"""SQLite persistence layer. Every call opens its own short-lived connection (WAL mode),
so the Telegram thread and the scanner thread never share a connection."""
from __future__ import annotations

import json
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterable, Iterator


SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS users (
    tg_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    is_admin INTEGER NOT NULL DEFAULT 0,
    activated INTEGER NOT NULL DEFAULT 1,
    activated_until INTEGER NOT NULL DEFAULT 0,
    license_key TEXT,
    interval INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_seen_at INTEGER
);

CREATE TABLE IF NOT EXISTS filters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    domain TEXT NOT NULL DEFAULT 'www.vinted.pl',
    search_text TEXT,
    price_from REAL,
    price_to REAL,
    size_ids TEXT NOT NULL DEFAULT '[]',
    sizes_raw TEXT NOT NULL DEFAULT '[]',
    sizes_text TEXT NOT NULL DEFAULT '',
    catalog_ids TEXT NOT NULL DEFAULT '[]',
    brand_ids TEXT NOT NULL DEFAULT '[]',
    currency TEXT,
    order_by TEXT NOT NULL DEFAULT 'newest_first',
    conditions TEXT NOT NULL DEFAULT '[]',
    interval INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    created_at INTEGER NOT NULL,
    last_run_at INTEGER,
    last_error TEXT
);

CREATE TABLE IF NOT EXISTS seen (
    filter_id INTEGER NOT NULL,
    item_id INTEGER NOT NULL,
    seen_at INTEGER NOT NULL,
    PRIMARY KEY (filter_id, item_id)
);

CREATE TABLE IF NOT EXISTS wizard (
    tg_id INTEGER PRIMARY KEY,
    step TEXT NOT NULL,
    data TEXT NOT NULL DEFAULT '{}',
    updated_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS catalogs (
    id INTEGER NOT NULL,
    domain TEXT NOT NULL,
    title TEXT NOT NULL,
    path TEXT NOT NULL,
    parent_id INTEGER,
    depth INTEGER,
    PRIMARY KEY (id, domain)
);

CREATE TABLE IF NOT EXISTS payments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tg_id INTEGER NOT NULL,
    username TEXT,
    amount TEXT,
    plan_days INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at INTEGER NOT NULL,
    decided_at INTEGER,
    decided_by INTEGER
);

