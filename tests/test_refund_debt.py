from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import bot as app
import db


async def test_refund_during_purchase_becomes_debt(pool):
    await db.credit_payment(pool, 5, "c1", 100)
    await db.set_auto(pool, 5, 1000, 1000, 1)
    pid = await db.reserve(pool, 5, 77, "bot", 100, 100)
    rec = await db.external_refund(pool, "c1")
    assert rec["shortfall"] == 100
    await db.settle(pool, pid, "failed")
    assert await db.get_stars(pool, 5) == 0  # the purchase credit repaid the debt
    await db.credit_payment(pool, 5, "c2", 30)
    assert await db.get_stars(pool, 5) == 30


async def test_new_payment_repays_debt_first(pool):
    await db.credit_payment(pool, 5, "c1", 100)
    await db.set_auto(pool, 5, 1000, 1000, 1)
    await db.settle(pool, await db.reserve(pool, 5, 77, "bot", 100, 100), "sent")
    await db.external_refund(pool, "c1")
    await db.credit_payment(pool, 5, "c2", 130)
    assert await db.get_stars(pool, 5) == 30


async def test_reconcile_books_refund_made_while_down(pool):
    await db.credit_payment(pool, 5, "c1", 100)
    fake = AsyncMock()
    fake.get_star_transactions.return_value = NS(transactions=[
        NS(id="c1", amount=100, source=None, receiver=object()),
        NS(id="gift", amount=15, source=None, receiver=object()),
    ])
    for _ in range(2):
        await app.reconcile_payments(pool, fake)
        assert await db.get_stars(pool, 5) == 0
    assert await db.payment_status(pool, "c1") == "refunded"
