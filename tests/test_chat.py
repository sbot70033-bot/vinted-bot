"""Offline simulation of a full Telegram conversation (commands, wizard, callbacks)
against fake Telegram API and fake Vinted client. Run: python tests/test_chat.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as app_config  # noqa: E402
from app import license as lic  # noqa: E402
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


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} chat test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
