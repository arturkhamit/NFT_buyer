import os
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

# Only used if conftest.py is missing; conftest sets the same names before config is imported.
for _k, _v in {"BOT_TOKEN": "123456:TEST", "API_ID": "1", "API_HASH": "x", "OWNER_ID": "1000",
               "DB_USER": "u", "DB_PASSWORD": "p"}.items():
    os.environ.setdefault(_k, _v)

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramNetworkError
from aiogram.fsm.storage.base import StorageKey
from aiogram.methods import AnswerPreCheckoutQuery, TelegramMethod
from aiogram.types import Chat, Message, RefundedPayment, SuccessfulPayment, Update, User

import bot as botmod
import config
import db
from html_check import assert_html

OWNER = config.OWNER_ID
USER = 555
POOL = object()


def msg(text=None, uid=USER, **kw):
    m = MagicMock()
    m.text = text
    m.from_user.id = uid
    m.chat.id = uid
    m.chat.type = "private"
    m.answer = AsyncMock()
    m.successful_payment = kw.get("payment")
    return m


def said(m):
    assert_html(m.answer.await_args.args[0])
    return m.answer.await_args.args[0]


def cmd(args=None):
    c = MagicMock()
    c.args = args
    return c


def payment(charge="ch1", amount=50, payload="topup", currency="XTR"):
    return SuccessfulPayment(currency=currency, total_amount=amount, invoice_payload=payload,
                             telegram_payment_charge_id=charge, provider_payment_charge_id="p")


@pytest.fixture
def d(monkeypatch):
    """Mock every db function the bot uses."""
    names = ["external_refund", "payment_status", "credit_payment", "add_user", "get_stars", "set_auto", "get_auto", "stop_auto", "books", "begin_refund",
             "end_refund", "settle"]
    for n in names:
        monkeypatch.setattr(db, n, AsyncMock(), raising=False)
    db.get_stars.return_value = 7
    db.get_auto.return_value = None
    db.external_refund.return_value = None
    return db


@pytest.fixture
def bot():
    b = MagicMock(spec=Bot)
    b.send_message = AsyncMock()
    b.send_invoice = AsyncMock()
    b.answer_pre_checkout_query = AsyncMock()
    b.refund_star_payment = AsyncMock()
    b.get_my_star_balance = AsyncMock()
    return b


# ---------- top-up amount ----------

@pytest.mark.parametrize("text", ["abc", "0", "-5", "10001", "1.5", "", "²", "١٢", "99999999999999999999"])
async def test_bad_amount_keeps_state_and_no_invoice(bot, text):
    state = AsyncMock()
    m = msg(text)
    await botmod.topup_amount(m, bot, state)
    bot.send_invoice.assert_not_awaited()
    state.clear.assert_not_awaited()
    assert "от 1 до 10\u00a0000" in said(m)


@pytest.mark.parametrize("text,amount", [("1", 1), (" 250 ", 250), ("10000", 10000)])
async def test_good_amount_sends_invoice(bot, text, amount):
    state = AsyncMock()
    await botmod.topup_amount(msg(text), bot, state)
    kw = bot.send_invoice.await_args.kwargs
    assert kw["start_parameter"] == "topup"
    assert kw["currency"] == "XTR" and kw["payload"] == "topup" and kw["prices"][0].amount == amount
    state.clear.assert_awaited_once()


# ---------- payment ----------

async def test_payment_credits_and_reports_charge_id(d, bot):
    d.credit_payment.return_value = True
    m = msg(payment=payment("chX", 50))
    await botmod.process_successful_payment(m, bot, POOL)
    d.credit_payment.assert_awaited_once_with(POOL, USER, "chX", 50)
    assert "50" in said(m) and "chX" in said(m)
    bot.send_message.assert_not_awaited()


async def test_duplicate_payment_not_credited_twice_message(d, bot):
    d.credit_payment.return_value = False
    m = msg(payment=payment("chX"))
    await botmod.process_successful_payment(m, bot, POOL)
    assert "уже был зачислен" in said(m)
    bot.send_message.assert_not_awaited()


async def test_credit_failure_alerts_owner(d, bot):
    d.credit_payment.side_effect = RuntimeError("db down")
    m = msg(payment=payment("chBAD", 77))
    await botmod.process_successful_payment(m, bot, POOL)  # must not raise
    chat, text = bot.send_message.await_args.args
    assert chat == OWNER and str(USER) in text and "77" in text and "chBAD" in text
    assert "chBAD" in said(m)


