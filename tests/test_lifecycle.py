"""Bot down / bot back notifications."""
import os
import signal
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, Chat, Message, SuccessfulPayment, Update, User

import bot as app
import db
from html_check import assert_html

NOW = datetime.now(UTC)


class FakeBot(Bot):
    def __init__(self, stale=False):
        super().__init__(token="123456:TEST")
        self.texts, self.stale = [], stale

    async def __call__(self, method, request_timeout=None):
        if type(method).__name__ == "AnswerCallbackQuery" and self.stale:
            raise TelegramBadRequest(method=method, message="Bad Request: query is too old and response timeout expired")
        if getattr(method, "text", None):
            self.texts.append(method.text)
        return True

    @property
    def greetings(self):
        return sum("снова работает" in t for t in self.texts)


@pytest.fixture
def started(pool, monkeypatch):
    monkeypatch.setattr(app, "_started_at", NOW)
    monkeypatch.setattr(app, "_greeted", set())
    app.dp["pool"] = pool
    yield
    app.dp.workflow_data.pop("pool", None)


def message(age, uid=81001, chat_type="private", text="/help", **kw):
    return Message(message_id=1, date=NOW - timedelta(seconds=age), chat=Chat(id=uid, type=chat_type), text=text,
                   from_user=User(id=uid, is_bot=False, first_name="t"), **kw)


async def feed(bot, **kw):
    await app.dp.feed_update(bot, Update(update_id=1, **kw))


async def test_waiting_user_is_greeted_once_and_then_answered(started):
    b = FakeBot()
    await feed(b, message=message(600))
    await feed(b, message=message(590))
    assert b.greetings == 1 and "снова работает" in b.texts[0] and len(b.texts) == 3


async def test_nobody_else_is_greeted(started):
    b = FakeBot()
    await feed(b, message=message(-1))  # sent while the bot is running
    await feed(b, message=message(600, chat_type="group"))
    pay = SuccessfulPayment(currency="XTR", total_amount=5, invoice_payload="topup",
                            telegram_payment_charge_id="c", provider_payment_charge_id="p")
    await feed(b, message=message(600, text=None, successful_payment=pay))  # not a command
    assert b.greetings == 0


async def test_button_pressed_while_down_still_works(started, pool):
    b = FakeBot(stale=True)
    await db.set_auto(pool, 81001, 1, 1, 1)
    q = {"id": "q", "chat_instance": "c", "message": message(900),
         "from_user": User(id=81001, is_bot=False, first_name="t")}
    await feed(b, callback_query=CallbackQuery(data="auto:off", **q))
    assert await db.get_auto(pool, 81001) is None and b.greetings == 1
    await feed(b, callback_query=CallbackQuery(data="auto:on", **q))  # state was lost with the restart
    assert "устарела" in b.texts[-1] and b.greetings == 1


@pytest.mark.parametrize("code, word", [(0, "остановлен"), (130, "остановлен"), (-signal.SIGTERM, "остановлен"),
                                        (1, "упал"), (-signal.SIGKILL, "SIGKILL")])
def test_exit_text(code, word):
    assert word in app.exit_text(code)
    assert_html(app.exit_text(code))


def test_exit_text_on_server_promises_restart(monkeypatch):
    monkeypatch.setenv("AUTO_RESTART", "1")
    assert "автоматически" in app.exit_text(1)
    assert_html(app.exit_text(1))


@pytest.fixture
def told(monkeypatch):
    saved = {s: signal.getsignal(s) for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)}
    tell = AsyncMock()
    monkeypatch.setattr(app, "_tell_owner", tell)
    yield tell
    for s, h in saved.items():
        signal.signal(s, h)


@pytest.mark.parametrize("code, word", [
    ("raise RuntimeError", "упал"), ("import os; os._exit(1)", "упал"),
    ("import os; os.kill(os.getpid(), 9)", "SIGKILL"), ("pass", "остановлен"),
])
def test_supervisor_reports_the_end(told, code, word):
    app.supervise([sys.executable, "-c", code])
    told.assert_awaited_once()
    assert word in told.await_args.args[0]


def test_supervisor_is_quiet_about_a_second_copy(told):
    assert app.supervise([sys.executable, "-c", f"raise SystemExit({db.ALREADY_RUNNING})"]) == db.ALREADY_RUNNING
    told.assert_not_awaited()


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGHUP])
def test_supervisor_passes_stop_to_the_bot(told, sig):
    def send():
        time.sleep(0.3)
        os.kill(os.getpid(), sig)

    threading.Thread(target=send).start()
    start = time.monotonic()
    app.supervise([sys.executable, "-c", "import time; time.sleep(30)"])
    assert time.monotonic() - start < 10 and "остановлен" in told.await_args.args[0]


def test_child_does_not_inherit_ignored_ctrl_c(told):
    probe = "import signal,sys; sys.exit(0 if signal.getsignal(signal.SIGINT) is signal.default_int_handler else 9)"
    assert app.supervise([sys.executable, "-c", probe]) == 0
