"""Offline simulation of a full Telegram conversation (commands, wizard, callbacks)
against fake Telegram API and fake Vinted client. Run: python tests/test_chat.py
"""
from __future__ import annotations

import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as app_config  # noqa: E402
from app import license as lic  # noqa: E402
from app import license_server as ls  # noqa: E402
from app.db import DB, license_active  # noqa: E402
from app.notifier import Notifier  # noqa: E402
from app.scanner import Scanner  # noqa: E402
from app.telegram_bot import Bot  # noqa: E402
from app.vinted import SearchResult  # noqa: E402


class FakeTG:
    def __init__(self):
        self.sent: list[dict] = []
        self.callbacks: list[tuple] = []

    def send_message(self, chat_id, text, reply_markup=None, disable_preview=True):
        self.sent.append({"chat_id": chat_id, "text": text, "markup": reply_markup})
        return {"message_id": len(self.sent)}

    def send_photo(self, chat_id, photo, caption, reply_markup=None):
        self.sent.append({"chat_id": chat_id, "text": caption, "markup": reply_markup, "photo": photo})
        return {"message_id": len(self.sent)}

    def answer_callback_query(self, callback_query_id, text=None, show_alert=False):
        self.callbacks.append((callback_query_id, text))

    def call(self, method, params=None, timeout=35):
        return {"username": "fake_bot"}

    def get_updates(self, offset, timeout=25):
        return []

    # helpers
    def last(self) -> dict:
        return self.sent[-1]

    def all_text(self) -> str:
        return "\n".join(m["text"] for m in self.sent)


class _Limiter:
    min_gap = 0.0

    def wait(self):
        pass


class FakeClient:
    def __init__(self, items):
        self.items = list(items)
        self.limiter = _Limiter()

    def search(self, domain, params):
        return SearchResult(items=list(self.items), pagination={}, catalogs=[])


def make_item(i, size="M", condition="Bardzo dobry", price=50.0):
    return {
        "id": i,
        "title": f"Nike testowa bluza {i}",
        "url": f"https://www.vinted.pl/items/{i}",
        "price": price,
        "currency": "PLN",
        "total_price": price + 5,
        "photo": "https://images1.vinted.net/test.webp",
        "brand": "Nike",
        "size": size,
        "condition": condition,
        "promoted": False,
        "label": "",
    }


def msg(chat_id, text, uid=None):
    uid = chat_id if uid is None else uid
    return {"message": {"chat": {"id": chat_id}, "from": {"id": uid, "username": "tester", "first_name": "Tester"}, "text": text}}


def cb(chat_id, data, uid=None):
    uid = chat_id if uid is None else uid
    return {"callback_query": {"id": "cq1", "data": data, "from": {"id": uid}, "message": {"chat": {"id": chat_id}}}}


def make_bot(tmp: Path, items=None, require_license: bool = False):
    db = DB(tmp / "t.db", require_license=require_license)
    tg = FakeTG()
    notifier = Notifier(tg)
    scanner = Scanner(db, FakeClient(items or []), notifier)
    bot = Bot(db, tg, notifier, scanner)
    return bot, db, tg, scanner


def test_full_chat_flow():
    with tempfile.TemporaryDirectory() as tmp:
        bot, db, tg, sc = make_bot(Path(tmp), [make_item(1), make_item(2, size="38")])

        bot._dispatch(msg(111, "/start"))
        assert "Cześć" in tg.last()["text"] and tg.last()["markup"]
        assert tg.last()["markup"]["inline_keyboard"]

        bot._dispatch(cb(111, "menu:new"))
        assert "Czego szukać" in tg.last()["text"]
        bot._dispatch(msg(111, "nike bluza"))
        assert "kategoria" in tg.last()["text"].lower()
        bot._dispatch(msg(111, "/pomiń"))
        assert "cena" in tg.last()["text"].lower()
        bot._dispatch(msg(111, "abc"))  # invalid price keeps the step
        assert "Nie rozumiem" in tg.last()["text"]
        bot._dispatch(msg(111, "20-80"))
        assert "rozmiar" in tg.last()["text"].lower()
        bot._dispatch(msg(111, "M, 38"))
        assert "stan" in tg.last()["text"].lower()
        bot._dispatch(msg(111, "bardzo dobry, nowy bez metki"))
        assert "serwis" in tg.last()["text"].lower() and tg.last()["markup"]
        bot._dispatch(cb(111, "wiz:domain:PL"))
        assert "jak często" in tg.last()["text"].lower()
        bot._dispatch(cb(111, "wiz:interval:60"))
        assert "Podsumowanie" in tg.last()["text"] and "20–80 zł" in tg.last()["text"]
        bot._dispatch(cb(111, "wiz:save"))
        assert "zapisany" in tg.last()["text"]

        filters = db.get_filters(111)
        assert len(filters) == 1
        f = filters[0]
        assert f["name"] == "nike bluza"
        assert f["search_text"] == "nike bluza"
        assert f["price_from"] == 20.0 and f["price_to"] == 80.0
        assert f["sizes_text"] == "M, 38"
        assert f["size_ids"] == "[]" and f["sizes_raw"] == '["M", "38"]'
        assert f["conditions"] == '["Bardzo dobry", "Nowy bez metki"]'
        assert f["domain"] == "www.vinted.pl" and f["interval"] == 60
        assert db.get_wizard(111) is None

        # /filtry card + buttons
        bot._dispatch(msg(111, "/filtry"))
        card = tg.last()
        assert "#1" in card["text"] and "nike bluza" in card["text"] and "20–80 zł" in card["text"]
        datas = [b["callback_data"] for row in card["markup"]["inline_keyboard"] for b in row]
        assert "f:test:1" in datas and "f:pause:1" in datas and "f:del:1" in datas

        # /test runs in a worker thread -> sends sample items without marking them seen
        before = len(tg.sent)
        bot._dispatch(cb(111, "f:test:1"))
        for _ in range(50):
            if len(tg.sent) >= before + 3:
                break
            time.sleep(0.05)
        new_texts = [m["text"] for m in tg.sent[before:]]
        assert any("Test filtru #1" in t for t in new_texts), new_texts
        assert sum("Nike testowa bluza" in t for t in new_texts) == 2, new_texts  # M + 38 both pass local filter
        assert db.seen_count(1) == 0

        # pause / resume / delete
        bot._dispatch(cb(111, "f:pause:1"))
        assert db.get_filter(1)["active"] == 0
        bot._dispatch(cb(111, "f:resume:1"))
        assert db.get_filter(1)["active"] == 1
        bot._dispatch(cb(111, "f:del:1"))
        assert "Usunąć filtr #1" in tg.last()["text"]
        bot._dispatch(cb(111, "f:delok:1"))
        assert db.get_filter(1) is None

        # settings + status + help + unknown text/command
        bot._dispatch(msg(111, "/ustawienia"))
        assert "Ustawienia" in tg.last()["text"]
        bot._dispatch(cb(111, "set:interval:300"))
        assert db.get_user(111)["interval"] == 300
        bot._dispatch(msg(111, "/status"))
        assert "Status" in tg.last()["text"] and "300" in tg.last()["text"]
        bot._dispatch(msg(111, "/pomoc"))
        assert "Pomoc" in tg.last()["text"]
        bot._dispatch(msg(111, "/cosdziwnego"))
        assert "Nie znam tej komendy" in tg.last()["text"]
        bot._dispatch(msg(111, "random text"))
        assert "Nie wiem" in tg.last()["text"]
        bot._dispatch(msg(111, "/stop"))
        assert db.get_user(111)["active"] == 0
        bot._dispatch(msg(111, "/wznow"))
        assert db.get_user(111)["active"] == 1
        bot._dispatch(msg(111, "/test 99"))
        assert "Nie znalazłem" in tg.last()["text"]
        bot._dispatch(msg(111, "/test"))
        assert "/test ID_FILTRU" in tg.last()["text"]


