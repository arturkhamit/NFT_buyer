import asyncio
import contextlib
import logging
import os
import re
import signal
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from html import escape

from aiogram import Bot, Dispatcher, F, types
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    CallbackQuery,
    CopyTextButton,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)

import buyer
import config
import db

log = logging.getLogger("bot")

PAYLOAD = "topup"
MIN_TOPUP, MAX_TOPUP = 1, 10000
INT32_MAX = 2**31 - 1
INT64_MAX = 2**63 - 1
MAX_COPIES = 100  # one user with huge `copies` must not make every tick retry for thousands of rounds
_started_at = None  # when polling began; older messages were sent while the bot was down
_greeted: set[int] = set()  # users already told that the bot is back
_stopping = False  # set on normal shutdown so the lock-lost handler stays quiet

dp = Dispatcher()
# Payment service messages are processed whatever the chat type; everything else is private only.
dp.message.filter((F.chat.type == "private") | F.successful_payment | F.refunded_payment)


class Form(StatesGroup):
    top_up_stars_balance = State()


class Auto(StatesGroup):
    price = State()
    supply = State()
    copies = State()
    confirm = State()


BTN_BALANCE, BTN_TOPUP, BTN_AUTO, BTN_HELP = "💰 Баланс", "➕ Пополнить", "🎁 Автопокупка", "❓ Помощь"
BTN_STATUS = "📊 Статус"  # owner only
BUTTONS = {BTN_BALANCE, BTN_TOPUP, BTN_AUTO, BTN_HELP, BTN_STATUS}

USER_COMMANDS = [
    BotCommand(command="start", description="Главное меню"),
    BotCommand(command="balance", description="Баланс и настройки"),
    BotCommand(command="create_invoice", description="Пополнить баланс"),
    BotCommand(command="auto", description="Настроить автопокупку"),
    BotCommand(command="stop", description="Выключить автопокупку"),
    BotCommand(command="help", description="Как это работает"),
    BotCommand(command="paysupport", description="Помощь с платежом"),
    BotCommand(command="cancel", description="Отменить ввод"),
]
OWNER_COMMANDS = USER_COMMANDS + [
    BotCommand(command="status", description="Состояние бота"),
    BotCommand(command="refund", description="Вернуть платёж: /refund charge_id"),
    BotCommand(command="resolve", description="Закрыть покупку: /resolve id sent|failed"),
]

# Shown before "Start" (up to 512 characters) and in the bot's profile (up to 120). Plain text: no markup there.
DESCRIPTION = (
    "🎁 Охотник за подарками Telegram\n\n"
    "Новые лимитированные подарки разбирают за минуты. Я слежу за выходом новых подарков и покупаю их "
    "сразу, пока вы спите, работаете или просто не смотрите в телефон.\n\n"
    "1️⃣ Пополните баланс звёздами\n"
    "2️⃣ Выберите цену, тираж и количество\n"
    "3️⃣ Получайте подарки автоматически\n\n"
    "Не получилось купить: звёзды вернутся на баланс. Об аукционах просто сообщу.\n\n"
    "Нажмите «Старт» 👇"
)
SHORT_DESCRIPTION = "🎁 Сам покупаю новые лимитированные подарки Telegram, как только они выходят. Пополните баланс и не пропускайте релизы."

TOPUP_PRESETS = (50, 100, 500, 1000, 2500, 5000)
# Auto-buy setup: step -> (question, preset values, upper bound)
AUTO_STEPS = {
    "price": ("<b>Шаг 1 из 3 · Цена</b>\n\nСколько звёзд максимум платить за один подарок?", (100, 500, 1000, 5000), INT32_MAX),
    "supply": ("<b>Шаг 2 из 3 · Тираж</b>\n\nКакой тираж подходит? Чем он меньше, тем реже подарок.",
               (1000, 10000, 100000, INT32_MAX), INT32_MAX),
    "copies": ("<b>Шаг 3 из 3 · Количество</b>\n\nСколько штук каждого подарка покупать?", (1, 2, 3, 5), MAX_COPIES),
}


def _int(text: str, high: int) -> int | None:
    """Positive ASCII integer up to `high`, else None."""
    if re.fullmatch(r"[0-9]{1,19}", text or "") and 1 <= int(text) <= high:
        return int(text)
    return None


def _n(value: int) -> str:
    """10000 -> 10 000 (no-break spaces)."""
    return f"{value:,}".replace(",", "\u00a0")