async def test_failed_alert_never_breaks_payment_handler(d, bot):
    d.credit_payment.side_effect = RuntimeError("db down")
    bot.send_message.side_effect = RuntimeError("chat not found")
    m = msg(payment=payment())
    await botmod.process_successful_payment(m, bot, POOL)
    m.answer.assert_awaited()


# ---------- pre_checkout ----------

def pcq(currency="XTR", payload="topup", amount=10):
    q = MagicMock()
    q.id, q.currency, q.invoice_payload, q.total_amount = "q1", currency, payload, amount
    return q


async def test_pre_checkout_ok(bot):
    await botmod.process_pre_checkout_query(pcq(), bot)
    bot.answer_pre_checkout_query.assert_awaited_once_with("q1", ok=True)


@pytest.mark.parametrize("kw", [{"currency": "USD"}, {"payload": "evil"}, {"amount": 0}, {"amount": 10001}])
async def test_pre_checkout_rejects(bot, kw):
    await botmod.process_pre_checkout_query(pcq(**kw), bot)
    a = bot.answer_pre_checkout_query.await_args
    assert a.kwargs["ok"] is False and a.kwargs["error_message"]


# ---------- /auto ----------

async def test_auto_copies_capped(d):
    m = msg("/auto")
    await botmod.cmd_auto(m, cmd("500 10000 101"), POOL)
    d.set_auto.assert_not_awaited()
    assert "100" in said(m)


@pytest.mark.parametrize("args", ["1 2", "1 2 3 4", "a b c", "0 1 1", "1 -1 1", "1 2 2147483648", "1.5 2 3"])
async def test_auto_bad_args(d, args):
    m = msg("/auto")
    await botmod.cmd_auto(m, cmd(args), POOL)
    d.set_auto.assert_not_awaited()
    assert "Использование" in said(m)


async def test_auto_good_user(d):
    m = msg("/auto")
    await botmod.cmd_auto(m, cmd("500 10000 100"), POOL)
    d.set_auto.assert_awaited_once_with(POOL, USER, 500, 10000, 100)
    assert "автоматически" in said(m) and "OWNER_STARS_BUDGET" not in said(m)


async def test_auto_good_owner_mentions_budget(d):
    m = msg("/auto", uid=OWNER)
    await botmod.cmd_auto(m, cmd("1 2 3"), POOL)
    assert "OWNER_STARS_BUDGET" in said(m)


async def test_stop(d):
    m = msg("/stop")
    await botmod.cmd_stop(m, POOL)
    d.stop_auto.assert_awaited_once_with(POOL, USER)


# ---------- owner-only ----------

async def test_non_owner_cannot_use_owner_commands(d, bot):
    for call in (
        botmod.cmd_status(m1 := msg("/status"), bot, POOL),
        botmod.cmd_refund(m2 := msg("/refund x"), cmd("x"), bot, POOL),
        botmod.cmd_resolve(m3 := msg("/resolve 1 sent"), cmd("1 sent"), POOL),
    ):
        await call
    for m in (m1, m2, m3):
        m.answer.assert_not_awaited()
    d.books.assert_not_awaited()
    d.begin_refund.assert_not_awaited()
    d.settle.assert_not_awaited()
    bot.refund_star_payment.assert_not_awaited()


async def test_owner_check_uses_user_id_not_chat_id(d, bot):
    m = msg("/refund x", uid=USER)
    m.chat.id = OWNER  # e.g. forged/group chat id must not matter
    await botmod.cmd_refund(m, cmd("x"), bot, POOL)
    d.begin_refund.assert_not_awaited()


# ---------- /status ----------

def books(liab=100, spent=5, unk=1, refunding=0):
    return {"liabilities": liab, "owner_spent": spent, "unknowns": unk, "refunding": refunding}


async def test_status_warns_when_balance_below_liabilities(d, bot):
    d.books.return_value = books(liab=100)
    bot.get_my_star_balance.return_value = MagicMock(amount=40)
    task = MagicMock()
    task.done.return_value = False
    m = msg("/status", uid=OWNER)
    await botmod.cmd_status(m, bot, POOL, task)
    t = said(m)
    assert "DRY_RUN" in t and "работает" in t and "40" in t and "ВНИМАНИЕ" in t
    assert "возвратов: <b>0</b>" in t


async def test_status_ok_and_watcher_dead_and_balance_error(d, bot):
    d.books.return_value = books(liab=10)
    bot.get_my_star_balance.return_value = MagicMock(amount=40)
    m = msg("/status", uid=OWNER)
    await botmod.cmd_status(m, bot, POOL, None)
    assert "НЕ работает" in said(m) and "ВНИМАНИЕ" not in said(m)
    bot.get_my_star_balance.side_effect = RuntimeError("x")
    await botmod.cmd_status(m, bot, POOL, None)
    assert "не удалось" in said(m)


