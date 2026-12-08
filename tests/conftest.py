import glob
import os
import shutil
import subprocess
import tempfile

# Must run before config is imported anywhere: config reads os.environ at import time.
PG_PORT = "55432"  # only names the unix socket file; listen_addresses is empty
_ENV = {
    "BOT_TOKEN": "123456:TEST",
    "API_ID": "1",
    "API_HASH": "x",
    "OWNER_ID": "1000",
    "DB_USER": "test_user",
    "DB_PASSWORD": "test_password",
    "DRY_RUN": "0",
    "OWNER_STARS_BUDGET": "1000",
    "DB_PORT": PG_PORT,
    "DB_NAME": "postgres",
}
os.environ.update(_ENV)

import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402


def _pg_bin() -> str:
    dirs = sorted(glob.glob("/usr/lib/postgresql/*/bin"))
    if not dirs:
        pytest.exit("PostgreSQL server binaries not found in /usr/lib/postgresql/*/bin")
    return dirs[-1]


@pytest.fixture(scope="session")
def pg_cluster():
    """Throwaway PostgreSQL cluster on a unix socket; removed at the end of the session."""
    root = tempfile.mkdtemp(prefix="pgt", dir="/tmp")  # short: unix socket path limit is 107 bytes
    bin_dir = _pg_bin()
    data = os.path.join(root, "d")
    try:
        subprocess.run(
            [f"{bin_dir}/initdb", "-D", data, "-U", _ENV["DB_USER"], "-A", "trust", "-E", "UTF8"],
            check=True, capture_output=True,
        )
        opts = f"-c listen_addresses='' -c unix_socket_directories='{root}' -c port={PG_PORT} -c fsync=off"
        subprocess.run(
            [f"{bin_dir}/pg_ctl", "-D", data, "-l", os.path.join(root, "log"), "-w", "-o", opts, "start"],
            check=True, capture_output=True,
        )
        os.environ["DB_HOST"] = root
        try:
            yield root
        finally:
            subprocess.run([f"{bin_dir}/pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"],
                           capture_output=True)
    finally:
        os.environ.pop("DB_HOST", None)
        shutil.rmtree(root, ignore_errors=True)


@pytest_asyncio.fixture
async def pool(pg_cluster):
    """Pool on an empty database with schema.sql applied. Function-scoped (one loop per test)."""
    import db

    p = await db.connect_db()
    try:
        await p.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public")
        await db.init_db(p)
        yield p
    finally:
        await p.close()


@pytest.fixture(autouse=True)
def every_alert_is_valid_html(monkeypatch):
    """Alerts swallow send errors, so broken markup would silently lose a message about money."""
    import bot
    import buyer
    from html_check import assert_html

    bad = []

    def wrap(module, name, pos):
        real = getattr(module, name)

        async def checked(*args, **kw):
            try:
                assert_html(args[pos])
            except AssertionError as e:
                bad.append(str(e))
            return await real(*args, **kw)

        monkeypatch.setattr(module, name, checked)

    wrap(bot, "notify", 2)
    wrap(buyer, "notify", 2)
    wrap(buyer, "alert", 1)
    yield
    assert not bad
