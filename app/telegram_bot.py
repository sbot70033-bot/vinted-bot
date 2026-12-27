"""Telegram long-polling loop + commands, menus and callbacks."""
from __future__ import annotations

import html
import logging
import threading
import time
from datetime import datetime
from typing import Any, Callable

from . import config, license_server, vinted
from .db import license_active
from .license import generate_key, normalize_key, verify_key
from .telegram_api import TelegramAPI, TelegramError
from .wizard import INTERVAL_BUTTONS, Wizard, parse_price_range

log = logging.getLogger(__name__)

try:  # strefa czasowa Polski (na Ubuntu jest systemowa baza tzdata)
    from zoneinfo import ZoneInfo

    _PL_TZ = ZoneInfo("Europe/Warsaw")
except Exception:  # pragma: no cover - fallback (np. Windows bez pakietu tzdata)
    _PL_TZ = None


def fmt_date(ts: int | float) -> str:
    """Timestamp -> 'DD.MM.RRRR GG:MM' czasu polskiego."""
    ts = int(ts)
    if _PL_TZ is not None:
        return datetime.fromtimestamp(ts, _PL_TZ).strftime("%d.%m.%Y %H:%M")
    return time.strftime("%d.%m.%Y %H:%M", time.localtime(ts))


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


COMMANDS = "/f /nowy /filtry /usun /test /katalog /ustawienia /stop /wznow /status /kup /aktywuj /pomoc"