def test_wizard_catalog_by_name_and_cancel():
    with tempfile.TemporaryDirectory() as tmp:
        bot, db, tg, sc = make_bot(Path(tmp))
        db.upsert_catalogs(
            "www.vinted.pl",
            [
                {"id": 4, "title": "Bluzy", "path": "Kobiety > Ubrania > Bluzy", "parent_id": 1, "depth": 3},
                {"id": 5, "title": "Bluzy męskie", "path": "Mężczyźni > Ubrania > Bluzy męskie", "parent_id": 2, "depth": 3},
            ],
        )
        # /katalog from cache
        bot._dispatch(msg(111, "/katalog bluzy"))
        assert "4" in tg.last()["text"] and "Bluzy" in tg.last()["text"]

        bot._dispatch(msg(111, "/nowy"))
        bot._dispatch(msg(111, "pomiń"))  # query skipped
        bot._dispatch(msg(111, "bluz"))  # partial matches -> list of ids, stays on catalog step
        assert "Pasujące kategorie" in tg.last()["text"] and db.get_wizard(111)["step"] == "catalog"
        bot._dispatch(msg(111, "4"))  # numeric id -> selected
        assert db.get_wizard(111)["step"] == "price"
        bot._dispatch(msg(111, "pomiń"))  # price skipped
        bot._dispatch(msg(111, "pomiń"))  # sizes skipped
        bot._dispatch(msg(111, "pomiń"))  # condition skipped
        bot._dispatch(cb(111, "wiz:domain:DE"))
        bot._dispatch(cb(111, "wiz:interval:120"))
        summary = tg.last()["text"]
        assert "Bluzy" in summary and "DE" in summary and "www.vinted.de" in summary
        bot._dispatch(cb(111, "wiz:save"))
        f = db.get_filters(111)[0]
        assert f["name"] == "Bluzy", f["name"]
        assert f["catalog_ids"] == "[4]" and f["domain"] == "www.vinted.de" and f["interval"] == 120
        assert f["search_text"] is None and f["price_from"] is None

        # cancel via /anuluj and via callback
        bot._dispatch(cb(111, "menu:new"))
        assert db.get_wizard(111) is not None
        bot._dispatch(msg(111, "/anuluj"))
        assert db.get_wizard(111) is None and "przerwane" in tg.last()["text"]
        bot._dispatch(cb(111, "menu:new"))
        bot._dispatch(cb(111, "wiz:cancel"))
        assert db.get_wizard(111) is None


def test_license_gate():
    old = app_config.REQUIRE_LICENSE
    app_config.REQUIRE_LICENSE = True
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bot, db, tg, sc = make_bot(Path(tmp), require_license=True)
            # a brand-new user is not activated
            bot._dispatch(msg(222, "/start", uid=222))
            assert "Aktywacja" in tg.last()["text"] and "499,99 zł" in tg.last()["text"]
            assert "349,99 zł" in tg.last()["text"]
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Aktywacja" in tg.last()["text"]
            assert db.get_wizard(222) is None
            bot._dispatch(msg(222, "/aktywuj VNT-BAD-KEY", uid=222))
            assert "Nieprawidłowy klucz" in tg.last()["text"]
            key = lic.generate_key(app_config.LICENSE_SECRET, "tester")
            bot._dispatch(msg(222, f"/aktywuj {key}", uid=222))
            assert "Licencja aktywna" in tg.last()["text"]
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Czego szukać" in tg.last()["text"]
            assert db.get_user(222)["activated"] == 1
    finally:
        app_config.REQUIRE_LICENSE = old


def test_admin_command():
    old_admin = app_config.ADMIN_IDS
    app_config.ADMIN_IDS = {111}
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bot, db, tg, sc = make_bot(Path(tmp))
            bot._dispatch(msg(111, "/start"))
            bot._dispatch(msg(111, "/admin"))
            assert "Admin" in tg.last()["text"] and "Użytkownicy: 1" in tg.last()["text"]
            bot._dispatch(msg(4242, "/admin"))
            assert "Brak dostępu" in tg.last()["text"]
    finally:
        app_config.ADMIN_IDS = old_admin


