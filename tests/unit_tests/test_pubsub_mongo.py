# SPDX-License-Identifier: LGPL-2.1-or-later
#
# Copyright (C) 2026 Collabora Limited
# Author: Denys Fedoryshchenko <denys.f@collabora.com>

"""Unit tests for the MongoDB-backed Pub/Sub Redis connection handling"""

import asyncio
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from redis import exceptions as redis_exceptions

from api.pubsub_mongo import PubSub, SubscriptionLimitError


@pytest.fixture
def mongo_pubsub(mocker):
    """PubSub instance backed by fakeredis and a dummy Mongo client"""
    pubsub = PubSub(mongo_client=MagicMock())
    mocker.patch.object(pubsub, "_redis", fakeredis.aioredis.FakeRedis())
    # Keep-alive timer is irrelevant here and needs a running loop thread
    mocker.patch.object(pubsub, "_start_keep_alive_timer")
    return pubsub


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redis_value,last_ack,events,expected",
    [
        (None, None, {}, 0),
        (3, 64, {"node": 17, "other": 42}, 64),
        (None, 7, {"node": 17, "other": 42, "expired": None}, 42),
        (75, 64, {"node": 17}, 75),
    ],
)
async def test_sequence_floor(
    mongo_pubsub, mocker, redis_value, last_ack, events, expected
):
    """An offset can outlive its event. Redis can be missing, stale or ahead."""
    p = mongo_pubsub
    states, history = AsyncMock(), AsyncMock()
    p._mongo_db = {
        p.SUBSCRIBER_STATE_COLLECTION: states,
        p.EVENT_HISTORY_COLLECTION: history,
    }
    states.find_one.return_value = (
        {"last_event_id": last_ack} if last_ack else None
    )
    history.distinct.return_value = list(events)

    def latest(query, fields, *, sort):
        assert sort == [("sequence_id", -1)]
        last = events[query["channel"]]
        return {"sequence_id": last} if last else None

    history.find_one.side_effect = latest
    if redis_value is not None:
        await p._redis.set(p.EVENT_SEQ_KEY, redis_value)
    mocker.patch.object(p, "_migrate_eventhistory_if_needed")
    mocker.patch.object(p, "_ensure_indexes")
    await p._init()
    assert int(await p._redis.get(p.EVENT_SEQ_KEY)) == expected
    assert await p._get_next_event_id() == expected + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reset_to", [None, 0])
async def test_idle_publisher_after_reset(mongo_pubsub, mocker, reset_to):
    """Another publisher stored event 1 while this worker was idle."""
    p = mongo_pubsub
    durable = mocker.patch.object(p, "_durable_sequence_floor", return_value=0)
    assert await p._recover_event_sequence() == 0
    durable.return_value = await p._redis.incr(p.EVENT_SEQ_KEY)
    if reset_to is None:
        await p._redis.delete(p.EVENT_SEQ_KEY)
    else:
        await p._redis.set(p.EVENT_SEQ_KEY, reset_to)
    assert await p._get_next_event_id() == 2


@pytest.mark.asyncio
async def test_recover_reset_counter(mongo_pubsub, mocker):
    """Handle counter loss with the API running, including new subscribers."""
    p = mongo_pubsub
    mocker.patch.object(p, "_durable_sequence_floor", return_value=500)
    await p._recover_event_sequence()
    assert await p._get_next_event_id() == 501
    await p._redis.delete(p.EVENT_SEQ_KEY)
    assert await p._current_event_id() == 501
    await p._redis.set(p.EVENT_SEQ_KEY, 5)
    ids = await asyncio.gather(*(p._get_next_event_id() for _ in range(12)))
    assert len(set(ids)) == 12 and min(ids) > 501


@pytest.mark.asyncio
async def test_racing_writer_never_rewound(mongo_pubsub, mocker):
    """Another worker advances the counter between WATCH and EXEC."""
    p = mongo_pubsub
    mocker.patch.object(p, "_durable_sequence_floor", return_value=800)
    original = p._redis.pipeline
    pipe = original()
    execute = pipe.execute

    async def racing_execute():
        await p._redis.set(p.EVENT_SEQ_KEY, 900)
        return await execute()

    mocker.patch.object(pipe, "execute", side_effect=racing_execute)
    mocker.patch.object(p._redis, "pipeline", side_effect=[pipe, original()])
    assert await p._recover_event_sequence() == 900
    assert await p._get_next_event_id() == 901


@pytest.mark.asyncio
async def test_continual_redis_resets_abort(mongo_pubsub, mocker):
    """Repeated rollback must fail rather than emit an old sequence."""
    p = mongo_pubsub
    mocker.patch.object(p, "_durable_sequence_floor", return_value=10)
    await p._recover_event_sequence()
    mocker.patch.object(p._redis, "incr", new=AsyncMock(return_value=1))
    with pytest.raises(RuntimeError, match="keeps regressing"):
        await p._get_next_event_id()


@pytest.mark.asyncio
async def test_cleanup_never_polled_subscription(mongo_pubsub):
    """
    Test Case: A subscription that was created but never polled must be
    removed once it is older than the stale cutoff.

    Expected Result:
        cleanup_stale_subscriptions() returns 1 and the subscription is
        gone from PubSub._subscriptions, releasing its Redis connection.
    """
    sub = await mongo_pubsub.subscribe("node", "test")
    assert mongo_pubsub._subscriptions[sub.id]["last_poll"] is None
    mongo_pubsub._subscriptions[sub.id]["created"] = (
        datetime.utcnow() - timedelta(minutes=20)
    )

    cleaned = await mongo_pubsub.cleanup_stale_subscriptions(15)

    assert cleaned == 1
    assert not mongo_pubsub._subscriptions