CREATE INDEX IF NOT EXISTS idx_catalogs_title ON catalogs(title);
CREATE INDEX IF NOT EXISTS idx_filters_tg ON filters(tg_id);
CREATE INDEX IF NOT EXISTS idx_seen_seen_at ON seen(seen_at);
CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status);
"""


def license_active(user: dict[str, Any] | None, now: float | None = None) -> bool:
    """Czy uzytkownik ma wazny dostep? Admin zawsze; aktywny = bez terminu (0) albo do przyszlej daty."""
    if not user:
        return False
    if user.get("is_admin"):
        return True
    if not user.get("activated"):
        return False
    until = int(user.get("activated_until") or 0)
    return until <= 0 or until > int(now if now is not None else time.time())


class DB:
    def __init__(self, path: str | Path, require_license: bool = False):
        self.path = str(path)
        self.require_license = require_license
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        with self.conn() as c:
            c.executescript(SCHEMA)
            cols = {row["name"] for row in c.execute("PRAGMA table_info(users)").fetchall()}
            if "activated_until" not in cols:
                # migracja starszej bazy (dodanie kolumny z terminem waznosci dostepu)
                c.execute("ALTER TABLE users ADD COLUMN activated_until INTEGER NOT NULL DEFAULT 0")

    # ------------------------------------------------------------------ infra
    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        c = sqlite3.connect(self.path, timeout=20)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA busy_timeout=20000")
        try:
            yield c
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

    # ------------------------------------------------------------------ users
    def ensure_user(self, tg_id: int, username: str | None, first_name: str | None, admin_ids: Iterable[int] = ()) -> dict[str, Any]:
        now = int(time.time())
        is_admin = 1 if tg_id in set(admin_ids) else 0
        activated = 0 if self.require_license else 1
        with self.conn() as c:
            c.execute(
                "INSERT OR IGNORE INTO users (tg_id, username, first_name, is_admin, activated, created_at) VALUES (?,?,?,?,?,?)",
                (tg_id, username, first_name, is_admin, activated, now),
            )
            c.execute(
                "UPDATE users SET username=?, first_name=?, is_admin=?, last_seen_at=?, activated=CASE WHEN ?=1 THEN 1 ELSE activated END WHERE tg_id=?",
                (username, first_name, is_admin, now, is_admin, tg_id),
            )
            row = c.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
            return dict(row)

    def get_user(self, tg_id: int) -> dict[str, Any] | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
            return dict(row) if row else None

    def set_user_interval(self, tg_id: int, interval: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE users SET interval=? WHERE tg_id=?", (int(interval), tg_id))

    def set_user_active(self, tg_id: int, active: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE users SET active=? WHERE tg_id=?", (1 if active else 0, tg_id))

    def activate_user(self, tg_id: int, key: str | None = None, days: int = 0) -> int:
        """Nadaje dostep. days=0 -> bez terminu (na zawsze); days>0 -> przedluza o days dni
        (od teraz albo od obecnego wygasniecia, jesli dostep jeszcze trwa). Zwraca timestamp wygasniecia (0 = bez terminu)."""
        now = int(time.time())
        with self.conn() as c:
            row = c.execute("SELECT activated, activated_until FROM users WHERE tg_id=?", (int(tg_id),)).fetchone()
            if row is None:
                return 0
            if days and int(days) > 0:
                cur = int(row["activated_until"] or 0)
                base = cur if (row["activated"] and cur > now) else now
                until = base + int(days) * 86400
            else:
                until = 0
            if key:
                c.execute("UPDATE users SET activated=1, license_key=?, activated_until=? WHERE tg_id=?", (key, until, int(tg_id)))
            else:
                c.execute("UPDATE users SET activated=1, activated_until=? WHERE tg_id=?", (until, int(tg_id)))
            return until

    def deactivate_user(self, tg_id: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE users SET activated=0, activated_until=0 WHERE tg_id=?", (int(tg_id),))

    def get_user_by_username(self, username: str) -> dict[str, Any] | None:
        name = (username or "").strip().lstrip("@").lower()
        if not name:
            return None
        with self.conn() as c:
            row = c.execute("SELECT * FROM users WHERE lower(username)=?", (name,)).fetchone()
            return dict(row) if row else None

    # --------------------------------------------------------------- payments
    def create_payment(self, tg_id: int, username: str | None, amount: str, plan_days: int) -> int:
        """Zgloszenie platnosci; jesli user ma juz oczekujace, zwraca jego ID."""
        with self.conn() as c:
            row = c.execute(
                "SELECT id FROM payments WHERE tg_id=? AND status='pending' ORDER BY id DESC LIMIT 1", (int(tg_id),)
            ).fetchone()
            if row:
                # uzytkownik zmienil plan przed potwierdzeniem — aktualizujemy to samo zgloszenie
                c.execute(
                    "UPDATE payments SET username=?, amount=?, plan_days=? WHERE id=? AND status='pending'",
                    (username, amount, int(plan_days), int(row["id"])),
                )
                return int(row["id"])
            cur = c.execute(
                "INSERT INTO payments (tg_id, username, amount, plan_days, status, created_at) VALUES (?,?,?,?, 'pending', ?)",
                (int(tg_id), username, amount, int(plan_days), int(time.time())),
            )
            return int(cur.lastrowid)

    def get_payment(self, payment_id: int) -> dict[str, Any] | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM payments WHERE id=?", (int(payment_id),)).fetchone()
            return dict(row) if row else None

    def pending_payments(self) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM payments WHERE status='pending' ORDER BY id").fetchall()
            return [dict(r) for r in rows]

    def set_payment_status(self, payment_id: int, status: str, decided_by: int | None = None) -> None:
        with self.conn() as c:
            c.execute(
                "UPDATE payments SET status=?, decided_at=?, decided_by=? WHERE id=? AND status='pending'",
                (status, int(time.time()), decided_by, int(payment_id)),
            )

    # ---------------------------------------------------------------- filters
    def create_filter(self, tg_id: int, data: dict[str, Any]) -> int:
        now = int(time.time())
        with self.conn() as c:
            cur = c.execute(
                """INSERT INTO filters (tg_id, name, domain, search_text, price_from, price_to, size_ids, sizes_raw,
                                        sizes_text, catalog_ids, brand_ids, currency, order_by, conditions, interval,
                                        active, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,?)""",
                (
                    tg_id,
                    (data.get("name") or "Filtr")[:80],
                    data.get("domain") or "www.vinted.pl",
                    data.get("search_text") or None,
                    data.get("price_from"),
                    data.get("price_to"),
                    json.dumps(data.get("size_ids") or []),
                    json.dumps(data.get("sizes_raw") or []),
                    (data.get("sizes_text") or "")[:160],
                    json.dumps(data.get("catalog_ids") or []),
                    json.dumps(data.get("brand_ids") or []),
                    data.get("currency") or None,
                    data.get("order_by") or "newest_first",
                    json.dumps(data.get("conditions") or []),
                    data.get("interval"),
                    now,
                ),
            )
            return int(cur.lastrowid)

    def get_filter(self, filter_id: int) -> dict[str, Any] | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM filters WHERE id=?", (int(filter_id),)).fetchone()
            return dict(row) if row else None

    def get_filters(self, tg_id: int) -> list[dict[str, Any]]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM filters WHERE tg_id=? ORDER BY id", (tg_id,)).fetchall()
            return [dict(r) for r in rows]

    def delete_filter(self, filter_id: int, tg_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM filters WHERE id=? AND tg_id=?", (int(filter_id), tg_id))
            c.execute("DELETE FROM seen WHERE filter_id=?", (int(filter_id),))

    def set_filter_active(self, filter_id: int, tg_id: int, active: int) -> None:
        with self.conn() as c:
            c.execute("UPDATE filters SET active=? WHERE id=? AND tg_id=?", (1 if active else 0, int(filter_id), tg_id))

    def touch_filter(self, filter_id: int, error: str | None = None) -> None:
        """Stamp the filter as just checked (or record the last error)."""
        with self.conn() as c:
            c.execute("UPDATE filters SET last_run_at=?, last_error=? WHERE id=?", (int(time.time()), error, int(filter_id)))

    def next_due_filter(self, now: int, ignore_user_license: bool = False) -> dict[str, Any] | None:
        """Najblizszy filtr do sprawdzenia. ignore_user_license=True (licencja serwerowa instalacji):
        licencja dotyczy calego bota, wiec nie wymagamy osobnej aktywacji kazdego uzytkownika."""
        lic_sql = (
            ""
            if ignore_user_license
            else "AND (u.is_admin = 1 OR (u.activated = 1 AND (u.activated_until IS NULL OR u.activated_until = 0 OR u.activated_until > ?))) "
        )
        args: list[Any] = []
        if not ignore_user_license:
            args.append(int(now))
        args.append(int(now))
        with self.conn() as c:
            row = c.execute(
                """SELECT f.*, u.interval AS user_interval
                   FROM filters f JOIN users u ON u.tg_id = f.tg_id
                   WHERE f.active = 1 AND u.active = 1
                     """ + lic_sql + """AND (f.last_run_at IS NULL
                          OR f.last_run_at + COALESCE(f.interval, u.interval, 120) <= ?)
                   ORDER BY COALESCE(f.last_run_at, 0) ASC, f.id ASC
                   LIMIT 1""",
                args,
            ).fetchone()
            return dict(row) if row else None

    # ------------------------------------------------------------------- seen
    def seen_ids(self, filter_id: int, ids: Iterable[int]) -> set[int]:
        ids = [int(i) for i in ids]
        if not ids:
            return set()
        out: set[int] = set()
        with self.conn() as c:
            for i in range(0, len(ids), 400):
                chunk = ids[i : i + 400]
                marks = ",".join("?" * len(chunk))
                rows = c.execute(f"SELECT item_id FROM seen WHERE filter_id=? AND item_id IN ({marks})", [int(filter_id), *chunk]).fetchall()
                out.update(int(r[0]) for r in rows)
        return out

    def mark_seen(self, filter_id: int, ids: Iterable[int]) -> None:
        rows_in = [(int(filter_id), int(i), int(time.time())) for i in ids]
        if not rows_in:
            return
        with self.conn() as c:
            c.executemany("INSERT OR IGNORE INTO seen (filter_id, item_id, seen_at) VALUES (?,?,?)", rows_in)

    def has_seen(self, filter_id: int) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM seen WHERE filter_id=? LIMIT 1", (int(filter_id),)).fetchone() is not None

    def seen_count(self, filter_id: int) -> int:
        with self.conn() as c:
            row = c.execute("SELECT COUNT(*) FROM seen WHERE filter_id=?", (int(filter_id),)).fetchone()
            return int(row[0]) if row else 0

    def prune_seen(self, ttl_days: int) -> int:
        cutoff = int(time.time()) - int(ttl_days) * 86400
        with self.conn() as c:
            cur = c.execute("DELETE FROM seen WHERE seen_at < ?", (cutoff,))
            return int(cur.rowcount or 0)

    # ----------------------------------------------------------------- wizard
    def get_wizard(self, tg_id: int) -> dict[str, Any] | None:
        with self.conn() as c:
            row = c.execute("SELECT * FROM wizard WHERE tg_id=?", (tg_id,)).fetchone()
        if not row:
            return None
        try:
            data = json.loads(row["data"] or "{}")
        except ValueError:
            data = {}
        return {"step": row["step"], "data": data}

    def set_wizard(self, tg_id: int, step: str, data: dict[str, Any]) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT INTO wizard (tg_id, step, data, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(tg_id) DO UPDATE SET step=excluded.step, data=excluded.data, updated_at=excluded.updated_at",
                (tg_id, step, json.dumps(data, ensure_ascii=False), int(time.time())),
            )

    def clear_wizard(self, tg_id: int) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM wizard WHERE tg_id=?", (tg_id,))

    # ------------------------------------------------------------------- meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self.conn() as c:
            row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row and row["value"] is not None else default

    def set_meta(self, key: str, value: Any) -> None:
        with self.conn() as c:
            c.execute(
                "INSERT INTO meta (key, value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    # --------------------------------------------------------------- catalogs
    def upsert_catalogs(self, domain: str, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        payload = [
            (int(r["id"]), domain, r.get("title") or "", r.get("path") or r.get("title") or "", r.get("parent_id"), r.get("depth"))
            for r in rows
            if r.get("id") is not None
        ]
        if not payload:
            return
        with self.conn() as c:
            c.executemany(
                "INSERT INTO catalogs (id, domain, title, path, parent_id, depth) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(id, domain) DO UPDATE SET title=excluded.title, path=excluded.path, "
                "parent_id=excluded.parent_id, depth=excluded.depth",
                payload,
            )

    def search_catalogs(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        with self.conn() as c:
            if q.isdigit():
                rows = c.execute(
                    "SELECT id, title, path, depth FROM catalogs WHERE id=? ORDER BY depth DESC LIMIT 1", (int(q),)
                ).fetchall()
                if rows:
                    return [dict(r) for r in rows]
            like = "%" + q.replace("%", "").replace("_", " ").replace(" ", "%") + "%"
            rows = c.execute(
                "SELECT id, title, path, depth FROM catalogs WHERE title LIKE ? OR path LIKE ? "
                "ORDER BY depth DESC, length(path) ASC LIMIT ?",
                (like, like, int(limit)),
            ).fetchall()
            return [dict(r) for r in rows]

    def get_catalog_title(self, catalog_id: int) -> str | None:
        with self.conn() as c:
            row = c.execute(
                "SELECT path FROM catalogs WHERE id=? ORDER BY depth DESC LIMIT 1", (int(catalog_id),)
            ).fetchone()
            return row["path"] if row else None

    # ------------------------------------------------------------------ stats
    def stats(self) -> dict[str, int]:
        """Global counters (used by /admin)."""
        with self.conn() as c:
            def one(sql: str, *args: Any) -> int:
                row = c.execute(sql, args).fetchone()
                return int(row[0]) if row and row[0] is not None else 0

            return {
                "users": one("SELECT COUNT(*) FROM users"),
                "activated_users": one("SELECT COUNT(*) FROM users WHERE activated=1"),
                "filters": one("SELECT COUNT(*) FROM filters"),
                "active_filters": one("SELECT COUNT(*) FROM filters WHERE active=1"),
                "seen": one("SELECT COUNT(*) FROM seen"),
                "catalogs": one("SELECT COUNT(*) FROM catalogs"),
                "pending_payments": one("SELECT COUNT(*) FROM payments WHERE status='pending'"),
                "paid_payments": one("SELECT COUNT(*) FROM payments WHERE status='paid'"),
            }


class CookieStore:
    """Keeps Vinted cookie headers (per domain) in the ``meta`` table.

    The scanner stores the cookies obtained by the browser bootstrap here, so a bot restart
    can keep using them instead of solving the Cloudflare challenge again right away.
    """

    KEY = "vinted_cookie"

    def __init__(self, db: DB):
        self.db = db

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.db.get_meta(self.KEY, "{}") or "{}")
        except ValueError:
            data = {}
        return data if isinstance(data, dict) else {}

    def get_cookie(self, domain: str) -> str | None:
        entry = self._load().get(domain)
        if isinstance(entry, dict):
            header = entry.get("header")
            return header if isinstance(header, str) and header else None
        return None

    def save_cookie(self, domain: str, header: str) -> None:
        data = self._load()
        data[domain] = {"header": header, "ts": int(time.time())}
        self.db.set_meta(self.KEY, json.dumps(data))

    def clear_cookie(self, domain: str) -> None:
        data = self._load()
        if domain in data:
            data.pop(domain, None)
            self.db.set_meta(self.KEY, json.dumps(data))
