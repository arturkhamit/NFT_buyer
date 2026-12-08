import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import exceptions as aio
from telethon import errors
from telethon.tl import functions, types
from telethon.tl.types import payments

import buyer
import config
import db

OWNER = 1000


def mk(id=1, stars=50, **kw):
    kw.setdefault("limited", True)
    kw.setdefault("availability_remains", 10)
    kw.setdefault("availability_total", 100)
    return types.StarGift(id=id, sticker=None, stars=stars, convert_stars=0, **kw)


class FakeDB:
    """In-memory stand-in for the db contract: one copy per user."""

    def __init__(self, users, copies=1):
        self.users, self.copies = list(users), copies
        self.rows, self.calls, self.fail_settle, self.deny = {}, [], False, set()

    async def candidates(self, pool, gift_id, price, supply, route, owner_id):
        self.calls.append(("candidates", gift_id, price, supply, route, owner_id))
        users = [owner_id] if route == "owner" else self.users
        return [u for u in users if sum(r["user"] == u and r["status"] != "released" for r in self.rows.values()) < self.copies]

    async def reserve(self, pool, user_id, gift_id, route, price, debit, budget=None):
        if user_id in self.deny:
            return None
        pid = len(self.rows) + 1
        self.rows[pid] = {"user": user_id, "gift": gift_id, "route": route, "price": price,
                              "debit": debit, "budget": budget, "status": "reserved"}
        return pid

    async def settle(self, pool, pid, status, expected="reserved"):
        if self.fail_settle:
            raise RuntimeError("db down")
        self.rows[pid]["status"] = status
        return True

    def statuses(self):
        return [r["status"] for r in self.rows.values()]


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    buyer._paused_until.clear()
    buyer._stopped.clear()
    buyer._last_alert.clear()
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "OWNER_ID", OWNER)
    monkeypatch.setattr(config, "OWNER_STARS_BUDGET", 1000)


@pytest.fixture
def fdb(monkeypatch):
    def install(users, copies=1):
        f = FakeDB(users, copies)
        for name in ("candidates", "reserve", "settle"):
            monkeypatch.setattr(db, name, getattr(f, name), raising=False)
        return f
    return install


def bot_with(*results):
    """Bot whose send_gift yields the given results (exceptions are raised) in order, then repeats the last."""
    bot = MagicMock()
    seq = list(results) or [True]

    async def send_gift(**kw):
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, BaseException):
            raise r
        return r

    bot.send_gift = AsyncMock(side_effect=send_gift)
    bot.send_message = AsyncMock()
    return bot


def tg(cls, msg="x", **kw):
    return cls(method=MagicMock(), message=msg, **kw)


def form(total=50, currency="XTR", gift_total=None):
    inv = types.Invoice(currency=currency, prices=[types.LabeledPrice("a", total - 1), types.LabeledPrice("b", 1)])
    return payments.PaymentFormStarGift(form_id=7, invoice=inv)


def client_with(form_result=None, send_result=None):
    """Telethon client: GetPaymentForm -> form_result, SendStarsForm -> send_result (exception is raised)."""
    sent = []

    async def call(req):
        r = form_result if isinstance(req, functions.payments.GetPaymentFormRequest) else send_result
        if isinstance(req, functions.payments.SendStarsFormRequest):
            sent.append(req)
        if isinstance(r, BaseException):
            raise r
        return r

    c = AsyncMock(side_effect=call)
    c.sent = sent
    return c


OK = payments.PaymentResult(updates=types.UpdatesTooLong())


# ---------- send_bot ----------

async def test_send_bot_sent():
    bot = bot_with(True)
    assert await buyer.send_bot(bot, 5, mk(id=77)) == "sent"
    bot.send_gift.assert_awaited_once_with(gift_id="77", user_id=5)


@pytest.mark.parametrize("cls", [aio.TelegramBadRequest, aio.TelegramForbiddenError, aio.TelegramNotFound,
                                 aio.TelegramUnauthorizedError])
