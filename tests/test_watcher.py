import asyncio
from pathlib import Path
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from telethon import errors
from telethon.tl import types
from telethon.tl.types import payments

import buyer
import config
import db
import watcher

OWNER = 1000


def mk(id=1, **kw):
    kw.setdefault("limited", True)
    kw.setdefault("availability_total", 100)
    kw.setdefault("availability_remains", 10)
    kw.setdefault("stars", 50)
    return types.StarGift(id=id, sticker=None, convert_stars=0, **kw)


def listing(*gifts, hash=1):
    return payments.StarGifts(hash=hash, gifts=list(gifts), chats=[], users=[])


class FakeDB:
    def __init__(self, auto=()):
        self.states, self.auto, self.set_calls = {}, list(auto), []

    async def gift_states(self, pool):
        return dict(self.states)

    async def set_gifts(self, pool, ids, state):
        self.set_calls.append((list(ids), state))
        for i in ids:
            self.states[i] = state

    async def auto_users(self, pool):
        return self.auto


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    watcher._cache.update(hash=0, gifts=[])
    buyer._paused_until.clear()
    buyer._stopped.clear()
    buyer._last_alert.clear()
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "OWNER_ID", OWNER)
    monkeypatch.setattr(config, "OWNER_STARS_BUDGET", 1000)


@pytest.fixture
def env(monkeypatch):
    f = FakeDB()
    for n in ("gift_states", "set_gifts", "auto_users"):
        monkeypatch.setattr(db, n, getattr(f, n), raising=False)
    bought = []

    async def buy(pool, bot, client, gift):
        bought.append(gift.id)

    monkeypatch.setattr(buyer, "buy_gift", buy)
    bot = MagicMock()
    bot.send_message = AsyncMock()
    replies = []  # scripted responses of GetStarGiftsRequest
    requests = []

    async def call(req):
        requests.append(req)
        r = replies.pop(0) if len(replies) > 1 else replies[0]
        if isinstance(r, BaseException):
            raise r
        return r

    client = AsyncMock(side_effect=call)
    return f, bot, client, bought, replies, requests


async def test_first_run_baselines_everything_and_buys_nothing(env):
    f, bot, client, bought, replies, _ = env
    replies.append(listing(mk(1), mk(2, auction=True), mk(3, require_premium=True)))
    await watcher.tick(None, bot, client)
    assert f.states == {1: "done", 2: "done", 3: "done"}
    assert bought == [] and bot.send_message.await_count == 0
    # later gift is a new one, not part of the baseline
    replies[:] = [listing(mk(1), mk(4), hash=2)]
    await watcher.tick(None, bot, client)
    assert bought == [4] and f.states[4] == "open"


async def test_routing_done_cases(env):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}
    unique = MagicMock(spec=types.StarGiftUnique)
    unique.id = 5
    replies.append(listing(mk(1, sold_out=True), mk(2, limited=None), unique, mk(3, auction=True, limited=None,
                                                                                    sold_out=True)))
    await watcher.tick(None, bot, client)
    assert f.states == {99: "done", 1: "done", 2: "done", 5: "done", 3: "done"}
    assert bought == [] and bot.send_message.await_count == 0


async def test_open_gift_is_bought_each_tick_until_sold_out(env):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}
    replies.append(listing(mk(1)))
    await watcher.tick(None, bot, client)
    await watcher.tick(None, bot, client)
    assert bought == [1, 1] and f.states[1] == "open"
    replies[:] = [listing(mk(1, sold_out=True), hash=2)]
    await watcher.tick(None, bot, client)
    assert bought == [1, 1] and f.states[1] == "done"


async def test_not_modified_retries_open_gifts_from_cache(env):
    f, bot, client, bought, replies, requests = env
    f.states = {99: "done"}
    replies.append(listing(mk(1), hash=77))
    await watcher.tick(None, bot, client)
    replies[:] = [payments.StarGiftsNotModified()]
    await watcher.tick(None, bot, client)
    assert bought == [1, 1]
    assert [r.hash for r in requests] == [0, 77]


