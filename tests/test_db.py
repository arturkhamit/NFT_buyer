import asyncio

import pytest

import db

OWNER = 1000


async def user(pool, uid, stars=0, auto=(100, 1000, 1)):
    await db.credit_payment(pool, uid, f"seed{uid}", stars) if stars else await db.add_user(pool, uid)
    if auto:
        await db.set_auto(pool, uid, *auto)


async def status_of(pool, pid):
    return await pool.fetchval("SELECT status FROM purchases WHERE id = $1", pid)


async def test_concurrent_reserves_never_overdraw(pool):
    await user(pool, 1, stars=25, auto=(100, 1000, 100))
    res = await asyncio.gather(*[db.reserve(pool, 1, g, "bot", 10, 10) for g in range(1, 21)])
    assert sum(r is not None for r in res) == 2
    assert await db.get_stars(pool, 1) == 5


async def test_concurrent_reserves_respect_copies(pool):
    await user(pool, 1, stars=1000, auto=(100, 1000, 3))
    res = await asyncio.gather(*[db.reserve(pool, 1, 7, "bot", 10, 10) for _ in range(15)])
    assert sum(r is not None for r in res) == 3
    assert await db.get_stars(pool, 1) == 970


async def test_concurrent_owner_reserves_respect_budget(pool):
    await user(pool, OWNER, auto=(500, 1000, 100))
    res = await asyncio.gather(*[db.reserve(pool, OWNER, g, "owner", 300, 0, budget=1000) for g in range(1, 11)])
    assert sum(r is not None for r in res) == 3
    assert (await db.books(pool))["owner_spent"] == 900


async def test_owner_route_only_for_owner_and_default_budget(pool):
    await user(pool, 5, stars=1000)
    await user(pool, OWNER, auto=(5000, 1000, 100))
    assert await db.reserve(pool, 5, 1, "owner", 10, 0, budget=1000) is None
    assert await db.reserve(pool, OWNER, 1, "owner", 600, 0) is not None  # config budget 1000
    assert await db.reserve(pool, OWNER, 2, "owner", 600, 0) is None


async def test_reserve_requires_auto_and_user(pool):
    assert await db.reserve(pool, 42, 1, "bot", 10, 10) is None
    await user(pool, 1, stars=100, auto=None)
    assert await db.reserve(pool, 1, 1, "bot", 10, 10) is None
    await db.set_auto(pool, 1, 100, 100, 1)
    assert await db.reserve(pool, 1, 1, "bot", 10, 10) is not None
    await db.stop_auto(pool, 1)
    assert await db.reserve(pool, 1, 2, "bot", 10, 10) is None


async def test_credit_payment_duplicate_and_unregistered(pool):
    assert await db.get_stars(pool, 77) == 0
    assert await db.credit_payment(pool, 77, "c1", 50) is True  # not registered before
    assert await db.credit_payment(pool, 77, "c1", 50) is False
    assert await db.get_stars(pool, 77) == 50
    r = await asyncio.gather(*[db.credit_payment(pool, 77, "c2", 5) for _ in range(5)])
    assert r.count(True) == 1 and await db.get_stars(pool, 77) == 55
    with pytest.raises(Exception):
        await db.credit_payment(pool, 77, "bad", 0)


async def test_set_auto_keeps_auto_since(pool):
    await db.set_auto(pool, 1, 10, 10, 1)
    first = await pool.fetchval("SELECT auto_since FROM users WHERE user_id = 1")
    await db.set_auto(pool, 1, 20, 30, 2)
    row = await pool.fetchrow("SELECT * FROM users WHERE user_id = 1")
    assert row["auto_since"] == first and (row["max_price"], row["max_supply"], row["copies"]) == (20, 30, 2)
    assert await db.auto_users(pool) == [1]
    await db.stop_auto(pool, 1)
    assert await db.auto_users(pool) == []


