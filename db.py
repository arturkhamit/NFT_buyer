import os
import sys
from pathlib import Path

import asyncpg

import config

# Advisory lock keys (bigint). Instance lock is session-level; the others are transaction-level.
_LOCK_INSTANCE = 0x4E465401
_LOCK_OWNER_BUDGET = 0x4E465402
_LOCK_SCHEMA = 0x4E465403

ALREADY_RUNNING = 3  # exit code when another instance holds the lock

# Statuses that occupy one of the user's copies / the owner's budget.
_COPY_STATUSES = ("reserved", "sent", "unknown", "failed")
_BUDGET_STATUSES = ("reserved", "sent", "unknown")
_SETTLE_TARGETS = ("sent", "failed", "released", "unknown")


def _conn_kwargs() -> dict:
    # Defaults are the production database; DB_HOST/DB_PORT/DB_NAME exist so tests can point elsewhere.
    return dict(
        user=config.DB_USER,
        password=config.DB_PASSWORD,
        database=os.environ.get("DB_NAME", "users_stars"),
        host=os.environ.get("DB_HOST", "localhost"),
        port=int(os.environ.get("DB_PORT", "5432")),
    )


async def connect_db():
    return await asyncpg.create_pool(**_conn_kwargs())


async def init_db(pool) -> None:
    sql = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK_SCHEMA)
            await conn.execute(sql)


async def lock_instance(pool):
    """Hold a session advisory lock on a dedicated connection (not from the pool) for the process life."""
    conn = await asyncpg.connect(**_conn_kwargs())
    if not await conn.fetchval("SELECT pg_try_advisory_lock($1)", _LOCK_INSTANCE):
        await conn.close()
        print("Another bot instance is already running (advisory lock is taken)", file=sys.stderr)
        raise SystemExit(ALREADY_RUNNING)
    return conn


async def add_user(pool, user_id: int) -> None:
    await pool.execute(
        "INSERT INTO users (user_id, stars) VALUES ($1, 0) ON CONFLICT (user_id) DO NOTHING", user_id
    )


async def get_stars(pool, user_id: int) -> int:
    return await pool.fetchval("SELECT stars FROM users WHERE user_id = $1", user_id) or 0


async def _credit(conn, user_id: int, amount: int) -> None:
    """Add Stars to the balance, repaying any debt first."""
    await conn.execute(
        "UPDATE users SET stars = stars + GREATEST($2::int - debt, 0), debt = GREATEST(debt - $2::int, 0) "
        "WHERE user_id = $1",
        user_id, amount,
    )


async def credit_payment(pool, user_id: int, charge_id: str, amount: int) -> bool:
    async with pool.acquire() as conn:
        async with conn.transaction():
            inserted = await conn.fetchval(
                "INSERT INTO payments (charge_id, user_id, amount) VALUES ($1, $2, $3) "
                "ON CONFLICT (charge_id) DO NOTHING RETURNING 1",
                charge_id, user_id, amount,
            )
            if not inserted:
                return False
            await conn.execute(
                "INSERT INTO users (user_id, stars) VALUES ($1, 0) ON CONFLICT (user_id) DO NOTHING", user_id
            )
            await _credit(conn, user_id, amount)
            return True


async def set_auto(pool, user_id: int, max_price: int, max_supply: int, copies: int) -> None:
    await pool.execute(
        "INSERT INTO users (user_id, stars, auto_since, max_price, max_supply, copies) "
        "VALUES ($1, 0, now(), $2, $3, $4) "
        "ON CONFLICT (user_id) DO UPDATE SET auto_since = COALESCE(users.auto_since, now()), "
        "max_price = EXCLUDED.max_price, max_supply = EXCLUDED.max_supply, copies = EXCLUDED.copies",
        user_id, max_price, max_supply, copies,
    )


async def get_auto(pool, user_id: int):
    """max_price, max_supply, copies while auto-buying is on, else None."""
    return await pool.fetchrow(
        "SELECT max_price, max_supply, copies FROM users WHERE user_id = $1 AND auto_since IS NOT NULL", user_id
    )


