"""Gift purchases: bot route (Bot API send_gift) and owner route (Telethon payment form).

Money rule: reserve first, then send, then settle. If the outcome is unclear it is 'unknown'
and never retried or credited. A row whose settle failed stays 'reserved' (startup recovery
turns it into 'unknown').
"""
import logging
import time
from html import escape

from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from telethon import errors
from telethon.tl import functions, types
from telethon.tl.types import payments

import config
import db

log = logging.getLogger("buyer")

MAX_ROUNDS = 1000  # hard stop for the rounds loop, whatever candidates()/reserve() return
BALANCE_PAUSE = 300  # seconds a route rests after BALANCE_TOO_LOW
ALERT_EVERY = 3600  # seconds between repeated BALANCE_TOO_LOW alerts
UNKNOWN_PAUSE = 300  # seconds a route rests after an unknown outcome (Telegram outage must not repeat per tick)
NOTIFY_TIMEOUT = 5  # seconds for a message to the owner/users: a slow Telegram must not stall buying

# A refusal with one of these means no copy is left for anybody: stop the gift.
SOLD_OUT_MARKS = ("STARGIFT_USAGE_LIMITED", "SOLD_OUT", "STARGIFT_NOT_FOUND")

# Generated Telethon errors (e.g. PeerIdInvalidError) carry no code in .message; recover it from the class.
_CODE_BY_CLASS = {cls: code for code, cls in errors.rpc_errors_dict.items()}

_paused_until: dict[str, float] = {}  # route -> time.monotonic() deadline (flood wait / low balance)
_stopped: set[str] = set()  # routes halted for the current tick (see new_tick)
_last_alert: dict[object, float] = {}


class Outcome(str):
    """'sent' | 'failed' | 'released' | 'unknown'; .detail keeps the error code for logs and routing."""

    detail = ""

    def __new__(cls, value: str, detail: str = ""):
        obj = super().__new__(cls, value)
        obj.detail = detail
        return obj


def new_tick() -> None:
    _stopped.clear()


def is_paused(route: str) -> bool:
    return route in _stopped or time.monotonic() < _paused_until.get(route, 0.0)


def pause(route: str, seconds: float) -> None:
    _paused_until[route] = max(_paused_until.get(route, 0.0), time.monotonic() + seconds)


def _refuse_dry_run() -> None:
    if config.DRY_RUN:
        raise RuntimeError("DRY_RUN is on: purchases are disabled")


def _rpc_code(e: errors.RPCError) -> str:
    return (_CODE_BY_CLASS.get(type(e)) or e.message or "").upper()


async def alert(bot, text: str, key=None, every: float = 0) -> None:
    """Message the owner; never raises. With key+every, the same key is sent at most once per `every` seconds."""
    now = time.monotonic()
    if key is not None and now - _last_alert.get(key, -1e18) < every:
        return
    if key is not None:
        _last_alert[key] = now
    try:
        await bot.send_message(config.OWNER_ID, text, request_timeout=NOTIFY_TIMEOUT)
    except Exception:
        log.exception("owner alert failed; the message was: %s", text)


async def notify(bot, user_id: int, text: str) -> None:
    try:
        await bot.send_message(user_id, text, request_timeout=NOTIFY_TIMEOUT)
    except Exception:
        log.warning("notification to %s failed", user_id, exc_info=True)


async def send_bot(bot, user_id: int, gift) -> str:
    _refuse_dry_run()
    try:
        ok = await bot.send_gift(gift_id=str(gift.id), user_id=user_id)
    except TelegramRetryAfter as e:
        pause("bot", e.retry_after + 1)
        return Outcome("released", "FLOOD")
    except (TelegramBadRequest, TelegramForbiddenError, TelegramNotFound, TelegramUnauthorizedError) as e:
        text = str(e.message).upper()
        if "FORM_SUBMIT_DUPLICATE" in text:  # an earlier attempt may have been charged
            return Outcome("unknown", text)
        if "BALANCE_TOO_LOW" in text:
            pause("bot", BALANCE_PAUSE)
            return Outcome("released", "BALANCE_TOO_LOW")
        return Outcome("failed", text)
    except Exception as e:  # noqa: BLE001  network, server, anything unlisted: money may have moved
        return Outcome("unknown", type(e).__name__)
    return Outcome("sent") if ok is True else Outcome("unknown", "send_gift returned " + repr(ok))