async def test_refund_racing_reserve(pool):
    for i in range(10):
        uid = 100 + i
        await db.credit_payment(pool, uid, f"p{i}", 10)
        await db.set_auto(pool, uid, 100, 100, 1)
        refund, res = await asyncio.gather(db.begin_refund(pool, f"p{i}"), db.reserve(pool, uid, 1, "bot", 10, 10))
        assert (refund is None) != (res is None)  # exactly one wins, never both
        assert await db.get_stars(pool, uid) == 0


async def test_refund_rerun_does_not_debit_twice(pool):
    await db.credit_payment(pool, 1, "c", 30)
    await db.credit_payment(pool, 1, "d", 20)
    r1 = await db.begin_refund(pool, "c")
    assert (r1["user_id"], r1["amount"]) == (1, 30) and await db.get_stars(pool, 1) == 20
    r2 = await db.begin_refund(pool, "c")
    assert r2["amount"] == 30 and await db.get_stars(pool, 1) == 20
    assert await db.end_refund(pool, "c", True) is True
    assert await db.begin_refund(pool, "c") is None
    assert await db.end_refund(pool, "c", True) is False
    assert await db.get_stars(pool, 1) == 20


async def test_refund_refused_credits_back_and_edge_cases(pool):
    assert await db.begin_refund(pool, "missing") is None
    await db.credit_payment(pool, 1, "c", 30)
    assert await db.begin_refund(pool, "c") is not None
    assert await db.end_refund(pool, "c", False) is True
    assert await db.get_stars(pool, 1) == 30
    assert await db.end_refund(pool, "c", False) is False  # no double credit
    assert await db.get_stars(pool, 1) == 30
    await db.set_auto(pool, 1, 100, 100, 1)
    await db.reserve(pool, 1, 1, "bot", 20, 20)  # balance 10 < 30
    assert await db.begin_refund(pool, "c") is None
    assert await db.get_stars(pool, 1) == 10


async def test_settle_credits_once(pool):
    await user(pool, 1, stars=50)
    pid = await db.reserve(pool, 1, 1, "bot", 20, 20)
    assert await db.get_stars(pool, 1) == 30
    r = await asyncio.gather(*[db.settle(pool, pid, "failed") for _ in range(5)])
    assert r.count(True) == 1 and await db.get_stars(pool, 1) == 50
    assert await db.settle(pool, pid, "sent") is False
    assert await status_of(pool, pid) == "failed"


async def test_settle_sent_keeps_debit_and_bad_status(pool):
    await user(pool, 1, stars=50)
    pid = await db.reserve(pool, 1, 1, "bot", 20, 20)
    assert await db.settle(pool, pid, "sent") is True
    assert await db.get_stars(pool, 1) == 30
    with pytest.raises(ValueError):
        await db.settle(pool, pid, "reserved")


async def test_unknown_to_failed_via_expected(pool):
    await user(pool, 1, stars=50)
    pid = await db.reserve(pool, 1, 1, "bot", 20, 20)
    assert await db.settle(pool, pid, "unknown") is True
    assert (await db.books(pool))["unknowns"] == 1
    assert await db.settle(pool, pid, "failed") is False  # expected defaults to 'reserved'
    assert await db.settle(pool, pid, "failed", expected="unknown") is True
    assert await db.get_stars(pool, 1) == 50 and (await db.books(pool))["unknowns"] == 0


async def test_copies_released_free_failed_counts(pool):
    await user(pool, 1, stars=100, auto=(100, 100, 1))
    p1 = await db.reserve(pool, 1, 9, "bot", 10, 10)
    assert await db.reserve(pool, 1, 9, "bot", 10, 10) is None
    await db.settle(pool, p1, "released")
    assert await db.candidates(pool, 9, 10, 10, "bot", OWNER) == [1]
    p2 = await db.reserve(pool, 1, 9, "bot", 10, 10)
    assert p2 is not None
    await db.settle(pool, p2, "failed")
    assert await db.candidates(pool, 9, 10, 10, "bot", OWNER) == []
    assert await db.reserve(pool, 1, 9, "bot", 10, 10) is None
    assert await db.get_stars(pool, 1) == 100