def _is_owner(message: types.Message) -> bool:
    return message.from_user is not None and message.from_user.id == config.OWNER_ID


async def notify(bot: Bot, chat_id: int, text: str) -> None:
    """Best-effort message: a failure (e.g. owner never pressed /start) is only logged."""
    try:
        await bot.send_message(chat_id, text, request_timeout=5)
    except Exception as e:
        log.warning("notify to %s failed: %s", chat_id, type(e).__name__)


async def alert_owner(bot: Bot, text: str) -> None:
    await notify(bot, config.OWNER_ID, text)


async def _greet_back(bot: Bot, user_id: int) -> None:
    """Tell somebody who wrote while the bot was down that it is back, once per run."""
    if user_id not in _greeted:
        _greeted.add(user_id)
        await notify(bot, user_id, "🟢 <b>Бот снова работает</b>\n\nИзвините за ожидание, отвечаю.")


@dp.message.outer_middleware()
async def greet_those_who_waited(handler, message: types.Message, data: dict):
    # 5 s of slack for clock skew between Telegram and this computer.
    if (
        _started_at and message.text and message.from_user and message.chat.type == "private"
        and message.date < _started_at - timedelta(seconds=5)
    ):
        await _greet_back(data["bot"], message.from_user.id)
    return await handler(message, data)


@dp.message.outer_middleware()
async def clear_state_on_command(handler, message: types.Message, data: dict):
    # A command or menu button pressed while waiting for a number is not that number.
    state: FSMContext | None = data.get("state")
    if state and message.text and (message.text.startswith("/") or message.text in BUTTONS) and await state.get_state():
        await state.clear()
    return await handler(message, data)


# Registration order matters: payment first, amount-state handler last.
async def _reply(message: types.Message, text: str, markup=None) -> None:
    try:
        await message.answer(text, reply_markup=markup)
    except Exception as e:  # the money is already booked; a failed reply must not fail the handler
        log.warning("reply failed: %s", type(e).__name__)


@dp.message(F.successful_payment)
async def process_successful_payment(message: types.Message, bot: Bot, pool):
    payment = message.successful_payment
    user_id = message.from_user.id
    charge_id = payment.telegram_payment_charge_id
    amount = payment.total_amount
    try:
        new = await db.credit_payment(pool, user_id, charge_id, amount)
    except Exception:
        log.exception("credit_payment failed: user=%s amount=%s charge=%s", user_id, amount, charge_id)
        await alert_owner(
            bot,
            f"🚨 <b>ОПЛАТА НЕ ЗАЧИСЛЕНА</b>\n\nПользователь: <code>{user_id}</code>\nСумма: <b>{_n(amount)} ⭐</b>\n"
            f"Платёж: <code>{escape(charge_id)}</code>\n\n"
            "Деньги получены, баланс не пополнен: разберитесь вручную.",
        )
        await _reply(message, "⚠️ <b>Платёж получен, но зачислить его не удалось</b>\n\nВладелец уже уведомлён. "
                              f"Номер платежа:\n<code>{escape(charge_id)}</code>")
        return
    if not new:
        await _reply(message, f"ℹ️ Этот платёж уже был зачислен:\n<code>{escape(charge_id)}</code>")
        return
    await _reply(
        message,
        f"✅ <b>Баланс пополнен на {_n(amount)} ⭐</b>\n\n"
        f"Номер платежа, нужен для возврата:\n<blockquote expandable><code>{escape(charge_id)}</code></blockquote>",
        # Telegram allows 1-256 characters in a copy button.
        InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text="📋 Скопировать номер", copy_text=CopyTextButton(text=charge_id))
        ]]) if 1 <= len(charge_id) <= 256 else None,
    )


@dp.message(F.refunded_payment)
async def process_refunded_payment(message: types.Message, bot: Bot, pool):
    """Telegram refunded a payment (possibly outside /refund): take the Stars back from the balance."""
    charge_id = message.refunded_payment.telegram_payment_charge_id
    try:
        rec = await db.external_refund(pool, charge_id)
        if rec is None:
            if await db.payment_status(pool, charge_id) is None:
                await alert_owner(bot, "⚠️ <b>Возврат неизвестного платежа</b>\n\nTelegram вернул платёж, которого нет в учёте "
                                       f"(старый?):\n<code>{escape(charge_id)}</code>\n\n"
                                       "Проверьте вручную.")
            return  # already processed (e.g. by /refund)
    except Exception:
        log.exception("external_refund failed for %s", charge_id)
        await alert_owner(bot, f"🚨 <b>ВОЗВРАТ НЕ УЧТЁН</b>\n\nПлатёж: <code>{escape(charge_id)}</code>\n\n"
                               "Telegram вернул платёж, но с баланса он не списан. Разберитесь вручную.")
        return
    await _alert_shortfall(bot, charge_id, rec)


