"""End to end without Telegram: real PostgreSQL, real db/buyer/watcher/bot handlers, fake Bot and Telethon client.

After every step: sum(balances) == credited payments - debits of purchases in reserved/sent/unknown.
"""
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import StarTransaction, StarTransactions, SuccessfulPayment, TransactionPartnerUser, User
from telethon.tl import functions, types
from telethon.tl.types import payments

import bot as botmod
import buyer
import config
import db
import watcher

OWNER, A, B = 1000, 2001, 2002


def gift(id, stars=50, **kw):
    kw.setdefault("limited", True)
    kw.setdefault("availability_total", 100)
    kw.setdefault("availability_remains", 10)
    return types.StarGift(id=id, sticker=None, stars=stars, convert_stars=0, title=f"g{id}", **kw)


def listing(*gifts, hash=1):
    return payments.StarGifts(hash=hash, gifts=list(gifts), chats=[], users=[])


class World:
    def __init__(self, pool):
        self.pool, self.gifts, self.bot_sends, self.owner_sends = pool, [], [], []
        self.send_gift_error = None
        self.refund_error = None
        self.bot = MagicMock(spec=Bot)
        self.bot.send_message = AsyncMock()
        self.bot.send_invoice = AsyncMock()
        self.bot.send_gift = AsyncMock(side_effect=self._send_gift)
        self.bot.refund_star_payment = AsyncMock(side_effect=self._refund)
        self.client = AsyncMock(side_effect=self._call)
        self.not_modified = False

    async def _send_gift(self, gift_id, user_id):
        if self.send_gift_error:
            raise self.send_gift_error
        self.bot_sends.append((int(gift_id), user_id))
        return True

    async def _refund(self, user_id, telegram_payment_charge_id):
        if self.refund_error:
            raise self.refund_error

    async def _call(self, req):
        if isinstance(req, functions.payments.GetStarGiftsRequest):
            return payments.StarGiftsNotModified() if self.not_modified else listing(*self.gifts, hash=len(self.gifts) + 1)
        if isinstance(req, functions.payments.GetPaymentFormRequest):
            g = next(g for g in self.gifts if g.id == req.invoice.gift_id)
            inv = types.Invoice(currency="XTR", prices=[types.LabeledPrice("x", g.stars)])
            return payments.PaymentFormStarGift(form_id=g.id, invoice=inv)
        self.owner_sends.append(req.form_id)
        return payments.PaymentResult(updates=types.UpdatesTooLong())

    async def tick(self):
        await watcher.tick(self.pool, self.bot, self.client)

    async def invariant(self):
        credited = await self.pool.fetchval("SELECT COALESCE(sum(amount), 0) FROM payments WHERE status = 'credited'")
        held = await self.pool.fetchval(
            "SELECT COALESCE(sum(debit), 0) FROM purchases WHERE status IN ('reserved', 'sent', 'unknown')")
        assert await self.pool.fetchval("SELECT COALESCE(sum(stars), 0) FROM users") == credited - held

    async def pay(self, uid, charge, amount):
        m = MagicMock()
        m.from_user.id, m.answer = uid, AsyncMock()
        m.successful_payment = SuccessfulPayment(currency="XTR", total_amount=amount, invoice_payload="topup",
                                                 telegram_payment_charge_id=charge, provider_payment_charge_id="p")
        await botmod.process_successful_payment(m, self.bot, self.pool)

    async def command(self, handler, uid, args=None, **kw):
        m, c = MagicMock(), MagicMock()
        m.from_user.id, m.answer, c.args = uid, AsyncMock(), args
        await handler(m, c, *kw.get("extra", ()), self.pool) if handler is botmod.cmd_auto else \
            await handler(m, c, self.bot, self.pool) if handler is botmod.cmd_refund else await handler(m, c, self.pool)
        return m.answer.await_args.args[0]

    def alerts(self):
        return [c.args[1] for c in self.bot.send_message.await_args_list if c.args[0] == OWNER]

    async def bal(self, uid):
        return await db.get_stars(self.pool, uid)

    async def rows(self, **where):
        q = " AND ".join(f"{k} = ${i}" for i, k in enumerate(where, 1)) or "true"
        return await self.pool.fetch(f"SELECT * FROM purchases WHERE {q} ORDER BY id", *where.values())


@pytest.fixture
def w(pool, monkeypatch):
    watcher._cache.update(hash=0, gifts=[])
    for attr in ("_paused_until", "_stopped", "_last_alert"):
        getattr(buyer, attr).clear()
    monkeypatch.setattr(config, "DRY_RUN", False)
    monkeypatch.setattr(config, "OWNER_ID", OWNER)
    monkeypatch.setattr(config, "OWNER_STARS_BUDGET", 200)
    return World(pool)