async def test_candidates_order_and_filters(pool):
    # auto_since order: 3, 1, 2, 4, 5, 6 (set_auto order); user 2 already has a copy of the gift
    for uid in (3, 1, 2, 4):
        await user(pool, uid, stars=100, auto=(50, 500, 2))
        await asyncio.sleep(0.01)
    await user(pool, 5, stars=100, auto=(5, 500, 2))     # max_price too low
    await user(pool, 6, stars=100, auto=(50, 5, 2))      # max_supply too low
    await user(pool, 7, stars=1, auto=(50, 500, 2))      # not enough stars
    await user(pool, 8, stars=100, auto=None)            # auto off
    await user(pool, OWNER, stars=0, auto=(50, 500, 2))  # owner with no balance
    await db.reserve(pool, 2, 1, "bot", 10, 10)
    assert await db.candidates(pool, 1, 10, 100, "bot", OWNER) == [3, 1, 4, 2]
    assert await db.candidates(pool, 1, 10, 100, "owner", OWNER) == [OWNER]
    await db.stop_auto(pool, OWNER)
    assert await db.candidates(pool, 1, 10, 100, "owner", OWNER) == []


async def test_recover_reserved(pool):
    await user(pool, 1, stars=100, auto=(100, 100, 5))
    a = await db.reserve(pool, 1, 1, "bot", 10, 10)
    b = await db.reserve(pool, 1, 2, "bot", 10, 10)
    await db.settle(pool, b, "sent")
    rows = await db.recover_reserved(pool)
    assert [(r["id"], r["user_id"], r["gift_id"], r["price"]) for r in rows] == [(a, 1, 1, 10)]
    assert await status_of(pool, a) == "unknown" and await status_of(pool, b) == "sent"
    assert await db.recover_reserved(pool) == []
    assert await db.get_stars(pool, 1) == 80  # nothing credited


async def test_gifts_and_books(pool):
    await db.set_gifts(pool, [1, 2], "open")
    await db.set_gifts(pool, [2, 3], "done")
    assert await db.gift_states(pool) == {1: "open", 2: "done", 3: "done"}
    with pytest.raises(Exception):
        await db.set_gifts(pool, [4], "bogus")
    assert await db.gift_states(pool) == {1: "open", 2: "done", 3: "done"}  # rolled back
    await user(pool, 1, stars=40)
    await user(pool, OWNER, auto=(500, 100, 5))
    await db.reserve(pool, OWNER, 1, "owner", 300, 0)
    b = await db.books(pool)
    assert (b["liabilities"], b["owner_spent"], b["unknowns"]) == (40, 300, 0)


async def test_lock_instance_second_holder_exits(pool):
    conn = await db.lock_instance(pool)
    try:
        with pytest.raises(SystemExit):
            await db.lock_instance(pool)
    finally:
        await conn.close()
    conn2 = await db.lock_instance(pool)  # released with the connection
    await conn2.close()


async def test_check_constraints(pool):
    with pytest.raises(Exception):
        await pool.execute("INSERT INTO users (user_id, stars) VALUES (9, -1)")
    with pytest.raises(Exception):
        await pool.execute("INSERT INTO purchases (user_id, gift_id, route, price, debit, status) "
                           "VALUES (1, 1, 'bot', 10, 10, 'bogus')")


LEGACY = "CREATE TABLE users (user_id INT PRIMARY KEY, stars INT)"


async def reset_legacy(pool, rows):
    await pool.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
    await pool.execute(LEGACY)
    for uid, stars in rows:
        await pool.execute("INSERT INTO users VALUES ($1, $2)", uid, stars)


async def test_schema_on_legacy_users_table_twice(pool):
    await reset_legacy(pool, [(1, 50), (2, None), (3, 0)])
    await db.init_db(pool)
    await db.init_db(pool)
    assert await db.get_stars(pool, 1) == 50 and await db.get_stars(pool, 2) == 0
    assert await pool.fetchval("SELECT atttypid::regtype::text FROM pg_attribute "
                               "WHERE attrelid = 'users'::regclass AND attname = 'user_id'") == "bigint"
    assert await pool.fetchval("SELECT count(*) FROM users") == 3
    assert await db.credit_payment(pool, 2**40, "big", 5) is True  # BIGINT id works
    await db.set_auto(pool, 1, 10, 10, 1)
    assert await db.reserve(pool, 1, 1, "bot", 10, 10) is not None
    assert await db.get_stars(pool, 1) == 40