def test_quick_filter_command():
    with tempfile.TemporaryDirectory() as tmp:
        bot, db, tg, sc = make_bot(Path(tmp))
        bot._dispatch(msg(111, "/f"))
        assert "Użycie" in tg.last()["text"]
        bot._dispatch(msg(111, "/f nike bluza | 20-80 | M, 38 | bardzo dobry, nowy bez metki"))
        assert "Filtr #1 zapisany" in tg.last()["text"], tg.last()["text"]
        f = db.get_filters(111)[0]
        assert f["name"] == "nike bluza" and f["search_text"] == "nike bluza"
        assert f["price_from"] == 20.0 and f["price_to"] == 80.0
        assert f["sizes_text"] == "M, 38" and f["sizes_raw"] == '["M", "38"]' and f["size_ids"] == "[]"
        assert f["conditions"] == '["Bardzo dobry", "Nowy bez metki"]'
        assert f["interval"] is None and f["domain"] == "www.vinted.pl"
        bot._dispatch(msg(111, "/f - | -80 | 38"))
        f2 = db.get_filters(111)[1]
        assert f2["search_text"] is None and f2["price_from"] is None and f2["price_to"] == 80.0
        assert f2["sizes_raw"] == '["38"]' and f2["name"] == "Filtr"
        bot._dispatch(msg(111, "/f x | abc"))
        assert "Nie rozumiem ceny" in tg.last()["text"]
        bot._dispatch(msg(111, "/f - | - | - | -"))
        assert "Pusty filtr" in tg.last()["text"]
        assert len(db.get_filters(111)) == 2
        assert db.next_due_filter(int(time.time())) is not None  # due at the next tick


def test_delete_filter_command():
    with tempfile.TemporaryDirectory() as tmp:
        bot, db, tg, sc = make_bot(Path(tmp))
        for name in ("nike bluza", "kurtka TNF", "adidas buty"):
            db.create_filter(111, {"name": name, "search_text": name})
        ids = [f["id"] for f in db.get_filters(111)]
        assert len(ids) == 3

        # /usun bez ID -> lista z przyciskami usuwania
        bot._dispatch(msg(111, "/usun"))
        txt = tg.last()["text"]
        assert "Usuwanie filtrów" in txt, txt
        datas = [b["callback_data"] for row in tg.last()["markup"]["inline_keyboard"] for b in row]
        assert all(f"f:del:{i}" in datas for i in ids), datas

        # zły numer / cudzy filtr
        bot._dispatch(msg(111, "/usun 99"))
        assert "Nie znalazłem filtru #99" in tg.last()["text"]
        bot._dispatch(msg(111, "/usun abc"))
        assert "Użycie" in tg.last()["text"]

        # /usun ID -> potwierdzenie z informacją ile zostanie
        bot._dispatch(msg(111, f"/usun {ids[1]}"))
        txt = tg.last()["text"]
        assert f"Usunąć filtr #{ids[1]}" in txt and "Zostało 2 z 3" in txt, txt
        # "Nie" nic nie usuwa
        assert len(db.get_filters(111)) == 3
        bot._dispatch(cb(111, f"f:delok:{ids[1]}"))
        rest = [f["id"] for f in db.get_filters(111)]
        assert rest == [ids[0], ids[2]], rest
        txt = tg.last()["text"]
        assert f"Filtr #{ids[1]}" in txt and "Zostało 2 z 3" in txt, txt

        # usunięcie pozostałych -> komunikat o braku filtrów
        bot._dispatch(cb(111, f"f:delok:{ids[0]}"))
        assert "Zostało 1 z 2" in tg.last()["text"]
        bot._dispatch(cb(111, f"f:delok:{ids[2]}"))
        assert "Nie masz już żadnych filtrów" in tg.last()["text"]
        assert db.get_filters(111) == []
        # cudzy filtr nie do usunięcia
        bot._dispatch(msg(222, f"/usun {ids[0]}"))
        assert "Nie masz żadnych filtrów" in tg.last()["text"]


def _btn_datas(markup: dict) -> list[str]:
    return [b.get("callback_data", "") for row in (markup or {}).get("inline_keyboard", []) for b in row]


