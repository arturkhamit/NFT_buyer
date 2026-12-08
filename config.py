import os

from dotenv import load_dotenv

load_dotenv()


def _required(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise SystemExit(f"Missing required environment variable: {name}")
    return value


BOT_TOKEN = _required("BOT_TOKEN")
DB_USER = _required("DB_USER")
DB_PASSWORD = _required("DB_PASSWORD")
API_ID = int(_required("API_ID"))
API_HASH = _required("API_HASH")
OWNER_ID = int(_required("OWNER_ID"))

# Purchases are real unless DRY_RUN is set to anything but 0 (emergency switch).
DRY_RUN = os.getenv("DRY_RUN", "0") != "0"
# Lifetime cap on the owner's personal Stars; 0 disables premium purchases.
OWNER_STARS_BUDGET = int(os.getenv("OWNER_STARS_BUDGET") or "0")