# ---------- /refund ----------

def bad_request(text):
    return TelegramBadRequest(method=MagicMock(spec=TelegramMethod), message=text)


async def refund(d, bot, rec=None):
    d.begin_refund.return_value = {"user_id": USER, "amount": 50} if rec is None else rec
    m = msg("/refund ch1", uid=OWNER)
    await botmod.cmd_refund(m, cmd("ch1"), bot, POOL)
    return m


async def test_refund_nothing_to_refund(d, bot):
    d.begin_refund.return_value = None
    m = msg("/refund ch1", uid=OWNER)
    await botmod.cmd_refund(m, cmd("ch1"), bot, POOL)
    bot.refund_star_payment.assert_not_awaited()
    d.end_refund.assert_not_awaited()


async def test_refund_usage(d, bot):
    m = msg("/refund", uid=OWNER)
    await botmod.cmd_refund(m, cmd(None), bot, POOL)
    d.begin_refund.assert_not_awaited()
    assert "Использование" in said(m)


async def test_refund_success(d, bot):
    await refund(d, bot)
    bot.refund_star_payment.assert_awaited_once_with(user_id=USER, telegram_payment_charge_id="ch1")
    d.end_refund.assert_awaited_once_with(POOL, "ch1", True)


async def test_refund_already_refunded_is_success(d, bot):
    bot.refund_star_payment.side_effect = bad_request("Bad Request: CHARGE_ALREADY_REFUNDED")
    await refund(d, bot)
    d.end_refund.assert_awaited_once_with(POOL, "ch1", True)


async def test_refund_other_bad_request_credits_back(d, bot):
    bot.refund_star_payment.side_effect = bad_request("Bad Request: CHARGE_ID_INVALID")
    m = await refund(d, bot)
    d.end_refund.assert_awaited_once_with(POOL, "ch1", False)
    assert "восстановлен" in said(m)


async def test_refund_unknown_error_stays_refunding(d, bot):
    bot.refund_star_payment.side_effect = TelegramNetworkError(MagicMock(spec=TelegramMethod), "timeout")
    m = await refund(d, bot)
    d.end_refund.assert_not_awaited()
    assert "<code>/refund ch1</code>" in said(m)


# ---------- /resolve ----------

async def test_resolve_ok_and_not_found(d):
    m = msg("/resolve", uid=OWNER)
    d.settle.return_value = True
    await botmod.cmd_resolve(m, cmd("12 failed"), POOL)
    d.settle.assert_awaited_once_with(POOL, 12, "failed", expected="unknown")
    assert "закрыта" in said(m)
    d.settle.return_value = False
    await botmod.cmd_resolve(m, cmd("12 sent"), POOL)
    assert "не найдена" in said(m)


@pytest.mark.parametrize("args", [None, "12", "x sent", "12 maybe", "0 sent", "12 sent extra", "-1 sent"])
async def test_resolve_bad_args(d, args):
    m = msg("/resolve", uid=OWNER)
    await botmod.cmd_resolve(m, cmd(args), POOL)
    d.settle.assert_not_awaited()
    assert "Использование" in said(m)


# ---------- through the dispatcher ----------

class FakeBot(Bot):
    def __init__(self):
        super().__init__(token="123456:TEST")
        self.calls = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        return True


@pytest.fixture
def fbot():
    return FakeBot()


@pytest.fixture
def dp_pool():
    botmod.dp["pool"] = POOL
    yield
    botmod.dp.workflow_data.pop("pool", None)


def update(uid, **kw):
    m = Message(message_id=1, date=datetime.now(), chat=Chat(id=uid, type="private"),
                from_user=User(id=uid, is_bot=False, first_name="t"), **kw)
    return Update(update_id=1, message=m)


async def in_amount_state(fbot, uid):
    key = StorageKey(bot_id=fbot.id, chat_id=uid, user_id=uid)
    await botmod.dp.fsm.storage.set_state(key, botmod.Form.top_up_stars_balance)
    return key


async def test_payment_wins_in_amount_state(d, fbot, dp_pool):
    d.credit_payment.return_value = True
    key = await in_amount_state(fbot, 7001)
    await botmod.dp.feed_update(fbot, update(7001, successful_payment=payment("chDP", 25)))
    d.credit_payment.assert_awaited_once_with(POOL, 7001, "chDP", 25)
    d.add_user.assert_not_awaited()
    assert await botmod.dp.fsm.storage.get_state(key) is not None  # payment did not touch the state