async def _alert_shortfall(bot: Bot, charge_id: str, rec) -> None:
    if rec["shortfall"]:
        await alert_owner(bot, f"⚠️ <b>Возврат: на балансе не хватило {_n(rec['shortfall'])} ⭐</b>\n\n"
                               f"Пользователь: <code>{rec['user_id']}</code>\nСумма: <b>{_n(rec['amount'])} ⭐</b>\n"
                               f"Платёж: <code>{escape(charge_id)}</code>\n\n"
                               "Остаток списан, автопокупка выключена. Долг погасится из следующих зачислений.")


@dp.pre_checkout_query()
async def process_pre_checkout_query(query: PreCheckoutQuery, bot: Bot):
    if (
        query.currency != "XTR"
        or query.invoice_payload != PAYLOAD
        or not MIN_TOPUP <= query.total_amount <= MAX_TOPUP
    ):
        await bot.answer_pre_checkout_query(query.id, ok=False, error_message="Некорректный счёт, создайте новый: /create_invoice")
        return
    await bot.answer_pre_checkout_query(query.id, ok=True)


def _menu(user_id: int) -> ReplyKeyboardMarkup:
    rows = [[BTN_BALANCE, BTN_TOPUP], [BTN_AUTO, BTN_HELP]]
    if user_id == config.OWNER_ID:
        rows.append([BTN_STATUS])
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=t) for t in row] for row in rows], resize_keyboard=True, is_persistent=True
    )


def _inline(*rows) -> InlineKeyboardMarkup:
    """Rows of (text, callback_data) or (text, callback_data, style); style: primary | success | danger."""
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=t, callback_data=d, style=style[0] if style else None) for t, d, *style in row]
        for row in rows
    ])


def _auto_text(price: int, supply: int, copies: int) -> str:
    return (
        "<blockquote>"
        f"💎 Цена: <b>до {_n(price)} ⭐</b>\n"
        f"📦 Тираж: <b>{'любой' if supply == INT32_MAX else f'до {_n(supply)}'}</b>\n"
        f"🔢 Количество: <b>{copies} шт.</b> каждого подарка"
        "</blockquote>"
    )


def _dry_run_note() -> str:
    return "\n\n🧪 <i>Тестовый режим: бот пока ничего не покупает.</i>" if config.DRY_RUN else ""


AUTO_OFF_TEXT = "⏹ <b>Автопокупка выключена</b>\n\nЗвёзды остались на балансе."


@dp.message(Command("start"))
async def cmd_start(message: types.Message, pool):
    user_id = message.from_user.id
    await db.add_user(pool, user_id)
    stars = await db.get_stars(pool, user_id)
    await message.answer(
        "👋 <b>Привет! Я охочусь за подарками</b>\n\n"
        "Как только в Telegram выходит новый лимитированный подарок, я сразу покупаю его для вас.\n\n"
        "<b>С чего начать</b>\n"
        "<blockquote>"
        f"1️⃣ <b>{BTN_TOPUP}</b>: внесите звёзды\n"
        f"2️⃣ <b>{BTN_AUTO}</b>: выберите, что покупать\n"
        "3️⃣ Готово! О каждой покупке я напишу"
        "</blockquote>\n"
        f"💰 Ваш баланс: <b>{_n(stars)} ⭐</b>" + _dry_run_note(),
        reply_markup=_menu(user_id),
    )


