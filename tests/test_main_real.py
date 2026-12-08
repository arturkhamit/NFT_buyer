"""bot.main() on a real PostgreSQL with fake Bot, fake polling and fake Telethon client."""
import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.types import SuccessfulPayment

import bot as botmod
import config
import db
import watcher


def fake_bot():
    b = MagicMock()
    b.send_message = AsyncMock()
    b.get_star_transactions = AsyncMock(return_value=MagicMock(transactions=[]))
    b.session.close = AsyncMock()
    return b


def fake_client(authorized=True, connect_error=None):
    c = MagicMock()
    c.connect = AsyncMock(side_effect=connect_error)
    c.is_user_authorized = AsyncMock(return_value=authorized)
    c.disconnect = AsyncMock()
    return c


@pytest.fixture
def run_main(pool, monkeypatch):
    """Runs main(); `during` is awaited in place of polling, while pool/lock/watcher are live."""
    monkeypatch.setattr(botmod, "_stopping", False)

    async def run(client, during, bot=None):
        bot = bot or fake_bot()
        def make_bot(token, default):
            assert default.parse_mode == "HTML"  # otherwise people would see raw tags
            return bot

        monkeypatch.setattr(botmod, "Bot", make_bot)
        monkeypatch.setattr(watcher, "make_client", lambda **kw: client)

        async def polling(b, **kw):
            await asyncio.sleep(0)  # let the watcher task run
            await during(bot)

        monkeypatch.setattr(botmod.dp, "start_polling", polling)
        await botmod.main()
        return bot

    return run


async def pay(pool, bot, uid, charge, amount):
    m = MagicMock()
    m.from_user.id, m.answer = uid, AsyncMock()
    m.successful_payment = SuccessfulPayment(currency="XTR", total_amount=amount, invoice_payload="topup",
                                             telegram_payment_charge_id=charge, provider_payment_charge_id="p")
    await botmod.process_successful_payment(m, bot, pool)


@pytest.mark.parametrize("client_kw, alert", [
    ({"authorized": False}, "не авторизована"),
    ({"connect_error": ConnectionError("no network")}, "Watcher упал"),
])
async def test_payments_work_while_watcher_is_down_and_shutdown_is_clean(pool, run_main, client_kw, alert):
    client, seen = fake_client(**client_kw), {}

    async def during(bot):
        await asyncio.sleep(0.05)
        task = botmod.dp["watcher_task"]
        seen["watcher_done"] = task.done()
        await pay(pool, bot, 5, "ch1", 40)
        seen["stars"] = await db.get_stars(pool, 5)
        seen["locked"] = None
        try:  # a second instance must be refused while main() runs
            await db.lock_instance(pool)
        except SystemExit:
            seen["locked"] = True

    bot = await run_main(client, during)
    assert seen == {"watcher_done": True, "stars": 40, "locked": True}
    assert any(alert in c.args[1] for c in bot.send_message.await_args_list if c.args[0] == config.OWNER_ID)
    # clean shutdown: lock released, flags set, resources closed
    assert botmod._stopping is True
    client.disconnect.assert_awaited()
    bot.session.close.assert_awaited()
    conn = await db.lock_instance(pool)  # pool is closed by main, but a fresh connection can take the lock
    await conn.close()


async def test_startup_recovers_reserved_row_and_reconciles(pool, run_main):
    await db.set_auto(pool, 1000, 100, 100, 5)
    await db.credit_payment(pool, 1000, "seed", 100)
    pid = await db.reserve(pool, 1000, 7, "bot", 30, 30)
    bot = fake_bot()

    async def during(b):
        assert await pool.fetchval("SELECT status FROM purchases WHERE id = $1", pid) == "unknown"
        assert await db.get_stars(pool, 1000) == 70  # not credited back

    await run_main(fake_client(), during, bot)
    texts = [c.args[1] for c in bot.send_message.await_args_list]
    assert any(f"#{pid}" in t and "/resolve" in t for t in texts)


async def test_cancelled_polling_still_cleans_up(pool, run_main):
    client = fake_client()

    async def during(bot):
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        await run_main(client, during)
    client.disconnect.assert_awaited()
    assert botmod._stopping is True