async def test_command_in_amount_state_runs_and_clears_state(d, fbot, dp_pool):
    key = await in_amount_state(fbot, 7002)
    await botmod.dp.feed_update(fbot, update(7002, text="/balance"))
    d.get_stars.assert_awaited_once_with(POOL, 7002)
    assert await botmod.dp.fsm.storage.get_state(key) is None
    assert not any(type(c).__name__ == "SendInvoice" for c in fbot.calls)


async def test_amount_text_in_state_creates_invoice(d, fbot, dp_pool):
    key = await in_amount_state(fbot, 7003)
    await botmod.dp.feed_update(fbot, update(7003, text="30"))
    assert [type(c).__name__ for c in fbot.calls] == ["SendInvoice"]
    assert await botmod.dp.fsm.storage.get_state(key) is None


async def test_plain_text_without_state_gets_hint_only(d, fbot, dp_pool):
    await botmod.dp.feed_update(fbot, update(7004, text="30"))
    assert [type(c).__name__ for c in fbot.calls] == ["SendMessage"]
    assert "/help" in fbot.calls[0].text


async def test_pre_checkout_through_dispatcher(fbot, dp_pool):
    from aiogram.types import PreCheckoutQuery
    q = PreCheckoutQuery(id="q9", from_user=User(id=7005, is_bot=False, first_name="t"), currency="USD",
                         total_amount=10, invoice_payload="topup")
    await botmod.dp.feed_update(fbot, Update(update_id=2, pre_checkout_query=q))
    c = fbot.calls[0]
    assert isinstance(c, AnswerPreCheckoutQuery) and c.ok is False


# ---------- alerts ----------

async def test_alert_owner_swallows_errors(bot):
    bot.send_message.side_effect = RuntimeError("Forbidden: bot can't initiate conversation")
    await botmod.alert_owner(bot, "x")  # must not raise


# ---------- payment service messages ----------

async def test_reply_failure_never_breaks_payment_handler(d, bot):
    d.credit_payment.return_value = True
    m = msg(payment=payment("chR"))
    m.answer.side_effect = RuntimeError("chat not found")
    await botmod.process_successful_payment(m, bot, POOL)  # must not raise


def group_update(uid, chat_type, **kw):
    m = Message(message_id=1, date=datetime.now(), chat=Chat(id=-5, type=chat_type),
                from_user=User(id=uid, is_bot=False, first_name="t"), **kw)
    return Update(update_id=1, message=m)


async def test_payment_in_group_chat_is_processed_but_commands_are_not(d, fbot, dp_pool):
    d.credit_payment.return_value = True
    await botmod.dp.feed_update(fbot, group_update(7010, "supergroup", successful_payment=payment("chG", 5)))
    d.credit_payment.assert_awaited_once_with(POOL, 7010, "chG", 5)
    await botmod.dp.feed_update(fbot, group_update(7010, "supergroup", text="/balance"))
    d.get_stars.assert_not_awaited()


def refunded(charge="chR", amount=50):
    return RefundedPayment(currency="XTR", total_amount=amount, invoice_payload="topup",
                           telegram_payment_charge_id=charge)


def rec(user_id=USER, amount=50, shortfall=0):
    return {"user_id": user_id, "amount": amount, "shortfall": shortfall}


async def test_refunded_payment_through_dispatcher_even_in_group(d, fbot, dp_pool):
    d.external_refund.return_value = rec()
    await botmod.dp.feed_update(fbot, group_update(7011, "group", refunded_payment=refunded("chZ")))
    d.external_refund.assert_awaited_once_with(POOL, "chZ")


async def test_refunded_payment_clean_is_quiet(d, bot):
    d.external_refund.return_value = rec()
    m = msg(); m.refunded_payment = refunded()
    await botmod.process_refunded_payment(m, bot, POOL)
    bot.send_message.assert_not_awaited()


async def test_refunded_payment_already_processed_is_quiet(d, bot):
    d.external_refund.return_value = None
    d.payment_status.return_value = "refunded"
    m = msg(); m.refunded_payment = refunded()
    await botmod.process_refunded_payment(m, bot, POOL)
    bot.send_message.assert_not_awaited()


async def test_refunded_payment_shortfall_alerts_owner(d, bot):
    d.external_refund.return_value = rec(shortfall=20)
    m = msg(); m.refunded_payment = refunded("chS")
    await botmod.process_refunded_payment(m, bot, POOL)
    chat, text = bot.send_message.await_args.args
    assert chat == OWNER and "chS" in text and "20" in text


