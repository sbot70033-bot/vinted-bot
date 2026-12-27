"""Configuration loaded from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


_load_dotenv(BASE_DIR / ".env")


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


def _ids(name: str) -> set[int]:
    out: set[int] = set()
    for part in os.environ.get(name, "").replace(";", ",").split(","):
        part = part.strip()
        if part.lstrip("-").isdigit():
            out.add(int(part))
    return out


BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_IDS = _ids("ADMIN_IDS")

DB_PATH = Path(os.environ.get("DB_PATH", "").strip() or (BASE_DIR / "data" / "bot.db"))

DEFAULT_INTERVAL = max(60, _int("DEFAULT_INTERVAL", 120))
MIN_INTERVAL = max(30, _int("MIN_INTERVAL", 60))
MAX_INTERVAL = max(MIN_INTERVAL, _int("MAX_INTERVAL", 3600))

MIN_REQUEST_GAP = max(1.0, _float("MIN_REQUEST_GAP", 10.0))
MAX_ALERTS_PER_RUN = max(1, _int("MAX_ALERTS_PER_RUN", 15))
CYCLE_PAUSE = max(0.2, _float("CYCLE_PAUSE", 1.0))
VINTED_TIMEOUT = max(5.0, _float("VINTED_TIMEOUT", 30.0))
VINTED_COOKIE = os.environ.get("VINTED_COOKIE", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()

# Real browser used to solve Vinted's Cloudflare challenge and fetch fresh cookies when the HTTP
# client gets HTTP 403. Uses the Chrome/Edge already installed on the machine (no downloads).
BROWSER_BOOTSTRAP = os.environ.get("BROWSER_BOOTSTRAP", "1").strip() != "0"
BROWSER_HEADLESS = os.environ.get("BROWSER_HEADLESS", "1").strip() != "0"
BROWSER_USER_AGENT = os.environ.get(
    "BROWSER_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
)
BROWSER_BOOTSTRAP_TIMEOUT = max(5.0, _float("BROWSER_BOOTSTRAP_TIMEOUT", 45.0))

# Optional HTTP health endpoint (Hugging Face Spaces require the app to listen on 7860).
HEALTH_PORT = _int("HEALTH_PORT", 0)

# Optional DB sync with a private Hugging Face dataset repo (keeps state across Space restarts).
HF_TOKEN = os.environ.get("HF_TOKEN", "").strip()
HF_SYNC_REPO = os.environ.get("HF_SYNC_REPO", "").strip()
HF_SYNC_INTERVAL = max(30.0, _float("HF_SYNC_INTERVAL", 300.0))
SEEN_TTL_DAYS = max(1, _int("SEEN_TTL_DAYS", 30))

# Płatny dostęp (licencje / subskrypcja)
REQUIRE_LICENSE = os.environ.get("REQUIRE_LICENSE", "0").strip() == "1"
LICENSE_SECRET = os.environ.get("LICENSE_SECRET", "zmien-mnie-na-dlugi-losowy-ciag")
PLAN_MONTH_LABEL = os.environ.get("PLAN_MONTH_LABEL", "349,99 zł / 30 dni")
PLAN_LIFETIME_LABEL = os.environ.get("PLAN_LIFETIME_LABEL", "499,99 zł — na zawsze")
ACCESS_DAYS = max(0, _int("ACCESS_DAYS", 30))  # ile dni daje plan miesięczny (0 = bez terminu)
PAYMENT_URL = os.environ.get("PAYMENT_URL", "").strip()
PAYMENT_BLIK = os.environ.get("PAYMENT_BLIK", "").strip()
PAYMENT_RECEIVER = os.environ.get("PAYMENT_RECEIVER", "").strip()
CONTACT = os.environ.get("CONTACT", "").strip()

# Licencja serwerowa (wspólny serwer licencji — Cloudflare Worker, patrz worker/vintedbot_license/).
# Gdy LICENSE_SERVER_URL jest ustawione, bot działa w trybie licencji przypisanej do instalacji:
# kupujący robi /kod -> sprzedawca wydaje kod (/wydaj) -> kupujący wpisuje /aktywuj VNT-...
LICENSE_SERVER_URL = os.environ.get("LICENSE_SERVER_URL", "").strip().rstrip("/")
# Klucz publiczny Ed25519 serwera (base64url). Pusty = wbudowany DEFAULT_PUBLIC_KEY z app/license_server.py
LICENSE_PUBLIC_KEY = os.environ.get("LICENSE_PUBLIC_KEY", "").strip()
# Token administracyjny serwera — TYLKO w bocie sprzedawcy (do /wydaj i /licencje). Nigdy w paczce kupującego.
LICENSE_ADMIN_TOKEN = os.environ.get("LICENSE_ADMIN_TOKEN", "").strip()
# Po ilu godzinach bez połączenia z serwerem licencja przestaje działać (karencja offline)
LICENSE_GRACE_HOURS = max(0, _int("LICENSE_GRACE_HOURS", 24))
# Co ile sekund bot odświeża stan licencji na serwerze
LICENSE_CHECK_INTERVAL = max(60, _int("LICENSE_CHECK_INTERVAL", 1800))

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper()