async def stop_auto(pool, user_id: int) -> None:
    await pool.execute("UPDATE users SET auto_since = NULL WHERE user_id = $1", user_id)


async def auto_users(pool) -> list[int]:
    rows = await pool.fetch("SELECT user_id FROM users WHERE auto_since IS NOT NULL ORDER BY auto_since, user_id")
    return [r["user_id"] for r in rows]


async def candidates(pool, gift_id: int, price: int, supply: int, route: str, owner_id: int) -> list[int]:
    rows = await pool.fetch(
        """
        SELECT u.user_id
        FROM users u
        LEFT JOIN (SELECT user_id, count(*) AS n FROM purchases
                   WHERE gift_id = $1 AND status = ANY($6::text[]) GROUP BY user_id) p USING (user_id)
        WHERE u.auto_since IS NOT NULL
          AND u.max_price >= $2 AND u.max_supply >= $3
          AND COALESCE(p.n, 0) < u.copies
          AND NOT EXISTS (SELECT 1 FROM purchases f WHERE f.user_id = u.user_id AND f.gift_id = $1
                          AND f.status = 'failed')
          AND (($4::text = 'bot' AND u.stars >= $2) OR ($4::text = 'owner' AND u.user_id = $5))
        ORDER BY COALESCE(p.n, 0), u.auto_since, u.user_id
        """,
        gift_id, price, supply, route, owner_id, list(_COPY_STATUSES),
    )
    return [r["user_id"] for r in rows]


async def reserve(pool, user_id: int, gift_id: int, route: str, price: int, debit: int, budget=None):
    if route not in ("bot", "owner") or price <= 0 or not 0 <= debit <= price:
        return None
    if route == "owner" and user_id != config.OWNER_ID:
        return None  # owner-paid gifts never go to anybody else
    async with pool.acquire() as conn:
        async with conn.transaction():
            if route == "owner":
                # Serialises the budget check across all owner-route reserves.
                await conn.execute("SELECT pg_advisory_xact_lock($1)", _LOCK_OWNER_BUDGET)
            u = await conn.fetchrow(
                "SELECT stars, auto_since, copies FROM users WHERE user_id = $1 FOR UPDATE", user_id
            )
            if u is None or u["auto_since"] is None or u["copies"] is None:
                return None
            have = await conn.fetchval(
                "SELECT count(*) FROM purchases WHERE user_id = $1 AND gift_id = $2 AND status = ANY($3::text[])",
                user_id, gift_id, list(_COPY_STATUSES),
            )
            if have >= u["copies"]:
                return None
            if await conn.fetchval(  # refused this gift once: do not retry it every tick
                "SELECT 1 FROM purchases WHERE user_id = $1 AND gift_id = $2 AND status = 'failed' LIMIT 1",
                user_id, gift_id,
            ):
                return None
            if route == "owner":
                limit = config.OWNER_STARS_BUDGET if budget is None else budget
                spent = await conn.fetchval(
                    "SELECT COALESCE(sum(price), 0) FROM purchases WHERE route = 'owner' AND status = ANY($1::text[])",
                    list(_BUDGET_STATUSES),
                )
                if spent + price > limit:
                    return None
            if debit:
                if u["stars"] < debit:
                    return None
                await conn.execute("UPDATE users SET stars = stars - $2 WHERE user_id = $1", user_id, debit)
            return await conn.fetchval(
                "INSERT INTO purchases (user_id, gift_id, route, price, debit) VALUES ($1, $2, $3, $4, $5) "
                "RETURNING id",
                user_id, gift_id, route, price, debit,
            )


async def settle(pool, purchase_id: int, status: str, expected: str = "reserved") -> bool:
    if status not in _SETTLE_TARGETS:
        raise ValueError(f"bad settle status: {status}")
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE purchases SET status = $2 WHERE id = $1 AND status = $3 RETURNING user_id, debit",
                purchase_id, status, expected,
            )
            if row is None:
                return False
            if status in ("failed", "released") and row["debit"]:
                await _credit(conn, row["user_id"], row["debit"])
            return True


