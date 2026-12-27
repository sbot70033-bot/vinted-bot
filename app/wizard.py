"""Conversational wizard that builds an alert filter step by step (/nowy)."""
from __future__ import annotations

import logging
import re
from typing import Any

from . import config, vinted

log = logging.getLogger(__name__)

STEPS = ("query", "catalog", "price", "sizes", "condition", "domain", "interval", "confirm")
TOTAL = len(STEPS) - 1  # number of questions
SKIP_WORDS = {"pomin", "skip", "-", "brak", "dowolny", "dowolna", "wszystko", "all", "any"}

DOMAIN_BUTTONS = [
    ("PL", "🇵🇱 PL"),
    ("DE", "🇩🇪 DE"),
    ("FR", "🇫🇷 FR"),
    ("UK", "🇬🇧 UK"),
    ("IT", "🇮🇹 IT"),
    ("ES", "🇪🇸 ES"),
    ("NL", "🇳🇱 NL"),
    ("CZ", "🇨🇿 CZ"),
    ("SK", "🇸🇰 SK"),
    ("LT", "🇱🇹 LT"),
    ("COM", "🌍 COM"),
]
INTERVAL_BUTTONS = [(60, "60 s"), (120, "2 min"), (300, "5 min"), (600, "10 min"), (900, "15 min")]


def esc(text: Any) -> str:
    import html

    return html.escape(str(text if text is not None else ""), quote=False)


def btn(text: str, data: str) -> dict[str, str]:
    return {"text": text, "callback_data": data}


def kb(*rows: list[dict[str, str]]) -> dict[str, Any]:
    return {"inline_keyboard": [list(r) for r in rows if r]}


def is_skip(text: str) -> bool:
    t = vinted.fold(text).lstrip("/")
    return t in SKIP_WORDS


def parse_price_range(text: str) -> tuple[float | None, float | None]:
    """'20-80' -> (20.0, 80.0); '-80' -> (None, 80.0); '20-' -> (20.0, None). Raises ValueError."""
    t = (text or "").strip().lower().replace("zł", "").replace("zl", "")
    t = t.replace(" ", "").replace(",", ".").replace("–", "-").replace("—", "-")
    m = re.fullmatch(r"(\d+(?:\.\d{1,2})?)?-(\d+(?:\.\d{1,2})?)?", t)
    if not m or (m.group(1) is None and m.group(2) is None):
        raise ValueError("bad price range")
    lo = float(m.group(1)) if m.group(1) else None
    hi = float(m.group(2)) if m.group(2) else None
    if lo is not None and hi is not None and lo > hi:
        raise ValueError("price from > price to")
    return lo, hi


