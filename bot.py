import asyncio
import contextlib
import logging
import os
import re

from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    LabeledPrice,
    PreCheckoutQuery,
    ReplyKeyboardMarkup,
)

import config
import db

log = logging.getLogger("bot")

PAYLOAD = "topup"
MIN_TOPUP, MAX_TOPUP = 1, 10000
INT32_MAX = 2**31 - 1
INT64_MAX = 2**63 - 1
MAX_COPIES = 100  # one user with huge `copies` must not make every tick retry for thousands of rounds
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

TOPUP_PRESETS = (50, 100, 500, 1000, 2500, 5000)
# Auto-buy setup: step -> (question, preset values, upper bound)
AUTO_STEPS = {
    "price": ("Шаг 1 из 3. Сколько звёзд максимум платить за один подарок?", (100, 500, 1000, 5000), INT32_MAX),
    "supply": ("Шаг 2 из 3. Какой тираж подходит? Чем он меньше, тем реже подарок.",
               (1000, 10000, 100000, INT32_MAX), INT32_MAX),
    "copies": ("Шаг 3 из 3. Сколько штук каждого подарка покупать?", (1, 2, 3, 5), MAX_COPIES),
}


def _int(text: str, high: int) -> int | None:
    """Positive ASCII integer up to `high`, else None."""
    if re.fullmatch(r"[0-9]{1,19}", text or "") and 1 <= int(text) <= high:
        return int(text)
    return None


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


@dp.message.outer_middleware()
async def clear_state_on_command(handler, message: types.Message, data: dict):
    # A command or menu button pressed while waiting for a number is not that number.
    state: FSMContext | None = data.get("state")
    if state and message.text and (message.text.startswith("/") or message.text in BUTTONS) and await state.get_state():
        await state.clear()
    return await handler(message, data)


# Registration order matters: payment first, amount-state handler last.
async def _reply(message: types.Message, text: str) -> None:
    try:
        await message.answer(text)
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
            f"ОПЛАТА НЕ ЗАЧИСЛЕНА: user {user_id}, {amount} Stars, charge_id {charge_id}. "
            "Деньги получены, баланс не пополнен: разберитесь вручную.",
        )
        await _reply(message, f"Платёж получен, но зачисление не удалось. Владелец уведомлён. charge_id: {charge_id}")
        return
    if not new:
        await _reply(message, f"Этот платёж уже был зачислен. charge_id: {charge_id}")
        return
    await _reply(
        message,
        f"Платёж зачислен: {amount} Stars.\ncharge_id: {charge_id}\n"
        "Сохраните charge_id: он нужен для возврата.",
    )


@dp.message(F.refunded_payment)
async def process_refunded_payment(message: types.Message, bot: Bot, pool):
    """Telegram refunded a payment (possibly outside /refund): take the Stars back from the balance."""
    charge_id = message.refunded_payment.telegram_payment_charge_id
    try:
        rec = await db.external_refund(pool, charge_id)
        if rec is None:
            if await db.payment_status(pool, charge_id) is None:
                await alert_owner(bot, f"Telegram вернул платёж {charge_id}, которого нет в учёте (старый платёж?). "
                                       "Проверьте вручную.")
            return  # already processed (e.g. by /refund)
    except Exception:
        log.exception("external_refund failed for %s", charge_id)
        await alert_owner(bot, f"ВОЗВРАТ НЕ УЧТЁН: charge_id {charge_id}. Telegram вернул платёж, баланс не "
                               "списан. Разберитесь вручную.")
        return
    await _alert_shortfall(bot, charge_id, rec)


