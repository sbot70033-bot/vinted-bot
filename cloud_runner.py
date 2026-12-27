"""GitHub Actions edition — jeden "tick" bota.

Uruchamiany z harmonogramu workflow (.github/workflows/bot.yml) co 5 minut:
  1. odbiera zalegle aktualizacje z Telegrama (komendy, kreator /nowy, /test, przyciski),
  2. sprawdza wszystkie filtry, ktorym minal interwal (z limitem na tick),
  3. wysyla powiadomienia i zapisuje stan do data/bot.db (workflow commit-uje plik z powrotem).

Ta sama logika co bot.py (parser, skaner, kreator) — roznica: petla zyje w GitHub Actions,
wiec nic nie musi chodzic na Twoim komputerze ani na zadnym serwerze.

Zmienne srodowiskowe:
  BOT_TOKEN            (sekret repo)  token bota z @BotFather
  ADMIN_IDS            (opcjonalnie)  ID adminow po przecinku
  DB_PATH              sciezka bazy (domyslnie data/bot.db)
  MAX_FILTERS_PER_TICK maks. filtrow na jeden tick (domyslnie 4)
  RUN_BUDGET_SECONDS   budzet czasu ticku (domyslnie 420 s)
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time

from app import config, license_server
from app.db import DB, CookieStore
from app.notifier import Notifier
from app.scanner import Scanner
from app.telegram_api import TelegramAPI, TelegramError
from app.telegram_bot import Bot
from app.vinted import VintedClient

log = logging.getLogger("cloud")


def main() -> int:
    logging.basicConfig(level=getattr(logging, config.LOG_LEVEL, logging.INFO), format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    if not config.BOT_TOKEN or ":" not in config.BOT_TOKEN:
        print("BLAD: brak BOT_TOKEN (ustaw sekret BOT_TOKEN w repo GitHub)", file=sys.stderr)
        return 2

    budget = float(os.environ.get("RUN_BUDGET_SECONDS", "420") or 420)
    started = time.time()
    db = DB(config.DB_PATH, require_license=config.REQUIRE_LICENSE)
    client = VintedClient(cookie_store=CookieStore(db))
    tg = TelegramAPI(config.BOT_TOKEN)
    notifier = Notifier(tg)
    scanner = Scanner(db, client, notifier)
    bot = Bot(db, tg, notifier, scanner)

    # Licencja serwerowa: kazdy tick (nowy proces) odswieza token, zeby wykryc wycofanie/wygasniecie.
    bot._maybe_refresh_license()

    # 1) Telegram: everything that arrived since the last tick (non-blocking getUpdates)
    handled = 0
    try:
        offset = int(db.get_meta("tg_offset", "0") or 0)
        updates = tg.get_updates(offset, timeout=0)
        for upd in updates:
            offset = max(offset, int(upd.get("update_id", 0)) + 1)
            try:
                bot._dispatch(upd)
                handled += 1
            except Exception:
                log.exception("update %s failed", upd.get("update_id"))
        if updates:
            db.set_meta("tg_offset", str(offset))
    except TelegramError as exc:
        log.warning("getUpdates failed: %s", exc)

    # /test and /katalog run in short worker threads (daemon) — let them finish before exiting
    for t in threading.enumerate():
        if t is threading.current_thread():
            continue
        if t.name.startswith(("test-", "catalog")):
            t.join(timeout=max(5.0, budget - (time.time() - started)))

    # 2) Filters: run every due filter while time and Vinted's cooldown allow
    max_filters = max(1, int(os.environ.get("MAX_FILTERS_PER_TICK", "4") or 4))
    pruned = db.prune_seen(config.SEEN_TTL_DAYS)
    if pruned:
        log.info("Pruned %d old seen rows", pruned)

    # Licencja serwerowa: bez waznej licencji instalacji nie sprawdzamy zadnych filtrow.
    server_mode = bool(config.REQUIRE_LICENSE and license_server.enabled())
    instance_ok = False
    if server_mode:
        instance_ok = license_server.instance_active(db)
        if not instance_ok:
            log.info("Licence inactive for this instance — skipping filter runs this tick")

    ran = 0
    while (not server_mode) or instance_ok:
        if ran >= max_filters or time.time() - started >= budget:
            break
        cooldown = float(db.get_meta("cooldown_until", "0") or 0)
        if cooldown > time.time():
            log.info("Vinted cooldown active for %d s — skipping filter runs this tick", int(cooldown - time.time()))
            break
        f = db.next_due_filter(int(time.time()), ignore_user_license=instance_ok)
        if not f:
            break
        scanner._run_filter(f)
        ran += 1
        time.sleep(0.5)

    log.info("Tick done: updates=%d filters=%d time=%.1fs", handled, ran, time.time() - started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