class Wizard:
    def __init__(self, db, tg, notifier):
        self.db = db
        self.tg = tg
        self.notifier = notifier

    # ------------------------------------------------------------ entry points
    def start(self, chat_id: int) -> None:
        self.db.set_wizard(chat_id, "query", {})
        text, markup = self._question("query", {})
        self.notifier.send_text(chat_id, text, reply_markup=markup)

    def cancel(self, chat_id: int) -> bool:
        if not self.db.get_wizard(chat_id):
            return False
        self.db.clear_wizard(chat_id)
        return True

    # ---------------------------------------------------------------- questions
    def _question(self, step: str, data: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        n = STEPS.index(step) + 1
        if step == "query":
            return (
                f"🔍 <b>Nowy filtr</b> — krok {n}/{TOTAL}\n\n"
                "Czego szukać? Wpisz frazę, np. <code>nike bluza</code>.\n\n"
                "<i>/pomiń</i> — bez frazy (przydatne, gdy wybierzesz kategorię)\n"
                "<i>/anuluj</i> — przerwij",
                None,
            )
        if step == "catalog":
            return (
                f"📂 Krok {n}/{TOTAL} — kategoria.\n\n"
                "Wpisz nazwę kategorii (np. <code>bluzy</code>, <code>buty męskie</code>) albo jej ID.\n"
                "Podpowiedź: <code>/katalog nazwa</code> — pokaże pasujące kategorie z ID.\n\n"
                "<i>/pomiń</i> — cały Vinted",
                None,
            )
        if step == "price":
            return (
                f"💰 Krok {n}/{TOTAL} — cena w zł.\n\n"
                "Format: <code>20-80</code> (od 20 do 80), <code>-80</code> (do 80), <code>20-</code> (od 20).\n\n"
                "<i>/pomiń</i> — bez limitu ceny",
                None,
            )
        if step == "sizes":
            return (
                f"📏 Krok {n}/{TOTAL} — rozmiar.\n\n"
                "Można kilka po przecinku, np. <code>M, L</code> lub <code>38, 39</code>.\n"
                "Dopasowuję po rozmiarze podanym w ofercie (np. <code>M</code>, <code>S/M</code>, <code>38</code>, <code>158 cm</code>).\n"
                "Zaawansowane: <code>id:208</code> wymusza filtr rozmiaru po stronie Vinted.\n\n"
                "<i>/pomiń</i> — każdy rozmiar",
                None,
            )
        if step == "condition":
            return (
                f"🏷 Krok {n}/{TOTAL} — stan.\n\n"
                "Dostępne: <code>nowy z metką</code>, <code>nowy bez metki</code>, <code>bardzo dobry</code>, "
                "<code>dobry</code>, <code>zadowalający</code>.\n"
                "Można kilka, np. <code>bardzo dobry, nowy bez metki</code>.\n\n"
                "<i>/pomiń</i> — każdy stan",
                None,
            )
        if step == "domain":
            return (
                f"🌍 Krok {n}/{TOTAL} — który serwis Vinted?\n\nWybierz przyciskiem (domyślnie PL).",
                self._domain_keyboard(),
            )
        if step == "interval":
            return (
                f"⏱ Krok {n}/{TOTAL} — jak często sprawdzać ten filtr?\n\n"
                "Im częściej, tym więcej zapytań do Vinted (wspólny limit bezpieczeństwa dla wszystkich filtrów).",
                self._interval_keyboard(),
            )
        return self._confirm_view(data)

    def _domain_keyboard(self) -> dict[str, Any]:
        buttons = [btn(label, f"wiz:domain:{cc}") for cc, label in DOMAIN_BUTTONS]
        rows = [buttons[i : i + 4] for i in range(0, len(buttons), 4)]
        rows.append([btn("✅ Pomiń (PL)", "wiz:domain:PL"), btn("❌ Anuluj", "wiz:cancel")])
        return kb(*rows)

    def _interval_keyboard(self) -> dict[str, Any]:
        buttons = [btn(label, f"wiz:interval:{sec}") for sec, label in INTERVAL_BUTTONS]
        rows = [buttons[i : i + 3] for i in range(0, len(buttons), 3)]
        rows.append([btn("❌ Anuluj", "wiz:cancel")])
        return kb(*rows)

    def _confirm_view(self, data: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
        lines = ["📋 <b>Podsumowanie filtru</b>", ""]
        lines.append(f"🔎 Fraza: <code>{esc(data['search_text'])}</code>" if data.get("search_text") else "🔎 Fraza: <i>dowolna</i>")
        if data.get("catalog_ids"):
            lines.append(f"📂 Kategoria: {esc(data.get('catalog_title') or ('ID ' + str(data['catalog_ids'][0])))}")
        else:
            lines.append("📂 Kategoria: <i>cały Vinted</i>")
        pf, pt = data.get("price_from"), data.get("price_to")
        if pf is not None or pt is not None:
            lo = vinted.fmt_money(pf) if pf is not None else "0"
            hi = vinted.fmt_money(pt) if pt is not None else "∞"
            lines.append(f"💰 Cena: {lo}–{hi} zł")
        else:
            lines.append("💰 Cena: <i>bez limitu</i>")
        if data.get("sizes_text"):
            extra = []
            if data.get("size_ids"):
                extra.append("Vinted ID: " + ", ".join(str(x) for x in data["size_ids"]))
                if data.get("sizes_raw"):
                    extra.append("pominięte (Vinted ma pierwszeństwo): " + ", ".join(data["sizes_raw"]))
            elif data.get("sizes_raw"):
                extra.append("lokalnie: " + ", ".join(data["sizes_raw"]))
            lines.append(f"📏 Rozmiar: {esc(data['sizes_text'])}" + (f"  <i>({esc('; '.join(extra))})</i>" if extra else ""))
        else:
            lines.append("📏 Rozmiar: <i>każdy</i>")
        if data.get("conditions"):
            lines.append("🏷 Stan: " + esc(", ".join(data["conditions"])))
        else:
            lines.append("🏷 Stan: <i>każdy</i>")
        cc = data.get("domain_cc") or vinted.DOMAIN_LABELS.get(data.get("domain") or vinted.DEFAULT_DOMAIN, "PL")
        lines.append(f"🌍 Serwis: {esc(cc)} ({esc(data.get('domain') or vinted.DEFAULT_DOMAIN)})")
        interval = data.get("interval") or config.DEFAULT_INTERVAL
        lines.append(f"⏱ Sprawdzanie: co {interval} s")
        lines.append("")
        lines.append("Zapisać filtr?")
        markup = kb([btn("✅ Zapisz", "wiz:save")], [btn("✏️ Od nowa", "wiz:restart"), btn("❌ Anuluj", "wiz:cancel")])
        return "\n".join(lines), markup

    # ------------------------------------------------------------------ helpers
    def _goto(self, chat_id: int, step: str, data: dict[str, Any]) -> None:
        self.db.set_wizard(chat_id, step, data)
        text, markup = self._question(step, data)
        self.notifier.send_text(chat_id, text, reply_markup=markup)

    @staticmethod
    def _auto_name(data: dict[str, Any]) -> str:
        if data.get("search_text"):
            name = str(data["search_text"])
        elif data.get("catalog_title"):
            name = str(data["catalog_title"]).split(" > ")[-1]
        else:
            name = "Filtr"
        return name[:60]

    # ---------------------------------------------------------------- text input
    def handle_text(self, chat_id: int, text: str, user: dict[str, Any]) -> bool:
        state = self.db.get_wizard(chat_id)
        if not state:
            return False
        step = state["step"]
        data = state["data"]
        text = (text or "").strip()

        if step == "query":
            if is_skip(text):
                data["search_text"] = ""
            else:
                if len(text) < 2:
                    self.notifier.send_text(chat_id, "❌ Fraza musi mieć min. 2 znaki. Wpisz frazę albo <i>/pomiń</i>.")
                    return True
                data["search_text"] = text[:100]
            self._goto(chat_id, "catalog", data)
            return True

        if step == "catalog":
            if is_skip(text):
                data.pop("catalog_ids", None)
                data.pop("catalog_title", None)
                self._goto(chat_id, "price", data)
                return True
            if text.lstrip("#").isdigit():
                cid = int(text.lstrip("#"))
                title = self.db.get_catalog_title(cid) or f"ID {cid}"
                data["catalog_ids"] = [cid]
                data["catalog_title"] = title
                self._goto(chat_id, "price", data)
                return True
            matches = self.db.search_catalogs(text, limit=8)
            if not matches:
                self.notifier.send_text(
                    chat_id,
                    "🤷 Nie znalazłem takiej kategorii w bazie.\n\n"
                    "Wpisz inne słowo, użyj <code>/katalog nazwa</code> albo podaj ID kategorii. "
                    "Możesz też wysłać <i>/pomiń</i>.",
                )
                return True
            exact = [m for m in matches if vinted.fold(m["title"]) == vinted.fold(text)]
            if len(exact) == 1:
                m = exact[0]
                data["catalog_ids"] = [int(m["id"])]
                data["catalog_title"] = m["path"]
                self._goto(chat_id, "price", data)
                return True
            lines = ["🔎 Pasujące kategorie — wpisz ID wybranej:", ""]
            for m in matches[:8]:
                lines.append(f"<code>{m['id']}</code> — {esc(m['path'])}")
            lines.append("\n<i>/pomiń</i> — cały Vinted")
            self.notifier.send_text(chat_id, "\n".join(lines))
            return True

        if step == "price":
            if is_skip(text):
                data["price_from"] = None
                data["price_to"] = None
            else:
                try:
                    lo, hi = parse_price_range(text)
                except ValueError:
                    self.notifier.send_text(
                        chat_id,
                        "❌ Nie rozumiem. Podaj zakres np. <code>20-80</code>, <code>-80</code> albo <code>20-</code>, lub <i>/pomiń</i>.",
                    )
                    return True
                data["price_from"] = lo
                data["price_to"] = hi
            self._goto(chat_id, "sizes", data)
            return True

        if step == "sizes":
            if is_skip(text):
                data["size_ids"] = []
                data["sizes_raw"] = []
                data["sizes_text"] = ""
            else:
                ids, raw = vinted.resolve_sizes(text)
                if not ids and not raw:
                    self.notifier.send_text(chat_id, "❌ Nie rozpoznałem rozmiaru. Spróbuj np. <code>M, L</code> lub <i>/pomiń</i>.")
                    return True
                data["size_ids"] = ids
                data["sizes_raw"] = raw
                data["sizes_text"] = text[:120]
            self._goto(chat_id, "condition", data)
            return True

        if step == "condition":
            if is_skip(text):
                data["conditions"] = []
            else:
                conds = vinted.resolve_conditions(text)
                if not conds:
                    self.notifier.send_text(chat_id, "❌ Nie rozpoznałem stanu. Wpisz np. <code>bardzo dobry, nowy bez metki</code> lub <i>/pomiń</i>.")
                    return True
                data["conditions"] = conds
            self._goto(chat_id, "domain", data)
            return True

        if step in ("domain", "interval"):
            self.notifier.send_text(chat_id, "Użyj przycisków powyżej 🙂 (albo /anuluj, aby przerwać).")
            return True

        if step == "confirm":
            if vinted.fold(text) in ("zapisz", "tak", "ok", "save"):
                self.save(chat_id, user)
            else:
                self.notifier.send_text(chat_id, "Użyj przycisków: ✅ Zapisz / ✏️ Od nowa / ❌ Anuluj.")
            return True

        return True

    # -------------------------------------------------------------- callbacks
    def handle_callback(self, chat_id: int, data_str: str, user: dict[str, Any]) -> bool:
        if not data_str.startswith("wiz:"):
            return False
        state = self.db.get_wizard(chat_id)
        if not state:
            self.notifier.send_text(chat_id, "Ta sesja wygasła — zacznij od nowa: /nowy")
            return True
        parts = data_str.split(":")
        action = parts[1] if len(parts) > 1 else ""
        step = state["step"]
        data = state["data"]

        if action == "cancel":
            self.db.clear_wizard(chat_id)
            self.notifier.send_text(chat_id, "❌ Tworzenie filtru przerwane. Menu: /start")
            return True
        if action == "restart":
            self.db.set_wizard(chat_id, "query", {})
            text, markup = self._question("query", {})
            self.notifier.send_text(chat_id, text, reply_markup=markup)
            return True
        if action == "save":
            self.save(chat_id, user)
            return True
        if action == "domain" and step == "domain" and len(parts) > 2:
            cc = parts[2].upper()
            domain = vinted.DOMAINS.get(cc, vinted.DEFAULT_DOMAIN)
            data["domain"] = domain
            data["domain_cc"] = cc if cc in vinted.DOMAINS else "PL"
            self._goto(chat_id, "interval", data)
            return True
        if action == "interval" and step == "interval" and len(parts) > 2:
            try:
                sec = max(config.MIN_INTERVAL, int(parts[2]))
            except ValueError:
                sec = config.DEFAULT_INTERVAL
            data["interval"] = sec
            self._goto(chat_id, "confirm", data)
            return True
        self.notifier.send_text(chat_id, "Ta opcja nie pasuje do bieżącego kroku. Wpisz /anuluj i zacznij od nowa (/nowy).")
        return True

    # ------------------------------------------------------------------- save
    def save(self, chat_id: int, user: dict[str, Any]) -> None:
        state = self.db.get_wizard(chat_id)
        if not state or state["step"] != "confirm":
            self.notifier.send_text(chat_id, "Sesja wygasła — zacznij od nowa: /nowy")
            return
        data = state["data"]
        data.setdefault("order_by", "newest_first")
        data["name"] = data.get("name") or self._auto_name(data)
        fid = self.db.create_filter(chat_id, data)
        self.db.clear_wizard(chat_id)
        interval = data.get("interval") or config.DEFAULT_INTERVAL
        self.notifier.send_text(
            chat_id,
            f"✅ <b>Filtr #{fid} zapisany</b> — «{esc(data['name'])}» (co {interval} s).\n\n"
            "Pierwsze sprawdzenie odbędzie się w ciągu kilku minut. Przy pierwszym przebiegu zapamiętuję istniejące oferty, "
            "żeby nie zasypać Cię starymi — od następnego powiadamiam tylko o nowych. 🚀\n\n"
            "Zarządzaj: /filtry",
        )