@dp.message(Command("help"))
@dp.message(F.text == BTN_HELP)
async def cmd_help(message: types.Message):
    await message.answer(
        "❓ <b>Как это работает</b>\n\n"
        "Выходит новый подарок, подходящий под ваши настройки, и я покупаю его за звёзды с вашего "
        "баланса в боте.\n\n"
        "<b>Важно знать</b>\n"
        "<blockquote expandable>"
        "↩️ Если Telegram откажет в покупке, звёзды вернутся на баланс.\n"
        "⏳ Подарок достаётся не всегда: тираж может закончиться.\n"
        "🔨 Об аукционах я только сообщаю, ставки не делаю.\n"
        "🛟 Вопросы по оплате: /paysupport"
        "</blockquote>\n"
        "<b>Команды</b>\n"
        "/balance — баланс и настройки\n"
        "/create_invoice — пополнить баланс\n"
        "/auto — настроить автопокупку\n"
        "/stop — выключить автопокупку\n"
        "/cancel — отменить ввод" + _dry_run_note(),
        reply_markup=_menu(message.from_user.id),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    # The middleware has already cleared the state.
    await message.answer("✖️ Отменено.", reply_markup=_menu(message.from_user.id))


@dp.message(Command("balance"))
@dp.message(F.text == BTN_BALANCE)
async def cmd_balance(message: types.Message, pool):
    user_id = message.from_user.id
    auto = await db.get_auto(pool, user_id)
    text = f"💰 <b>Баланс: {_n(await db.get_stars(pool, user_id))} ⭐</b>\n\n"
    text += "🟢 Автопокупка включена\n" + _auto_text(*auto) if auto else "⚪️ Автопокупка выключена"
    await message.answer(
        text + _dry_run_note(),
        reply_markup=_inline([("➕ Пополнить", "topup", "success"), ("⚙️ Автопокупка", "auto:setup", "primary")]),
    )


@dp.message(Command("paysupport"))
async def cmd_paysupport(message: types.Message):
    await message.answer(
        "🛟 <b>Помощь с платежом</b>\n\n"
        "Напишите владельцу бота и пришлите номер платежа: он был в сообщении о пополнении."
    )


@dp.message(Command("create_invoice"))
@dp.message(F.text == BTN_TOPUP)
async def cmd_create_invoice(message: types.Message, state: FSMContext):
    buttons = [(f"{_n(n)} ⭐", f"topup:{n}") for n in TOPUP_PRESETS]
    await state.set_state(Form.top_up_stars_balance)
    await message.answer(
        "➕ <b>Пополнение баланса</b>\n\n"
        f"Выберите сумму или напишите свою: от {MIN_TOPUP} до {_n(MAX_TOPUP)} ⭐.",
        reply_markup=_inline(buttons[:3], buttons[3:], [("✖️ Отмена", "cancel")]),
    )


@dp.message(Command("auto"))
@dp.message(F.text == BTN_AUTO)
async def cmd_auto(message: types.Message, command: CommandObject | None = None, pool=None):
    args = command.args if command else None
    if not args:
        auto = await db.get_auto(pool, message.from_user.id)
        if auto:
            await message.answer(
                "🟢 <b>Автопокупка включена</b>\n" + _auto_text(*auto) + _dry_run_note(),
                reply_markup=_inline([("⚙️ Изменить", "auto:setup", "primary"), ("⏹ Выключить", "auto:off", "danger")]),
            )
        else:
            await message.answer(
                "⚪️ <b>Автопокупка выключена</b>\n\nОтветьте на три вопроса, и я начну покупать подходящие подарки."
                + _dry_run_note(),
                reply_markup=_inline([("⚙️ Настроить", "auto:setup", "primary")]),
            )
        return
    parts = args.split()
    vals = [_int(p, INT32_MAX) for p in parts]
    if len(parts) != 3 or None in vals:
        await message.answer(
            "ℹ️ <b>Использование</b>\n<code>/auto цена тираж штук</code>\n\n"
            "Например: <code>/auto 500 10000 2</code>\n\n<i>Проще отправить /auto без чисел: я всё спрошу сам.</i>"
        )
        return
    price, supply, copies = vals
    if copies > MAX_COPIES:
        await message.answer(f"⚠️ Слишком много штук: максимум <b>{MAX_COPIES}</b> каждого подарка.")
        return
    await message.answer(await _enable_auto(pool, message.from_user.id, price, supply, copies))


async def _enable_auto(pool, user_id: int, price: int, supply: int, copies: int) -> str:
    await db.set_auto(pool, user_id, price, supply, copies)
    text = (
        "✅ <b>Автопокупка включена</b>\n" + _auto_text(price, supply, copies)
        + "\nПодарки покупаются автоматически с вашего баланса в боте."
    )
    if user_id == config.OWNER_ID:
        budget = config.OWNER_STARS_BUDGET
        text += (
            "\n\n👑 Premium-подарки оплачиваются с ваших личных звёзд в пределах "
            f"<code>OWNER_STARS_BUDGET</code> ({_n(budget)} ⭐"
            + ("; сейчас выключено)." if budget == 0 else ").")
        )
    return text + _dry_run_note()


@dp.message(Command("stop"))
async def cmd_stop(message: types.Message, pool):
    await db.stop_auto(pool, message.from_user.id)
    await message.answer(AUTO_OFF_TEXT)


@dp.message(Command("status"))
@dp.message(F.text == BTN_STATUS)
async def cmd_status(message: types.Message, bot: Bot, pool, watcher_task=None):
    if not _is_owner(message):
        return
    b = await db.books(pool)
    running = watcher_task is not None and not watcher_task.done()
    lines = [
        "📊 <b>Состояние бота</b>\n",
        f"{'🧪 DRY_RUN: <b>да</b>, бот не тратит звёзды' if config.DRY_RUN else '🔥 DRY_RUN: <b>НЕТ</b>, покупки настоящие'}",
        f"{'🟢 Watcher: <b>работает</b>' if running else '🔴 Watcher: <b>НЕ работает</b>'}\n",
        f"👥 Балансы людей: <b>{_n(b['liabilities'])} ⭐</b>",
        f"👑 Личных звёзд потрачено: <b>{_n(b['owner_spent'])}</b> из {_n(config.OWNER_STARS_BUDGET)} ⭐",
        f"❔ Неясных покупок: <b>{b['unknowns']}</b>",
        f"↩️ Незавершённых возвратов: <b>{b['refunding']}</b>",
    ]
    try:
        have = (await bot.get_my_star_balance()).amount
        lines.append(f"🤖 Баланс бота: <b>{_n(have)} ⭐</b>")
        if have < b["liabilities"]:
            lines.append("\n⚠️ <b>ВНИМАНИЕ:</b> на балансе бота меньше звёзд, чем у людей. Возвраты и покупки могут не пройти!")
    except Exception as e:
        lines.append(f"🤖 Баланс бота получить не удалось: {type(e).__name__}")
    await message.answer("\n".join(lines))


@dp.message(Command("refund"))
async def cmd_refund(message: types.Message, command: CommandObject, bot: Bot, pool):
    if not _is_owner(message):
        return
    charge_id = (command.args or "").strip()
    if not charge_id or " " in charge_id:
        await message.answer("ℹ️ <b>Использование</b>\n<code>/refund номер_платежа</code>")
        return
    rec = await db.begin_refund(pool, charge_id)
    if rec is None:
        await message.answer("❌ <b>Нельзя вернуть</b>\n\nПлатёж не найден, уже возвращён или у человека не хватает баланса.")
        return
    user_id, amount = rec["user_id"], rec["amount"]
    try:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
        ok, note = True, "✅ <b>Возврат выполнен</b>"
    except TelegramBadRequest as e:
        if "CHARGE_ALREADY_REFUNDED" in str(e).upper():
            ok, note = True, "ℹ️ Telegram уже вернул этот платёж раньше, учёт обновлён."
        else:
            ok, note = False, f"❌ <b>Telegram отказал</b>\n<blockquote>{escape(e.message)}</blockquote>\nБаланс человека восстановлен."
    except Exception as e:
        log.exception("refund_star_payment failed for %s", charge_id)
        await message.answer(
            f"⚠️ <b>Результат возврата неизвестен</b> ({type(e).__name__})\n\n"
            f"Нажмите, чтобы скопировать, и повторите:\n<code>/refund {escape(charge_id)}</code>\n\n"
            "<i>Второй раз баланс не спишется.</i>"
        )
        return
    try:
        await db.end_refund(pool, charge_id, ok)
    except Exception:
        log.exception("end_refund failed for %s", charge_id)
        await message.answer(f"{note}\n\n⚠️ Но учёт не обновился, повторите:\n<code>/refund {escape(charge_id)}</code>")
        return
    await message.answer(note)
    if ok:
        await notify(bot, user_id, f"↩️ <b>Вам возвращено {_n(amount)} ⭐</b>\n\nПлатёж: <code>{escape(charge_id)}</code>")


@dp.message(Command("resolve"))
async def cmd_resolve(message: types.Message, command: CommandObject, pool):
    if not _is_owner(message):
        return
    parts = (command.args or "").split()
    pid = _int(parts[0], INT64_MAX) if len(parts) == 2 else None
    if pid is None or parts[1] not in ("sent", "failed"):
        await message.answer("ℹ️ <b>Использование</b>\n<code>/resolve номер sent</code>: подарок пришёл\n"
                             "<code>/resolve номер failed</code>: не пришёл, вернуть звёзды")
        return
    if await db.settle(pool, pid, parts[1], expected="unknown"):
        await message.answer(f"✅ Покупка <b>#{pid}</b> закрыта как <b>{parts[1]}</b>.")
    else:
        await message.answer(f"❌ Покупка <b>#{pid}</b> не найдена или уже закрыта.")


async def _send_invoice(bot: Bot, chat_id: int, amount: int) -> None:
    await bot.send_invoice(
        chat_id=chat_id,
        title="Пополнение баланса",
        description=f"Пополнение баланса на {amount} Stars",
        payload=PAYLOAD,
        start_parameter="topup",
        currency="XTR",
        prices=[LabeledPrice(label="Stars", amount=amount)],
    )


@dp.message(Form.top_up_stars_balance)
async def topup_amount(message: types.Message, bot: Bot, state: FSMContext):
    amount = _int((message.text or "").strip(), MAX_TOPUP)
    if amount is None:
        await message.answer(f"⚠️ Нужно целое число <b>от {MIN_TOPUP} до {_n(MAX_TOPUP)}</b>. Попробуйте ещё раз или /cancel.")
        return
    await state.clear()
    await _send_invoice(bot, message.chat.id, amount)


def _auto_question(step: str) -> tuple[str, InlineKeyboardMarkup]:
    question, presets, _ = AUTO_STEPS[step]
    buttons = [("Любой" if n == INT32_MAX else _n(n), f"pick:{step}:{n}") for n in presets]
    return question + "\n\n<i>Выберите или напишите своё число.</i>", _inline(buttons, [("✖️ Отмена", "cancel")])


async def _auto_answer(state: FSMContext, step: str, value: int) -> tuple[str, InlineKeyboardMarkup]:
    """Store the answer and return the next question (or the confirmation)."""
    data = await state.update_data({step: value})
    steps = list(AUTO_STEPS)
    if step != steps[-1]:
        following = steps[steps.index(step) + 1]
        await state.set_state(getattr(Auto, following))
        return _auto_question(following)
    await state.set_state(Auto.confirm)
    total = data["price"] * data["copies"]
    return (
        "👀 <b>Проверьте настройки</b>\n" + _auto_text(*(data[s] for s in steps))
        + f"\nНа каждый новый подарок уйдёт не больше <b>{_n(total)} ⭐</b>, и только в пределах баланса.",
        _inline([("✅ Включить", "auto:on", "success")], [("🔄 Заново", "auto:setup"), ("✖️ Отмена", "cancel")]),
    )


@dp.message(StateFilter(Auto.price, Auto.supply, Auto.copies))
async def auto_typed(message: types.Message, state: FSMContext):
    step = (await state.get_state()).split(":")[1]
    high = AUTO_STEPS[step][2]
    value = _int((message.text or "").strip(), high)
    if value is None:
        await message.answer(f"⚠️ Нужно целое число <b>от 1 до {_n(high)}</b>. Попробуйте ещё раз или /cancel.")
        return
    text, markup = await _auto_answer(state, step, value)
    await message.answer(text, reply_markup=markup)


@dp.message(F.text)
async def unknown_text(message: types.Message):
    await message.answer("🤔 <b>Не понял</b>\n\nВыберите действие в меню или откройте /help.",
                         reply_markup=_menu(message.from_user.id))


# ---------- inline buttons ----------

dp.callback_query.filter(F.message.chat.type == "private")


async def _ack(query: CallbackQuery, alert: str | None = None) -> None:
    """Answer a button press. A press made while the bot was down can no longer be answered, only handled."""
    try:
        await query.answer(alert, show_alert=bool(alert))
    except TelegramBadRequest as e:
        if "query is too old" not in str(e):
            raise
        if _started_at and datetime.now(UTC) - _started_at < timedelta(minutes=2):
            await _greet_back(query.bot, query.from_user.id)
        if alert:
            await query.message.answer(alert)


async def _edit(query: CallbackQuery, text: str, markup: InlineKeyboardMarkup | None = None) -> None:
    """Replace the message under the button; if Telegram no longer allows it, send a new one."""
    if isinstance(query.message, types.Message):
        try:
            await query.message.edit_text(text, reply_markup=markup)
            return
        except TelegramBadRequest as e:
            if "not modified" in str(e):
                return
    await query.message.answer(text, reply_markup=markup)


@dp.callback_query(F.data == "cancel")
async def cb_cancel(query: CallbackQuery, state: FSMContext):
    await _ack(query)
    await state.clear()
    await _edit(query, "✖️ Отменено.")


@dp.callback_query(F.data == "topup")
async def cb_topup(query: CallbackQuery, state: FSMContext):
    await _ack(query)
    await cmd_create_invoice(query.message, state)


@dp.callback_query(F.data.startswith("topup:"))
async def cb_topup_amount(query: CallbackQuery, bot: Bot, state: FSMContext):
    await _ack(query)
    amount = _int(query.data.removeprefix("topup:"), MAX_TOPUP)
    if amount is None:
        return
    await state.clear()
    await _send_invoice(bot, query.from_user.id, amount)


@dp.callback_query(F.data == "auto:setup")
async def cb_auto_setup(query: CallbackQuery, state: FSMContext):
    await _ack(query)
    await state.clear()
    await state.set_state(Auto.price)
    await _edit(query, *_auto_question("price"))


@dp.callback_query(F.data.startswith("pick:"))
async def cb_auto_pick(query: CallbackQuery, state: FSMContext):
    step, _, raw = query.data.removeprefix("pick:").partition(":")
    value = _int(raw, AUTO_STEPS[step][2]) if step in AUTO_STEPS else None
    if value is None or await state.get_state() != f"Auto:{step}":
        await _ack(query, "Эта кнопка устарела. Начните заново: /auto")
        return
    await _ack(query)
    await _edit(query, *await _auto_answer(state, step, value))


@dp.callback_query(F.data == "auto:on")
async def cb_auto_on(query: CallbackQuery, state: FSMContext, pool):
    if await state.get_state() != Auto.confirm.state:
        await _ack(query, "Эта кнопка устарела. Начните заново: /auto")
        return
    data = await state.get_data()
    await state.clear()
    text = await _enable_auto(pool, query.from_user.id, data["price"], data["supply"], data["copies"])
    await _ack(query)
    await _edit(query, text, _inline([("➕ Пополнить", "topup", "success"), ("⏹ Выключить", "auto:off", "danger")]))


@dp.callback_query(F.data == "auto:off")
async def cb_auto_off(query: CallbackQuery, pool):
    await db.stop_auto(pool, query.from_user.id)
    await _ack(query)
    await _edit(query, AUTO_OFF_TEXT, _inline([("⚙️ Настроить", "auto:setup", "primary")]))


async def _run_watcher(pool, bot: Bot, client) -> None:
    import watcher  # lazy: keeps `import bot` free of Telethon side effects

    try:
        await watcher.run(pool, bot, client)
    except Exception as e:
        log.exception("watcher died")
        await alert_owner(bot, f"🔴 <b>Watcher упал</b> ({type(e).__name__})\n\nПлатежи работают, покупки нет. Смотрите логи.")


async def setup_commands(bot: Bot) -> None:
    """Command hints in the "/" menu (the owner's chat also gets owner commands) and the bot description. Best effort."""
    for commands, scope in (
        (USER_COMMANDS, BotCommandScopeAllPrivateChats()),
        (OWNER_COMMANDS, BotCommandScopeChat(chat_id=config.OWNER_ID)),
    ):
        try:
            await bot.set_my_commands(commands, scope=scope, request_timeout=5)
        except Exception as e:  # e.g. the owner never pressed /start
            log.warning("set_my_commands failed: %s", type(e).__name__)
    try:
        await bot.set_my_description(DESCRIPTION, request_timeout=5)
        await bot.set_my_short_description(SHORT_DESCRIPTION, request_timeout=5)
    except Exception as e:
        log.warning("setting the bot description failed: %s", type(e).__name__)


def _lock_lost(_conn) -> None:
    """Termination listener of the advisory-lock connection: without the lock a second instance may start."""
    if not _stopping:
        log.critical("advisory lock connection lost; exiting")
        os._exit(1)


async def reconcile_payments(pool, bot: Bot) -> int:
    """Credit Stars payments that Telegram took but we never booked (crash between payment and credit).

    StarTransaction.id equals telegram_payment_charge_id for incoming payments, and equals the original id for
    refund transactions (outgoing, `receiver` set). credit_payment is idempotent. Returns the number newly credited.
    """
    txs, offset = [], 0
    while True:
        page = (await bot.get_star_transactions(offset=offset, limit=100)).transactions
        txs += page
        if len(page) < 100:
            break
        offset += len(page)
    refunded = {t.id for t in txs if t.receiver is not None}
    new = 0
    for t in txs:
        src = t.source
        if (
            isinstance(src, types.TransactionPartnerUser)
            and src.transaction_type == "invoice_payment"
            and src.invoice_payload == PAYLOAD  # the old bot version used another payload: never matches
            and t.id not in refunded
            and t.amount > 0
            and await db.credit_payment(pool, src.user.id, t.id, t.amount)
        ):
            new += 1
            log.warning("reconciliation credited charge %s: user %s, %s Stars", t.id, src.user.id, t.amount)
    for charge_id in refunded:  # refunds made while the bot was down; no-op for anything not a booked payment
        rec = await db.external_refund(pool, charge_id)
        if rec is not None:
            await _alert_shortfall(bot, charge_id, rec)
    return new


async def main():
    global _started_at, _stopping
    import watcher

    logging.basicConfig(level=logging.INFO)
    # HTML by default: every dynamic string in a message must go through escape().
    bot = Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    pool = await db.connect_db()
    client = watcher.make_client(request_retries=0)  # a purchase request must never be resent by Telethon
    task = None
    try:
        lock_conn = await db.lock_instance(pool)  # held until process exit; before init_db
        lock_conn.add_termination_listener(_lock_lost)
        await db.init_db(pool)
        for r in await db.recover_reserved(pool):
            await alert_owner(
                bot,
                buyer.unknown_text(r["id"], r["gift_id"], r["user_id"], "бот перезапустился посреди покупки"),
            )
        try:
            n = await reconcile_payments(pool, bot)
            if n:
                await alert_owner(bot, f"✅ <b>Сверка платежей</b>\n\nЗачислено потерянных платежей: <b>{n}</b>. Подробности в логах.")
        except Exception as e:
            log.exception("payment reconciliation failed")
            await alert_owner(bot, f"⚠️ <b>Сверка платежей не удалась</b> ({type(e).__name__})\n\nБот продолжает запуск.")
        await setup_commands(bot)
        task = asyncio.create_task(_run_watcher(pool, bot, client))
        dp["pool"] = pool
        dp["watcher_task"] = task
        _started_at = datetime.now(UTC)
        await dp.start_polling(bot, tasks_shutdown_timeout=10)  # handles SIGINT/SIGTERM
    finally:
        _stopping = True
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        with contextlib.suppress(Exception):
            await client.disconnect()
        with contextlib.suppress(Exception):
            await pool.close()
        with contextlib.suppress(Exception):
            await bot.session.close()


def exit_text(code: int) -> str | None:
    """What to tell the owner when the bot process ends."""
    if code == db.ALREADY_RUNNING:
        return None  # a second copy refused to start; the first one is fine
    if code in (0, 130, -signal.SIGINT, -signal.SIGTERM):
        return "⏹ <b>Бот остановлен</b>\n\nЧтобы включить, запустите его снова."
    reason = f"сигнал {signal.Signals(-code).name}" if code < 0 else f"код {code}"
    if os.getenv("AUTO_RESTART"):  # Docker starts it again
        return f"🔴 <b>Бот упал</b> ({reason})\n\nПерезапускаюсь автоматически. Причина в логах на сервере."
    return (
        f"🔴 <b>Бот упал</b> ({reason})\n\nКоманды, платежи и покупки не работают, пока вы его не запустите. "
        "Причина в терминале."
    )


async def _tell_owner(text: str) -> None:
    async with Bot(token=config.BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML)) as bot:
        for _ in range(3):
            try:
                await bot.send_message(config.OWNER_ID, text, request_timeout=5)
                return
            except Exception as e:
                log.warning("could not tell the owner that the bot ended: %s", type(e).__name__)
                await asyncio.sleep(2)


def supervise(cmd: list[str]) -> int:
    """Run the bot as a child process and report its end: a crashed process cannot report itself."""
    child = None

    def stop(signum, _frame):
        if child and signum != signal.SIGINT:  # Ctrl+C reaches the child directly from the terminal
            child.terminate()

    # Python handlers, not SIG_IGN: an ignored signal would stay ignored in the child.
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, stop)
    child = subprocess.Popen(cmd)
    code = child.wait()
    if text := exit_text(code):
        asyncio.run(_tell_owner(text))
    return code


if __name__ == "__main__":
    if sys.argv[1:] == ["--worker"]:
        signal.signal(signal.SIGHUP, signal.SIG_IGN)  # closed terminal: the parent asks for a clean stop instead
        asyncio.run(main())
    else:
        logging.basicConfig(level=logging.INFO)
        returncode = supervise([sys.executable, __file__, "--worker"])
        sys.exit(returncode if returncode >= 0 else 128 - returncode)