async def test_full_life_cycle(w):
    inv = w.invariant
    # top-ups, duplicate delivery of the same payment credits once
    await w.pay(A, "cA", 200); await w.pay(A, "cA", 200)
    await w.pay(B, "cB", 60); await w.pay(B, "cB2", 10); await w.pay(OWNER, "cO", 100)
    assert [await w.bal(u) for u in (A, B, OWNER)] == [200, 70, 100]
    await inv()
    for uid in (A, B, OWNER):
        assert "включена" in await w.command(botmod.cmd_auto, uid, "500 10000 1")

    # first tick: baseline, nothing bought even though everybody could afford it
    w.gifts = [gift(1)]
    await w.tick(); await inv()
    assert w.bot_sends == [] and await db.gift_states(w.pool) == {1: "done"}

    # regular, premium, auction, locked, too expensive for most
    locked = gift(13, locked_until_date=datetime.now(UTC) + timedelta(hours=1))
    w.gifts = [gift(1), gift(10), gift(11, 80, require_premium=True), gift(12, auction=True, limited=None), locked,
               gift(14, 150)]
    await w.tick(); await inv()
    assert sorted(w.bot_sends) == sorted([(10, A), (10, B), (10, OWNER), (14, A)])  # B 70<150, owner 50<150
    assert w.owner_sends == [11]
    prem = await w.rows(gift_id=11)
    assert [(r["user_id"], r["route"], r["debit"], r["status"]) for r in prem] == [(OWNER, "owner", 0, "sent")]
    assert await w.bal(OWNER) == 50 and await w.bal(B) == 20 and await w.bal(A) == 0
    assert await db.gift_states(w.pool) == {1: "done", 10: "open", 11: "open", 12: "done", 13: "open", 14: "open"}
    auction_notes = [c.args[0] for c in w.bot.send_message.await_args_list if "Аукцион" in c.args[1]]
    assert sorted(auction_notes) == [OWNER, A, B]

    # not modified: nothing is bought twice (copies=1)
    w.not_modified = True
    await w.tick(); await inv()
    assert len(w.bot_sends) == 4 and w.owner_sends == [11] and not await w.rows(gift_id=13)
    w.not_modified = False

    # lock ends -> bought
    w.gifts = [g if g.id != 13 else gift(13) for g in w.gifts]
    await w.tick(); await inv()
    assert sorted(r["user_id"] for r in await w.rows(gift_id=13)) == [OWNER]  # A has 0, B 20 < 50, owner 50 -> only owner
    assert await w.bal(OWNER) == 0

    # Telegram timeout on the bot route: unknown, debit stays held, never retried, alert has the id
    await w.pay(A, "cA2", 100)
    await inv()
    w.send_gift_error = TelegramNetworkError(method=MagicMock(), message="timeout")
    w.gifts.append(gift(20, 30))
    n_sends = len(w.bot_sends)
    await w.tick(); await inv()
    (unk,) = await w.rows(status="unknown")  # open gifts are retried: the new money buys one, route then stops
    assert any(f"#{unk['id']}" in a and "/resolve" in a for a in w.alerts())
    w.send_gift_error = None
    await w.tick(); await inv()
    assert len(w.bot_sends) == n_sends
    assert len(await w.rows(status="unknown")) == 1 and not await w.rows(gift_id=20)  # route paused: no retry
    assert "закрыта" in await w.command(botmod.cmd_resolve, OWNER, f"{unk['id']} failed")
    await inv()
    assert "не найдена" in await w.command(botmod.cmd_resolve, OWNER, f"{unk['id']} failed")  # twice: no double credit
    await inv()

    # refund: Telegram error leaves 'refunding' (balance held), rerun finishes without a second debit
    before = await w.bal(B)
    w.refund_error = TelegramNetworkError(method=MagicMock(), message="boom")
    await w.command(botmod.cmd_refund, OWNER, "cB2"); await inv()
    assert await w.bal(B) == before - 10 and await db.payment_status(w.pool, "cB2") == "refunding"
    w.refund_error = None
    await w.command(botmod.cmd_refund, OWNER, "cB2"); await inv()
    assert await w.bal(B) == before - 10 and await db.payment_status(w.pool, "cB2") == "refunded"
    assert "Нельзя" in await w.command(botmod.cmd_refund, OWNER, "cB2")  # already refunded
    assert "Нельзя" in await w.command(botmod.cmd_refund, OWNER, "cB")  # B no longer has 60

    # restart with a reserved row (crash mid-send) -> unknown; reconciliation credits only the lost top-up
    pid = await db.reserve(w.pool, A, 99, "bot", 10, 10)
    assert pid is not None
    for r in await db.recover_reserved(w.pool):
        await botmod.alert_owner(w.bot, f"#{r['id']}")
    assert (await w.rows(id=pid))[0]["status"] == "unknown"
    await inv()

    def tx(id, amount, uid, payload="topup", outgoing=False):
        p = TransactionPartnerUser(transaction_type="invoice_payment", user=User(id=uid, is_bot=False, first_name="t"),
                                   invoice_payload=payload)
        return StarTransaction(id=id, amount=amount, date=datetime.now(), **({"receiver": p} if outgoing else {"source": p}))

    known = [tx("cA", 200, A), tx("cB2", 10, B), tx("cB2", 10, B, outgoing=True)]
    lost = [tx("cLost", 40, B), tx("cOld", 25, B, payload="old"), tx("cLostRefunded", 15, B),
            tx("cLostRefunded", 15, B, outgoing=True)]
    w.bot.get_star_transactions = AsyncMock(return_value=StarTransactions(transactions=known + lost))
    b0 = await w.bal(B)
    assert await botmod.reconcile_payments(w.pool, w.bot) == 1
    assert await botmod.reconcile_payments(w.pool, w.bot) == 0  # idempotent
    assert await w.bal(B) == b0 + 40
    await inv()


async def test_dry_run_end_to_end_spends_nothing(w, monkeypatch):
    monkeypatch.setattr(config, "DRY_RUN", True)
    await w.pay(A, "cA", 200)
    await w.command(botmod.cmd_auto, A, "500 10000 5")
    w.gifts = [gift(1)]
    await w.tick()
    w.gifts += [gift(10), gift(11, 80, require_premium=True)]
    await w.tick(); await w.tick()
    assert w.bot_sends == [] and w.owner_sends == [] and not await w.rows()
    assert await w.bal(A) == 200
    assert sum("DRY_RUN" in a for a in w.alerts()) == 2  # one report per new gift, not per tick
    await w.invariant()