async def test_send_bot_definite_refusal(cls):
    assert await buyer.send_bot(bot_with(tg(cls, "USER_DISALLOWED")), 5, mk()) == "failed"


async def test_send_bot_balance_too_low_is_released_and_pauses():
    out = await buyer.send_bot(bot_with(tg(aio.TelegramBadRequest, "not enough: balance_too_low")), 5, mk())
    assert out == "released" and out.detail == "BALANCE_TOO_LOW" and buyer.is_paused("bot")
    assert not buyer.is_paused("owner")


async def test_send_bot_retry_after_is_released_and_pauses():
    out = await buyer.send_bot(bot_with(tg(aio.TelegramRetryAfter, "flood", retry_after=30)), 5, mk())
    assert out == "released" and buyer.is_paused("bot") and not buyer.is_paused("owner")


@pytest.mark.parametrize("exc", [tg(aio.TelegramServerError), tg(aio.TelegramNetworkError), tg(aio.TelegramConflictError),
                                 tg(aio.RestartingTelegram), TimeoutError(), RuntimeError("boom")])
async def test_send_bot_everything_else_is_unknown(exc):
    assert await buyer.send_bot(bot_with(exc), 5, mk()) == "unknown"


async def test_send_bot_non_true_result_is_unknown():
    assert await buyer.send_bot(bot_with(False), 5, mk()) == "unknown"


async def test_send_bot_cancel_propagates():
    with pytest.raises(asyncio.CancelledError):
        await buyer.send_bot(bot_with(asyncio.CancelledError()), 5, mk())


# ---------- send_owner ----------

async def test_send_owner_sent_uses_self_peer_and_form_id():
    c = client_with(form(50), OK)
    assert await buyer.send_owner(c, mk(id=9, stars=50)) == "sent"
    inv = c.await_args_list[0].args[0].invoice
    assert isinstance(inv.peer, types.InputPeerSelf) and inv.gift_id == 9
    assert c.sent[0].form_id == 7


@pytest.mark.parametrize("f", [form(49), form(51), form(50, currency="USD"), object()])
async def test_send_owner_form_mismatch_sends_nothing(f):
    c = client_with(f, OK)
    assert await buyer.send_owner(c, mk(stars=50)) == "failed"
    assert c.sent == []


async def test_send_owner_verification_needed_is_unknown():
    c = client_with(form(), payments.PaymentVerificationNeeded(url="https://x"))
    assert await buyer.send_owner(c, mk(stars=50)) == "unknown"


@pytest.mark.parametrize("exc", [
    errors.BadRequestError(None, "STARGIFT_USAGE_LIMITED", 400),  # the old allowlist
    errors.BadRequestError(None, "BALANCE_TOO_LOW", 400),
    errors.FloodWaitError(None, 30),
    errors.PeerIdInvalidError(None),
])
async def test_send_owner_every_error_after_send_is_unknown(exc):
    # Telethon may resend SendStarsForm itself, so nothing after the send proves "not charged".
    c = client_with(form(), exc)
    assert await buyer.send_owner(c, mk(stars=50)) == "unknown"
    assert len(c.sent) == 1 and not buyer.is_paused("bot")


async def test_send_owner_generated_error_class_is_recognised_before_send():
    # PeerIdInvalidError has class-level message 'BAD_REQUEST'; the code must come from the class.
    e = errors.PeerIdInvalidError(None)
    out = await buyer.send_owner(client_with(e, OK), mk(stars=50))
    assert out == "failed" and out.detail == "PEER_ID_INVALID"


async def test_send_owner_unlisted_rpc_error_after_send_is_unknown():
    assert await buyer.send_owner(client_with(form(), errors.BadRequestError(None, "SOMETHING_NEW", 400)),
                                  mk(stars=50)) == "unknown"
    assert await buyer.send_owner(client_with(form(), errors.ServerError(None, "INTERNAL", 500)),
                                  mk(stars=50)) == "unknown"
    # generated class that is not on the allowlist
    assert await buyer.send_owner(client_with(form(), errors.AboutTooLongError(None)), mk(stars=50)) == "unknown"