async def test_refunded_payment_unknown_charge_alerts_owner(d, bot):
    d.external_refund.return_value = None
    d.payment_status.return_value = None
    m = msg(); m.refunded_payment = refunded("chNone")
    await botmod.process_refunded_payment(m, bot, POOL)
    assert "chNone" in bot.send_message.await_args.args[1]


async def test_refunded_payment_db_error_alerts_and_does_not_raise(d, bot):
    d.external_refund.side_effect = RuntimeError("db down")
    m = msg(); m.refunded_payment = refunded("chE")
    await botmod.process_refunded_payment(m, bot, POOL)
    assert "chE" in bot.send_message.await_args.args[1]


# ---------- startup: reconciliation, lock ----------

def stx(id, amount=50, payload="topup", ttype="invoice_payment", uid=9, outgoing=False):
    from aiogram.types import StarTransaction, TransactionPartnerUser
    partner = TransactionPartnerUser(transaction_type=ttype, user=User(id=uid, is_bot=False, first_name="t"),
                                     invoice_payload=payload)
    return StarTransaction(id=id, amount=amount, date=datetime.now(),
                           **({"receiver": partner} if outgoing else {"source": partner}))


def txs_bot(*txs):
    from aiogram.types import StarTransactions
    b = MagicMock(spec=Bot)

    async def get(offset=0, limit=100):
        return StarTransactions(transactions=list(txs)[offset:offset + limit])

    b.get_star_transactions = AsyncMock(side_effect=get)
    return b


async def test_reconcile_credits_only_matching_unrefunded_topups(d):
    d.credit_payment.return_value = True
    b = txs_bot(
        stx("good", 50, uid=11),
        stx("old", payload="Top-up balance"),
        stx("gift", ttype="gift_purchase"),
        stx("ref", 30), stx("ref", 30, outgoing=True),  # refunded outside: skip
        stx("out_only", outgoing=True),
    )
    assert await botmod.reconcile_payments(POOL, b) == 1
    d.credit_payment.assert_awaited_once_with(POOL, 11, "good", 50)


async def test_reconcile_counts_only_new_and_pages(d):
    d.credit_payment.side_effect = [False, True] * 60
    b = txs_bot(*[stx(f"c{i}") for i in range(120)])
    assert await botmod.reconcile_payments(POOL, b) == 60
    assert d.credit_payment.await_count == 120  # second page was read


def test_lock_lost_exits_unless_stopping(monkeypatch):
    calls = []
    monkeypatch.setattr(botmod.os, "_exit", calls.append)
    monkeypatch.setattr(botmod, "_stopping", False)
    botmod._lock_lost(None)
    assert calls == [1]
    monkeypatch.setattr(botmod, "_stopping", True)
    botmod._lock_lost(None)
    assert calls == [1]


async def test_main_locks_before_schema_reconciles_before_polling(d, monkeypatch):
    import watcher
    order = []
    lock_conn = MagicMock()
    lock_conn.add_termination_listener.side_effect = lambda cb: order.append(("listener", cb))

    async def rec(name, ret=None):
        order.append(name)
        return ret

    monkeypatch.setattr(db, "connect_db", AsyncMock(return_value=MagicMock(close=AsyncMock())))
    monkeypatch.setattr(db, "lock_instance", lambda pool: rec("lock", lock_conn))
    monkeypatch.setattr(db, "init_db", lambda pool: rec("init"))
    monkeypatch.setattr(db, "recover_reserved", lambda pool: rec("recover", []))
    monkeypatch.setattr(botmod, "reconcile_payments", lambda pool, bot: rec("reconcile", 0))
    made = {}
    client = MagicMock(disconnect=AsyncMock())
    monkeypatch.setattr(watcher, "make_client", lambda **kw: made.update(kw) or client)
    monkeypatch.setattr(botmod, "_run_watcher", lambda *a: rec("watcher"))

    async def polling(bot, **kw):
        order.append(("poll", kw))

    monkeypatch.setattr(botmod.dp, "start_polling", polling)
    monkeypatch.setattr(botmod, "Bot", lambda token, **kw: MagicMock(session=MagicMock(close=AsyncMock())))
    monkeypatch.setattr(botmod, "_stopping", False)
    await botmod.main()
    names = [o if isinstance(o, str) else o[0] for o in order]
    assert names.index("lock") < names.index("listener") < names.index("init") < names.index("reconcile") < names.index("poll")
    assert ("poll", {"tasks_shutdown_timeout": 10}) in order
    assert made == {"request_retries": 0}
    assert botmod._stopping is True