@pytest.mark.asyncio
async def test_cleanup_keeps_fresh_subscriptions(mongo_pubsub):
    """
    Test Case: Subscriptions that are either recently created or recently
    polled must survive the stale cleanup.

    Expected Result:
        cleanup_stale_subscriptions() returns 0 and both entries remain.
    """
    fresh = await mongo_pubsub.subscribe("node", "test")
    polled = await mongo_pubsub.subscribe("node", "test")
    mongo_pubsub._subscriptions[polled.id]["created"] = (
        datetime.utcnow() - timedelta(hours=5)
    )
    mongo_pubsub._subscriptions[polled.id]["last_poll"] = datetime.utcnow()

    cleaned = await mongo_pubsub.cleanup_stale_subscriptions(15)

    assert cleaned == 0
    assert set(mongo_pubsub._subscriptions) == {fresh.id, polled.id}


@pytest.mark.asyncio
async def test_rebuild_closes_old_redis_subscription(mongo_pubsub):
    """
    Test Case: Rebuilding the Redis subscription after a connection error
    must close the previous PubSub object.

    Expected Result:
        The old PubSub is unsubscribed and closed, and the subscription
        entry points at a new PubSub object.
    """
    sub = await mongo_pubsub.subscribe("node", "test")
    sub_data = mongo_pubsub._subscriptions[sub.id]
    old_redis_sub = AsyncMock()
    sub_data["redis_sub"] = old_redis_sub

    await mongo_pubsub._rebuild_redis_subscription(sub.id, sub, sub_data)

    old_redis_sub.unsubscribe.assert_awaited_once()
    old_redis_sub.aclose.assert_awaited_once()
    assert sub_data["redis_sub"] is not old_redis_sub
    assert (
        mongo_pubsub._subscriptions[sub.id]["redis_sub"]
        is sub_data["redis_sub"]
    )


@pytest.mark.asyncio
async def test_subscribe_failure_releases_connection(mongo_pubsub, mocker):
    """
    Test Case: When the Redis SUBSCRIBE command fails, the half-initialised
    PubSub must be closed and nothing recorded in PubSub._subscriptions.

    Expected Result:
        The Redis error propagates, the PubSub object is closed and no
        subscription entry is left behind.
    """
    failing_sub = AsyncMock()
    failing_sub.subscribe.side_effect = redis_exceptions.MaxConnectionsError(
        "Too many connections"
    )
    mocker.patch.object(
        mongo_pubsub._redis, "pubsub", MagicMock(return_value=failing_sub)
    )

    with pytest.raises(redis_exceptions.MaxConnectionsError):
        await mongo_pubsub.subscribe("node", "test")

    failing_sub.aclose.assert_awaited_once()
    assert not mongo_pubsub._subscriptions


@pytest.mark.asyncio
async def test_keep_alive_survives_redis_error(mongo_pubsub, mocker):
    """
    Test Case: A Redis error while publishing the keep-alive BEEP must not
    terminate the keep-alive loop.

    Expected Result:
        _keep_alive() keeps iterating after the failed publish and only
        stops once there are no channels left to keep alive.
    """
    await mongo_pubsub.subscribe("node", "test")
    publish = mocker.patch.object(
        mongo_pubsub,
        "_publish_keepalive",
        AsyncMock(side_effect=redis_exceptions.MaxConnectionsError("Too many")),
    )

    async def drop_channels(_period):
        # Simulate the last subscriber going away during the sleep
        mongo_pubsub._channels = set()

    mocker.patch("api.pubsub_mongo.asyncio.sleep", side_effect=drop_channels)

    await mongo_pubsub._keep_alive()

    publish.assert_awaited_once()


@pytest.mark.asyncio
async def test_subscription_limit_per_user(mongo_pubsub):
    """
    Test Case: A user may hold at most max_subscriptions_per_user active
    subscriptions; another user is not affected by that count.

    Expected Result:
        The 21st subscribe() for the same user raises
        SubscriptionLimitError while a different user can still subscribe.
    """
    limit = mongo_pubsub._settings.max_subscriptions_per_user
    assert limit == 20
    for _ in range(limit):
        sub = await mongo_pubsub.subscribe("node", "greedy")
        # Recently polled subscriptions are legitimately active
        mongo_pubsub._subscriptions[sub.id]["last_poll"] = datetime.utcnow()

    with pytest.raises(SubscriptionLimitError):
        await mongo_pubsub.subscribe("node", "greedy")

    other = await mongo_pubsub.subscribe("node", "other")
    assert other.user == "other"
    assert len(mongo_pubsub._subscriptions) == limit + 1


@pytest.mark.asyncio
async def test_subscribe_evicts_abandoned_subscriptions(mongo_pubsub):
    """
    Test Case: Never-polled subscriptions older than one minute belonging
    to the subscribing user are evicted before the limit is enforced, but
    fresh never-polled ones (client may still be about to listen) are kept.

    Expected Result:
        The old abandoned subscriptions disappear, the fresh one survives,
        and the new subscribe() succeeds despite the user having been at
        the limit.
    """
    limit = mongo_pubsub._settings.max_subscriptions_per_user
    old = datetime.utcnow() - timedelta(minutes=2)
    abandoned_ids = []
    for _ in range(limit - 1):
        sub = await mongo_pubsub.subscribe("node", "crashy")
        mongo_pubsub._subscriptions[sub.id]["created"] = old
        abandoned_ids.append(sub.id)
    fresh = await mongo_pubsub.subscribe("node", "crashy")

    new = await mongo_pubsub.subscribe("node", "crashy")

    remaining = set(mongo_pubsub._subscriptions)
    assert not remaining & set(abandoned_ids)
    assert remaining == {fresh.id, new.id}