async def test_restart_keeps_done_and_reads_full_list(env):
    f, bot, client, bought, replies, requests = env
    f.states = {1: "done", 2: "open"}
    replies.append(listing(mk(1), mk(2), hash=5))
    await watcher.tick(None, bot, client)  # "restart": cache empty, states from the db
    assert requests[0].hash == 0 and bought == [2]


async def test_gift_that_disappears_becomes_done(env):
    f, bot, client, _bought, replies, _ = env
    f.states = {1: "open", 99: "done"}
    replies.append(listing(mk(2)))
    await watcher.tick(None, bot, client)
    assert f.states[1] == "done"


async def test_locked_then_unlocked(env):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}
    replies.append(listing(mk(1, locked_until_date=datetime.now(UTC) + timedelta(hours=1))))
    await watcher.tick(None, bot, client)
    assert bought == [] and f.states[1] == "open"
    replies[:] = [listing(mk(1, locked_until_date=datetime.now(UTC) - timedelta(seconds=1)), hash=2)]
    await watcher.tick(None, bot, client)
    assert bought == [1]


async def test_auction_notifies_everybody_once(env):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}
    f.auto = [1, 2, OWNER]
    replies.append(listing(mk(1, auction=True, limited=None)))
    await watcher.tick(None, bot, client)
    await watcher.tick(None, bot, client)
    await asyncio.gather(*watcher._bg)  # notices go out in a background task
    assert sorted(c.args[0] for c in bot.send_message.await_args_list) == [1, 2, OWNER]
    assert bought == [] and f.states[1] == "done"


async def test_dry_run_reports_to_owner_and_buys_nothing(env, monkeypatch):
    f, bot, client, bought, replies, _ = env
    monkeypatch.setattr(config, "DRY_RUN", True)
    f.states = {99: "done"}
    replies.append(listing(mk(1), mk(2, require_premium=True)))
    await watcher.tick(None, bot, client)
    await watcher.tick(None, bot, client)
    assert bought == [] and f.states[1] == f.states[2] == "done"
    assert [c.args[0] for c in bot.send_message.await_args_list] == [OWNER, OWNER]


async def test_scarcest_first(env):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}
    replies.append(listing(mk(1, availability_total=5000), mk(2, availability_total=10), mk(3, availability_total=None),
                           mk(4, availability_total=300)))
    await watcher.tick(None, bot, client)
    assert bought == [2, 4, 1, 3]


async def test_error_in_one_gift_does_not_stop_others_or_mark_done(env, monkeypatch):
    f, bot, client, bought, replies, _ = env
    f.states = {99: "done"}

    async def buy(pool, bot, client, gift):
        if gift.id == 1:
            raise RuntimeError("boom")
        bought.append(gift.id)

    monkeypatch.setattr(buyer, "buy_gift", buy)
    replies.append(listing(mk(1, availability_total=1), mk(2)))
    await watcher.tick(None, bot, client)
    assert bought == [2] and f.states[1] == "open"


async def test_cancellation_propagates_out_of_tick(env, monkeypatch):
    f, bot, client, _bought, replies, _ = env
    f.states = {99: "done"}

    async def buy(*a):
        raise asyncio.CancelledError()

    monkeypatch.setattr(buyer, "buy_gift", buy)
    replies.append(listing(mk(1)))
    with pytest.raises(asyncio.CancelledError):
        await watcher.tick(None, bot, client)