def test_payment_flow():
    old = (
        app_config.REQUIRE_LICENSE,
        app_config.ADMIN_IDS,
        app_config.PLAN_MONTH_LABEL,
        app_config.PLAN_LIFETIME_LABEL,
        app_config.ACCESS_DAYS,
        app_config.CONTACT,
        app_config.PAYMENT_BLIK,
        app_config.PAYMENT_URL,
    )
    app_config.REQUIRE_LICENSE = True
    app_config.ADMIN_IDS = {111}
    app_config.PLAN_MONTH_LABEL = "349,99 zł / 30 dni"
    app_config.PLAN_LIFETIME_LABEL = "499,99 zł — na zawsze"
    app_config.ACCESS_DAYS = 30
    app_config.CONTACT = "@admin"
    app_config.PAYMENT_BLIK = "+48 600 000 000"
    app_config.PAYMENT_URL = ""
    try:
        with tempfile.TemporaryDirectory() as tmp:
            bot, db, tg, sc = make_bot(Path(tmp), require_license=True)
            # nowy user: /start pokazuje cennik (2 plany) z płatnością i przyciskami
            bot._dispatch(msg(222, "/start", uid=222))
            txt = tg.last()["text"]
            assert "Aktywacja" in txt and "349,99 zł / 30 dni" in txt and "499,99 zł — na zawsze" in txt, txt
            assert "+48 600 000 000" in txt and "Miesięczny" in txt and "Dożywotni" in txt, txt
            datas = _btn_datas(tg.last()["markup"])
            assert "pay:plan:month" in datas and "pay:plan:life" in datas and "pay:key" in datas, datas
            # bez dostępu nie da się dodać filtru
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Aktywacja" in tg.last()["text"] and db.get_wizard(222) is None
            bot._dispatch(msg(222, "/f nike | 20-80", uid=222))
            assert "Aktywacja" in tg.last()["text"]

            # wybór planu miesięcznego -> instrukcja płatności z kwotą i przyciskiem "Zapłaciłem"
            bot._dispatch(cb(222, "pay:plan:month", uid=222))
            txt = tg.last()["text"]
            assert "Plan: Miesięczny" in txt and "349,99 zł / 30 dni" in txt and "30 dni dostępu" in txt, txt
            assert "<code>VintedBot 222</code>" in txt and "VintedBot 222 LIFE" not in txt, txt
            assert "pay:paid:month" in _btn_datas(tg.last()["markup"])
            # wybór planu dożywotniego -> inny tytuł płatności
            bot._dispatch(cb(222, "pay:plan:life", uid=222))
            txt = tg.last()["text"]
            assert "Plan: Dożywotni" in txt and "499,99 zł — na zawsze" in txt and "bezterminowy" in txt, txt
            assert "<code>VintedBot 222 LIFE</code>" in txt, txt
            assert "pay:paid:life" in _btn_datas(tg.last()["markup"])
            # stary przycisk bez planu nie zgaduje planu — pokazuje wybór
            bot._dispatch(cb(222, "pay:paid", uid=222))
            assert "pay:plan:month" in _btn_datas(tg.last()["markup"])
            assert db.pending_payments() == []

            # "Zapłaciłem — miesięczny" -> zgłoszenie + powiadomienie admina z przyciskami
            before = len(tg.sent)
            bot._dispatch(cb(222, "pay:paid:month", uid=222))
            sent = tg.sent[before:]
            user_msgs = [m for m in sent if m["chat_id"] == 222]
            admin_msgs = [m for m in sent if m["chat_id"] == 111]
            assert any("Zgłoszenie płatności przyjęte" in m["text"] and "P1" in m["text"] and "Miesięczny" in m["text"] for m in user_msgs), user_msgs
            assert admin_msgs and "Nowa płatność P1" in admin_msgs[0]["text"] and "349,99 zł / 30 dni" in admin_msgs[0]["text"], admin_msgs
            adm_btns = _btn_datas(admin_msgs[0]["markup"])
            assert "pay:ok:1" in adm_btns and "pay:forever:1" in adm_btns and "pay:no:1" in adm_btns, adm_btns
            p1 = db.get_payment(1)
            assert p1["plan_days"] == 30 and p1["amount"] == "349,99 zł / 30 dni", p1

            # zmiana planu przed potwierdzeniem aktualizuje to samo zgłoszenie (bez duplikatu)
            bot._dispatch(cb(222, "pay:paid:life", uid=222))
            pend = db.pending_payments()
            assert len(pend) == 1 and pend[0]["id"] == 1, pend
            assert pend[0]["plan_days"] == 0 and pend[0]["amount"] == "499,99 zł — na zawsze", pend[0]
            # admin przy planie dożywotnim dostaje: Aktywuj na zawsze / +30 dni / Odrzuć
            adm_btns = _btn_datas(tg.sent[-1]["markup"])
            assert "pay:ok:1" in adm_btns and "pay:month:1" in adm_btns and "pay:no:1" in adm_btns, adm_btns
            # wracamy do miesięcznego
            bot._dispatch(cb(222, "pay:paid:month", uid=222))
            assert db.get_payment(1)["plan_days"] == 30

            # nie-admin nie może zatwierdzić
            bot._dispatch(cb(222, "pay:ok:1", uid=222))
            assert "Brak dostępu" in tg.last()["text"]
            assert not license_active(db.get_user(222))

            # admin zatwierdza plan miesięczny -> user dostaje dostęp na 30 dni i wiadomość
            bot._dispatch(cb(111, "pay:ok:1", uid=111))
            u2 = db.get_user(222)
            assert u2["activated"] == 1 and license_active(u2), u2
            left = u2["activated_until"] - int(time.time())
            assert 29 * 86400 < left <= 30 * 86400 + 5, left
            assert db.get_payment(1)["status"] == "paid"
            assert any(m["chat_id"] == 222 and "Płatność potwierdzona" in m["text"] for m in tg.sent[-3:])
            # drugie kliknięcie -> już rozpatrzone
            bot._dispatch(cb(111, "pay:ok:1", uid=111))
            assert "już rozpatrzone" in tg.last()["text"]
            # admin widzi aktywny dostęp w /kup
            bot._dispatch(msg(111, "/kup", uid=111))
            assert "dostęp jest aktywny" in tg.last()["text"].lower()

            # user z dostępem może dodać filtr
            bot._dispatch(msg(222, "/f nike bluza | 20-80", uid=222))
            assert "zapisany" in tg.last()["text"]
            fid = db.get_filters(222)[0]["id"]

            # wygaszenie dostępu -> filtr przestaje być sprawdzany, /status pokazuje wygasły
            with db.conn() as c:
                c.execute("UPDATE users SET activated_until=? WHERE tg_id=222", (int(time.time()) - 60,))
            assert not license_active(db.get_user(222))
            assert db.next_due_filter(int(time.time()) + 5) is None
            bot._dispatch(msg(222, "/status", uid=222))
            assert "wygasł" in tg.last()["text"] and "/kup" in tg.last()["text"]
            bot._dispatch(msg(222, "/filtry", uid=222))
            assert "Aktywacja" in tg.last()["text"]

            # admin: /nadaj przedłuża dostęp (dolicza do obecnego)
            bot._dispatch(msg(111, "/nadaj 222 30", uid=111))
            u2 = db.get_user(222)
            assert license_active(u2)
            assert any("dostęp aktywny" in m["text"].lower() for m in tg.sent[-2:])
            assert db.next_due_filter(int(time.time()) + 5) is not None
            # /nadaj 0 -> na zawsze
            bot._dispatch(msg(111, "/nadaj 222 0", uid=111))
            assert db.get_user(222)["activated_until"] == 0
            # /odbierz -> dostęp wyłączony
            bot._dispatch(msg(111, "/odbierz 222", uid=111))
            assert not license_active(db.get_user(222))
            assert db.next_due_filter(int(time.time()) + 5) is None
            # nie-admin nie może nadawać ani odbierać
            bot._dispatch(msg(222, "/nadaj 222 99", uid=222))
            assert "Brak dostępu" in tg.last()["text"]

            # admin: /klucz generuje prawdziwe klucze; /aktywuj je przyjmuje
            bot._dispatch(msg(111, "/klucz 2 jan", uid=111))
            keys_txt = tg.last()["text"]
            assert "Nowe klucze" in keys_txt
            import re
            keys = re.findall(r"<code>(VNT-[A-Z0-9-]+)</code>", keys_txt)
            assert len(keys) == 2, keys
            assert lic.verify_key(keys[0], app_config.LICENSE_SECRET) == "jan"
            bot._dispatch(msg(222, f"/aktywuj {keys[0]}", uid=222))
            assert "Licencja aktywna" in tg.last()["text"] and license_active(db.get_user(222))
            # /klucz tylko dla admina
            bot._dispatch(msg(222, "/klucz", uid=222))
            assert "Brak dostępu" in tg.last()["text"]

            # admin: /platnosci — płatność za plan dożywotni: lista + odrzucenie
            bot._dispatch(msg(333, "/start", uid=333))
            bot._dispatch(cb(333, "pay:paid:life", uid=333))
            p3 = db.pending_payments()[0]
            assert p3["id"] == 2 and p3["plan_days"] == 0, p3
            bot._dispatch(msg(111, "/platnosci", uid=111))
            txt = tg.last()["text"]
            assert "P2" in txt and "499,99 zł — na zawsze" in txt and "na zawsze" in txt, txt
            plat_btns = _btn_datas(tg.last()["markup"])
            assert "pay:ok:2" in plat_btns and "pay:month:2" in plat_btns and "pay:no:2" in plat_btns, plat_btns
            bot._dispatch(cb(111, "pay:no:2", uid=111))
            assert db.get_payment(2)["status"] == "rejected"
            assert not license_active(db.get_user(333))

            # plan dożywotni: admin klika "Aktywuj na zawsze" -> activated_until = 0
            bot._dispatch(msg(444, "/start", uid=444))
            bot._dispatch(cb(444, "pay:paid:life", uid=444))
            pid = db.pending_payments()[0]["id"]
            assert db.get_payment(pid)["plan_days"] == 0
            bot._dispatch(cb(111, f"pay:ok:{pid}", uid=111))
            u4 = db.get_user(444)
            assert u4["activated"] == 1 and u4["activated_until"] == 0 and license_active(u4), u4
            assert any(m["chat_id"] == 444 and "bez terminu" in m["text"].lower() for m in tg.sent[-2:])

            # plan miesięczny, ale admin daje dożywotni przyciskiem "Na zawsze"
            bot._dispatch(msg(555, "/start", uid=555))
            bot._dispatch(cb(555, "pay:paid:month", uid=555))
            pid = db.pending_payments()[0]["id"]
            bot._dispatch(cb(111, f"pay:forever:{pid}", uid=111))
            u5 = db.get_user(555)
            assert u5["activated"] == 1 and u5["activated_until"] == 0 and license_active(u5), u5

            # plan dożywotni, a admin daje tylko "+30 dni" przyciskiem pay:month
            bot._dispatch(msg(666, "/start", uid=666))
            bot._dispatch(cb(666, "pay:paid:life", uid=666))
            pid = db.pending_payments()[0]["id"]
            bot._dispatch(cb(111, f"pay:month:{pid}", uid=111))
            u6 = db.get_user(666)
            left = u6["activated_until"] - int(time.time())
            assert u6["activated"] == 1 and 29 * 86400 < left <= 30 * 86400 + 5, u6

            # /admin pokazuje płatności
            bot._dispatch(msg(111, "/admin", uid=111))
            assert "Płatności" in tg.last()["text"]
    finally:
        (
            app_config.REQUIRE_LICENSE,
            app_config.ADMIN_IDS,
            app_config.PLAN_MONTH_LABEL,
            app_config.PLAN_LIFETIME_LABEL,
            app_config.ACCESS_DAYS,
            app_config.CONTACT,
            app_config.PAYMENT_BLIK,
            app_config.PAYMENT_URL,
        ) = old


