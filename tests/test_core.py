"""Offline tests: parsing, filter logic, licence keys. Run: python tests/test_core.py"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import license as lic  # noqa: E402
from app import vinted  # noqa: E402
from app.db import DB  # noqa: E402
from app.wizard import parse_price_range, is_skip  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixture_flight.html"


def test_parse_fixture():
    html = FIXTURE.read_text(encoding="utf-8")
    res = vinted.parse_search_html(html, "www.vinted.pl")
    assert len(res.items) == 3, res.items
    first = res.items[0]
    assert first["id"] == 11323758043
    assert first["title"] == "Nike bluza"
    assert first["price"] == 79.0
    assert first["currency"] == "PLN"
    assert first["total_price"] == 85.85
    assert first["size"] == "M"
    assert first["condition"] == "Bardzo dobry"
    assert first["brand"] == "Nike"
    assert first["url"] == "https://www.vinted.pl/items/11323758043-nike-bluza"
    assert first["photo"].startswith("https://images1.vinted.net/")
    assert res.items[2]["size"] == "38"
    assert res.pagination["per_page"] == 96
    assert res.pagination["total_pages"] == 10
    assert any(c["id"] == 4733 and c["path"].endswith("Narty zjazdowe") and c["parent_id"] == 4713 for c in res.catalogs), res.catalogs


def test_build_params():
    f = {
        "search_text": "nike bluza",
        "price_from": 20.0,
        "price_to": 80.0,
        "size_ids": "[208, 209]",
        "catalog_ids": "[]",
        "brand_ids": "[]",
        "sizes_raw": "[]",
        "conditions": "[]",
        "order_by": "newest_first",
        "currency": None,
    }
    p = vinted.build_search_params(f)
    assert p == {"order": "newest_first", "page": "1", "search_text": "nike bluza", "price_from": "20", "price_to": "80", "size_ids": "208,209"}, p
    url = vinted.search_url("www.vinted.pl", p)
    assert url == "https://www.vinted.pl/catalog?order=newest_first&search_text=nike+bluza&price_from=20&price_to=80&size_ids=208%2C209", url


def test_resolve_sizes():
    ids, raw = vinted.resolve_sizes("M, L, 38, XXS, m, id:999")
    assert ids == [999], ids
    assert raw == ["M", "L", "38", "XXS"], raw


def test_item_size_matches():
    assert vinted.item_size_matches("M", ["m"])
    assert vinted.item_size_matches("158 cm / 13 lat", ["158"])
    assert not vinted.item_size_matches("38", ["39", "XL"])
    assert vinted.item_size_matches("Uniwersalny", ["uniwersalny"])
    assert vinted.item_size_matches("M", [])


def test_conditions():
    assert vinted.resolve_conditions("bardzo dobry, nowy bez metki") == ["Bardzo dobry", "Nowy bez metki"]
    assert vinted.resolve_conditions("NBM") == ["Nowy bez metki"]
    assert vinted.resolve_conditions("używany") == ["używany"]
    assert vinted.condition_matches("Bardzo dobry", ["bardzo dobry"])
    assert not vinted.condition_matches("Dobry", ["Bardzo dobry"])
    assert vinted.condition_matches("Nowy z metką", ["Nowy z metką"])


def test_local_match():
    item = {"title": "x", "size": "M", "condition": "Bardzo dobry", "price": 50.0}
    base = {"sizes_raw": "[]", "conditions": "[]", "price_from": 10.0, "price_to": 60.0}
    assert vinted.local_match(base, item)
    assert not vinted.local_match({**base, "sizes_raw": '["L"]'}, item)
    assert vinted.local_match({**base, "sizes_raw": '["M"]'}, item)
    # server-resolved size ids take precedence: local raw sizes are ignored (union would be impossible server-side)
    assert vinted.local_match({**base, "sizes_raw": '["38"]', "size_ids": "[208]"}, item)
    assert not vinted.local_match({**base, "sizes_raw": '["38"]'}, item)
    assert not vinted.local_match({**base, "conditions": '["Nowy z metk\\u0105"]'}, item)
    assert not vinted.local_match({**base, "price_to": 40.0}, item)


def test_price_range_and_skip():
    assert parse_price_range("20-80") == (20.0, 80.0)
    assert parse_price_range("-80") == (None, 80.0)
    assert parse_price_range("20-") == (20.0, None)
    assert parse_price_range(" 15,5 - 99 zł ") == (15.5, 99.0)
    for bad in ("abc", "80-20", "-", "", "20"):
        try:
            parse_price_range(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"expected ValueError for {bad!r}")
    assert is_skip("/pomiń") and is_skip("Pomiń") and is_skip("skip") and not is_skip("nike")


def test_license_roundtrip():
    secret = "test-secret"
    key = lic.generate_key(secret, note="jan-kowalski")
    assert key.startswith("VNT-")
    assert lic.verify_key(key, secret) == "jan-kowalski"
    assert lic.verify_key("  " + key.lower() + " ", secret) == "jan-kowalski"
    assert lic.verify_key(key, "other-secret") is None
    parts = key.split("-")
    sig = parts[-1]
    tampered = "-".join(parts[:-1] + [("B" if sig[0] != "B" else "C") + sig[1:]])
    assert lic.verify_key(tampered, secret) is None
    assert lic.verify_key("VNT-BAD-BAD", secret) is None


def test_db_flow():
    with tempfile.TemporaryDirectory() as tmp:
        db = DB(Path(tmp) / "t.db")
        u = db.ensure_user(1, "alice", "Alice", admin_ids={1})
        assert u["is_admin"] == 1 and u["activated"] == 1
        fid = db.create_filter(
            1,
            {
                "name": "bluzy",
                "search_text": "bluza nike",
                "price_from": 20,
                "price_to": 80,
                "size_ids": [208],
                "sizes_raw": ["XXS"],
                "sizes_text": "M, XXS",
                "conditions": ["Bardzo dobry"],
                "domain": "www.vinted.pl",
                "interval": 60,
            },
        )
        now = int(time.time())
        f = db.next_due_filter(now)
        assert f and f["id"] == fid and f["search_text"] == "bluza nike"
        db.mark_seen(fid, [1, 2, 3])
        assert db.seen_ids(fid, [2, 3, 4]) == {2, 3}
        assert db.has_seen(fid)
        db.touch_filter(fid)
        assert db.next_due_filter(now) is None  # just checked, interval not elapsed
        assert db.next_due_filter(now + 61) is not None  # due again after the interval
        db.set_filter_active(fid, 1, 0)
        assert db.next_due_filter(now + 10**6) is None  # paused
        db.set_filter_active(fid, 1, 1)
        assert db.next_due_filter(now + 10**6) is not None
        db.delete_filter(fid, 1)
        assert db.get_filters(1) == [] and db.seen_count(fid) == 0
        # wizard state
        db.set_wizard(5, "price", {"search_text": "x"})
        st = db.get_wizard(5)
        assert st["step"] == "price" and st["data"]["search_text"] == "x"
        db.clear_wizard(5)
        assert db.get_wizard(5) is None
        # catalogs
        db.upsert_catalogs("www.vinted.pl", [{"id": 4720, "title": "Gogle narciarskie", "path": "Sport > Sporty zimowe > Gogle narciarskie", "parent_id": 4344, "depth": 3}])
        hits = db.search_catalogs("gogle")
        assert hits and hits[0]["id"] == 4720
        assert db.get_catalog_title(4720).endswith("Gogle narciarskie")
        assert db.search_catalogs("4720")[0]["id"] == 4720


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
