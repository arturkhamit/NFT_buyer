"""Gift watcher: polls the star gift list from the owner's account and hands gifts to buyer."""
import asyncio
import logging
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from telethon import TelegramClient, errors
from telethon.tl import functions, types
from telethon.tl.types import payments

import buyer
import config
import db

log = logging.getLogger("watcher")

POLL_SECONDS = 3
SESSION = str(Path(os.getenv("SESSION_DIR") or Path(__file__).parent) / "owner")  # independent of the working directory
GIFT_LIST_TIMEOUT = 30  # seconds; a hung poll must not freeze the loop

# Last list from Telegram; reused on StarGiftsNotModified so open gifts keep being retried.
_cache: dict = {"hash": 0, "gifts": []}
_bg: set = set()  # strong references to background tasks (the loop keeps only weak ones)


def make_client(request_retries: int = 1) -> TelegramClient:
    # connection_retries=-1: reconnect forever (default gives up after ~35 s offline).
    # The bot passes request_retries=0 so a purchase request is never resent by Telethon; login needs retries (DC migration).
    old = os.umask(0o077)  # session file is created by the constructor
    try:
        client = TelegramClient(SESSION, config.API_ID, config.API_HASH, flood_sleep_threshold=0,
                              request_retries=request_retries, connection_retries=-1)
    finally:
        os.umask(old)
    _chmod_session()
    return client


def _chmod_session() -> None:
    try:
        os.chmod(SESSION + ".session", 0o600)
    except FileNotFoundError:
        pass


def _scarcity(g):
    total = getattr(g, "availability_total", None)
    return (total is None, total or 0)  # most scarce first, unlimited last


async def _fetch(client) -> list:
    res = await asyncio.wait_for(
        client(functions.payments.GetStarGiftsRequest(hash=_cache["hash"])), GIFT_LIST_TIMEOUT
    )
    if isinstance(res, payments.StarGifts):
        _cache["hash"], _cache["gifts"] = res.hash, list(res.gifts)
    elif not _cache["gifts"]:  # NotModified without a cache (should not happen): ask for the full list again
        _cache["hash"] = 0
    return _cache["gifts"]


async def _notify_all(bot, user_ids, text) -> None:
    try:
        for user_id in user_ids:
            await buyer.notify(bot, user_id, text)
    except Exception:
        log.exception("auction notification task failed")


async def _handle(pool, bot, client, g, state) -> None:
    gid = g.id
    if not isinstance(g, types.StarGift) or g.sold_out or not (g.limited or g.auction):
        await db.set_gifts(pool, [gid], "done")
        return
    if g.auction:
        await db.set_gifts(pool, [gid], "done")  # first: a crash after this must not notify twice
        task = asyncio.create_task(_notify_all(
            bot, await db.auto_users(pool),
            f"🔨 <b>Аукцион!</b>\n\n🎁 {buyer._label(g)}\n\n<i>Ставки я не делаю: участвуйте вручную.</i>"))
        _bg.add(task)
        task.add_done_callback(_bg.discard)
        return
    if g.locked_until_date is not None and g.locked_until_date > datetime.now(UTC):
        if state is None:
            await db.set_gifts(pool, [gid], "open")
        return
    if config.DRY_RUN:
        await db.set_gifts(pool, [gid], "done")
        route = "👑 личные звёзды (Premium)" if g.require_premium else "🤖 балансы в боте"
        note = "\n\n⚠️ Но бюджет 0: не купил бы." if g.require_premium and config.OWNER_STARS_BUDGET <= 0 else ""
        await buyer.alert(bot, f"🧪 <b>DRY_RUN: новый подарок</b>\n\n🎁 {buyer._label(g)} (<code>{gid}</code>)\n"
                               f"💰 Цена: <b>{g.stars} ⭐</b>\n💳 Оплата: {route}{note}")
        return
    if state is None:
        await db.set_gifts(pool, [gid], "open")
    await buyer.buy_gift(pool, bot, client, g)  # stays 'open' until sold out or gone


async def tick(pool, bot, client) -> None:
    gifts = await _fetch(client)
    states = await db.gift_states(pool)
    if not states:
        if gifts:  # first ever run: remember everything, buy nothing
            await db.set_gifts(pool, [g.id for g in gifts], "done")
        return
    gone = [i for i, s in states.items() if s == "open" and i not in {g.id for g in gifts}]
    if gone:
        await db.set_gifts(pool, gone, "done")
    buyer.new_tick()
    for g in sorted(gifts, key=_scarcity):
        if states.get(g.id) == "done":
            continue
        try:
            await _handle(pool, bot, client, g, states.get(g.id))
        except Exception:
            log.exception("gift %s failed", getattr(g, "id", "?"))


async def run(pool, bot, client) -> None:
    await client.connect()
    try:
        _chmod_session()
        if not await client.is_user_authorized():
            await buyer.alert(bot, "🔴 <b>Watcher остановлен</b>\n\nСессия не авторизована. Выполните:\n"
                                   "<code>.venv/bin/python watcher.py login</code>")
            return
        me = await client.get_me()
        if me.id != config.OWNER_ID:
            await buyer.alert(bot, f"🔴 <b>Watcher остановлен</b>\n\nВход выполнен под <code>{me.id}</code>, "
                                   f"а OWNER_ID = <code>{config.OWNER_ID}</code>.")
            return
        if not getattr(me, "premium", False):
            await buyer.alert(bot, "⚠️ <b>На аккаунте нет Telegram Premium</b>\n\nPremium-подарки купить не получится.")
        while True:
            delay = POLL_SECONDS
            try:
                await tick(pool, bot, client)
            except errors.FloodError as e:
                delay = max(delay, getattr(e, "seconds", 60) + 1)
                log.warning("flood wait on gift list: %s s", delay)
            except Exception:
                log.exception("tick failed")
            await asyncio.sleep(delay)
    finally:
        await client.disconnect()


async def _login() -> None:
    client = make_client()
    await client.start()  # interactive: phone, code, 2FA
    me = await client.get_me()
    print(f"Вход выполнен, id аккаунта: {me.id}, Premium: {'да' if me.premium else 'нет'}")
    if me.id != config.OWNER_ID:
        print(f"OWNER_ID в .env сейчас {config.OWNER_ID}: замените на OWNER_ID={me.id}")
    _chmod_session()
    await client.disconnect()


if __name__ == "__main__":
    if sys.argv[1:] == ["login"]:
        asyncio.run(_login())
    else:
        sys.exit("usage: python watcher.py login")
