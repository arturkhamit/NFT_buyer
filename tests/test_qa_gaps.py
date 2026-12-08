"""Gaps found by mutation testing: budget counts 'unknown' owner spend; DRY_RUN is on by default."""
import importlib

import dotenv
import pytest

import config
import db

OWNER = 1000


async def test_unknown_owner_purchase_still_occupies_budget(pool):
    await db.set_auto(pool, OWNER, 5000, 1000, 100)
    pid = await db.reserve(pool, OWNER, 1, "owner", 600, 0, budget=1000)
    assert await db.settle(pool, pid, "unknown")
    assert await db.reserve(pool, OWNER, 2, "owner", 600, 0, budget=1000) is None  # 600 + 600 > 1000
    assert await db.settle(pool, pid, "failed", expected="unknown")  # resolved as not sent: budget frees
    assert await db.reserve(pool, OWNER, 2, "owner", 600, 0, budget=1000) is not None


@pytest.mark.parametrize("value, expected", [(None, False), ("", True), ("1", True), ("false", True), ("0", False)])
def test_dry_run_is_off_unless_set(monkeypatch, value, expected):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)  # never read the real .env
    if value is None:
        monkeypatch.delenv("DRY_RUN", raising=False)
    else:
        monkeypatch.setenv("DRY_RUN", value)
    try:
        assert importlib.reload(config).DRY_RUN is expected
    finally:
        monkeypatch.undo()
        importlib.reload(config)