async def test_send_owner_form_submit_duplicate_is_unknown():
    c = client_with(form(), errors.BadRequestError(None, "FORM_SUBMIT_DUPLICATE", 400))
    assert await buyer.send_owner(c, mk(stars=50)) == "unknown"


async def test_send_owner_timeout_after_send_is_unknown():
    assert await buyer.send_owner(client_with(form(), TimeoutError()), mk(stars=50)) == "unknown"


@pytest.mark.parametrize("exc", [errors.BadRequestError(None, "SOMETHING_NEW", 400), ConnectionError()])
async def test_send_owner_any_failure_before_send_is_failed(exc):
    c = client_with(exc, OK)
    assert await buyer.send_owner(c, mk(stars=50)) == "failed"
    assert c.sent == []


async def test_send_owner_flood_before_send_is_released_and_pauses_owner_only():
    c = client_with(errors.FloodWaitError(None, 30), OK)
    assert await buyer.send_owner(c, mk(stars=50)) == "released"
    assert buyer.is_paused("owner") and not buyer.is_paused("bot")


async def test_send_owner_balance_too_low_before_send_is_released():
    c = client_with(errors.BadRequestError(None, "BALANCE_TOO_LOW", 400), OK)
    out = await buyer.send_owner(c, mk(stars=50))
    assert out == "released" and out.detail == "BALANCE_TOO_LOW"


async def test_send_owner_cancel_propagates():
    with pytest.raises(asyncio.CancelledError):
        await buyer.send_owner(client_with(form(), asyncio.CancelledError()), mk(stars=50))


# ---------- DRY_RUN ----------

async def test_dry_run_blocks_every_money_call(monkeypatch, fdb):
    monkeypatch.setattr(config, "DRY_RUN", True)
    f = fdb([1, 2])
    bot, c = bot_with(True), client_with(form(), OK)
    with pytest.raises(RuntimeError):
        await buyer.send_bot(bot, 1, mk())
    with pytest.raises(RuntimeError):
        await buyer.send_owner(c, mk(stars=50))
    await buyer.buy_gift(None, bot, c, mk())
    await buyer.buy_gift(None, bot, c, mk(require_premium=True))
    bot.send_gift.assert_not_awaited()
    c.assert_not_awaited()
    assert f.rows == {} and f.calls == []


# ---------- buy_gift: bot route ----------

async def test_bot_route_buys_for_everybody_and_notifies(fdb):
    f = fdb([1, 2, OWNER])
    bot = bot_with(True)
    await buyer.buy_gift(None, bot, client_with(), mk(id=5, stars=50))
    assert f.statuses() == ["sent"] * 3
    assert all(r["route"] == "bot" and r["debit"] == 50 and r["budget"] is None for r in f.rows.values())
    assert sorted(c.kwargs["user_id"] for c in bot.send_gift.await_args_list) == [1, 2, OWNER]
    assert sorted(c.args[0] for c in bot.send_message.await_args_list) == [1, 2, OWNER]
    assert f.calls[0] == ("candidates", 5, 50, 100, "bot", OWNER)


async def test_bot_route_stops_at_remaining_copies(fdb):
    f = fdb([1, 2, 3])
    bot = bot_with(True)
    await buyer.buy_gift(None, bot, client_with(), mk(availability_remains=2))
    assert f.statuses() == ["sent", "sent"]


async def test_bot_route_rounds_give_each_user_copies(fdb):
    f = fdb([1, 2], copies=2)
    await buyer.buy_gift(None, bot_with(True), client_with(), mk())
    assert [r["user"] for r in f.rows.values()] == [1, 2, 1, 2]


async def test_bot_failed_is_settled_and_others_still_served(fdb):
    f = fdb([1, 2])
    bot = bot_with(tg(aio.TelegramForbiddenError, "bot was blocked by the user"), True)
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["failed", "sent"]


async def test_bot_failed_sold_out_stops_gift(fdb):
    f = fdb([1, 2, 3])
    bot = bot_with(tg(aio.TelegramBadRequest, "STARGIFT_USAGE_LIMITED"))
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["failed"]


