"""Menu, command hints and inline buttons, through the real dispatcher and database."""
from datetime import datetime
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot
from aiogram.types import CallbackQuery, Chat, Message, Update, User

import bot as app
import config
import db
import buyer
from html_check import assert_html


class FakeBot(Bot):
    def __init__(self):
        super().__init__(token="123456:TEST")
        self.calls = []

    async def __call__(self, method, request_timeout=None):
        self.calls.append(method)
        return True


class Chatter:
    def __init__(self, uid):
        self.uid, self.bot = uid, FakeBot()

    def _msg(self, text, chat_type="private"):
        return Message(message_id=1, date=datetime.now(), chat=Chat(id=self.uid, type=chat_type), text=text,
                       from_user=User(id=self.uid, is_bot=False, first_name="t"))

    async def _feed(self, **kw):
        self.bot.calls.clear()
        await app.dp.feed_update(self.bot, Update(update_id=1, **kw))
        for c in self.bot.calls:
            if type(c).__name__ in ("SendMessage", "EditMessageText"):
                assert_html(c.text)
        return self.bot.calls

    async def say(self, text):
        return await self._feed(message=self._msg(text))

    async def press(self, data, chat_type="private"):
        return await self._feed(callback_query=CallbackQuery(
            id="q", chat_instance="c", data=data, message=self._msg("x", chat_type),
            from_user=User(id=self.uid, is_bot=False, first_name="t")))


_uid = iter(range(90001, 99999))


@pytest.fixture
def chat(pool):
    app.dp["pool"] = pool
    yield Chatter(next(_uid))
    app.dp.workflow_data.pop("pool", None)


def names(calls):
    return [type(c).__name__ for c in calls]


async def test_wizard_by_buttons_enables_only_after_confirmation(chat, pool):
    await chat.press("auto:setup")
    await chat.press("pick:price:500")
    await chat.press(f"pick:supply:{app.INT32_MAX}")
    calls = await chat.press("pick:copies:2")
    assert "1\u00a0000 ⭐" in calls[-1].text and "любой" in calls[-1].text
    assert await db.get_auto(pool, chat.uid) is None
    await chat.press("auto:on")
    assert tuple(await db.get_auto(pool, chat.uid)) == (500, app.INT32_MAX, 2)
    await chat.press("auto:off")
    assert await db.get_auto(pool, chat.uid) is None


async def test_wizard_by_typing_rejects_bad_numbers(chat, pool):
    await chat.press("auto:setup")
    for text in ("много", "700", "0", "5000", "101", "3"):
        await chat.say(text)
    await chat.press("auto:on")
    assert tuple(await db.get_auto(pool, chat.uid)) == (700, 5000, 3)


@pytest.mark.parametrize("data", ["pick:copies:2", "pick:price:500", "auto:on", "pick:zzz:1", "pick:price:-1"])
async def test_stale_or_forged_buttons_change_nothing(chat, pool, data):
    calls = await chat.press(data)
    assert names(calls) == ["AnswerCallbackQuery"] and calls[0].show_alert
    assert await db.get_auto(pool, chat.uid) is None


async def test_menu_button_or_cancel_leaves_wizard(chat, pool):
    for leave in (chat.say(app.BTN_BALANCE), chat.say("/cancel"), chat.press("cancel")):
        await chat.press("auto:setup")
        await leave
        assert (await chat.press("pick:price:500"))[0].show_alert


async def test_topup_buttons(chat):
    await chat.say(app.BTN_TOPUP)
    calls = await chat.press("topup:500")
    assert names(calls) == ["AnswerCallbackQuery", "SendInvoice"] and calls[1].prices[0].amount == 500
    for bad in ("topup:0", "topup:10001", "topup:x"):
        assert names(await chat.press(bad)) == ["AnswerCallbackQuery"]


async def test_every_menu_button_and_command_answers(chat, pool):
    for text in ("/start", "/help", "/cancel", "/auto", "/balance", "/create_invoice", "/stop",
                 *(app.BUTTONS - {app.BTN_STATUS})):
        calls = await chat.say(text)
        assert names(calls) == ["SendMessage"] and "Не понял" not in calls[0].text, text


async def test_status_button_is_owner_only(chat):
    assert await chat.say(app.BTN_STATUS) == []
    labels = lambda uid: {b.text for row in app._menu(uid).keyboard for b in row}  # noqa: E731
    assert app.BTN_STATUS in labels(config.OWNER_ID) and app.BTN_STATUS not in labels(chat.uid)


async def test_buttons_ignored_outside_private_chat(chat):
    assert await chat.press("auto:off", chat_type="group") == []


async def test_command_hints_hide_owner_commands_and_never_raise():
    b = AsyncMock()
    await app.setup_commands(b)
    public, owner = [{c.command for c in call.args[0]} for call in b.set_my_commands.await_args_list]
    assert owner - public == {"status", "refund", "resolve"}
    b.set_my_description.assert_awaited_once_with(app.DESCRIPTION, request_timeout=5)
    b.set_my_short_description.assert_awaited_once_with(app.SHORT_DESCRIPTION, request_timeout=5)
    b.set_my_commands.side_effect = b.set_my_description.side_effect = RuntimeError
    await app.setup_commands(b)


def test_descriptions_fit_telegram_limits():
    assert len(app.DESCRIPTION) <= 512 and len(app.SHORT_DESCRIPTION) <= 120


def test_gift_title_and_error_text_are_escaped():
    from types import SimpleNamespace
    assert_html(buyer._label(SimpleNamespace(id=1, title="<b>Cat & Co")))
    assert_html(buyer.unknown_text(1, 2, 3, "bot: <html>502 & more"))


@pytest.mark.parametrize("bad", ["a < b", "a & b", "<b>x", "</b>", "<b><i>x</b></i>", "<h1>x</h1>"])
def test_html_check_catches_broken_markup(bad):
    with pytest.raises(AssertionError):
        assert_html(bad)
