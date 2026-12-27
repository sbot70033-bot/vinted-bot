"""Entry point:  python bot.py

Runs two threads forever: the Telegram long-polling handler and the Vinted scanner.
"""
from __future__ import annotations

import io
import logging
import os
import sys
import threading

from app import config
from app.db import DB, CookieStore
from app.hf_sync import HFSync
from app.notifier import Notifier
from app.scanner import Scanner
from app.telegram_api import TelegramAPI
from app.telegram_bot import Bot
from app.vinted import VintedClient

log = logging.getLogger("bot")


def start_health_server(port: int) -> None:
    """Tiny HTTP endpoint (GET / -> 200 "ok"). Required by Hugging Face Spaces, which expect
    the container to listen on port 7860; also handy for uptime pingers that keep it awake."""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def do_HEAD(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()

        def log_message(self, *args):  # silence request logs
            pass

    server = ThreadingHTTPServer(("0.0.0.0", int(port)), Handler)
    threading.Thread(target=server.serve_forever, name="health", daemon=True).start()


def acquire_lock(path) -> io.TextIOBase | None:
    """Single-instance lock: prevents two bots polling the same token / DB."""
    handle = open(path, "w", encoding="utf-8")
    try:
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    handle.write(str(os.getpid()))
    handle.flush()
    return handle


def main() -> int:
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(getattr(logging, config.LOG_LEVEL, logging.INFO))
    stream = logging.StreamHandler()
    stream.setFormatter(fmt)
    root.addHandler(stream)
    try:
        from logging.handlers import RotatingFileHandler

        file_log = RotatingFileHandler(config.DB_PATH.parent / "bot.log", maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        file_log.setFormatter(fmt)
        root.addHandler(file_log)
    except OSError:
        pass
    if not config.BOT_TOKEN or ":" not in config.BOT_TOKEN:
        print(
            "BLAD: brak BOT_TOKEN. Skopiuj .env.example do .env i wklej token z @BotFather.",
            file=sys.stderr,
        )
        return 2

    if config.HEALTH_PORT:
        start_health_server(config.HEALTH_PORT)

    # Hugging Face Spaces: pull the newest DB from the private dataset repo before opening it.
    hf_sync: HFSync | None = None
    if config.HF_SYNC_REPO and config.HF_TOKEN:
        hf_sync = HFSync(config.DB_PATH, config.HF_SYNC_REPO, config.HF_TOKEN, config.HF_SYNC_INTERVAL)
        hf_sync.download()

    lock = acquire_lock(config.DB_PATH.with_suffix(".lock"))
    if lock is None:
        print("BLAD: bot juz dziala (plik blokady data/bot.lock jest zajety).", file=sys.stderr)
        return 3

    db = DB(config.DB_PATH, require_license=config.REQUIRE_LICENSE)
    client = VintedClient(cookie_store=CookieStore(db))
    tg = TelegramAPI(config.BOT_TOKEN)
    notifier = Notifier(tg)
    scanner = Scanner(db, client, notifier)
    bot = Bot(db, tg, notifier, scanner)

    scanner.start()
    if hf_sync is not None:
        hf_sync.start()
    log.info(
        "Bot started | DB=%s | gap=%.0fs | default interval=%ss | license=%s | health port=%s | HF sync=%s",
        config.DB_PATH,
        config.MIN_REQUEST_GAP,
        config.DEFAULT_INTERVAL,
        "ON" if config.REQUIRE_LICENSE else "OFF",
        config.HEALTH_PORT or "-",
        config.HF_SYNC_REPO if hf_sync is not None else "off",
    )
    try:
        bot.run()
    except KeyboardInterrupt:
        log.info("Shutting down...")
    finally:
        scanner.stop()
        if hf_sync is not None:
            hf_sync.upload(force=False)
            hf_sync.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