async def _alert_shortfall(bot: Bot, charge_id: str, rec) -> None:
    if rec["shortfall"]:
        await alert_owner(bot, f"Telegram вернул платёж {charge_id} (user {rec['user_id']}, {rec['amount']} Stars), "
                               f"но на балансе не хватило {rec['shortfall']} Stars: списано только остаток, "
                               "автопокупка выключена, остальное спишется из следующих зачислений.")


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
    """Rows of (text, callback_data)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text=t, callback_data=d) for t, d in row] for row in rows]
    )


def _auto_text(price: int, supply: int, copies: int) -> str:
    return (
        f"• цена: до {price} ⭐\n"
        f"• тираж: {'любой' if supply == INT32_MAX else f'до {supply}'}\n"
        f"• количество: {copies} шт. каждого подарка"
    )


def _dry_run_note() -> str:
    return "\n\n🧪 Тестовый режим: бот пока ничего не покупает." if config.DRY_RUN else ""


@dp.message(Command("start"))
async def cmd_start(message: types.Message, pool):
    user_id = message.from_user.id
    await db.add_user(pool, user_id)
    stars = await db.get_stars(pool, user_id)
    await message.answer(
        "👋 Привет! Я сам покупаю новые лимитированные подарки Telegram, как только они выходят.\n\n"
        f"1. Пополните баланс: «{BTN_TOPUP}»\n"
        f"2. Выберите, что покупать: «{BTN_AUTO}»\n"
        "3. Готово: о каждой покупке я напишу\n\n"
        f"Ваш баланс: {stars} ⭐" + _dry_run_note(),
        reply_markup=_menu(user_id),
    )


@dp.message(Command("help"))
@dp.message(F.text == BTN_HELP)
async def cmd_help(message: types.Message):
    await message.answer(
        "❓ Как это работает\n\n"
        "Когда выходит новый лимитированный подарок, подходящий под ваши настройки, я покупаю его вам "
        "за звёзды с вашего баланса в боте.\n\n"
        "• Если Telegram откажет в покупке, звёзды вернутся на баланс.\n"
        "• Подарок достаётся не всегда: тираж может закончиться.\n"
        "• Об аукционах я только сообщаю, ставки не делаю.\n\n"
        "Команды\n"
        "/balance: баланс и настройки\n/create_invoice: пополнить баланс\n/auto: настроить автопокупку\n"
        "/stop: выключить автопокупку\n/paysupport: помощь с платежом\n/cancel: отменить ввод" + _dry_run_note(),
        reply_markup=_menu(message.from_user.id),
    )


@dp.message(Command("cancel"))
async def cmd_cancel(message: types.Message):
    # The middleware has already cleared the state.
    await message.answer("Отменено.", reply_markup=_menu(message.from_user.id))


@dp.message(Command("balance"))
@dp.message(F.text == BTN_BALANCE)
async def cmd_balance(message: types.Message, pool):
    user_id = message.from_user.id
    auto = await db.get_auto(pool, user_id)
    text = f"💰 Баланс: {await db.get_stars(pool, user_id)} ⭐\n\n"
    text += "🎁 Автопокупка включена:\n" + _auto_text(*auto) if auto else "🎁 Автопокупка выключена"
    await message.answer(
        text + _dry_run_note(),
        reply_markup=_inline([("➕ Пополнить", "topup"), ("⚙️ Автопокупка", "auto:setup")]),
    )


@dp.message(Command("paysupport"))
async def cmd_paysupport(message: types.Message):
    await message.answer(
        "Поддержка по платежам: напишите владельцу бота и укажите charge_id платежа "
        "(он был в сообщении о зачислении)."
    )


@dp.message(Command("create_invoice"))
@dp.message(F.text == BTN_TOPUP)
async def cmd_create_invoice(message: types.Message, state: FSMContext):
    buttons = [(f"{n} ⭐", f"topup:{n}") for n in TOPUP_PRESETS]
    await state.set_state(Form.top_up_stars_balance)
    await message.answer(
        f"➕ На сколько звёзд пополнить баланс?\nВыберите сумму или напишите свою: от {MIN_TOPUP} до {MAX_TOPUP}.",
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
                "🎁 Автопокупка включена:\n" + _auto_text(*auto) + _dry_run_note(),
                reply_markup=_inline([("⚙️ Изменить", "auto:setup"), ("⏹ Выключить", "auto:off")]),
            )
        else:
            await message.answer(
                "🎁 Автопокупка выключена.\nОтветьте на три вопроса, и я начну покупать подходящие подарки."
                + _dry_run_note(),
                reply_markup=_inline([("⚙️ Настроить", "auto:setup")]),
            )
        return
    parts = args.split()
    vals = [_int(p, INT32_MAX) for p in parts]
    if len(parts) != 3 or None in vals:
        await message.answer(
            "Использование: /auto <макс. цена в Stars> <макс. тираж> <сколько штук каждого подарка>\n"
            "Пример: /auto 500 10000 2\n\nПроще: отправьте /auto без чисел, и я всё спрошу."
        )
        return
    price, supply, copies = vals
    if copies > MAX_COPIES:
        await message.answer(f"Слишком много штук: максимум {MAX_COPIES} каждого подарка.")
        return
    await message.answer(await _enable_auto(pool, message.from_user.id, price, supply, copies))


async def _enable_auto(pool, user_id: int, price: int, supply: int, copies: int) -> str:
    await db.set_auto(pool, user_id, price, supply, copies)
    text = (
        "✅ Автопокупка включена:\n" + _auto_text(price, supply, copies)
        + "\n\nПодарки покупаются автоматически с вашего баланса в боте."
    )
    if user_id == config.OWNER_ID:
        budget = config.OWNER_STARS_BUDGET
        text += (
            "\nPremium-подарки оплачиваются с ваших личных Stars в пределах "
            f"OWNER_STARS_BUDGET ({budget}"
            + ("; сейчас выключено)." if budget == 0 else ").")
        )
    return text + _dry_run_note()


@dp.message(Command("stop"))
async def cmd_stop(message: types.Message, pool):
    await db.stop_auto(pool, message.from_user.id)
    await message.answer("⏹ Автопокупка выключена. Звёзды остались на балансе.")


@dp.message(Command("status"))
@dp.message(F.text == BTN_STATUS)
async def cmd_status(message: types.Message, bot: Bot, pool, watcher_task=None):
    if not _is_owner(message):
        return
    b = await db.books(pool)
    running = watcher_task is not None and not watcher_task.done()
    lines = [
        f"DRY_RUN: {'да' if config.DRY_RUN else 'НЕТ, покупки настоящие'}",
        f"Watcher: {'работает' if running else 'НЕ работает'}",
        f"Обязательства перед людьми: {b['liabilities']} Stars",
        f"Потрачено личных Stars владельца: {b['owner_spent']} (бюджет {config.OWNER_STARS_BUDGET})",
        f"Покупок в статусе unknown: {b['unknowns']}",
        f"Возвратов в статусе refunding: {b['refunding']}",
    ]
    try:
        have = (await bot.get_my_star_balance()).amount
        lines.append(f"Баланс бота: {have} Stars")
        if have < b["liabilities"]:
            lines.append("ВНИМАНИЕ: баланс бота меньше обязательств, возвраты и покупки могут не пройти!")
    except Exception as e:
        lines.append(f"Баланс бота получить не удалось: {type(e).__name__}")
    await message.answer("\n".join(lines))


@dp.message(Command("refund"))
async def cmd_refund(message: types.Message, command: CommandObject, bot: Bot, pool):
    if not _is_owner(message):
        return
    charge_id = (command.args or "").strip()
    if not charge_id or " " in charge_id:
        await message.answer("Использование: /refund <charge_id>")
        return
    rec = await db.begin_refund(pool, charge_id)
    if rec is None:
        await message.answer("Нельзя вернуть: платёж не найден, уже возвращён или у человека не хватает баланса.")
        return
    user_id, amount = rec["user_id"], rec["amount"]
    try:
        await bot.refund_star_payment(user_id=user_id, telegram_payment_charge_id=charge_id)
        ok, note = True, "Возврат выполнен."
    except TelegramBadRequest as e:
        if "CHARGE_ALREADY_REFUNDED" in str(e).upper():
            ok, note = True, "Telegram: платёж уже был возвращён, учёт обновлён."
        else:
            ok, note = False, f"Telegram отказал: {e.message}. Баланс человека восстановлен."
    except Exception as e:
        log.exception("refund_star_payment failed for %s", charge_id)
        await message.answer(
            f"Результат возврата неизвестен ({type(e).__name__}). Платёж остался в статусе refunding: "
            f"повторите /refund {charge_id}. Второй раз баланс не спишется."
        )
        return
    try:
        await db.end_refund(pool, charge_id, ok)
    except Exception:
        log.exception("end_refund failed for %s", charge_id)
        await message.answer(f"{note}\nНо учёт не обновился: повторите /refund {charge_id}.")
        return
    await message.answer(note)
    if ok:
        await notify(bot, user_id, f"Возвращено {amount} Stars (charge_id {charge_id}).")


@dp.message(Command("resolve"))
async def cmd_resolve(message: types.Message, command: CommandObject, pool):
    if not _is_owner(message):
        return
    parts = (command.args or "").split()
    pid = _int(parts[0], INT64_MAX) if len(parts) == 2 else None
    if pid is None or parts[1] not in ("sent", "failed"):
        await message.answer("Использование: /resolve <id покупки> sent|failed")
        return
    if await db.settle(pool, pid, parts[1], expected="unknown"):
        await message.answer(f"Покупка {pid} закрыта как {parts[1]}.")
    else:
        await message.answer(f"Покупка {pid} не найдена или не в статусе unknown.")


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
        await message.answer(f"Нужно целое число от {MIN_TOPUP} до {MAX_TOPUP}. Попробуйте ещё раз или /cancel.")
        return
    await state.clear()
    await _send_invoice(bot, message.chat.id, amount)


def _auto_question(step: str) -> tuple[str, InlineKeyboardMarkup]:
    question, presets, _ = AUTO_STEPS[step]
    buttons = [("Любой" if n == INT32_MAX else str(n), f"pick:{step}:{n}") for n in presets]
    return question + "\nВыберите или напишите число.", _inline(buttons, [("✖️ Отмена", "cancel")])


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
        "Проверьте настройки:\n" + _auto_text(*(data[s] for s in steps))
        + f"\n\nОдин подарок обойдётся максимум в {total} ⭐ ({data['copies']} шт.), "
        "но не больше, чем есть на балансе.",
        _inline([("✅ Включить", "auto:on")], [("🔄 Заново", "auto:setup"), ("✖️ Отмена", "cancel")]),
    )


@dp.message(StateFilter(Auto.price, Auto.supply, Auto.copies))
async def auto_typed(message: types.Message, state: FSMContext):
    step = (await state.get_state()).split(":")[1]
    high = AUTO_STEPS[step][2]
    value = _int((message.text or "").strip(), high)
    if value is None:
        await message.answer(f"Нужно целое число от 1 до {high}. Попробуйте ещё раз или /cancel.")
        return
    text, markup = await _auto_answer(state, step, value)
    await message.answer(text, reply_markup=markup)


@dp.message(F.text)
async def unknown_text(message: types.Message):
    await message.answer("Не понял 🤔 Выберите действие в меню или откройте /help.",
                         reply_markup=_menu(message.from_user.id))


# ---------- inline buttons ----------

dp.callback_query.filter(F.message.chat.type == "private")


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
    await query.answer()
    await state.clear()
    await _edit(query, "Отменено.")


@dp.callback_query(F.data == "topup")
async def cb_topup(query: CallbackQuery, state: FSMContext):
    await query.answer()
    await cmd_create_invoice(query.message, state)


@dp.callback_query(F.data.startswith("topup:"))
async def cb_topup_amount(query: CallbackQuery, bot: Bot, state: FSMContext):
    await query.answer()
    amount = _int(query.data.removeprefix("topup:"), MAX_TOPUP)
    if amount is None:
        return
    await state.clear()
    await _send_invoice(bot, query.from_user.id, amount)


@dp.callback_query(F.data == "auto:setup")
async def cb_auto_setup(query: CallbackQuery, state: FSMContext):
    await query.answer()
    await state.clear()
    await state.set_state(Auto.price)
    await _edit(query, *_auto_question("price"))


@dp.callback_query(F.data.startswith("pick:"))
async def cb_auto_pick(query: CallbackQuery, state: FSMContext):
    step, _, raw = query.data.removeprefix("pick:").partition(":")
    value = _int(raw, AUTO_STEPS[step][2]) if step in AUTO_STEPS else None
    if value is None or await state.get_state() != f"Auto:{step}":
        await query.answer("Эта кнопка устарела. Начните заново: /auto", show_alert=True)
        return
    await query.answer()
    await _edit(query, *await _auto_answer(state, step, value))


@dp.callback_query(F.data == "auto:on")
async def cb_auto_on(query: CallbackQuery, state: FSMContext, pool):
    if await state.get_state() != Auto.confirm.state:
        await query.answer("Эта кнопка устарела. Начните заново: /auto", show_alert=True)
        return
    data = await state.get_data()
    await state.clear()
    text = await _enable_auto(pool, query.from_user.id, data["price"], data["supply"], data["copies"])
    await query.answer()
    await _edit(query, text, _inline([("➕ Пополнить", "topup"), ("⏹ Выключить", "auto:off")]))


@dp.callback_query(F.data == "auto:off")
async def cb_auto_off(query: CallbackQuery, pool):
    await db.stop_auto(pool, query.from_user.id)
    await query.answer()
    await _edit(query, "⏹ Автопокупка выключена. Звёзды остались на балансе.",
                _inline([("⚙️ Настроить", "auto:setup")]))


async def _run_watcher(pool, bot: Bot, client) -> None:
    import watcher  # lazy: keeps `import bot` free of Telethon side effects

    try:
        await watcher.run(pool, bot, client)
    except Exception as e:
        log.exception("watcher died")
        await alert_owner(bot, f"Watcher упал ({type(e).__name__}). Платежи работают, покупки нет. Смотрите логи.")


async def setup_commands(bot: Bot) -> None:
    """Command hints in the "/" menu; the owner's chat also gets the owner commands. Best effort."""
    for commands, scope in (
        (USER_COMMANDS, BotCommandScopeAllPrivateChats()),
        (OWNER_COMMANDS, BotCommandScopeChat(chat_id=config.OWNER_ID)),
    ):
        try:
            await bot.set_my_commands(commands, scope=scope, request_timeout=5)
        except Exception as e:  # e.g. the owner never pressed /start
            log.warning("set_my_commands failed: %s", type(e).__name__)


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
    global _stopping
    import watcher

    logging.basicConfig(level=logging.INFO)
    bot = Bot(token=config.BOT_TOKEN)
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
                f"После перезапуска покупка #{r['id']} (user {r['user_id']}, gift {r['gift_id']}, "
                f"{r['price']} Stars) в статусе unknown. Проверьте и закройте: /resolve {r['id']} sent|failed",
            )
        try:
            n = await reconcile_payments(pool, bot)
            if n:
                await alert_owner(bot, f"Сверка платежей при старте: зачислено {n} потерянных платежей. См. логи.")
        except Exception as e:
            log.exception("payment reconciliation failed")
            await alert_owner(bot, f"Сверка платежей при старте не удалась ({type(e).__name__}). Старт продолжается.")
        await setup_commands(bot)
        task = asyncio.create_task(_run_watcher(pool, bot, client))
        dp["pool"] = pool
        dp["watcher_task"] = task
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


if __name__ == "__main__":
    asyncio.run(main())
