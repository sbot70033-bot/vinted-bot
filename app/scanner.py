"""Background scanner: checks due filters against Vinted and pushes alerts about new items."""
from __future__ import annotations

import html
import logging
import threading
import time
from typing import Any

from . import config, license_server, vinted
from .telegram_api import TelegramError
from .vinted import BlockedError, VintedError, build_search_params, local_match, search_url

log = logging.getLogger(__name__)


def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


class Scanner(threading.Thread):
    def __init__(self, db, client: vinted.VintedClient, notifier):
        super().__init__(name="scanner", daemon=True)
        self.db = db
        self.client = client
        self.notifier = notifier
        self.stop_event = threading.Event()
        self._last_prune = 0.0

    def stop(self) -> None:
        self.stop_event.set()

    # ------------------------------------------------------------------- loop
    def run(self) -> None:
        log.info("Scanner started (min gap %.1f s between Vinted requests)", self.client.limiter.min_gap)
        while not self.stop_event.is_set():
            try:
                self._cycle()
            except Exception:
                log.exception("scanner cycle crashed; retrying in 5 s")
                self.stop_event.wait(5.0)

    def _cycle(self) -> None:
        now = time.time()
        if now - self._last_prune > 3600:
            self._last_prune = now
            removed = self.db.prune_seen(config.SEEN_TTL_DAYS)
            if removed:
                log.info("Pruned %d old rows from seen", removed)

        # Licencja serwerowa (LICENSE_SERVER_URL): bez waznej licencji instalacji skaner nic nie sprawdza.
        instance_ok = False
        if config.REQUIRE_LICENSE and license_server.enabled():
            instance_ok = license_server.instance_active(self.db)
            if not instance_ok:
                self.stop_event.wait(min(60.0, max(5.0, float(config.CYCLE_PAUSE))))
                return

        cooldown = float(self.db.get_meta("cooldown_until", "0") or 0)
        if cooldown > now:
            self.stop_event.wait(min(cooldown - now, 15.0))
            return

        f = self.db.next_due_filter(int(now), ignore_user_license=instance_ok)
        if not f:
            self.stop_event.wait(config.CYCLE_PAUSE)
            return
        self._run_filter(f)
        self.stop_event.wait(0.1)

    # ------------------------------------------------------------- one filter
    def _run_filter(self, f: dict[str, Any]) -> None:
        domain = f["domain"] or vinted.DEFAULT_DOMAIN
        params = build_search_params(f)
        try:
            res = self.client.search(domain, params)
        except BlockedError as exc:
            self._register_block(f, exc)
            return
        except VintedError as exc:
            log.warning("Filter #%s failed: %s", f["id"], exc)
            self.db.touch_filter(f["id"], error=str(exc)[:300])
            return

        self.db.set_meta("block_count", "0")
        self.db.set_meta("cooldown_until", "0")
        if res.catalogs:
            self.db.upsert_catalogs(domain, res.catalogs)

        items = [it for it in res.items if local_match(f, it)]
        ids = [it["id"] for it in items]
        first_run = f["last_run_at"] is None and not self.db.has_seen(f["id"])

        if first_run:
            self.db.mark_seen(f["id"], ids)
            self.db.touch_filter(f["id"])
            log.info("Filter #%s baseline: %d current items memorised", f["id"], len(ids))
            self._safe_text(
                f["tg_id"],
                f"✅ Filtr #{f['id']} «{esc(f['name'])}» działa. Zapamiętałem {len(ids)} obecnych ofert — "
                "kolejne nowe wyślę od razu, gdy się pojawią.",
            )
            return

        known = self.db.seen_ids(f["id"], ids)
        fresh = [it for it in items if it["id"] not in known]
        sent = 0
        if fresh:
            cap = config.MAX_ALERTS_PER_RUN
            to_send = list(reversed(fresh[:cap]))  # newest first from Vinted → send oldest first, newest lands on the bottom
            for it in to_send:
                if self.stop_event.is_set():
                    break
                try:
                    self.notifier.send_item(f["tg_id"], domain, it)
                    sent += 1
                except TelegramError as exc:
                    log.warning("notify failed for filter #%s: %s", f["id"], exc)
                    if exc.code == 429:
                        time.sleep(float(exc.retry_after or 3.0))
                        continue
                    if exc.code in (400, 403):
                        # chat gone / bot blocked by the user — stop hammering
                        break
                time.sleep(0.05)
            self.db.mark_seen(f["id"], [it["id"] for it in fresh])
            rest = len(fresh) - cap
            if rest > 0 and sent:
                link = html.escape(search_url(domain, params), quote=True)
                self._safe_text(
                    f["tg_id"],
                    f"➕ Filtr #{f['id']} «{esc(f['name'])}»: {rest} starszych nowych ofert nie zmieściło się w limicie — "
                    f'<a href="{link}">zobacz wszystkie</a>.',
                )

        self.db.touch_filter(f["id"])
        if fresh:
            log.info("Filter #%s «%s»: %d new, %d sent", f["id"], f["name"], len(fresh), sent)

    # ------------------------------------------------------- one-off test runs
    def preview(self, f: dict[str, Any], limit: int = 5) -> tuple[list[dict[str, Any]], str | None]:
        """Fetch results for a filter right now without touching seen/last_run (used by /test)."""
        domain = f["domain"] or vinted.DEFAULT_DOMAIN
        try:
            res = self.client.search(domain, build_search_params(f))
        except BlockedError as exc:
            self._register_block(f, exc)
            return [], "Vinted chwilowo ograniczył zapytania (ochrona antybotowa). Spróbuj ponownie za kilka minut."
        except VintedError as exc:
            return [], f"Błąd Vinted: {exc}"
        self.db.set_meta("block_count", "0")
        self.db.set_meta("cooldown_until", "0")
        if res.catalogs:
            self.db.upsert_catalogs(domain, res.catalogs)
        items = [it for it in res.items if local_match(f, it)]
        return items[:limit], None

    # ---------------------------------------------------------------- helpers
    def _register_block(self, f: dict[str, Any], exc: Exception) -> None:
        n = int(self.db.get_meta("block_count", "0") or 0) + 1
        cooldown = min(900, 120 * (2 ** (n - 1)))
        until = time.time() + cooldown
        self.db.set_meta("block_count", str(n))
        self.db.set_meta("cooldown_until", str(int(until)))
        self.db.touch_filter(f["id"], error=f"Vinted challenge (cooldown {cooldown}s)")
        log.warning("Vinted challenge (%s) — cooldown %ss (attempt %s)", exc, cooldown, n)
        if n == 1:
            self._safe_text(
                f["tg_id"],
                f"⏳ Vinted chwilowo ograniczył zapytania (ochrona antybotowa). Filtr #{f['id']} wznowi sprawdzanie "
                f"automatycznie za ok. {cooldown // 60} min.",
            )

    def _safe_text(self, chat_id: int, text: str) -> None:
        try:
            self.notifier.send_text(chat_id, text)
        except TelegramError as exc:
            log.warning("sendMessage to %s failed: %s", chat_id, exc)