async def test_released_stops_pass_without_hot_loop(fdb):
    f = fdb([1, 2, 3])
    bot = bot_with(tg(aio.TelegramRetryAfter, "flood", retry_after=30))
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["released"] and bot.send_gift.await_count == 1
    # route stays paused: a second call on another gift does not even reserve
    await buyer.buy_gift(None, bot, client_with(), mk(id=2))
    assert len(f.rows) == 1


async def test_bot_flood_does_not_pause_owner_route(fdb):
    f = fdb([1])
    bot = bot_with(tg(aio.TelegramRetryAfter, "flood", retry_after=30))
    await buyer.buy_gift(None, bot, client_with(), mk())
    c = client_with(form(), OK)
    await buyer.buy_gift(None, bot, c, mk(id=2, require_premium=True))
    assert f.rows[2]["route"] == "owner" and f.rows[2]["status"] == "sent"


async def test_balance_alert_is_throttled(fdb):
    fdb([1])
    bot = bot_with(tg(aio.TelegramBadRequest, "BALANCE_TOO_LOW"))
    await buyer.buy_gift(None, bot, client_with(), mk())
    buyer._paused_until.clear()
    await buyer.buy_gift(None, bot, client_with(), mk(id=2))
    assert bot.send_gift.await_count == 2
    assert bot.send_message.await_count == 1  # one alert to the owner, not two


async def test_unknown_alerts_with_purchase_id_and_stops_route(fdb):
    f = fdb([1, 2])
    bot = bot_with(RuntimeError("timeout"))
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["unknown"] and bot.send_gift.await_count == 1
    (call,) = bot.send_message.await_args_list
    assert call.args[0] == OWNER and "#1" in call.args[1]
    assert buyer.is_paused("bot")
    buyer._paused_until.clear()
    # other gifts on the same route are not tried in this tick, but are in the next
    await buyer.buy_gift(None, bot, client_with(), mk(id=2))
    assert len(f.rows) == 1
    buyer.new_tick()
    await buyer.buy_gift(None, bot, client_with(), mk(id=2))
    assert len(f.rows) == 2


async def test_settle_failure_leaves_reserved_and_alerts(fdb):
    f = fdb([1, 2])
    f.fail_settle = True
    bot = bot_with(True)
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["reserved"] and bot.send_gift.await_count == 1
    (call,) = bot.send_message.await_args_list  # no notification to the user, only the owner alert
    assert call.args[0] == OWNER


async def test_cancellation_during_send_leaves_row_reserved(fdb):
    f = fdb([1, 2])
    with pytest.raises(asyncio.CancelledError):
        await buyer.buy_gift(None, bot_with(asyncio.CancelledError()), client_with(), mk())
    assert f.statuses() == ["reserved"]


async def test_failed_notification_does_not_break_buying(fdb):
    f = fdb([1, 2])
    bot = bot_with(True)
    bot.send_message = AsyncMock(side_effect=aio.TelegramForbiddenError(MagicMock(), "blocked"))
    await buyer.buy_gift(None, bot, client_with(), mk())
    assert f.statuses() == ["sent", "sent"]


async def test_reserve_none_everywhere_terminates(fdb):
    f = fdb([1, 2, 3])
    f.deny = {1, 2, 3}
    bot = bot_with(True)
    await asyncio.wait_for(buyer.buy_gift(None, bot, client_with(), mk()), 2)
    bot.send_gift.assert_not_awaited()


async def test_rounds_are_capped_even_if_candidates_never_shrink(fdb, monkeypatch):
    f = fdb([1])

    async def same(*a):
        return [1]

    monkeypatch.setattr(db, "candidates", same, raising=False)
    monkeypatch.setattr(buyer, "MAX_ROUNDS", 4)
    bot = bot_with(True)
    await asyncio.wait_for(buyer.buy_gift(None, bot, client_with(), mk(availability_remains=None)), 2)
    assert len(f.rows) == 4


# ---------- buy_gift: owner route ----------