async def test_unknown_on_one_gift_stops_the_route_for_the_tick(env, monkeypatch):
    # real buyer.buy_gift with a tiny in-memory db
    f, bot, client, _bought, replies, _ = env
    monkeypatch.undo()  # drop the fake buy_gift, then reinstall the db fakes
    f.states = {99: "done"}
    for n in ("gift_states", "set_gifts", "auto_users"):
        monkeypatch.setattr(db, n, getattr(f, n), raising=False)
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "OWNER_ID", OWNER)
    rows = []

    async def candidates(pool, gid, price, supply, route, owner):
        return [] if any(r == gid for r in rows) else [1]

    async def reserve(pool, uid, gid, route, price, debit, budget=None):
        rows.append(gid)
        return len(rows)

    async def settle(pool, pid, status, expected="reserved"):
        return True

    for fn in (candidates, reserve, settle):
        monkeypatch.setattr(db, fn.__name__, fn, raising=False)
    bot.send_gift = AsyncMock(side_effect=RuntimeError("timeout"))
    replies.append(listing(mk(1, availability_total=1), mk(2, availability_total=2)))
    await watcher.tick(None, bot, client)
    assert rows == [1] and bot.send_gift.await_count == 1
    assert "#1" in bot.send_message.await_args.args[1]


# ---------- run ----------

def run_client(authorized=True, me_id=OWNER, premium=True):
    c = MagicMock()
    c.connect, c.disconnect = AsyncMock(), AsyncMock()
    c.is_user_authorized = AsyncMock(return_value=authorized)
    c.get_me = AsyncMock(return_value=MagicMock(id=me_id, premium=premium))
    return c


async def test_run_unauthorized_alerts_and_returns(env):
    _, bot, _, *_ = env
    c = run_client(authorized=False)
    await asyncio.wait_for(watcher.run(None, bot, c), 2)
    assert bot.send_message.await_args.args[0] == OWNER
    c.disconnect.assert_awaited_once()


async def test_run_wrong_account_alerts_and_returns(env):
    _, bot, *_ = env
    await asyncio.wait_for(watcher.run(None, bot, run_client(me_id=5)), 2)
    assert bot.send_message.await_count == 1


async def test_run_not_premium_only_warns_and_survives_errors(env, monkeypatch):
    _, bot, *_ = env
    monkeypatch.setattr(watcher, "POLL_SECONDS", 0)
    calls = []

    async def tick(pool, bot, client):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        if len(calls) == 2:
            raise errors.FloodWaitError(None, 0)
        raise asyncio.CancelledError()

    monkeypatch.setattr(watcher, "tick", tick)
    c = run_client(premium=False)
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(watcher.run(None, bot, c), 5)
    assert len(calls) == 3 and bot.send_message.await_count == 1
    c.disconnect.assert_awaited_once()


def test_make_client_uses_no_flood_sleep(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "SESSION", str(tmp_path / "owner"))
    c = watcher.make_client()
    assert c.flood_sleep_threshold == 0
    assert (tmp_path / "owner.session").stat().st_mode & 0o777 == 0o600


async def test_auction_notice_does_not_block_the_tick(env):
    f, bot, client, bought, replies, _ = env
    f.states, f.auto = {99: "done"}, [1]
    gate = asyncio.Event()

    async def slow(*a, **k):
        await gate.wait()

    bot.send_message.side_effect = slow
    replies.append(listing(mk(1, auction=True, limited=None)))
    await asyncio.wait_for(watcher.tick(None, bot, client), 2)  # would hang if notices were awaited inline
    assert len(watcher._bg) == 1  # strong reference kept
    gate.set()
    await asyncio.gather(*watcher._bg)
    await asyncio.sleep(0)
    assert not watcher._bg


async def test_gift_list_request_has_a_timeout(env, monkeypatch):
    f, bot, client, bought, replies, _ = env
    monkeypatch.setattr(watcher, "GIFT_LIST_TIMEOUT", 0.05)

    async def hang(req):
        await asyncio.sleep(10)

    client.side_effect = hang
    with pytest.raises(asyncio.TimeoutError):
        await watcher.tick(None, bot, client)


def test_make_client_retries(tmp_path, monkeypatch):
    monkeypatch.setattr(watcher, "SESSION", str(tmp_path / "owner"))
    c = watcher.make_client(request_retries=0)
    assert c._request_retries == 0 and c._connection_retries == -1
    assert watcher.make_client()._request_retries == 1  # login keeps retries (DC migration)


def test_session_path_does_not_depend_on_cwd():
    assert watcher.SESSION == str(Path(watcher.__file__).parent / "owner")