HELP_TEXT = (
    "ℹ️ <b>Pomoc</b>\n\n"
    "<b>Komendy</b>\n"
    "• <code>/f fraza | cena | rozmiar | stan</code> — filtr w jednej wiadomości, np. "
    "<code>/f nike bluza | 20-80 | M | bardzo dobry</code> (pola można pomijać, <code>-</code> = brak)\n"
    "• <code>/nowy</code> — kreator nowego filtru (fraza, kategoria, cena, rozmiar, stan, serwis, częstotliwość)\n"
    "• <code>/filtry</code> — lista filtrów z przyciskami: test, pauza/wznowienie, usuwanie\n"
    "• <code>/usun ID</code> — usuń filtr (np. <code>/usun 2</code>); bez ID pokaże listę z przyciskami „🗑 Usuń”\n"
    "• <code>/test ID</code> — sprawdź filtr od razu i zobacz 5 przykładowych ofert\n"
    "• <code>/katalog nazwa</code> — znajdź ID kategorii Vinted (np. <code>/katalog bluzy</code>)\n"
    "• <code>/ustawienia</code> — domyślna częstotliwość, pauza powiadomień\n"
    "• <code>/stop</code> / <code>/wznow</code> — wstrzymaj / włącz powiadomienia\n"
    "• <code>/kup</code> — dostęp do bota: cena, płatność, aktywacja\n"
    "• <code>/kod</code> — kod zgłoszenia do aktywacji licencji (wyślij go sprzedawcy)\n"
    "• <code>/aktywuj KOD</code> — wpisz kod aktywacyjny od sprzedawcy (np. <code>VNT-XXXX-XXXX-XXXX</code>)\n"
    "• <code>/status</code> — stan filtrów, dostęp i limity Vinted\n"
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
        self._last_lic_refresh = 0.0

    # ------------------------------------------------------------------- loop
    def run(self) -> None:
        try:
            self._me = self.tg.call("getMe")
        except TelegramError as exc:
            log.warning("getMe failed: %s", exc)
        offset = int(self.db.get_meta("tg_offset", "0") or 0)
        log.info("Telegram polling started (bot @%s)", (self._me or {}).get("username"))
        while not self.scanner.stop_event.is_set():
            self._maybe_refresh_license()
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

    def _menu(self, user: dict[str, Any] | None = None) -> dict[str, Any]:
        rows = [
            [btn("➕ Nowy filtr", "menu:new"), btn("📋 Moje filtry", "menu:list")],
            [btn("⚙️ Ustawienia", "menu:settings"), btn("ℹ️ Pomoc", "menu:help")],
        ]
        if config.REQUIRE_LICENSE:
            if user is not None and self._has_access(user):
                rows.append([btn("💳 Mój dostęp / przedłuż", "menu:buy")])
            else:
                rows.append([btn("💳 Kup dostęp", "menu:buy")])
        return kb(*rows)

    # ------------------------------------------------------ licencja serwerowa
    def _server_mode(self) -> bool:
        """True = bot korzysta ze wspólnego serwera licencji (LICENSE_SERVER_URL)."""
        return bool((config.LICENSE_SERVER_URL or "").strip())

    def _instance_state(self) -> tuple[bool, dict[str, Any]]:
        """Stan licencji tej instalacji bota (token Ed25519 podpisany przez serwer)."""
        if not self._server_mode():
            return False, {}
        return license_server.active_state(self.db)

    def _has_access(self, user: dict[str, Any]) -> bool:
        if not config.REQUIRE_LICENSE:
            return True
        if self._server_mode():
            # Tryb serwerowy: licencja przypisana do instalacji bota RP — admin nie omija bramki.
            return self._instance_state()[0]
        return license_active(user)

    def _licensed(self, chat_id: int, user: dict[str, Any]) -> bool:
        """Bramka funkcji bota: bez waznego dostepu pokazuje oferte i zwraca False."""
        if self._has_access(user):
            return True
        self._reply(chat_id, self._activation_text(chat_id, user), reply_markup=self._pay_kb())
        return False

    def _maybe_refresh_license(self) -> None:
        """Co LICENSE_CHECK_INTERVAL sekund dociąga z serwera świeży token i wykrywa wycofanie/wygasnięcie."""
        if not (config.REQUIRE_LICENSE and self._server_mode()):
            return
        now = time.time()
        if now - self._last_lic_refresh < max(30.0, float(config.LICENSE_CHECK_INTERVAL)):
            return
        self._last_lic_refresh = now
        ok, info = license_server.refresh(self.db)
        if ok:
            log.info("Licence OK for instance %s (until=%s, days=%s)", license_server.instance_id(self.db)[:8], info.get("until"), info.get("days"))
        else:
            log.warning("Licence for instance %s not active: %s", license_server.instance_id(self.db)[:8], info.get("reason"))

    def _payment_methods_lines(self) -> list[str]:
        lines: list[str] = []
        if config.PAYMENT_BLIK:
            who = f" (odbiorca: {esc(config.PAYMENT_RECEIVER)})" if config.PAYMENT_RECEIVER else ""
            lines.append(f"📱 BLIK / przelew: <code>{esc(config.PAYMENT_BLIK)}</code>{who}")
        if config.PAYMENT_URL:
            lines.append(f"🌐 Płatność online: {esc(config.PAYMENT_URL)}")
        if config.CONTACT:
            lines.append(f"📩 Kontakt: {esc(config.CONTACT)}")
        return lines

    def _plans(self) -> list[dict[str, Any]]:
        """Dwa plany: miesieczny (ACCESS_DAYS dni) i dozywotni (bez terminu)."""
        return [
            {"code": "month", "icon": "📅", "title": "Miesięczny", "label": config.PLAN_MONTH_LABEL, "days": int(config.ACCESS_DAYS)},
            {"code": "life", "icon": "♾", "title": "Dożywotni", "label": config.PLAN_LIFETIME_LABEL, "days": 0},
        ]

    @staticmethod
    def _plan_what(days: int) -> str:
        return f"{days} dni dostępu" if int(days) > 0 else "dostęp bezterminowy"

    def _plan(self, code: str) -> dict[str, Any] | None:
        for p in self._plans():
            if p["code"] == (code or "").strip().lower():
                return p
        return None

    def _activation_text(self, chat_id: int | None = None, user: dict[str, Any] | None = None) -> str:
        lines: list[str] = []
        if user and user.get("activated"):
            until = int(user.get("activated_until") or 0)
            if until and until <= int(time.time()):
                lines += [f"⌛️ <b>Twój dostęp wygasł</b> ({fmt_date(until)}). Przedłuż go, aby dalej korzystać z bota.", ""]
        lines += [
            "🔑 <b>Aktywacja</b>",
            "",
        ]
        if self._server_mode():
            contact = f" ({esc(config.CONTACT)})" if config.CONTACT else ""
            lines += [
                "Aby korzystać z bota (filtry, alerty, /test), aktywuj licencję w 3 krokach:",
                f"1. Wyślij tutaj <code>/kod</code> — bot poda Ci <b>kod zgłoszenia</b> (<code>VB-XXXX-XXXX</code>).",
                f"2. Wyślij ten kod sprzedawcy{contact} — dostaniesz od niego <b>kod aktywacyjny</b> (<code>VNT-XXXX-XXXX-XXXX</code>).",
                "3. Wpisz tutaj <code>/aktywuj VNT-XXXX-XXXX-XXXX</code> — bot odblokuje się od razu.",
                "",
                "Kod aktywacyjny jest <b>jednorazowy</b> i działa tylko w tej instalacji bota.",
            ]
            return "\n".join(lines)
        lines += [
            "Aby korzystać z bota (filtry, alerty, /test), wykup dostęp.",
            "",
            "💳 <b>Cennik</b>",
        ]
        for p in self._plans():
            lines.append(f"{p['icon']} {esc(p['title'])}: <b>{esc(p['label'])}</b>")
        methods = self._payment_methods_lines()
        if methods:
            lines.append("")
            lines += methods
        lines += ["", f"🏷 Tytuł płatności: <code>VintedBot {chat_id if chat_id is not None else 'TWÓJ-ID'}</code> (dla planu dożywotniego: <code>VintedBot {chat_id if chat_id is not None else 'TWÓJ-ID'} LIFE</code>)"]
        lines.append("Wybierz plan przyciskiem poniżej, zapłać, a potem naciśnij <b>✅ Zapłaciłem</b> — admin potwierdzi wpłatę i aktywuje dostęp (zwykle w kilka minut).")
        lines += ["", "Masz już klucz? Wyślij <code>/aktywuj TWOJ-KLUCZ</code>."]
        return "\n".join(lines)

    def _pay_kb(self) -> dict[str, Any]:
        if self._server_mode():
            return kb(
                [btn("📨 Pobierz kod zgłoszenia", "pay:req")],
                [btn("🔑 Mam kod aktywacyjny", "pay:key")],
            )
        rows: list[list[dict[str, str]]] = []
        for p in self._plans():
            rows.append([btn(f"{p['icon']} {p['title']} — {p['label']}", f"pay:plan:{p['code']}")])
        if config.PAYMENT_URL:
            rows.append([url_btn("🌐 Zapłać online", config.PAYMENT_URL)])
        rows.append([btn("🔑 Mam klucz", "pay:key")])
        return kb(*rows)

    def _plan_message(self, chat_id: int, user: dict[str, Any], code: str) -> str:
        """Wybrany plan -> instrukcja platnosci + przycisk „Zaplacilem”."""
        p = self._plan(code)
        if not p:
            self._reply(chat_id, "Nieznany plan. Wpisz /kup.")
            return "Nieznany plan"
        days = int(p["days"])
        title = f"VintedBot {chat_id} LIFE" if days == 0 else f"VintedBot {chat_id}"
        lines = [
            f"{p['icon']} <b>Plan: {esc(p['title'])}</b>",
            f"💳 Kwota: <b>{esc(p['label'])}</b> — {self._plan_what(days)}",
            "",
        ]
        methods = self._payment_methods_lines()
        if methods:
            lines += methods + [""]
        lines.append(f"🏷 Tytuł płatności: <code>{title}</code>")
        lines.append("Po opłaceniu naciśnij <b>✅ Zapłaciłem</b> — admin potwierdzi wpłatę i aktywuje dostęp (zwykle w kilka minut).")
        rows = [
            [btn(f"✅ Zapłaciłem — {p['label']}", f"pay:paid:{p['code']}")],
            [btn("↩️ Zmień plan", "pay:info")],
        ]
        self._reply(chat_id, "\n".join(lines), reply_markup=kb(*rows))
        return "Plan wybrany"

    def _payment_admin_kb(self, pid: int, plan_days: int) -> dict[str, Any]:
        days = int(plan_days or 0)
        if days > 0:
            rows = [
                [btn(f"✅ Aktywuj {days} dni", f"pay:ok:{pid}"), btn("♾ Na zawsze", f"pay:forever:{pid}")],
                [btn("❌ Odrzuć", f"pay:no:{pid}")],
            ]
        else:
            rows = [
                [btn("✅ Aktywuj na zawsze", f"pay:ok:{pid}"), btn(f"📅 +{config.ACCESS_DAYS} dni", f"pay:month:{pid}")],
                [btn("❌ Odrzuć", f"pay:no:{pid}")],
            ]
        return kb(*rows)

    def _user_label(self, u: dict[str, Any]) -> str:
        bits: list[str] = []
        if u.get("username"):
            bits.append("@" + esc(u["username"]))
        if u.get("first_name"):
            bits.append(esc(u["first_name"]))
        bits.append(f"ID <code>{u.get('tg_id')}</code>")
        return " · ".join(bits)

    def _resolve_user(self, spec: str) -> tuple[int, dict[str, Any] | None]:
        s = (spec or "").strip()
        if s.lstrip("-").isdigit():
            uid = int(s)
            return uid, self.db.get_user(uid)
        if s:
            u = self.db.get_user_by_username(s)
            if u:
                return int(u["tg_id"]), u
        return 0, None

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
            "/usun": self.cmd_delete,
            "/usunf": self.cmd_delete,
            "/delete": self.cmd_delete,
            "/del": self.cmd_delete,
            "/remove": self.cmd_delete,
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
            "/kod": self.cmd_request_code,
            "/moj-kod": self.cmd_request_code,
            "/request": self.cmd_request_code,
            "/wydaj": self.cmd_issue,
            "/issue": self.cmd_issue,
            "/licencje": self.cmd_licences,
            "/licenses": self.cmd_licences,
            "/cofnij": self.cmd_license_revoke,
            "/przywroc": self.cmd_license_restore,
            "/blokuj": self.cmd_license_block,
            "/odblokuj": self.cmd_license_unblock,
            "/kup": self.cmd_buy,
            "/oplata": self.cmd_buy,
            "/opłata": self.cmd_buy,
            "/zaplac": self.cmd_buy,
            "/zapłać": self.cmd_buy,
            "/buy": self.cmd_buy,
            "/sub": self.cmd_buy,
            "/klucz": self.cmd_keygen,
            "/keys": self.cmd_keygen,
            "/nadaj": self.cmd_grant,
            "/grant": self.cmd_grant,
            "/odbierz": self.cmd_revoke,
            "/revoke": self.cmd_revoke,
            "/platnosci": self.cmd_payments,
            "/płatności": self.cmd_payments,
            "/payments": self.cmd_payments,
            "/admin": self.cmd_admin,
        }
        h = handlers.get(cmd)
        if not h:
            self._reply(chat_id, "Nie znam tej komendy. Wpisz /pomoc.")
            return
        h(arg, chat_id, user)

    # --------------------------------------------------------------- commands
    def cmd_start(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if config.REQUIRE_LICENSE and not self._has_access(user):
            self._reply(chat_id, "👋 Cześć!\n\n" + self._activation_text(chat_id, user), reply_markup=self._pay_kb())
            return
        name = esc(user.get("first_name") or "cześć")
        self._reply(
            chat_id,
            f"👋 Cześć, {name}!\n\n"
            "Jestem botem, który 24/7 przeszukuje Vinted według Twoich filtrów i wysyła tutaj linki do nowych okazji.\n\n"
            "• ➕ <b>Nowy filtr</b> — kreator krok po kroku (fraza, kategoria, cena, rozmiar, stan, serwis, częstotliwość)\n"
            "• 📋 <b>Moje filtry</b> — podgląd, test, pauza, usuwanie\n"
            "• 🗑 <b>Usuwanie</b> — przycisk „Usuń” przy filtrze albo <code>/usun ID</code>\n"
            "• ⚙️ <b>Ustawienia</b> — częstotliwość i pauza powiadomień\n\n"
            f"Komendy: <code>{COMMANDS}</code>",
            reply_markup=self._menu(user),
        )

    def cmd_help(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._reply(chat_id, HELP_TEXT, reply_markup=self._menu(user))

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
        if not self._licensed(chat_id, user):
            return
        filters = self.db.get_filters(chat_id)
        if not filters:
            self._reply(
                chat_id,
                "📭 Nie masz jeszcze żadnych filtrów.\n\nDodaj pierwszy: /nowy",
                reply_markup=kb([btn("➕ Nowy filtr", "menu:new")]),
            )
            return
        lines = [f"📋 <b>Twoje filtry</b> ({len(filters)})", ""]
        rows: list[list[dict[str, str]]] = []
        for f in filters:
            lines.append(self._filter_card(f))
            state_btn = btn(f"⏸ Pauza #{f['id']}", f"f:pause:{f['id']}") if f["active"] else btn(f"▶️ Wznów #{f['id']}", f"f:resume:{f['id']}")
            rows.append([btn(f"🔎 Test #{f['id']}", f"f:test:{f['id']}"), state_btn, btn(f"🗑 Usuń #{f['id']}", f"f:del:{f['id']}")])
        rows.append([btn("➕ Nowy filtr", "menu:new")])
        self._reply(chat_id, "\n\n".join(lines), reply_markup=kb(*rows))

    def cmd_delete(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/usun ID — usuwa filtr (z potwierdzeniem). /usun bez ID — lista z przyciskami usuwania."""
        filters = self.db.get_filters(chat_id)
        if not filters:
            self._reply(chat_id, "📭 Nie masz żadnych filtrów — nie ma czego usuwać.\n\nDodaj pierwszy: /nowy")
            return
        raw = (arg or "").strip().lstrip("#")
        if not raw:
            lines = [
                f"🗑 <b>Usuwanie filtrów</b> — masz {len(filters)} filtr(y).",
                "Kliknij „🗑 Usuń” przy wybranym albo napisz <code>/usun ID</code>:",
                "",
            ]
            rows: list[list[dict[str, str]]] = []
            for f in filters:
                lines.append(self._filter_card(f))
                rows.append([btn(f"🗑 Usuń #{f['id']}", f"f:del:{f['id']}")])
            rows.append([btn("📋 Wszystkie filtry", "menu:list")])
            self._reply(chat_id, "\n\n".join(lines), reply_markup=kb(*rows))
            return
        if not raw.isdigit():
            self._reply(chat_id, "Użycie: <code>/usun ID</code>, np. <code>/usun 2</code> (ID znajdziesz w /filtry)")
            return
        fid = int(raw)
        f = self.db.get_filter(fid)
        if not f or f["tg_id"] != chat_id:
            ids = ", ".join(f"#{x['id']}" for x in filters)
            self._reply(chat_id, f"Nie znalazłem filtru #{fid} na Twoim koncie.\nTwoje filtry: {ids}")
            return
        left = len(filters) - 1
        tail = f"Zostało {left} z {len(filters)} filtrów." if left else "To Twój ostatni filtr."
        self._reply(
            chat_id,
            f"🗑 Usunąć filtr #{fid} «{esc(f['name'])}»? Tego nie można cofnąć. {tail}",
            reply_markup=kb([btn("✅ Tak, usuń", f"f:delok:{fid}"), btn("❌ Nie", "menu:list")]),
        )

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
        if not self._licensed(chat_id, user):
            return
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
        if not self._licensed(chat_id, user):
            return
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
            if self._server_mode():
                ok, info = self._instance_state()
                if ok:
                    until = int(info.get("until") or 0)
                    lines.append(f"🔑 Licencja: aktywna {'do ' + fmt_date(until) if until else 'bezterminowa (na zawsze)'}")
                else:
                    reason = str((info or {}).get("reason") or "none")
                    label = {
                        "expired": "wygasła",
                        "revoked": "wycofana",
                        "blocked": "zablokowana",
                        "stale": "brak połączenia z serwerem",
                    }.get(reason, "nieaktywna")
                    lines.append(f"🔑 Licencja: {label} — aktywuj: /kod")
            elif u.get("is_admin"):
                lines.append("🔑 Dostęp: admin (bez limitu)")
            elif license_active(u):
                until = int(u.get("activated_until") or 0)
                lines.append(f"🔑 Dostęp: aktywny {'do ' + fmt_date(until) if until else 'bez terminu'}")
            elif u.get("activated"):
                until = int(u.get("activated_until") or 0)
                lines.append(f"🔑 Dostęp: wygasł {fmt_date(until) if until else ''} — przedłuż: /kup")
            else:
                lines.append("🔑 Dostęp: nieaktywny — kup: /kup")
        self._reply(chat_id, "\n".join(lines), reply_markup=self._menu(u) if config.REQUIRE_LICENSE and not self._has_access(u) else None)

    def cmd_buy(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/kup (i przycisk „Kup dostęp”) — cena, sposoby płatności, aktywacja."""
        if not config.REQUIRE_LICENSE:
            self._reply(chat_id, "✅ Dostęp do bota jest teraz darmowy — nic nie musisz płacić. Miłego korzystania! /nowy")
            return
        if self._server_mode():
            ok, info = self._instance_state()
            if ok:
                until = int(info.get("until") or 0)
                status = f"do <b>{fmt_date(until)}</b>" if until else "<b>bez terminu (na zawsze)</b>"
                self._reply(
                    chat_id,
                    f"✅ <b>Licencja tego bota jest aktywna</b> ({status}).\n\n" + self._activation_text(chat_id, None),
                    reply_markup=self._pay_kb(),
                )
            else:
                self._reply(chat_id, self._activation_text(chat_id, user), reply_markup=self._pay_kb())
            return
        if license_active(user):
            until = int(user.get("activated_until") or 0)
            status = f"do <b>{fmt_date(until)}</b>" if until else "<b>bez terminu (na zawsze)</b>"
            extra = "\n\nMożesz przedłużyć dostęp miesięczny w każdej chwili — nowy okres doliczy się do obecnego." if until else ""
            self._reply(
                chat_id,
                f"✅ <b>Twój dostęp jest aktywny</b> ({status}).{extra}\n\n" + self._activation_text(chat_id, None),
                reply_markup=self._pay_kb(),
            )
            return
        self._reply(chat_id, self._activation_text(chat_id, user), reply_markup=self._pay_kb())

    def _payment_request(self, chat_id: int, user: dict[str, Any], plan_code: str) -> str:
        """„✅ Zapłaciłem — <plan>” — zapisuje zgłoszenie i powiadamia adminów z przyciskami aktywacji."""
        if not config.REQUIRE_LICENSE:
            self._reply(chat_id, "Dostęp jest teraz darmowy — nic nie musisz płacić 🙂")
            return "Darmowy"
        p = self._plan(plan_code)
        if not p:
            self._reply(chat_id, "Najpierw wybierz plan: /kup")
            return "Wybierz plan"
        days = int(p["days"])
        label = p["label"]
        pid = self.db.create_payment(chat_id, user.get("username"), label, days)
        contact = f"\nPytania: {esc(config.CONTACT)}" if config.CONTACT else ""
        self._reply(
            chat_id,
            f"⏳ <b>Zgłoszenie płatności przyjęte</b> (nr P{pid}).\n\n"
            f"Plan: <b>{esc(p['title'])}</b> — <b>{esc(label)}</b> ({self._plan_what(days)})\n"
            "Admin sprawdzi wpłatę i aktywuje dostęp — dostaniesz tu wiadomość.\n"
            f"Jeśli jeszcze nie zapłaciłeś, zrób to według instrukcji z /kup.{contact}",
        )
        label_u = self._user_label(user)
        txt = (
            f"💰 <b>Nowa płatność P{pid}</b>\n\n"
            f"Użytkownik: {label_u}\n"
            f"Plan: {p['icon']} <b>{esc(p['title'])}</b> — <b>{esc(label)}</b> ({self._plan_what(days)})\n\n"
            "Sprawdź wpłatę i potwierdź:"
        )
        for admin_id in sorted(config.ADMIN_IDS):
            if admin_id != chat_id:
                self._reply(admin_id, txt, reply_markup=self._payment_admin_kb(pid, days))
        return "Zgłoszono"

    def _payment_decide(self, action: str, pid: int, chat_id: int, admin_user: dict[str, Any]) -> str:
        """Admin klika przycisk przy zgłoszeniu: ok / forever / month / no."""
        if not admin_user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return "Brak dostępu"
        p = self.db.get_payment(pid)
        if not p:
            self._reply(chat_id, f"Nie ma zgłoszenia P{pid}.")
            return "Brak zgłoszenia"
        if p["status"] != "pending":
            self._reply(chat_id, f"Zgłoszenie P{pid} jest już rozpatrzone ({p['status']}).")
            return "Już rozpatrzone"
        uid = int(p["tg_id"])
        uname = f"@{p['username']}" if p.get("username") else f"ID {uid}"
        if action in ("ok", "forever", "month"):
            if action == "forever":
                days = 0
            elif action == "month":
                days = int(config.ACCESS_DAYS)
            else:
                days = int(p["plan_days"] or 0)
            until = self.db.activate_user(uid, days=days)
            self.db.set_payment_status(pid, "paid", chat_id)
            if until:
                until_txt = f"do {fmt_date(until)}"
                user_txt = f"Dostęp aktywny {until_txt}."
                adm_txt = f"dostęp {until_txt}"
                ack = "Aktywowano"
            else:
                until_txt = "bezterminowo (na zawsze)"
                user_txt = "Dostęp aktywny <b>bez terminu</b> (na zawsze)."
                adm_txt = "dostęp bezterminowy"
                ack = "Aktywowano na zawsze"
            self._reply(chat_id, f"✅ P{pid}: aktywowano {uname} — {adm_txt}.")
            target = self.db.get_user(uid) or {}
            self._reply(
                uid,
                f"🎉 <b>Płatność potwierdzona!</b> {user_txt}\n\nZaczynaj: /nowy albo /f ...",
                reply_markup=self._menu(target),
            )
            return ack
        self.db.set_payment_status(pid, "rejected", chat_id)
        self._reply(chat_id, f"❌ P{pid} odrzucone ({uname}).")
        contact = f" Napisz: {esc(config.CONTACT)}" if config.CONTACT else ""
        self._reply(uid, f"❌ Płatność nie została potwierdzona.{contact}\nMasz pytania? Wpisz /kup.")
        return "Odrzucono"

    def cmd_keygen(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/klucz [ile] [notatka] — generuje klucze licencyjne (dostęp bezterminowy) — tylko admin."""
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return
        parts = (arg or "").split()
        count, note = 1, ""
        if parts and parts[0].isdigit():
            count = max(1, min(int(parts[0]), 50))
            note = parts[1] if len(parts) > 1 else ""
        elif parts:
            note = parts[0]
        keys = [generate_key(config.LICENSE_SECRET, note) for _ in range(count)]
        warn = ""
        if config.LICENSE_SECRET in ("", "zmien-mnie-na-dlugi-losowy-ciag"):
            warn = "\n\n⚠️ LICENSE_SECRET w .env jest domyślny — ustaw długi, losowy ciąg, inaczej każdy może zgadnąć klucz!"
        self._reply(
            chat_id,
            f"🔑 <b>Nowe klucze</b> ({count}) — aktywacja: <code>/aktywuj KLUCZ</code> (dostęp bezterminowy):\n\n"
            + "\n".join(f"<code>{k}</code>" for k in keys)
            + warn,
        )

    def cmd_grant(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/nadaj ID|@nick [dni] — admin nadaje dostęp (domyślnie ACCESS_DAYS; 0 = na zawsze)."""
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return
        parts = (arg or "").split()
        if not parts:
            self._reply(chat_id, "Użycie: <code>/nadaj ID_LUB_@NICK [dni]</code> — bez dni = "
                                 f"{config.ACCESS_DAYS} dni, <code>0</code> = na zawsze")
            return
        uid, target = self._resolve_user(parts[0])
        if not target:
            self._reply(chat_id, "Nie znam takiego użytkownika — musi najpierw napisać coś do bota (/start) i mieć nick w profilu.")
            return
        days = config.ACCESS_DAYS
        if len(parts) > 1 and parts[1].isdigit():
            days = int(parts[1])
        until = self.db.activate_user(uid, days=days)
        until_txt = f"do {fmt_date(until)} ({days} dni)" if until else "bezterminowo"
        self._reply(chat_id, f"✅ {self._user_label(target)} — dostęp aktywny {until_txt}.")
        fresh = self.db.get_user(uid) or target
        self._reply(uid, f"🎉 Admin aktywował Ci dostęp {until_txt}. Miłego korzystania! /nowy", reply_markup=self._menu(fresh))

    def cmd_revoke(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/odbierz ID|@nick — admin wyłącza dostęp użytkownikowi."""
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return
        parts = (arg or "").split()
        if not parts:
            self._reply(chat_id, "Użycie: <code>/odbierz ID_LUB_@NICK</code>")
            return
        uid, target = self._resolve_user(parts[0])
        if not target:
            self._reply(chat_id, "Nie znam takiego użytkownika.")
            return
        self.db.deactivate_user(uid)
        note = " (konto admina — admin zawsze ma dostęp)" if target.get("is_admin") else ""
        self._reply(chat_id, f"⛔️ Odebrano dostęp: {self._user_label(target)}{note}")
        contact = f" Napisz: {esc(config.CONTACT)}" if config.CONTACT else ""
        self._reply(uid, f"⛔️ Twój dostęp do bota został wyłączony.{contact}")

    def cmd_payments(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/platnosci — lista oczekujących płatności z przyciskami (tylko admin)."""
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return
        pend = self.db.pending_payments()
        if not pend:
            self._reply(chat_id, "📭 Brak oczekujących płatności.")
            return
        lines = [f"💳 <b>Oczekujące płatności</b> ({len(pend)})", ""]
        rows: list[list[dict[str, str]]] = []
        for p in pend:
            uname = f"@{p['username']}" if p.get("username") else f"ID {p['tg_id']}"
            days = int(p.get("plan_days") or 0)
            rows_p = self._payment_admin_kb(int(p["id"]), days)["inline_keyboard"]
            lines.append(
                f"<b>P{p['id']}</b> · {uname} (<code>{p['tg_id']}</code>) · {esc(p.get('amount') or '')}"
                + (f" · {days} dni" if days else " · na zawsze")
                + f" · zgłoszono {ago(p.get('created_at'))}"
            )
            rows.extend(rows_p)
        self._reply(chat_id, "\n".join(lines), reply_markup=kb(*rows))

    # --------------------------------------------------- licencja: kod zgłoszenia
    def cmd_request_code(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/kod — kupujący dostaje kod zgłoszenia (VB-XXXX-XXXX) do przekazania sprzedawcy."""
        if not config.REQUIRE_LICENSE:
            self._reply(chat_id, "✅ Ten bot nie wymaga licencji — wszystko działa od razu. Wpisz /nowy, aby dodać filtr.")
            return
        if not self._server_mode():
            self._reply(
                chat_id,
                "ℹ️ Ten bot nie korzysta z serwera licencji. Aktywacja odbywa się kluczem: "
                "<code>/aktywuj KLUCZ</code>.\nNie masz klucza? Wpisz /kup.",
                reply_markup=None if self._has_access(user) else self._pay_kb(),
            )
            return
        ok, info = self._instance_state()
        if ok:
            until = int((info or {}).get("until") or 0)
            status = f"do <b>{fmt_date(until)}</b>" if until else "<b>bez terminu (na zawsze)</b>"
            self._reply(chat_id, f"✅ Licencja tego bota jest już aktywna ({status}).")
            return
        res = license_server.request_code(self.db, chat_id, user.get("username"))
        if not res.get("ok"):
            self._reply(chat_id, "❌ Nie udało się pobrać kodu zgłoszenia — serwer licencji nie odpowiada. Spróbuj za chwilę: /kod")
            return
        code = str(res.get("code") or "")
        exp = int(res.get("expires_at") or 0)
        contact = f" ({esc(config.CONTACT)})" if config.CONTACT else ""
        lines = [
            "📨 <b>Twój kod zgłoszenia</b>",
            "",
            f"<code>{esc(code)}</code>",
            "",
            f"1. Skopiuj kod i wyślij go sprzedawcy{contact}.",
            "2. Dostaniesz od niego <b>kod aktywacyjny</b> (<code>VNT-XXXX-XXXX-XXXX</code>).",
            "3. Wpisz tutaj: <code>/aktywuj VNT-XXXX-XXXX-XXXX</code>",
        ]
        if exp:
            lines += ["", f"Kod jest ważny do <b>{fmt_date(exp)}</b>. Zgubiony kod odzyskasz ponownie komendą /kod."]
        self._reply(chat_id, "\n".join(lines))

    # --------------------------------------------------- licencja: aktywacja kodu
    def cmd_activate(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not config.REQUIRE_LICENSE:
            self._reply(chat_id, "Ten bot nie wymaga aktywacji — wszystko działa od razu 🙂")
            return
        if self._server_mode():
            ok, info = self._instance_state()
            if ok:
                until = int((info or {}).get("until") or 0)
                status = f"do <b>{fmt_date(until)}</b>" if until else "<b>bez terminu (na zawsze)</b>"
                self._reply(chat_id, f"✅ Licencja tego bota jest już aktywna ({status}).")
                return
            code = license_server.normalize_activation_code(arg)
            if not code:
                self._reply(
                    chat_id,
                    "Użycie: <code>/aktywuj VNT-XXXX-XXXX-XXXX</code>\n\n"
                    "Nie masz kodu? Wyślij <code>/kod</code> — dostaniesz kod zgłoszenia do przekazania sprzedawcy.",
                    reply_markup=self._pay_kb(),
                )
                return
            self._activate_server_code(code, chat_id, user)
            return
        if license_active(user) and not user.get("is_admin"):
            self._reply(chat_id, "✅ Twoja licencja jest już aktywna.")
            return
        key = normalize_key(arg)
        if not key:
            self._reply(chat_id, "Użycie: <code>/aktywuj TWOJ-KLUCZ</code>\n\nNie masz klucza? Zobacz /kup", reply_markup=self._pay_kb())
            return
        info = verify_key(key, config.LICENSE_SECRET)
        if info is None:
            self._reply(chat_id, "❌ Nieprawidłowy klucz. Sprawdź, czy przepisałeś go w całości, i spróbuj ponownie: <code>/aktywuj KLUCZ</code>")
            return
        self.db.activate_user(chat_id, key, days=0)
        log.info("User %s activated a licence key", chat_id)
        fresh = self.db.get_user(chat_id) or user
        self._reply(chat_id, "🎉 Licencja aktywna! Możesz tworzyć filtry: /nowy", reply_markup=self._menu(fresh))

    @staticmethod
    def _server_error_text(res: dict[str, Any]) -> str:
        err = str(res.get("error") or "server")
        msgs = {
            "used": "❌ Ten kod został już wykorzystany. Każdy kod jest jednorazowy — poproś sprzedawcę o nowy.",
            "wrong_instance": "❌ Ten kod wydano dla innej instalacji bota. Wyślij tutaj <code>/kod</code> i poproś o kod dla tego bota.",
            "wrong_user": "❌ Ten kod wydano dla innego konta Telegram. Kod musi wpisać konto, które wysłało <code>/kod</code>.",
            "expired": "❌ Ten kod wygasł. Wyślij <code>/kod</code> i poproś sprzedawcę o nowy.",
            "blocked": "⛔️ Ta instalacja bota jest zablokowana (zbyt wiele błędnych kodów albo decyzja sprzedawcy). Napisz do sprzedawcy.",
            "bad_code": "❌ Nieprawidłowy kod. Sprawdź, czy przepisałeś cały kod <code>VNT-XXXX-XXXX-XXXX</code>.",
            "network": "❌ Nie mogę połączyć się z serwerem licencji. Sprawdź internet i spróbuj za chwilę.",
            "bad_token": "❌ Serwer przysłał nieprawidłowy token licencji. Spróbuj ponownie za chwilę.",
            "token_key": "❌ Serwer licencji nie ma ustawionego klucza podpisującego (TOKEN_KEY). Zgłoś to sprzedawcy.",
        }
        out = msgs.get(err, f"❌ Nie udało się aktywować kodu (błąd: {esc(err)}).")
        left = res.get("attempts_left")
        if left is not None and err in ("bad_code", "wrong_instance", "wrong_user"):
            out += f"\nPozostało prób: <b>{int(left)}</b>."
        return out

    def _activate_server_code(self, code: str, chat_id: int, user: dict[str, Any]) -> None:
        res = license_server.activate(self.db, code, chat_id, user.get("username"))
        if not res.get("ok"):
            self._reply(chat_id, self._server_error_text(res))
            return
        payload = res.get("payload") or {}
        until = int(payload.get("until") or res.get("until") or 0)
        days = int(payload.get("days") or res.get("days") or 0)
        if until:
            what = f"Licencja aktywna do <b>{fmt_date(until)}</b>" + (f" ({days} dni)." if days else ".")
        else:
            what = "Licencja aktywna <b>bezterminowo (na zawsze)</b>."
        log.info("Instance %s licensed by user %s (days=%s, until=%s)", license_server.instance_id(self.db)[:8], chat_id, days, until)
        fresh = self.db.get_user(chat_id) or user
        self._reply(chat_id, f"🎉 <b>Licencja aktywna!</b> {what}\n\nMożesz tworzyć filtry: /nowy", reply_markup=self._menu(fresh))

    # --------------------------------------------------- licencja: narzędzia sprzedawcy
    def _require_license_admin(self, chat_id: int, user: dict[str, Any]) -> bool:
        if not user.get("is_admin"):
            self._reply(chat_id, "Brak dostępu.")
            return False
        if not self._server_mode():
            self._reply(chat_id, "Serwer licencji nie jest skonfigurowany (<code>LICENSE_SERVER_URL</code>). Klucze offline: /klucz.")
            return False
        if not license_server.admin_configured():
            self._reply(chat_id, "Brak <code>LICENSE_ADMIN_TOKEN</code> w .env — bez niego bot nie może wydawać kodów przez serwer.")
            return False
        return True

    def cmd_issue(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/wydaj VB-XXXX-XXXX [dni] (admin) — kod aktywacyjny VNT-... dla zgłoszenia kupującego."""
        if not self._require_license_admin(chat_id, user):
            return
        parts = (arg or "").split()
        if not parts:
            self._reply(
                chat_id,
                f"Użycie: <code>/wydaj VB-XXXX-XXXX [dni]</code>\n\n"
                f"Bez liczby dni = <b>{config.ACCESS_DAYS} dni</b> (plan miesięczny), <code>0</code> = <b>na zawsze</b> (plan dożywotni).\n"
                "Kod zgłoszenia (VB-...) dostaje kupujący w bocie komendą /kod.",
            )
            return
        req = license_server.normalize_request_code(parts[0])
        if not req:
            self._reply(chat_id, "❌ Zły kod zgłoszenia. Format: <code>VB-XXXX-XXXX</code>.")
            return
        days = int(config.ACCESS_DAYS)
        if len(parts) > 1 and parts[1].isdigit():
            days = max(0, int(parts[1]))
        res = license_server.admin_issue(req, days)
        if not res.get("ok"):
            err = str(res.get("error") or "server")
            msg = {
                "bad_request": "❌ Nie znam takiego kodu zgłoszenia (może wygasł — kupujący niech wyśle /kod ponownie).",
                "expired": "❌ Kod zgłoszenia wygasł — kupujący niech wyśle /kod ponownie.",
                "bad_request_code": "❌ Zły kod zgłoszenia. Format: <code>VB-XXXX-XXXX</code>.",
                "network": "❌ Brak połączenia z serwerem licencji.",
            }.get(err, f"❌ Błąd serwera: {esc(err)}")
            self._reply(chat_id, msg)
            return
        code = str(res.get("code") or "")
        who = f"@{esc(res.get('username'))}" if res.get("username") else f"ID <code>{esc(res.get('tg_id'))}</code>"
        what = f"<b>{days} dni</b>" if days > 0 else "<b>bezterminowo (na zawsze)</b>"
        exp = int(res.get("expires_at") or 0)
        lines = [
            f"🔑 <b>Kod aktywacyjny</b> dla {who}",
            "",
            f"<code>{esc(code)}</code>",
            "",
            f"Plan: {what}" + (f" · kod ważny do {fmt_date(exp)}" if exp else ""),
            "",
            "Wyślij ten kod kupującemu — wpisze go w bocie: "
            f"<code>/aktywuj {esc(code)}</code>",
            "Kod jest <b>jednorazowy</b> i działa tylko w instalacji bota, z której przyszło zgłoszenie.",
        ]
        self._reply(chat_id, "\n".join(lines))

    def cmd_licences(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        """/licencje (admin) — licencje i zgłoszenia z serwera."""
        if not self._require_license_admin(chat_id, user):
            return
        data = license_server.admin_list()
        if not data.get("ok"):
            self._reply(chat_id, "❌ Nie udało się pobrać listy z serwera licencji.")
            return
        lic = data.get("lic") or {}
        req = data.get("req") or {}
        revoked = data.get("revoked") or {}
        blocked = data.get("blocked") or {}
        now_ts = int(time.time())
        lines = [f"📋 <b>Licencje (serwer)</b> — aktywne: {len(lic)} · zgłoszenia: {len(req)} · wycofane: {len(revoked)} · zablokowane: {len(blocked)}", ""]
        if lic:
            lines.append("<b>Aktywne licencje</b>")
            for inst, rec in sorted(lic.items(), key=lambda kv: int((kv[1] or {}).get("activated_ts") or 0), reverse=True)[:30]:
                until = int(rec.get("until") or 0)
                left = f"do {fmt_date(until)}" if until else "na zawsze"
                state = ""
                if inst in revoked:
                    state = " · ⛔️ WYCOFANA"
                elif inst in blocked:
                    state = " · ⛔️ ZABLOKOWANA"
                elif until and until <= now_ts:
                    state = " · ⌛️ WYGASŁA"
                uname = f"@{esc(rec.get('username'))}" if rec.get("username") else f"ID {rec.get('tg_id')}"
                days = int(rec.get("days") or 0)
                lines.append(f"• <code>{inst}</code>\n  {uname} · {left}" + (f" ({days} dni)" if days else "") + state)
            lines.append("")
        if req:
            lines.append("<b>Zgłoszenia (kody VB-...)</b>")
            items = sorted(req.items(), key=lambda kv: int((kv[1] or {}).get("created_ts") or 0), reverse=True)[:30]
            for code, rec in items:
                exp = int(rec.get("expires_ts") or 0)
                uname = f"@{esc(rec.get('username'))}" if rec.get("username") else f"ID {rec.get('tg_id')}"
                if exp and exp <= now_ts:
                    state = "wygasło"
                elif rec.get("issued_code"):
                    state = f"wydany kod (dzień: {int(rec.get('issued_days') or 0) or 'na zawsze'})"
                else:
                    state = "czeka na /wydaj"
                lines.append(f"• <code>{code}</code> — {uname} · {state}")
            lines.append("")
        if revoked:
            lines.append("<b>Wycofane</b>: " + ", ".join(f"<code>{esc(k)}</code>" for k in list(revoked)[:20]))
        if blocked:
            lines.append("<b>Zablokowane</b>: " + ", ".join(f"<code>{esc(k)}</code>" for k in list(blocked)[:20]))
        lines.append("\nAkcje: <code>/cofnij INSTANCE</code> · <code>/przywroc INSTANCE</code> · <code>/blokuj INSTANCE</code> · <code>/odblokuj INSTANCE</code>")
        self._reply(chat_id, "\n".join(lines).strip())

    def _license_admin_action(self, action: str, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        if not self._require_license_admin(chat_id, user):
            return
        inst = license_server.normalize_instance(arg)
        if not inst:
            cmd_name = {"revoke": "cofnij", "restore": "przywroc", "block": "blokuj", "unblock": "odblokuj"}[action]
            self._reply(chat_id, f"Użycie: <code>/{cmd_name} INSTANCE</code>\n\nINSTANCE (32 znaki hex) znajdziesz w /licencje.")
            return
        res = license_server.admin_action(action, inst)
        if not res.get("ok"):
            self._reply(chat_id, "❌ Nie udało się wykonać akcji na serwerze licencji.")
            return
        done = {
            "revoke": "⛔️ Licencja wycofana",
            "restore": "✅ Licencja przywrócona",
            "block": "⛔️ Instalacja zablokowana",
            "unblock": "✅ Instalacja odblokowana",
        }[action]
        self._reply(chat_id, f"{done}: <code>{inst}</code>")

    def cmd_license_revoke(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._license_admin_action("revoke", arg, chat_id, user)

    def cmd_license_restore(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._license_admin_action("restore", arg, chat_id, user)

    def cmd_license_block(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._license_admin_action("block", arg, chat_id, user)

    def cmd_license_unblock(self, arg: str, chat_id: int, user: dict[str, Any]) -> None:
        self._license_admin_action("unblock", arg, chat_id, user)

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
            f"Płatności: oczekujące {s['pending_payments']}, opłacone {s['paid_payments']}\n"
            f"Przerwa Vinted: {int(cooldown)} s\n"
            f"Minimalny odstęp zapytań: {config.MIN_REQUEST_GAP:.0f} s\n\n"
            "Płatny dostęp: /platnosci · /klucz [ile] [notatka] · /nadaj ID [dni] · /odbierz ID\n"
            "Licencje serwerowe: /wydaj VB-XXXX-XXXX [dni] · /licencje · /cofnij INSTANCE · /przywroc INSTANCE",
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
                self._reply(chat_id, HELP_TEXT, reply_markup=self._menu(user))
            elif data == "menu:settings":
                self.cmd_settings("", chat_id, user)
            elif data == "menu:pause":
                self.cmd_stop("", chat_id, user)
            elif data == "menu:resume":
                self.cmd_resume("", chat_id, user)
            elif data in ("menu:activate", "menu:buy", "pay:info"):
                self.cmd_buy("", chat_id, user)
            elif data.startswith("pay:plan:"):
                ack = self._plan_message(chat_id, user, data.split(":", 2)[2])
            elif data == "pay:paid":
                # stary przycisk bez wybranego planu — pokaz wybor planu zamiast zgadywac
                self._reply(chat_id, self._activation_text(chat_id, user), reply_markup=self._pay_kb())
                ack = "Wybierz plan"
            elif data.startswith("pay:paid:"):
                ack = self._payment_request(chat_id, user, data.split(":", 2)[2])
            elif data == "pay:req":
                self.cmd_request_code("", chat_id, user)
                ack = "Kod zgłoszenia"
            elif data == "pay:key":
                if self._server_mode():
                    self._reply(
                        chat_id,
                        "🔑 Masz kod od sprzedawcy? Wyślij: <code>/aktywuj VNT-XXXX-XXXX-XXXX</code>\n\n"
                        "Nie masz jeszcze kodu? Wyślij <code>/kod</code>, skopiuj kod zgłoszenia i wyślij go sprzedawcy.",
                        reply_markup=self._pay_kb(),
                    )
                    ack = "Podaj kod"
                else:
                    self._reply(chat_id, "🔑 Wyślij teraz wiadomość: <code>/aktywuj TWÓJ-KLUCZ</code>")
                    ack = "Wyślij klucz"
            elif data.startswith("pay:"):
                parts = data.split(":")
                pid = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
                ack = self._payment_decide(parts[1], pid, chat_id, user)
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
            filters = self.db.get_filters(chat_id)
            left = len(filters) - 1
            tail = f"Zostało {left} z {len(filters)} filtrów." if left else "To Twój ostatni filtr."
            self._reply(
                chat_id,
                f"🗑 Usunąć filtr #{fid} «{esc(f['name'])}»? Tego nie można cofnąć. {tail}",
                reply_markup=kb([btn("✅ Tak, usuń", f"f:delok:{fid}"), btn("❌ Nie", "menu:list")]),
            )
            return None
        if action == "delok":
            name = f["name"]
            total = len(self.db.get_filters(chat_id))
            self.db.delete_filter(fid, chat_id)
            rest = self.db.get_filters(chat_id)
            if rest:
                ids = ", ".join(f"#{x['id']}" for x in rest)
                self._reply(
                    chat_id,
                    f"✅ Filtr #{fid} «{esc(name)}» usunięty.\nZostało {len(rest)} z {total} filtrów: {ids}\n"
                    "Powiadomienia z usuniętego filtru przestały przychodzić.",
                    reply_markup=kb([btn("📋 Moje filtry", "menu:list"), btn("➕ Nowy filtr", "menu:new")]),
                )
            else:
                self._reply(
                    chat_id,
                    f"✅ Filtr #{fid} «{esc(name)}» usunięty.\nNie masz już żadnych filtrów.",
                    reply_markup=kb([btn("➕ Nowy filtr", "menu:new")]),
                )
            return "Usunięto"
        if action == "test":
            self.cmd_test(str(fid), chat_id, user)
            return None
        return "Nieznana akcja"