async def test_premium_goes_only_to_owner_never_through_bot(fdb):
    f = fdb([1, 2, OWNER])
    bot, c = bot_with(True), client_with(form(), OK)
    await buyer.buy_gift(None, bot, c, mk(stars=50, require_premium=True))
    bot.send_gift.assert_not_awaited()
    assert [r["user"] for r in f.rows.values()] == [OWNER]
    r = f.rows[1]
    assert r["route"] == "owner" and r["debit"] == 0 and r["budget"] == 1000 and r["status"] == "sent"
    assert f.calls[0][4:] == ("owner", OWNER)
    assert len(c.sent) == 1


async def test_premium_with_zero_budget_does_nothing(fdb, monkeypatch):
    monkeypatch.setattr(config, "OWNER_STARS_BUDGET", 0)
    f = fdb([OWNER])
    bot, c = bot_with(True), client_with(form(), OK)
    await buyer.buy_gift(None, bot, c, mk(require_premium=True))
    assert f.rows == {} and f.calls == []
    bot.send_gift.assert_not_awaited()
    c.assert_not_awaited()


async def test_premium_price_mismatch_sends_nothing_and_fails(fdb):
    f = fdb([OWNER])
    c = client_with(form(49), OK)
    await buyer.buy_gift(None, bot_with(True), c, mk(stars=50, require_premium=True))
    assert c.sent == [] and f.statuses() == ["failed"]


async def test_per_user_remains_limits_owner_copies(fdb):
    f = fdb([OWNER], copies=5)
    c = client_with(form(), OK)
    await buyer.buy_gift(None, bot_with(True), c, mk(stars=50, require_premium=True, per_user_remains=2))
    assert f.statuses() == ["sent", "sent"] and len(c.sent) == 2


async def test_per_user_remains_zero_buys_nothing(fdb):
    f = fdb([OWNER])
    await buyer.buy_gift(None, bot_with(True), client_with(form(), OK),
                         mk(stars=50, require_premium=True, per_user_remains=0))
    assert f.rows == {}


async def test_owner_failed_stops_gift(fdb):
    f = fdb([OWNER], copies=5)
    c = client_with(form(49), OK)  # price mismatch: refused before anything is sent
    await buyer.buy_gift(None, bot_with(True), c, mk(stars=50, require_premium=True))
    assert f.statuses() == ["failed"]


async def test_owner_unknown_alerts_and_never_credits(fdb):
    f = fdb([OWNER], copies=5)
    bot = bot_with(True)
    c = client_with(form(), errors.BadRequestError(None, "FORM_SUBMIT_DUPLICATE", 400))
    await buyer.buy_gift(None, bot, c, mk(stars=50, require_premium=True))
    assert f.statuses() == ["unknown"]
    assert "#1" in bot.send_message.await_args.args[1]


async def test_owner_flood_released(fdb):
    f = fdb([OWNER], copies=5)
    c = client_with(errors.FloodWaitError(None, 20), OK)
    await buyer.buy_gift(None, bot_with(True), c, mk(stars=50, require_premium=True))
    assert f.statuses() == ["released"] and buyer.is_paused("owner")


async def test_unknown_pauses_route_beyond_the_tick(fdb):
    fdb([1, 2])
    await buyer.buy_gift(None, bot_with(RuntimeError("down")), client_with(), mk())
    buyer.new_tick()
    assert buyer.is_paused("bot") and not buyer.is_paused("owner")
    assert buyer._paused_until["bot"] - __import__("time").monotonic() > buyer.UNKNOWN_PAUSE - 5


async def test_send_bot_form_submit_duplicate_is_unknown():
    out = await buyer.send_bot(bot_with(tg(aio.TelegramBadRequest, "Bad Request: FORM_SUBMIT_DUPLICATE")), 5, mk())
    assert out == "unknown"


async def test_notify_and_alert_use_short_timeout():
    bot = bot_with(True)
    await buyer.notify(bot, 5, "x")
    await buyer.alert(bot, "y")
    assert [c.kwargs["request_timeout"] for c in bot.send_message.await_args_list] == [5, 5]
