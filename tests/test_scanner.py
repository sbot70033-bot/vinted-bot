"""Offline tests for the scanner logic with a fake Vinted client and fake notifier.
Run: python tests/test_scanner.py
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as app_config  # noqa: E402
from app.db import DB  # noqa: E402
from app.scanner import Scanner  # noqa: E402
from app.vinted import BlockedError, SearchResult  # noqa: E402


class _Limiter:
    min_gap = 0.0

    def wait(self) -> None:
        pass


class FakeClient:
    def __init__(self, items):
        self.items = list(items)
        self.catalogs: list[dict] = []
        self.calls = 0
        self.limiter = _Limiter()
        self.block = False

    def search(self, domain, params):
        self.calls += 1
        if self.block:
            raise BlockedError("test challenge")
        return SearchResult(items=list(self.items), pagination={}, catalogs=list(self.catalogs))


class FakeNotifier:
    def __init__(self):
        self.items: list[tuple[int, int]] = []
        self.texts: list[str] = []

    def send_item(self, chat_id, domain, item):
        self.items.append((chat_id, int(item["id"])))

    def send_text(self, chat_id, text, reply_markup=None):
        self.texts.append(text)


def make_item(i, size="M", condition="Bardzo dobry", price=50.0):
    return {
        "id": i,
        "title": f"item {i}",
        "url": f"https://www.vinted.pl/items/{i}",
        "price": price,
        "currency": "PLN",
        "total_price": price + 5,
        "photo": None,
        "brand": "Nike",
        "size": size,
        "condition": condition,
        "promoted": False,
        "label": "",
    }


def test_scanner_flow():
    old_cap = app_config.MAX_ALERTS_PER_RUN
    app_config.MAX_ALERTS_PER_RUN = 2
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(Path(tmp) / "t.db")
            db.ensure_user(1, "a", "A")
            fid = db.create_filter(1, {"name": "bluzy", "search_text": "nike", "interval": 60})
            client = FakeClient([make_item(3), make_item(2), make_item(1)])
            notifier = FakeNotifier()
            sc = Scanner(db, client, notifier)

            # 1) first run = baseline, nothing pushed, one "filter active" message
            sc._run_filter(db.get_filter(fid))
            assert notifier.items == [], notifier.items
            assert db.seen_count(fid) == 3
            assert len(notifier.texts) == 1 and "działa" in notifier.texts[0]
            assert db.get_filter(fid)["last_run_at"] is not None

            # 2) new items arrive: 4 and 5 (newest first from Vinted) -> sent oldest-first
            client.items = [make_item(5), make_item(4), make_item(3), make_item(2), make_item(1)]
            notifier.texts.clear()
            sc._run_filter(db.get_filter(fid))
            assert [i for _, i in notifier.items] == [4, 5], notifier.items
            assert db.seen_count(fid) == 5
            assert notifier.texts == []

            # 3) flood: 4 new items but MAX_ALERTS_PER_RUN=2 -> newest two sent, summary message
            notifier.items.clear()
            client.items = [make_item(i) for i in (9, 8, 7, 6, 5, 4, 3, 2, 1)]
            sc._run_filter(db.get_filter(fid))
            assert [i for _, i in notifier.items] == [8, 9], notifier.items
            assert db.seen_count(fid) == 9
            assert len(notifier.texts) == 1 and "2 starszych" in notifier.texts[0]

            # 4) local size filter: unresolved size "XXS" is matched by text
            fid2 = db.create_filter(1, {"name": "xxs", "sizes_raw": ["XXS"], "interval": 60})
            client.items = [make_item(20, size="XXS"), make_item(21, size="M")]
            sc._run_filter(db.get_filter(fid2))  # baseline -> only 20 memorised
            assert db.seen_count(fid2) == 1
            notifier.items.clear()
            client.items = [make_item(22, size="XXS"), make_item(23, size="L")]
            sc._run_filter(db.get_filter(fid2))
            assert [i for _, i in notifier.items] == [22], notifier.items

            # 5) condition filter is checked locally
            fid3 = db.create_filter(1, {"name": "new", "conditions": ["Nowy z metką"], "interval": 60})
            client.items = [make_item(30, condition="Dobry"), make_item(31, condition="Nowy z metką")]
            sc._run_filter(db.get_filter(fid3))
            assert db.seen_count(fid3) == 1
            notifier.items.clear()
            client.items = [make_item(32, condition="Dobry"), make_item(33, condition="Nowy z metką")]
            sc._run_filter(db.get_filter(fid3))
            assert [i for _, i in notifier.items] == [33], notifier.items

            # 6) blocked -> cooldown meta set, a single message to the owner
            fid4 = db.create_filter(1, {"name": "blocked", "search_text": "x", "interval": 60})
            notifier.texts.clear()
            client.block = True
            sc._run_filter(db.get_filter(fid4))
            assert float(db.get_meta("cooldown_until", "0")) > time.time()
            assert db.get_meta("block_count") == "1"
            assert len(notifier.texts) == 1 and "Vinted" in notifier.texts[0]
            sc._run_filter(db.get_filter(fid4))
            assert db.get_meta("block_count") == "2"
            assert len(notifier.texts) == 1  # no repeat spam within the same block episode
            client.block = False
            sc._run_filter(db.get_filter(fid4))
            assert db.get_meta("block_count") == "0" and db.get_meta("cooldown_until") == "0"
    finally:
        app_config.MAX_ALERTS_PER_RUN = old_cap


def test_preview_does_not_mark_seen():
    with tempfile.TemporaryDirectory() as tmp:
        db = DB(Path(tmp) / "t.db")
        db.ensure_user(1, "a", "A")
        fid = db.create_filter(1, {"name": "test", "search_text": "nike"})
        client = FakeClient([make_item(1), make_item(2)])
        notifier = FakeNotifier()
        sc = Scanner(db, client, notifier)
        items, err = sc.preview(db.get_filter(fid), limit=5)
        assert err is None and [it["id"] for it in items] == [1, 2]
        assert db.seen_count(fid) == 0
        client.block = True
        items, err = sc.preview(db.get_filter(fid), limit=5)
        assert items == [] and err and "Vinted" in err
        client.block = False
        items, err = sc.preview(db.get_filter(fid), limit=1)
        assert err is None and len(items) == 1


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} scanner test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