# ---------------------------------------------------------------------------
#  Licencja serwerowa: /kod -> sprzedawca /wydaj -> /aktywuj VNT-...
#  (odpowiednik chmurowego Workera z worker/vintedbot_license/worker.js w pamięci)
# ---------------------------------------------------------------------------
class FakeLicServer:
    def __init__(self, seed: bytes, admin_token: str = "sekret-admina"):
        import secrets as _secrets

        self.seed = seed
        self.admin_token = admin_token
        self.requests: dict[str, dict] = {}   # VB-... -> rekord zgłoszenia
        self.by_idx: dict[tuple[str, int], str] = {}
        self.codes: dict[str, dict] = {}      # VNT-... -> rekord kodu
        self.lic: dict[str, dict] = {}        # instance -> licencja
        self.revoked: set[str] = set()
        self.blocked: set[str] = set()
        self._secrets = _secrets

    def now(self) -> int:
        return int(time.time())

    def _rand(self, n: int) -> str:
        return "".join(self._secrets.choice(ls.ALPHABET) for _ in range(n))

    def token(self, inst: str, tg: int, days: int, until: int) -> str:
        now = self.now()
        payload = {"v": 1, "app": "vintedbot", "inst": inst, "tg": int(tg), "days": int(days), "until": int(until), "iat": now, "exp": now + 3600, "n": self._secrets.token_hex(8)}
        body = ls.b64u_encode(json.dumps(payload, separators=(",", ":")).encode())
        return body + "." + ls.b64u_encode(ls.ed25519_sign(self.seed, body.encode("ascii")))

    def post(self, path, payload, admin=False, timeout=8.0):
        if path.startswith("/api/admin/") and not admin:
            return {"ok": False, "error": "zły admin_token"}
        if path == "/api/request":
            inst, tg = payload["instance"], int(payload["tg_id"])
            code = self.by_idx.get((inst, tg))
            rec = self.requests.get(code) if code else None
            if not rec or rec["expires_ts"] <= self.now():
                code = f"VB-{self._rand(4)}-{self._rand(4)}"
                rec = {"instance": inst, "tg_id": tg, "username": payload.get("username") or "", "expires_ts": self.now() + 7 * 86400, "issued_code": ""}
                self.requests[code] = rec
                self.by_idx[(inst, tg)] = code
            return {"ok": True, "code": code, "expires_at": rec["expires_ts"], "issued": bool(rec["issued_code"])}
        if path == "/api/activate":
            inst, tg = payload["instance"], int(payload["tg_id"])
            code = ls.normalize_activation_code(payload.get("code"))
            if inst in self.blocked:
                return {"ok": False, "error": "blocked", "attempts_left": 0}
            rec = self.codes.get(code)
            if not rec:
                return {"ok": False, "error": "bad_code", "attempts_left": 9}
            if rec.get("used_ts"):
                return {"ok": False, "error": "used", "used_at": rec["used_at"]}
            if rec["expires_ts"] <= self.now():
                return {"ok": False, "error": "expired"}
            if rec["instance"] != inst:
                return {"ok": False, "error": "wrong_instance", "attempts_left": 9}
            if int(rec["tg_id"]) != tg:
                return {"ok": False, "error": "wrong_user", "attempts_left": 9}
            rec["used_ts"] = self.now()
            rec["used_at"] = "teraz"
            days = int(rec["days"])
            old = self.lic.get(inst) or {}
            now = self.now()
            until = 0
            if days > 0:
                base = max(now, int(old.get("until") or 0))
                until = base + days * 86400
            self.lic[inst] = {"tg_id": tg, "days": days, "until": until, "username": rec.get("username") or "", "activated_ts": now}
            return {"ok": True, "token": self.token(inst, tg, days, until), "until": until, "days": days, "instance": inst, "activated_at": "teraz"}
        if path == "/api/status":
            inst = payload["instance"]
            if inst in self.blocked:
                return {"ok": True, "active": False, "reason": "blocked"}
            if inst in self.revoked:
                return {"ok": True, "active": False, "reason": "revoked"}
            lic = self.lic.get(inst)
            if not lic:
                return {"ok": True, "active": False, "reason": "none"}
            if lic["until"] and self.now() >= lic["until"]:
                return {"ok": True, "active": False, "reason": "expired", "until": lic["until"], "days": lic["days"]}
            return {"ok": True, "active": True, "token": self.token(inst, lic["tg_id"], lic["days"], lic["until"]), "until": lic["until"], "days": lic["days"]}
        if path == "/api/admin/issue":
            req = ls.normalize_request_code(payload.get("req"))
            rec = self.requests.get(req) if req else None
            if not rec:
                return {"ok": False, "error": "bad_request"}
            if rec["expires_ts"] <= self.now():
                return {"ok": False, "error": "expired"}
            old = rec.get("issued_code")
            if old and old in self.codes and not self.codes[old].get("used_ts"):
                self.codes.pop(old, None)
            code = f"VNT-{self._rand(4)}-{self._rand(4)}-{self._rand(4)}"
            days = int(payload.get("days") or 0)
            self.codes[code] = {"req": req, "instance": rec["instance"], "tg_id": rec["tg_id"], "username": rec["username"], "days": days, "expires_ts": self.now() + 7 * 86400}
            rec["issued_code"] = code
            rec["issued_days"] = days
            return {"ok": True, "code": code, "req": req, "instance": rec["instance"], "tg_id": rec["tg_id"], "username": rec["username"], "days": days, "expires_at": self.codes[code]["expires_ts"]}
        if path.startswith("/api/admin/"):
            action = path.rsplit("/", 1)[1]
            inst = ls.normalize_instance(payload.get("instance"))
            if not inst:
                return {"ok": False, "error": "bad_instance"}
            if action == "revoke":
                self.revoked.add(inst)
                return {"ok": True}
            if action == "restore":
                self.revoked.discard(inst)
                return {"ok": True}
            if action == "block":
                self.blocked.add(inst)
                return {"ok": True}
            if action == "unblock":
                self.blocked.discard(inst)
                return {"ok": True}
        return {"ok": False, "error": "not_found"}

    def get(self, path, admin=False, timeout=8.0):
        if path != "/api/admin/list" or not admin:
            return {"ok": False, "error": "not_found"}
        return {
            "ok": True,
            "lic": {k: {"tg_id": v["tg_id"], "days": v["days"], "until": v["until"], "username": v.get("username") or "", "activated_ts": v.get("activated_ts") or self.now()} for k, v in self.lic.items()},
            "req": {k: dict(v) for k, v in self.requests.items()},
            "revoked": {k: {} for k in self.revoked},
            "blocked": {k: {} for k in self.blocked},
        }


