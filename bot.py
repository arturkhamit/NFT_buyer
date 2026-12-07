import asyncio
import contextlib
import logging
import os
import re

from aiogram import Bot, Dispatcher, F, types
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import LabeledPrice, PreCheckoutQuery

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
    # A command typed while waiting for the amount is a command, not an amount.
    state: FSMContext | None = data.get("state")
    if state and message.text and message.text.startswith("/") and await state.get_state():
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


@dp.message(Command("start"))
async def cmd_start(message: types.Message, pool):
    await db.add_user(pool, message.from_user.id)
    stars = await db.get_stars(pool, message.from_user.id)
    await message.answer(
        f"Вы зарегистрированы. Баланс: {stars} Stars.\n"
        "/create_invoice: пополнить\n/balance: баланс\n"
        "/auto <макс. цена> <макс. тираж> <штук>: автопокупка лимитных подарков\n"
        "/stop: выключить автопокупку\n/paysupport: поддержка по платежам"
    )


@dp.message(Command("balance"))
async def cmd_balance(message: types.Message, pool):
    await message.answer(f"Баланс: {await db.get_stars(pool, message.from_user.id)} Stars.")


@dp.message(Command("paysupport"))
async def cmd_paysupport(message: types.Message):
    await message.answer(
        "Поддержка по платежам: напишите владельцу бота и укажите charge_id платежа "
        "(он был в сообщении о зачислении)."
    )


@dp.message(Command("create_invoice"))
async def cmd_create_invoice(message: types.Message, state: FSMContext):
    await message.answer(f"Напишите сумму пополнения в Stars: целое число от {MIN_TOPUP} до {MAX_TOPUP}.")
    await state.set_state(Form.top_up_stars_balance)


@dp.message(Command("auto"))
async def cmd_auto(message: types.Message, command: CommandObject, pool):
    parts = (command.args or "").split()
    vals = [_int(p, INT32_MAX) for p in parts]
    if len(parts) != 3 or None in vals:
        await message.answer(
            "Использование: /auto <макс. цена в Stars> <макс. тираж> <сколько штук каждого подарка>\n"
            "Пример: /auto 500 10000 2\nВсе три числа: целые, от 1 до 2147483647."
        )
        return
    price, supply, copies = vals
    if copies > MAX_COPIES:
        await message.answer(f"Слишком много штук: максимум {MAX_COPIES} каждого подарка.")
        return
    await db.set_auto(pool, message.from_user.id, price, supply, copies)
    text = (
        f"Автопокупка включена: цена до {price}, тираж до {supply}, по {copies} шт. каждого подарка.\n"
        "Подарки покупаются автоматически с вашего баланса в боте (/create_invoice)."
    )
    if _is_owner(message):
        budget = config.OWNER_STARS_BUDGET
        text += (
            "\nPremium-подарки оплачиваются с ваших личных Stars в пределах "
            f"OWNER_STARS_BUDGET ({budget}"
            + ("; сейчас выключено)." if budget == 0 else ").")
        )
    await message.answer(text)


@dp.message(Command("stop"))
async def cmd_stop(message: types.Message, pool):
    await db.stop_auto(pool, message.from_user.id)
    await message.answer("Автопокупка выключена.")


@dp.message(Command("status"))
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


@dp.message(Form.top_up_stars_balance)
async def topup_amount(message: types.Message, bot: Bot, state: FSMContext):
    amount = _int((message.text or "").strip(), MAX_TOPUP)
    if amount is None:
        await message.answer(f"Нужно целое число от {MIN_TOPUP} до {MAX_TOPUP}. Попробуйте ещё раз.")
        return
    await state.clear()
    await bot.send_invoice(
        chat_id=message.chat.id,
        title="Stars в боте",
        description=f"Пополнение баланса на {amount} Stars",
        payload=PAYLOAD,
        start_parameter="topup",
        currency="XTR",
        prices=[LabeledPrice(label="Stars", amount=amount)],
    )


async def _run_watcher(pool, bot: Bot, client) -> None:
    import watcher  # lazy: keeps `import bot` free of Telethon side effects

    try:
        await watcher.run(pool, bot, client)
    except Exception as e:
        log.exception("watcher died")
        await alert_owner(bot, f"Watcher упал ({type(e).__name__}). Платежи работают, покупки нет. Смотрите логи.")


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