async def send_owner(client, gift) -> str:
    _refuse_dry_run()
    sending = False  # True once SendStarsForm may have reached Telegram
    try:
        invoice = types.InputInvoiceStarGift(peer=types.InputPeerSelf(), gift_id=gift.id)
        form = await client(functions.payments.GetPaymentFormRequest(invoice=invoice))
        if not isinstance(form, payments.PaymentFormStarGift):
            return Outcome("failed", "form type " + type(form).__name__)
        inv = form.invoice
        total = sum(p.amount for p in inv.prices)
        if inv.currency != "XTR" or total != gift.stars:
            return Outcome("failed", f"form mismatch {inv.currency} {total} != {gift.stars}")
        sending = True
        result = await client(functions.payments.SendStarsFormRequest(form_id=form.form_id, invoice=invoice))
    except Exception as e:  # noqa: BLE001
        code = _rpc_code(e) if isinstance(e, errors.RPCError) else type(e).__name__
        if sending:  # Telethon may itself resend SendStarsForm: no error here proves nothing was charged
            return Outcome("unknown", code)
        if isinstance(e, errors.FloodError):  # FloodWait / FloodPremiumWait / other 420
            pause("owner", getattr(e, "seconds", 60) + 1)
            return Outcome("released", "FLOOD")
        if "BALANCE_TOO_LOW" in code:
            pause("owner", BALANCE_PAUSE)
            return Outcome("released", "BALANCE_TOO_LOW")
        return Outcome("failed", code)
    if isinstance(result, payments.PaymentResult):
        return Outcome("sent")
    return Outcome("unknown", type(result).__name__)  # PaymentVerificationNeeded and anything else


def _label(gift) -> str:
    return f"<b>{escape(getattr(gift, 'title', None) or f'#{gift.id}')}</b>"


def unknown_text(pid: int, gift_id: int, user_id: int, reason: str) -> str:
    return (
        f"🚨 <b>ВНИМАНИЕ: неясная покупка #{pid}</b>\n\n"
        f"Подарок: <code>{gift_id}</code>\nПользователь: <code>{user_id}</code>\n"
        f"Причина: {escape(reason)}\n\n"
        "Проверьте, пришёл ли подарок, и закройте покупку. Нажмите, чтобы скопировать:\n"
        f"✅ пришёл: <code>/resolve {pid} sent</code>\n"
        f"↩️ не пришёл: <code>/resolve {pid} failed</code>"
    )


async def buy_gift(pool, bot, client, gift) -> None:
    if config.DRY_RUN:
        return
    owner_route = bool(gift.require_premium)
    route = "owner" if owner_route else "bot"
    if owner_route and config.OWNER_STARS_BUDGET <= 0:
        return
    price = gift.stars
    debit = 0 if owner_route else price
    budget = config.OWNER_STARS_BUDGET if owner_route else None
    left = gift.availability_remains  # None = unknown; decremented per sent copy
    user_left = gift.per_user_remains if owner_route else None
    for _ in range(MAX_ROUNDS):
        if is_paused(route) or (left is not None and left <= 0) or (user_left is not None and user_left <= 0):
            return
        users = await db.candidates(pool, gift.id, price, gift.availability_total, route, config.OWNER_ID)
        reserved_any = False
        for user_id in users:
            if is_paused(route) or (left is not None and left <= 0) or (user_left is not None and user_left <= 0):
                return
            pid = await db.reserve(pool, user_id, gift.id, route, price, debit, budget)
            if pid is None:
                continue
            reserved_any = True
            # CancelledError here propagates and leaves the row 'reserved'.
            try:
                outcome = await (send_owner(client, gift) if owner_route else send_bot(bot, user_id, gift))
            except Exception as e:  # send_* should not raise; if it does the result is unknown
                log.exception("send crashed")
                outcome = Outcome("unknown", type(e).__name__)
            try:
                settled = await db.settle(pool, pid, str(outcome))
            except Exception:
                log.exception("settle failed")
                settled = False
            if not settled:
                _stopped.add(route)
                await alert(bot, f"🚨 <b>ВНИМАНИЕ: покупка #{pid} не записана</b>\n\n"
                                 f"Подарок: <code>{gift.id}</code>\nПользователь: <code>{user_id}</code>\n"
                                 f"Исход: <b>{outcome}</b>\n\nБаланс не возвращён. Проверьте вручную.")
                return
            detail = getattr(outcome, "detail", "")
            log.info("purchase %s gift=%s user=%s route=%s -> %s %s", pid, gift.id, user_id, route, outcome, detail)
            if outcome == "sent":
                left = left - 1 if left is not None else None
                user_left = user_left - 1 if user_left is not None else None
                await notify(bot, user_id, f"🎉 <b>Подарок куплен!</b>\n\n🎁 {_label(gift)}\n💰 Цена: <b>{price} ⭐</b>")
            elif outcome == "failed":
                if owner_route or any(m in detail for m in SOLD_OUT_MARKS):
                    return  # nothing more to try for this gift
                await notify(bot, user_id, f"😔 <b>Не удалось купить подарок</b>\n\n🎁 {_label(gift)}\n"
                                           "↩️ Звёзды вернулись на баланс.")
            elif outcome == "released":
                if detail == "BALANCE_TOO_LOW":
                    await alert(bot, f"⚠️ <b>Не хватает звёзд</b>\n\n🎁 {_label(gift)}\nПополните "
                                     f"{'личный счёт' if owner_route else 'баланс бота'}: позже попробую снова.",
                                key=("balance", route), every=ALERT_EVERY)
                return  # route is paused; retry on a later tick
            else:  # unknown
                _stopped.add(route)
                pause(route, UNKNOWN_PAUSE)
                await alert(bot, unknown_text(pid, gift.id, user_id, f"{route}: {detail}"))
                return
        if not reserved_any:
            return
    log.error("gift %s: MAX_ROUNDS reached", gift.id)
