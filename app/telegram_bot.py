"""Telegram long-polling loop + commands, menus and callbacks."""
from __future__ import annotations

import html
import logging
import threading
import time
from typing import Any, Callable

from . import config, vinted
from .license import normalize_key, verify_key
from .telegram_api import TelegramAPI, TelegramError
from .wizard import INTERVAL_BUTTONS, Wizard, parse_price_range

log = logging.getLogger(__name__)


def esc(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def btn(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def url_btn(text: str, url: str) -> dict[str, str]:
    return {"text": text, "url": url}


def kb(*rows: list[dict[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [list(r) for r in rows if r]}


def ago(ts: int | None) -> str:
    if not ts:
        return "jeszcze nie sprawdzany"
    diff = max(0, int(time.time() - ts))
    if diff < 60:
        return "przed chwilą"
    if diff < 3600:
        return f"{diff // 60} min temu"
    if diff < 86400:
        return f"{diff // 3600} godz. temu"
    return f"{diff // 86400} dni temu"


COMMANDS = "/f /nowy /filtry /test /katalog /ustawienia /stop /wznow /status /pomoc"

HELP_TEXT = (
    "ℹ️ <b>Pomoc</b>\n\n"
    "<b>Komendy</b>\n"
    "• <code>/f fraza | cena | rozmiar | stan</code> — filtr w jednej wiadomości, np. "
    "<code>/f nike bluza | 20-80 | M | bardzo dobry</code> (pola można pomijać, <code>-</code> = brak)\n"
    "• <code>/nowy</code> — kreator nowego filtru (fraza, kategoria, cena, rozmiar, stan, serwis, częstotliwość)\n"
    "• <code>/filtry</code> — lista filtrów z przyciskami: test, pauza/wznowienie, usuwanie\n"
    "• <code>/test ID</code> — sprawdź filtr od razu i zobacz 5 przykładowych ofert\n"
    "• <code>/katalog nazwa</code> — znajdź ID kategorii Vinted (np. <code>/katalog bluzy</code>)\n"
    "• <code>/ustawienia</code> — domyślna częstotliwość, pauza powiadomień\n"
    "• <code>/stop</code> / <code>/wznow</code> — wstrzymaj / włącz powiadomienia\n"
    "• <code>/status</code> — stan filtrów i limitów Vinted\n"
    "• <code>/anuluj</code> — przerwij kreator\n\n"
    "<b>Jak to działa</b>\n"
    "Bot cyklicznie przeszukuje Vinted (sortowanie: najnowsze) i porównuje wyniki z bazą już widzianych ofert. "
    "Gdy pojawi się coś nowego i pasującego do filtru — dostajesz tu zdjęcie, cenę, rozmiar, stan i przycisk do oferty.\n\n"
    "<b>Wskazówki</b>\n"
    "• Pierwsze sprawdzenie filtru zapamiętuje istniejące oferty (nie wysyła starych).\n"
    "• Rozmiary (M, L, S/M, 38, 158 cm…) dopasowuję lokalnie po rozmiarze z oferty — działa w każdej kategorii. "
    "Zaawansowane: <code>id:208</code> wymusza filtr rozmiaru po stronie Vinted.\n"
    "• Vinted blokuje zbyt szybkie zapytania — bot sam zachowuje odstępy i robi przerwę, gdy dostanie 403.\n"
    "• Więcej filtrów = rzadsze sprawdzanie każdego z nich (wspólny limit zapytań)."
)


class Bot:
    def __init__(self, db, tg: TelegramAPI, notifier, scanner):
        self.db = db
        self.tg = tg
        self.notifier = notifier
        self.scanner = scanner
        self.wizard = Wizard(db, tg, notifier)
        self._me: dict[str, Any] | None = None

    # ------------------------------------------------------------------- loop
    def run(self) -> None:
        try:
            self._me = self.tg.call("getMe")
        except TelegramError as exc:
            log.warning("getMe failed: %s", exc)
        offset = int(self.db.get_meta("tg_offset", "0") or 0)
        log.info("Telegram polling started (bot @%s)", (self._me or {}).get("username"))
        while not self.scanner.stop_event.is_set():
            try:
                updates = self.tg.get_updates(offset, timeout=25)
            except TelegramError as exc:
                log.warning("getUpdates failed: %s", exc)
                time.sleep(3)
                continue
            except Exception:
                log.exception("getUpdates crashed")
                time.sleep(3)
                continue
            for upd in updates:
                offset = max(offset, int(upd.get("update_id", 0)) + 1)
                try:
                    self._dispatch(upd)
                except Exception:
                    log.exception("update %s failed", upd.get("update_id"))
                self.db.set_meta("tg_offset", str(offset))

    def _dispatch(self, upd: dict[str, Any]) -> None:
        if "message" in upd:
            self._on_message(upd["message"])
        elif "callback_query" in upd:
            self._on_callback(upd["callback_query"])

    # ---------------------------------------------------------------- helpers
    def _touch_user(self, tg_user: dict[str, Any]) -> dict[str, Any]:
        return self.db.ensure_user(tg_user["id"], tg_user.get("username"), tg_user.get("first_name"), config.ADMIN_IDS)

    def _reply(self, chat_id: int, text: str, reply_markup: dict[str, Any] | None = None) -> Any:
        try:
            return self.tg.send_message(chat_id, text, reply_markup=reply_markup)
        except TelegramError as exc:
            log.warning("sendMessage to %s failed: %s", chat_id, exc)
            return None

    def _menu(self) -> dict[str, Any]:
        rows = [
            [btn("➕ Nowy filtr", "menu:new"), btn("📋 Moje filtry", "menu:list")],
            [btn("⚙️ Ustawienia", "menu:settings"), btn("ℹ️ Pomoc", "menu:help")],
        ]
        if config.REQUIRE_LICENSE:
            rows.append([btn("🔑 Aktywacja", "menu:activate")])
        return kb(*rows)

    def _licensed(self, chat_id: int, user: dict[str, Any]) -> bool:
        if not config.REQUIRE_LICENSE or user.get("is_admin") or user.get("activated"):
            return True
        self._reply(chat_id, self._activation_text())
        return False

    def _activation_text(self) -> str:
        return (
            "🔑 <b>Aktywacja</b>\n\n"
            "Aby korzystać z bota, aktywuj go kluczem licencyjnym.\n"
            f"💳 Cena: <b>{esc(config.PRICE_LABEL)}</b> — jednorazowo, bez limitu czasu\n"
            f"👉 Płatność: {esc(config.PAYMENT_URL)}\n"
            f"📩 Po opłaceniu wyślij potwierdzenie na {esc(config.CONTACT)} — otrzymasz klucz.\n\n"
            "Klucz aktywujesz komendą:\n<code>/aktywuj TWOJ-KLUCZ</code>"
        )

    def _interval_for(self, f: dict[str, Any]) -> int:
        if f.get("interval"):
            return int(f["interval"])
        user = self.db.get_user(f["tg_id"]) or {}
        return int(user.get("interval") or config.DEFAULT_INTERVAL)

    # --------------------------------------------------------------- messages
    def _on_message(self, msg: dict[str, Any]) -> None:
        chat = msg.get("chat") or {}
        chat_id = chat.get("id")
        tg_user = msg.get("from") or {}
        if not chat_id or not tg_user or tg_user.get("is_bot"):
            return
        user = self._touch_user(tg_user)
        text = (msg.get("text") or "").strip()

        if text.startswith("/"):
            parts = text.split(None, 1)
            cmd = parts[0].split("@")[0].lower()
            arg = parts[1].strip() if len(parts) > 1 else ""
            self._on_command(cmd, arg, chat_id, user)
            return

        if not text:
            self._reply(chat_id, "Obsługuję tekst i przyciski. Wpisz /pomoc.")
            return
        if self.wizard.handle_text(chat_id, text, user):
            return
        self._reply(chat_id, "Nie wiem, co zrobić z tą wiadomością. Wpisz /nowy, aby dodać filtr, albo /pomoc.")

    def _on_command(self, cmd: str, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if cmd in ("/pomiń", "/pomin", "/skip") and self.db.get_wizard(chat_id):
            self.wizard.handle_text(chat_id, "pomiń", user)
            return
        handlers: dict[str, Callable[[str, int, dict[str, Any]], None]] = {
            "/start": self.cmd_start,
            "/f": self.cmd_quick,
            "/szybki": self.cmd_quick,
            "/quick": self.cmd_quick,
            "/nowy": self.cmd_new,
            "/add": self.cmd_new,
            "/filtry": self.cmd_list,
            "/filtr": self.cmd_list,
            "/list": self.cmd_list,
            "/test": self.cmd_test,
            "/katalog": self.cmd_catalog,
            "/ustawienia": self.cmd_settings,
            "/settings": self.cmd_settings,
            "/stop": self.cmd_stop,
            "/wznow": self.cmd_resume,
            "/status": self.cmd_status,
            "/pomoc": self.cmd_help,
            "/help": self.cmd_help,
            "/anuluj": self.cmd_cancel,
            "/aktywuj": self.cmd_activate,
            "/activate": self.cmd_activate,
            "/admin": self.cmd_admin,
        }
        h = handlers.get(cmd)
        if not h:
            self._reply(chat_id, "Nie znam tej komendy. Wpisz /pomoc.")
            return
        h(arg, chat_id, user)

    # --------------------------------------------------------------- commands
    def cmd_start(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if config.REQUIRE_LICENSE and not user.get("is_admin") and not user.get("activated"):
            self._reply(chat_id, "👋 Cześć!\n\n" + self._activation_text())
            return
        name = esc(user.get("first_name") or "cześć")
        self._reply(
            chat_id,
            f"👋 Cześć, {name}!\n\n"
            "Jestem botem, który 24/7 przeszukuje Vinted według Twoich filtrów i wysyła tutaj linki do nowych okazji.\n\n"
            "• ➕ <b>Nowy filtr</b> — kreator krok po kroku (fraza, kategoria, cena, rozmiar, stan, serwis, częstotliwość)\n"
            "• 📋 <b>Moje filtry</b> — podgląd, test, pauza, usuwanie\n"
            "• ⚙️ <b>Ustawienia</b> — częstotliwość i pauza powiadomień\n\n"
            f"Komendy: <code>{COMMANDS}</code>",
            reply_markup=self._menu(),
        )

    def cmd_help(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._reply(chat_id, HELP_TEXT, reply_markup=self._menu())

    def cmd_quick(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """Filtr w jednej wiadomosci:  /f fraza | cena | rozmiar | stan"""
        if not self._licensed(chat_id, user):
            return
        raw = (arg or "").strip()
        if not raw:
            self._reply(
                chat_id,
                "Użycie: <code>/f nike bluza | 20-80 | M, L | bardzo dobry</code>\n"
                "Pola można pomijać, <code>-</code> oznacza „brak”:\n"
                "• <code>/f nike bluza | 20-80</code> — tylko fraza i cena\n"
                "• <code>/f - | -80 | 38</code> — do 80 zł, rozmiar 38, bez frazy\n"
                "• <code>/f kurtka the north face | | L | nowy bez metki, bardzo dobry</code>",
            )
            return

        def blank(value: str) -> bool:
            return value.strip().lower() in ("", "-", "pomiń", "pomin", "brak", "x")

        parts = [p.strip() for p in raw.split("|")]
        parts += [""] * (4 - len(parts))
        query = "" if blank(parts[0]) else parts[0][:100]
        price_from = price_to = None
        if not blank(parts[1]):
            try:
                price_from, price_to = parse_price_range(parts[1])
            except ValueError:
                self._reply(chat_id, "❌ Nie rozumiem ceny. Format: <code>20-80</code>, <code>-80</code>, <code>20-</code> albo <code>-</code>.")
                return
        size_ids: list[int] = []
        sizes_raw: list[str] = []
        sizes_text = ""
        if not blank(parts[2]):
            size_ids, sizes_raw = vinted.resolve_sizes(parts[2])
            sizes_text = parts[2][:120]
        conds = [] if blank(parts[3]) else vinted.resolve_conditions(parts[3])
        if not (query or price_from is not None or price_to is not None or sizes_text or conds):
            self._reply(chat_id, "❌ Pusty filtr — podaj przynajmniej frazę albo cenę/rozmiar/stan.")
            return
        data: dict[str, Any] = {
            "name": (query or "Filtr")[:60],
            "search_text": query or None,
            "price_from": price_from,
            "price_to": price_to,
            "size_ids": size_ids,
            "sizes_raw": sizes_raw,
            "sizes_text": sizes_text,
            "conditions": conds,
            "domain": vinted.DEFAULT_DOMAIN,
            "interval": None,
            "order_by": "newest_first",
        }
        fid = self.db.create_filter(chat_id, data)
        bits: list[str] = []
        if query:
            bits.append(f"🔎 <code>{esc(query)}</code>")
        if price_from is not None or price_to is not None:
            lo = vinted.fmt_money(price_from) if price_from is not None else "0"
            hi = vinted.fmt_money(price_to) if price_to is not None else "∞"
            bits.append(f"💰 {lo}–{hi} zł")
        if sizes_text:
            bits.append(f"📏 {esc(sizes_text)}")
        if conds:
            bits.append("🏷 " + esc(", ".join(conds)))
        self._reply(
            chat_id,
            f"✅ <b>Filtr #{fid} zapisany</b> «{esc(data['name'])}»\n" + " · ".join(bits) +
            "\n\nPierwsze sprawdzenie: najbliższy tick. Zarządzaj: /filtry",
        )

    def cmd_new(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not self._licensed(chat_id, user):
            return
        if self.db.get_wizard(chat_id):
            self._reply(chat_id, "Masz niedokończony filtr — dokończ go albo wyślij /anuluj.")
            return
        self.wizard.start(chat_id)

    def cmd_cancel(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if self.wizard.cancel(chat_id):
            self._reply(chat_id, "❌ Tworzenie filtru przerwane. Menu: /start")
        else:
            self._reply(chat_id, "Nie masz żadnej aktywnej sesji.")

    def cmd_list(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        filters = self.db.get_filters(chat_id)
        if not filters:
            self._reply(
                chat_id,
                "📭 Nie masz jeszcze żadnych filtrów.\n\nDodaj pierwszy: /nowy",
                reply_markup=kb([btn("➕ Nowy filtr", "menu:new")]),
            )
            return
        lines = ["📋 <b>Twoje filtry</b>", ""]
        rows: list[list[dict[str, str]]] = []
        for f in filters:
            lines.append(self._filter_card(f))
            state_btn = btn(f"⏸ Pauza #{f['id']}", f"f:pause:{f['id']}") if f["active"] else btn(f"▶️ Wznów #{f['id']}", f"f:resume:{f['id']}")
            rows.append([btn(f"🔎 Test #{f['id']}", f"f:test:{f['id']}"), state_btn, btn(f"🗑 Usuń #{f['id']}", f"f:del:{f['id']}")])
        rows.append([btn("➕ Nowy filtr", "menu:new")])
        self._reply(chat_id, "\n\n".join(lines), reply_markup=kb(*rows))

    def _filter_card(self, f: dict[str, Any]) -> str:
        parts: list[str] = []
        if f.get("search_text"):
            parts.append(f"🔎 <code>{esc(f['search_text'])}</code>")
        cids = vinted.as_list(f.get("catalog_ids"))
        if cids:
            parts.append("📂 " + esc(self.db.get_catalog_title(cids[0]) or f"ID {cids[0]}"))
        if f.get("price_from") is not None or f.get("price_to") is not None:
            lo = vinted.fmt_money(f["price_from"]) if f.get("price_from") is not None else "0"
            hi = vinted.fmt_money(f["price_to"]) if f.get("price_to") is not None else "∞"
            parts.append(f"💰 {lo}–{hi} zł")
        if f.get("sizes_text"):
            parts.append(f"📏 {esc(f['sizes_text'])}")
        conds = vinted.as_list(f.get("conditions"))
        if conds:
            parts.append("🏷 " + esc(", ".join(conds)))
        cc = vinted.DOMAIN_LABELS.get(f.get("domain") or "", "?")
        parts.append(f"🌍 {cc}")
        parts.append(f"⏱ co {self._interval_for(f)} s")
        status = "🟢 aktywny" if f["active"] else "⚪️ wstrzymany"
        line1 = f"<b>#{f['id']} «{esc(f['name'])}»</b> — {status}"
        line2 = " · ".join(parts)
        line3 = f"<i>Ostatnio: {ago(f.get('last_run_at'))} · zapisane oferty: {self.db.seen_count(f['id'])}</i>"
        out = [line1, line2, line3]
        if f.get("last_error"):
            out.append(f"⚠️ {esc(f['last_error'])}")
        return "\n".join(out)

    def cmd_test(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not arg.strip().lstrip("#").isdigit():
            self._reply(chat_id, "Użycie: <code>/test ID_FILTRU</code> (ID znajdziesz w /filtry)")
            return
        f = self.db.get_filter(int(arg.strip().lstrip("#")))
        if not f or f["tg_id"] != chat_id:
            self._reply(chat_id, "Nie znalazłem takiego filtru na Twoim koncie.")
            return
        self._reply(chat_id, f"🔎 Sprawdzam filtr #{f['id']} «{esc(f['name'])}»...")
        threading.Thread(target=self._test_worker, args=(chat_id, f["id"]), daemon=True, name=f"test-{f['id']}").start()

    def _test_worker(self, chat_id: int, filter_id: int) -> None:
        f = self.db.get_filter(filter_id)
        if not f:
            return
        items, err = self.scanner.preview(f, limit=5)
        if err:
            self._reply(chat_id, f"⚠️ {esc(err)}")
            return
        if not items:
            self._reply(chat_id, "🔎 Teraz nic nie pasuje do tego filtru. Powiadomię, gdy coś się pojawi.")
            return
        self._reply(chat_id, f"🔎 <b>Test filtru #{filter_id}</b> — znalezione teraz (nie oznaczam jako wysłane):")
        for it in items:
            try:
                self.notifier.send_item(chat_id, f["domain"] or vinted.DEFAULT_DOMAIN, it)
            except TelegramError as exc:
                log.warning("test notify failed: %s", exc)
                break

    def cmd_catalog(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        q = arg.strip()
        if not q:
            self._reply(chat_id, "Użycie: <code>/katalog nazwa</code>, np. <code>/katalog bluzy</code>")
            return
        matches = self.db.search_catalogs(q, limit=10)
        if matches:
            self._reply(chat_id, self._catalog_text(q, matches))
            return
        self._reply(chat_id, f"🔎 Szukam kategorii „{esc(q)}” w Vinted...")
        threading.Thread(target=self._catalog_worker, args=(chat_id, q), daemon=True, name="catalog").start()

    @staticmethod
    def _catalog_text(q: str, matches: list[dict[str, Any]]) -> str:
        lines = [f"📂 Kategorie dla „{esc(q)}” — wpisz ID w kreatorze filtru (/nowy):", ""]
        for m in matches[:10]:
            lines.append(f"<code>{m['id']}</code> — {esc(m['path'])}")
        return "\n".join(lines)

    def _catalog_worker(self, chat_id: int, q: str) -> None:
        try:
            res = self.scanner.client.search(vinted.DEFAULT_DOMAIN, {"search_text": q, "order": "newest_first"})
        except vinted.VintedError as exc:
            self._reply(chat_id, f"⚠️ Nie udało się pobrać kategorii z Vinted: {esc(str(exc))}")
            return
        if res.catalogs:
            self.db.upsert_catalogs(vinted.DEFAULT_DOMAIN, res.catalogs)
        matches = self.db.search_catalogs(q, limit=10)
        if matches:
            self._reply(chat_id, self._catalog_text(q, matches))
        else:
            self._reply(chat_id, f"🤷 Nie znalazłem kategorii „{esc(q)}”. Spróbuj innego słowa.")

    def cmd_settings(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        u = self.db.get_user(chat_id) or user
        cur = int(u.get("interval") or config.DEFAULT_INTERVAL)
        active = bool(u.get("active"))
        txt = (
            "⚙️ <b>Ustawienia</b>\n\n"
            f"Domyślna częstotliwość sprawdzania: <b>{cur} s</b>\n"
            f"Powiadomienia: <b>{'🟢 włączone' if active else '⏸ wstrzymane'}</b>\n\n"
            "Wybierz domyślną częstotliwość (dla filtrów bez własnej):"
        )
        buttons = [btn(f"{'✅ ' if s == cur else ''}{label}", f"set:interval:{s}") for s, label in INTERVAL_BUTTONS]
        rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        rows.append(
            [btn("▶️ Wznów powiadomienia", "menu:resume")]
            if not active
            else [btn("⏸ Wstrzymaj powiadomienia", "menu:pause")]
        )
        self._reply(chat_id, txt, reply_markup=kb(*rows))

    def cmd_stop(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self.db.set_user_active(chat_id, 0)
        self._reply(chat_id, "⏸ Powiadomienia wstrzymane. Wznów: /wznow")

    def cmd_resume(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self.db.set_user_active(chat_id, 1)
        self._reply(chat_id, "▶️ Powiadomienia wznowione.")

    def cmd_status(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        u = self.db.get_user(chat_id) or user
        filters = self.db.get_filters(chat_id)
        active = [f for f in filters if f["active"]]
        cooldown = float(self.db.get_meta("cooldown_until", "0") or 0)
        now = time.time()
        lines = ["📊 <b>Status</b>", ""]
        lines.append(f"Filtry: <b>{len(active)}</b> aktywnych z {len(filters)}")
        lines.append(f"Powiadomienia: {'🟢 włączone' if u.get('active') else '⏸ wstrzymane'}")
        if cooldown > now:
            lines.append(f"⏳ Limit Vinted: przerwa jeszcze {int(cooldown - now)} s (auto-wznowienie)")
        else:
            lines.append("✅ Vinted: brak ograniczeń")
        lines.append(f"⚙️ Minimalny odstęp zapytań: {config.MIN_REQUEST_GAP:.0f} s, domyślnie co {int(u.get('interval') or config.DEFAULT_INTERVAL)} s")
        if config.REQUIRE_LICENSE:
            lines.append(f"🔑 Licencja: {'aktywna' if (u.get('activated') or u.get('is_admin')) else 'brak'}")
        self._reply(chat_id, "\n".join(lines))

    def cmd_activate(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not config.REQUIRE_LICENSE:
            self._reply(chat_id, "Ten bot nie wymaga aktywacji — wszystko działa od razu 🙂")
            return
        if user.get("activated") and not user.get("is_admin"):
            self._reply(chat_id, "✅ Twoja licencja jest już aktywna.")
            return
        key = normalize_key(arg)
        if not key:
            self._reply(chat_id, "Użycie: <code>/aktywuj TWOJ-KLUCZ</code>")
            return
        info = verify_key(key, config.LICENSE_SECRET)
        if info is None:
            self._reply(chat_id, "❌ Nieprawidłowy klucz. Sprawdź, czy przepisałeś go w całości, i spróbuj ponownie: <code>/aktywuj KLUCZ</code>")
            return
        self.db.activate_user(chat_id, key)
        log.info("User %s activated a licence key", chat_id)
        self._reply(chat_id, "🎉 Licencja aktywna! Możesz tworzyć filtry: /nowy", reply_markup=self._menu())

    def cmd_admin(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return
        s = self.db.stats()
        cooldown = max(0.0, float(self.db.get_meta("cooldown_until", "0") or 0) - time.time())
        self._reply(
            chat_id,
            "🛠 <b>Admin</b>\n\n"
            f"Użytkownicy: {s['users']} (aktywowani: {s['activated_users']})\n"
            f"Filtry: {s['filters']} (aktywne: {s['active_filters']})\n"
            f"Zapisane oferty (seen): {s['seen']}\n"
            f"Kategorie w bazie: {s['catalogs']}\n"
            f"Przerwa Vinted: {int(cooldown)} s\n"
            f"Minimalny odstęp zapytań: {config.MIN_REQUEST_GAP:.0f} s",
        )

    # -------------------------------------------------------------- callbacks
    def _on_callback(self, cq: dict[str, Any]) -> None:
        cq_id = cq.get("id")
        data = cq.get("data") or ""
        msg = cq.get("message") or {}
        chat_id = (msg.get("chat") or {}).get("id")
        tg_user = cq.get("from") or {}
        if not chat_id or not tg_user:
            return
        user = self._touch_user(tg_user)
        ack: str | None = None
        try:
            if data == "menu:new":
                self.cmd_new("", chat_id, user)
            elif data == "menu:list":
                self.cmd_list("", chat_id, user)
            elif data == "menu:help":
                self._reply(chat_id, HELP_TEXT, reply_markup=self._menu())
            elif data == "menu:settings":
                self.cmd_settings("", chat_id, user)
            elif data == "menu:pause":
                self.cmd_stop("", chat_id, user)
            elif data == "menu:resume":
                self.cmd_resume("", chat_id, user)
            elif data == "menu:activate":
                self._reply(chat_id, self._activation_text())
            elif data.startswith("set:interval:"):
                try:
                    sec = max(config.MIN_INTERVAL, int(data.split(":")[2]))
                except ValueError:
                    sec = config.DEFAULT_INTERVAL
                self.db.set_user_interval(chat_id, sec)
                ack = f"Zapisano: co {sec} s"
                self.cmd_settings("", chat_id, user)
            elif data.startswith("f:"):
                ack = self._filter_callback(data, chat_id, user)
            elif data.startswith("wiz:"):
                self.wizard.handle_callback(chat_id, data, user)
            else:
                ack = "Nieznana akcja"
        finally:
            if cq_id:
                self.tg.answer_callback_query(cq_id, ack)

    def _filter_callback(self, data: str, chat_id: int, user: dict[str, Any]) -> str | None:
        parts = data.split(":")
        action = parts[1] if len(parts) > 1 else ""
        fid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        f = self.db.get_filter(fid)
        if not f or f["tg_id"] != chat_id:
            self._reply(chat_id, "Nie znalazłem tego filtru na Twoim koncie.")
            return "Brak filtru"
        if action == "pause":
            self.db.set_filter_active(fid, chat_id, 0)
            self._reply(chat_id, f"⏸ Filtr #{fid} «{esc(f['name'])}» wstrzymany.")
            return "Wstrzymano"
        if action == "resume":
            self.db.set_filter_active(fid, chat_id, 1)
            self._reply(chat_id, f"▶️ Filtr #{fid} «{esc(f['name'])}» wznowiony.")
            return "Wznowiono"
        if action == "del":
            self._reply(
                chat_id,
                f"🗑 Usunąć filtr #{fid} «{esc(f['name'])}»? Tego nie można cofnąć.",
                reply_markup=kb([btn("✅ Tak, usuń", f"f:delok:{fid}"), btn("❌ Nie", "menu:list")]),
            )
            return None
        if action == "delok":
            self.db.delete_filter(fid, chat_id)
            self._reply(chat_id, f"✅ Filtr #{fid} usunięty.")
            return "Usunięto"
        if action == "test":
            self.cmd_test(str(fid), chat_id, user)
            return None
        return "Nieznana akcja"