async def test_schema_legacy_negative_stars_fails_loudly(pool):
    await reset_legacy(pool, [(1, 50), (2, -5)])
    with pytest.raises(Exception, match="negative"):
        await db.init_db(pool)
    assert await pool.fetchval("SELECT stars FROM users WHERE user_id = 2") == -5  # untouched
    assert await pool.fetchval("SELECT stars FROM users WHERE user_id = 1") == 50


async def purchase_row(pool, uid, gid, status):
    await pool.execute(
        "INSERT INTO purchases (user_id, gift_id, route, price, debit, status) VALUES ($1,$2,'bot',10,0,$3)",
        uid, gid, status)


async def test_failed_user_is_excluded_for_that_gift_only(pool):
    await user(pool, 1, stars=100, auto=(100, 1000, 50))
    await user(pool, 2, stars=100, auto=(100, 1000, 50))
    await purchase_row(pool, 1, 7, "failed")
    assert await db.candidates(pool, 7, 10, 10, "bot", 1000) == [2]
    assert await db.reserve(pool, 1, 7, "bot", 10, 10) is None
    assert await db.get_stars(pool, 1) == 100
    assert await db.candidates(pool, 8, 10, 10, "bot", 1000) == [1, 2]
    assert await db.reserve(pool, 1, 8, "bot", 10, 10) is not None


async def pay(pool, uid, stars, charge="c1", amount=50):
    await user(pool, uid, stars=0)
    await db.credit_payment(pool, uid, charge, amount)
    if stars != amount:
        await pool.execute("UPDATE users SET stars = $2 WHERE user_id = $1", uid, stars)


async def test_external_refund_full_and_idempotent(pool):
    await pay(pool, 1, 80)
    r = await db.external_refund(pool, "c1")
    assert (r["user_id"], r["amount"], r["shortfall"]) == (1, 50, 0)
    assert await db.get_stars(pool, 1) == 30
    assert await db.external_refund(pool, "c1") is None
    assert await db.get_stars(pool, 1) == 30
    assert await db.external_refund(pool, "missing") is None
    assert await db.payment_status(pool, "missing") is None


async def test_external_refund_shortfall_debits_remainder_and_stops_auto(pool):
    await pay(pool, 1, 20)
    r = await db.external_refund(pool, "c1")
    assert r["shortfall"] == 30 and await db.get_stars(pool, 1) == 0
    assert await db.auto_users(pool) == []


async def test_external_refund_during_own_refund_does_not_debit_twice(pool):
    await pay(pool, 1, 80)
    assert await db.begin_refund(pool, "c1") is not None
    assert await db.get_stars(pool, 1) == 30
    r = await db.external_refund(pool, "c1")
    assert r["shortfall"] == 0 and await db.get_stars(pool, 1) == 30
    assert await db.end_refund(pool, "c1", True) is False  # already refunded: nothing to do
    assert await db.get_stars(pool, 1) == 30


async def test_books_counts_refunding(pool):
    await pay(pool, 1, 50)
    await db.begin_refund(pool, "c1")
    assert (await db.books(pool))["refunding"] == 1


async def test_schema_legacy_extra_not_null_column_fails_loudly(pool):
    await reset_legacy(pool, [(1, 5)])
    await pool.execute("ALTER TABLE users ADD COLUMN name TEXT NOT NULL DEFAULT 'x'")
    await db.init_db(pool)  # a default is fine
    await pool.execute("ALTER TABLE users ADD COLUMN must TEXT NOT NULL DEFAULT 'x'; ALTER TABLE users ALTER COLUMN must DROP DEFAULT")
    with pytest.raises(Exception, match="NOT NULL"):
        await db.init_db(pool)