def test_server_license_flow():
    import re

    names = (
        "REQUIRE_LICENSE",
        "ADMIN_IDS",
        "ACCESS_DAYS",
        "CONTACT",
        "LICENSE_SERVER_URL",
        "LICENSE_PUBLIC_KEY",
        "LICENSE_ADMIN_TOKEN",
        "LICENSE_GRACE_HOURS",
        "LICENSE_CHECK_INTERVAL",
    )
    old = tuple(getattr(app_config, n) for n in names)
    orig_post, orig_get = ls._post, ls._get
    seed = ls.new_seed()
    srv = FakeLicServer(seed)
    app_config.REQUIRE_LICENSE = True
    app_config.ADMIN_IDS = {111}
    app_config.ACCESS_DAYS = 30
    app_config.CONTACT = "@sprzedawca"
    app_config.LICENSE_SERVER_URL = "https://vintedbot-license.example.workers.dev"
    app_config.LICENSE_PUBLIC_KEY = ls.b64u_encode(ls.ed25519_public_from_seed(seed))
    app_config.LICENSE_ADMIN_TOKEN = srv.admin_token
    app_config.LICENSE_GRACE_HOURS = 24
    app_config.LICENSE_CHECK_INTERVAL = 1800
    ls._post, ls._get = srv.post, srv.get
    try:
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as tmp2:
            bot, db, tg, sc = make_bot(Path(tmp), require_license=True)
            bot2, db2, tg2, sc2 = make_bot(Path(tmp2), require_license=True)
            inst1 = ls.instance_id(db)
            inst2 = ls.instance_id(db2)
            assert inst1 != inst2

            # 1. nowy kupujący: /start pokazuje aktywację przez /kod (bez cennika i przycisków płatności)
            bot._dispatch(msg(222, "/start", uid=222))
            txt = tg.last()["text"]
            assert "Aktywacja" in txt and "/kod" in txt and "jednorazowy" in txt and "VNT-XXXX-XXXX-XXXX" in txt, txt
            assert "349,99" not in txt and "@sprzedawca" in txt, txt
            datas = _btn_datas(tg.last()["markup"])
            assert "pay:req" in datas and "pay:key" in datas and "pay:plan:month" not in datas, datas
            # bez licencji nie da się dodać filtru
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Aktywacja" in tg.last()["text"] and db.get_wizard(222) is None
            # przycisk "Pobierz kod zgłoszenia" działa jak /kod
            bot._dispatch(cb(222, "pay:req", uid=222))
            req1 = re.search(r"VB-[A-Z2-9]{4}-[A-Z2-9]{4}", tg.last()["text"])
            assert req1, tg.last()["text"]
            req1 = req1.group(0)
            assert "wyślij go sprzedawcy" in tg.last()["text"] and "@sprzedawca" in tg.last()["text"]
            # drugie /kod zwraca ten sam kod zgłoszenia
            bot._dispatch(msg(222, "/kod", uid=222))
            assert req1 in tg.last()["text"]
            bot._dispatch(cb(222, "pay:key", uid=222))
            assert "/aktywuj VNT-XXXX-XXXX-XXXX" in tg.last()["text"]

            # 2. zły format kodu aktywacyjnego -> podpowiedź, bez zużywania prób
            bot._dispatch(msg(222, "/aktywuj VNT-BAD-KEY", uid=222))
            assert "Użycie" in tg.last()["text"] and "/kod" in tg.last()["text"]

            # 3. tylko admin wydaje kod; zły kod zgłoszenia -> czytelny błąd
            bot._dispatch(msg(222, f"/wydaj {req1}", uid=222))
            assert "Brak dostępu" in tg.last()["text"]
            bot._dispatch(msg(111, "/wydaj VB-AAAA-AAAA", uid=111))
            assert "Nie znam takiego kodu zgłoszenia" in tg.last()["text"]
            bot._dispatch(msg(111, "/wydaj", uid=111))
            assert "Użycie" in tg.last()["text"] and "0</code> = <b>na zawsze" in tg.last()["text"]

            # admin wydaje kod (bez dni = ACCESS_DAYS = 30)
            bot._dispatch(msg(111, f"/wydaj {req1}", uid=111))
            txt = tg.last()["text"]
            m = re.search(r"VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", txt)
            assert m, txt
            code1 = m.group(0)
            assert "30 dni" in txt and "<code>222</code>" in txt and "jednorazowy" in txt, txt

            # 4. kod przypisany do konta, które zrobiło /kod — inne konto na tej samej instalacji odpada
            bot._dispatch(msg(333, f"/aktywuj {code1}", uid=333))
            assert "innego konta Telegram" in tg.last()["text"] and "Pozostało prób: <b>9</b>" in tg.last()["text"], tg.last()["text"]
            assert not ls.instance_active(db)

            # 5. kod przypisany do instalacji — inna instalacja (bot2) odpada
            bot2._dispatch(msg(444, "/kod", uid=444))
            req2 = re.search(r"VB-[A-Z2-9]{4}-[A-Z2-9]{4}", tg2.last()["text"]).group(0)
            assert (req2, inst2) not in srv.by_idx or srv.by_idx[(inst2, 444)] == req2
            bot._dispatch(msg(111, f"/wydaj {req2} 0", uid=111))
            code2 = re.search(r"VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", tg.last()["text"]).group(0)
            assert "na zawsze" in tg.last()["text"]
            bot._dispatch(msg(222, f"/aktywuj {code2}", uid=222))
            assert "innej instalacji bota" in tg.last()["text"], tg.last()["text"]
            assert not ls.instance_active(db) and not ls.instance_active(db2)

            # 6. właściwa instalacja + właściwe konto -> sukces; plan dożywotni (0 dni)
            bot2._dispatch(msg(444, f"/aktywuj {code2}", uid=444))
            assert "Licencja aktywna" in tg2.last()["text"] and "bezterminowo" in tg2.last()["text"], tg2.last()["text"]
            assert ls.instance_active(db2) and srv.lic[inst2]["until"] == 0
            # drugie wpisanie tego samego kodu (nawet w innej instalacji) -> "wykorzystany"
            bot._dispatch(msg(222, f"/aktywuj {code2}", uid=222))
            assert "został już wykorzystany" in tg.last()["text"], tg.last()["text"]
            bot2._dispatch(msg(444, f"/aktywuj {code2}", uid=444))
            assert "już aktywna" in tg2.last()["text"]

            # 7. aktywacja kodu miesięcznego na instalacji 1 (kod ważny 7 dni, licencja 30 dni)
            bot._dispatch(msg(222, f"/aktywuj {code1}", uid=222))
            txt = tg.last()["text"]
            assert "Licencja aktywna" in txt and "do <b>" in txt and "30 dni" in txt, txt
            assert ls.instance_active(db) and srv.lic[inst1]["days"] == 30
            until1 = srv.lic[inst1]["until"]
            assert time.time() + 29 * 86400 < until1 <= time.time() + 30 * 86400 + 5
            # ponowne wpisanie -> "już aktywna"
            bot._dispatch(msg(222, f"/aktywuj {code1}", uid=222))
            assert "już aktywna" in tg.last()["text"]

            # 8. licencja należy do instalacji: każdy użytkownik tego bota ma dostęp (także bez lokalnej aktywacji)
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Czego szukać" in tg.last()["text"]
            bot._dispatch(msg(222, "/anuluj", uid=222))
            bot._dispatch(msg(555, "/f nike bluza | 20-80", uid=555))
            assert "zapisany" in tg.last()["text"], tg.last()["text"]
            assert db.get_user(555)["activated"] == 0  # bez lokalnej aktywacji — licencja jest na instalację
            fid = db.get_filters(555)[0]["id"]
            # skaner: filtr użytkownika bez lokalnej aktywacji jest sprawdzany, gdy licencja instalacji jest ważna
            assert db.next_due_filter(int(time.time()) + 5) is None
            assert db.next_due_filter(int(time.time()) + 5, ignore_user_license=True) is not None
            sc._cycle()
            assert db.get_filter(fid)["last_run_at"] is not None
            # /status pokazuje licencję
            bot._dispatch(msg(555, "/status", uid=555))
            assert "Licencja: aktywna do" in tg.last()["text"], tg.last()["text"]
            # /kup pokazuje aktywną licencję
            bot._dispatch(msg(222, "/kup", uid=222))
            assert "Licencja tego bota jest aktywna" in tg.last()["text"]

            # 9. /licencje (admin) — widać obie instalacje i zgłoszenia
            bot._dispatch(msg(111, "/licencje", uid=111))
            txt = tg.last()["text"]
            assert "Licencje (serwer)" in txt and inst1 in txt and inst2 in txt and req1 in txt, txt
            assert "Aktywne licencje" in txt and "@tester" in txt and "na zawsze" in txt, txt
            bot._dispatch(msg(222, "/licencje", uid=222))
            assert "Brak dostępu" in tg.last()["text"]

            # 10. wycofanie licencji: /cofnij -> bot po odświeżeniu traci dostęp, skaner staje
            bot._dispatch(msg(222, f"/cofnij {inst1}", uid=222))
            assert "Brak dostępu" in tg.last()["text"]
            bot._dispatch(msg(111, "/cofnij zle", uid=111))
            assert "Użycie" in tg.last()["text"] and "/cofnij INSTANCE" in tg.last()["text"]
            bot._dispatch(msg(111, f"/cofnij {inst1}", uid=111))
            assert "Licencja wycofana" in tg.last()["text"] and inst1 in tg.last()["text"]
            bot._last_lic_refresh = 0.0
            bot._maybe_refresh_license()
            assert not ls.instance_active(db) and ls.instance_active(db2)
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Aktywacja" in tg.last()["text"] and db.get_wizard(222) is None
            bot._dispatch(msg(555, "/status", uid=555))
            assert "Licencja: wycofana" in tg.last()["text"], tg.last()["text"]
            # skaner nie sprawdza filtrów, gdy licencja wycofana
            bot._dispatch(msg(555, "/f adidas | 20-80", uid=555))
            assert "Aktywacja" in tg.last()["text"]
            # (filtr dodany wcześniej nie jest już sprawdzany)
            with db.conn() as c:
                c.execute("UPDATE filters SET last_run_at=NULL WHERE id=?", (fid,))
            sc._cycle()
            assert db.get_filter(fid)["last_run_at"] is None

            # 11. przywrócenie licencji -> dostęp wraca
            bot._dispatch(msg(111, f"/przywroc {inst1}", uid=111))
            assert "Licencja przywrócona" in tg.last()["text"]
            bot._last_lic_refresh = 0.0
            bot._maybe_refresh_license()
            assert ls.instance_active(db)
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Czego szukać" in tg.last()["text"]
            bot._dispatch(msg(222, "/anuluj", uid=222))

            # 12. wygaśnięcielicencji (czas minął) -> /status "wygasła", /kod daje nowy kod zgłoszenia (ten sam)
            srv.lic[inst1]["until"] = int(time.time()) - 10
            bot._last_lic_refresh = 0.0
            bot._maybe_refresh_license()
            assert not ls.instance_active(db)
            bot._dispatch(msg(222, "/status", uid=222))
            assert "Licencja: wygasła" in tg.last()["text"], tg.last()["text"]
            bot._dispatch(msg(222, "/kod", uid=222))
            assert req1 in tg.last()["text"]

            # 13. przedłużenie: admin wydaje nowy kod dla tego samego zgłoszenia -> nowy kod, stary unieważniony
            bot._dispatch(msg(111, f"/wydaj {req1} 30", uid=111))
            code3 = re.search(r"VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}", tg.last()["text"]).group(0)
            assert code3 != code1
            bot._dispatch(msg(222, f"/aktywuj {code1}", uid=222))
            assert "Nieprawidłowy kod" in tg.last()["text"] or "wykorzystany" in tg.last()["text"]
            bot._dispatch(msg(222, f"/aktywuj {code3}", uid=222))
            assert "Licencja aktywna" in tg.last()["text"], tg.last()["text"]
            new_until = srv.lic[inst1]["until"]
            assert time.time() + 29 * 86400 < new_until <= time.time() + 30 * 86400 + 5
            assert ls.instance_active(db)

            # 14. brak połączenia z serwerem: /kod zgłasza błąd, ale ważny token działa dalej (karencja)
            ls._post, ls._get = (lambda *a, **k: (_ for _ in ()).throw(ls.ServerUnavailable("down"))), (lambda *a, **k: (_ for _ in ()).throw(ls.ServerUnavailable("down")))
            bot._dispatch(msg(222, "/nowy", uid=222))
            assert "Czego szukać" in tg.last()["text"]
            bot._dispatch(msg(222, "/anuluj", uid=222))
            # (karencja 24 h: token z 25 h temu jest nieważny)
            with db.conn() as c:
                c.execute("UPDATE meta SET value=? WHERE key=?", (str(int(time.time()) - 25 * 3600), ls.META_CHECKED))
            old_token = db.get_meta(ls.META_TOKEN)
            assert old_token
            # token ma iat z przed chwilą — symulujemy stary token podmieniając iat w payloadzie nie przejdzie podpisu,
            # więc sprawdzamy sam mechanizm karencji na poziomie active_state:
            ls._post, ls._get = srv.post, srv.get
            ok_g, info_g = ls.active_state(db, now=time.time() + 25 * 3600)
            assert not ok_g and info_g["reason"] == "stale"
            ok_now, _ = ls.active_state(db)
            assert ok_now

            # 15. blokada instalacji przez admina: /blokuj / /odblokuj
            bot._dispatch(msg(111, f"/blokuj {inst2}", uid=111))
            assert "Instalacja zablokowana" in tg.last()["text"]
            bot2._last_lic_refresh = 0.0
            bot2._maybe_refresh_license()
            assert not ls.instance_active(db2)
            bot2._dispatch(msg(444, "/status", uid=444))
            assert "Licencja: zablokowana" in tg2.last()["text"], tg2.last()["text"]
            bot._dispatch(msg(111, f"/odblokuj {inst2}", uid=111))
            assert "Instalacja odblokowana" in tg.last()["text"]
            bot2._last_lic_refresh = 0.0
            bot2._maybe_refresh_license()
            assert ls.instance_active(db2)
    finally:
        ls._post, ls._get = orig_post, orig_get
        for n, v in zip(names, old):
            setattr(app_config, n, v)


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} chat test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