async def recover_reserved(pool):
    return await pool.fetch(
        "UPDATE purchases SET status = 'unknown' WHERE status = 'reserved' RETURNING id, user_id, gift_id, price"
    )


async def begin_refund(pool, charge_id: str):
    async with pool.acquire() as conn:
        async with conn.transaction():
            p = await conn.fetchrow(
                "SELECT user_id, amount, status FROM payments WHERE charge_id = $1 FOR UPDATE", charge_id
            )
            if p is None or p["status"] == "refunded":
                return None
            if p["status"] == "credited":
                debited = await conn.fetchval(
                    "UPDATE users SET stars = stars - $2 WHERE user_id = $1 AND stars >= $2 RETURNING 1",
                    p["user_id"], p["amount"],
                )
                if not debited:
                    return None
                await conn.execute("UPDATE payments SET status = 'refunding' WHERE charge_id = $1", charge_id)
            return await conn.fetchrow("SELECT user_id, amount FROM payments WHERE charge_id = $1", charge_id)


async def end_refund(pool, charge_id: str, ok: bool) -> bool:
    async with pool.acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "UPDATE payments SET status = $2 WHERE charge_id = $1 AND status = 'refunding' "
                "RETURNING user_id, amount",
                charge_id, "refunded" if ok else "credited",
            )
            if row is None:
                return False
            if not ok:
                await _credit(conn, row["user_id"], row["amount"])
            return True


async def payment_status(pool, charge_id: str):
    return await pool.fetchval("SELECT status FROM payments WHERE charge_id = $1", charge_id)


async def external_refund(pool, charge_id: str):
    """Telegram refunded a payment outside /refund. Returns user_id, amount, shortfall; None if missing or done."""
    async with pool.acquire() as conn:
        async with conn.transaction():
            p = await conn.fetchrow(
                "SELECT user_id, amount, status FROM payments WHERE charge_id = $1 FOR UPDATE", charge_id
            )
            if p is None or p["status"] == "refunded":
                return None
            shortfall = 0
            if p["status"] == "credited":  # 'refunding' was already debited by begin_refund
                have = await conn.fetchval("SELECT stars FROM users WHERE user_id = $1 FOR UPDATE", p["user_id"])
                debit = min(have or 0, p["amount"])
                shortfall = p["amount"] - debit
                await conn.execute(
                    "UPDATE users SET stars = stars - $2, debt = debt + $3, "
                    "auto_since = CASE WHEN $3 > 0 THEN NULL ELSE auto_since END WHERE user_id = $1",
                    p["user_id"], debit, shortfall,
                )
            await conn.execute("UPDATE payments SET status = 'refunded' WHERE charge_id = $1", charge_id)
            return await conn.fetchrow(
                "SELECT $1::bigint AS user_id, $2::int AS amount, $3::int AS shortfall",
                p["user_id"], p["amount"], shortfall,
            )


async def gift_states(pool) -> dict[int, str]:
    return {r["gift_id"]: r["state"] for r in await pool.fetch("SELECT gift_id, state FROM seen_gifts")}


async def set_gifts(pool, ids, state: str) -> None:
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.executemany(
                "INSERT INTO seen_gifts (gift_id, state) VALUES ($1, $2) "
                "ON CONFLICT (gift_id) DO UPDATE SET state = EXCLUDED.state",
                [(i, state) for i in ids],
            )


async def books(pool):
    return await pool.fetchrow(
        """
        SELECT (SELECT COALESCE(sum(stars), 0)::bigint FROM users) AS liabilities,
               (SELECT COALESCE(sum(price), 0)::bigint FROM purchases
                 WHERE route = 'owner' AND status = ANY($1::text[])) AS owner_spent,
               (SELECT count(*) FROM purchases WHERE status = 'unknown') AS unknowns,
               (SELECT count(*) FROM payments WHERE status = 'refunding') AS refunding
        """,
        list(_BUDGET_STATUSES),
    )
