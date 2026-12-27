"""Serwer licencji Vinted Finder Bot — logika i HTTP (WSGI), niezależna od Google Cloud.

Ten moduł nie importuje żadnej biblioteki Google, więc działa też w testach lokalnych.
Produkcyjnie uruchamia go ``main.py`` na Google Cloud Run, a dane trzyma w Firestore.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import secrets
import time
from http import HTTPStatus
from typing import Any

log = logging.getLogger("gcp_license")

ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 znaki, bez I/O/0/1 — 5 bitów na znak
APP_ID = "vintedbot"
TOKEN_TTL_S = 3600
REQUEST_TTL_S = 7 * 86400
CODE_TTL_S = 7 * 86400
MAX_FAILS = 10
MAX_DAYS = 36500
MAX_BODY = 65536


# ------------------------------------------------------------------ pomocnicze
def now_sec() -> int:
    return int(time.time())


def now_text() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())


def _as_int(value: Any, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_username(value: Any) -> str:
    return str(value or "")[:64]


def _digits_days(value: Any) -> int:
    days = _as_int(value, 0)
    if days is None or days < 0:
        days = 0
    return min(MAX_DAYS, days)


def _safe_equal(a: str, b: str) -> bool:
    return bool(a) and bool(b) and hmac.compare_digest(a, b)


# ------------------------------------------------------------------ kody
def normalize_instance(value: Any) -> str:
    s = str(value or "").strip().lower()
    return s if len(s) == 32 and all(ch in "0123456789abcdef" for ch in s) else ""


def normalize_req_code(value: Any) -> str:
    s = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    if s.startswith("VB"):
        s = s[2:]
    if len(s) != 8 or any(ch not in ALPHABET for ch in s):
        return ""
    return f"VB-{s[:4]}-{s[4:8]}"


def normalize_act_code(value: Any) -> str:
    s = "".join(ch for ch in str(value or "").upper() if ch.isalnum())
    if s.startswith("VNT"):
        s = s[3:]
    if len(s) != 12 or any(ch not in ALPHABET for ch in s):
        return ""
    return f"VNT-{s[:4]}-{s[4:8]}-{s[8:12]}"


def rand_code(length: int) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


# ------------------------------------------------------------------ Ed25519 (RFC 8032)
_P = 2 ** 255 - 19
_L = 2 ** 252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, _P - 2, _P) % _P
_I = pow(2, (_P - 1) // 4, _P)


def _xrecover(y: int) -> int:
    xx = (y * y - 1) * pow(_D * y * y + 1, _P - 2, _P) % _P
    x = pow(xx, (_P + 3) // 8, _P)
    if (x * x - xx) % _P != 0:
        x = (x * _I) % _P
    if x % 2 != 0:
        x = _P - x
    return x


_By = 4 * pow(5, _P - 2, _P) % _P
_Bx = _xrecover(_By)
_ED_B = (_Bx % _P, _By % _P, 1, (_Bx * _By) % _P)


def _ed_add(p: tuple, q: tuple) -> tuple:
    x1, y1, z1, t1 = p
    x2, y2, z2, t2 = q
    a = (y1 - x1) * (y2 - x2) % _P
    b = (y1 + x1) * (y2 + x2) % _P
    c = t1 * 2 * _D * t2 % _P
    d = z1 * 2 * z2 % _P
    e = (b - a) % _P
    f = (d - c) % _P
    g = (d + c) % _P
    h = (b + a) % _P
    return (e * f % _P, g * h % _P, f * g % _P, e * h % _P)


def _ed_mul(p: tuple, e: int) -> tuple:
    q = (0, 1, 1, 0)
    while e > 0:
        if e & 1:
            q = _ed_add(q, p)
        p = _ed_add(p, p)
        e >>= 1
    return q


def _ed_encode(p: tuple) -> bytes:
    x, y, z, _t = p
    zi = pow(z, _P - 2, _P)
    x = x * zi % _P
    y = y * zi % _P
    return int.to_bytes(y | ((x & 1) << 255), 32, "little")


def _clamp(b: bytes) -> int:
    arr = bytearray(b[:32])
    arr[0] &= 248
    arr[31] &= 127
    arr[31] |= 64
    return int.from_bytes(arr, "little")


def ed25519_public_from_seed(seed: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("seed musi mieć 32 bajty")
    h = hashlib.sha512(seed).digest()
    return _ed_encode(_ed_mul(_ED_B, _clamp(h[:32])))


def ed25519_sign(seed: bytes, message: bytes) -> bytes:
    if len(seed) != 32:
        raise ValueError("seed musi mieć 32 bajty")
    h = hashlib.sha512(seed).digest()
    a = _clamp(h[:32])
    prefix = h[32:]
    pub = _ed_encode(_ed_mul(_ED_B, a))
    r = int.from_bytes(hashlib.sha512(prefix + message).digest(), "little") % _L
    big_r = _ed_encode(_ed_mul(_ED_B, r))
    k = int.from_bytes(hashlib.sha512(big_r + pub + message).digest(), "little") % _L
    s = (r + k * a) % _L
    return big_r + s.to_bytes(32, "little")


# ------------------------------------------------------------------ tokeny
def b64u_encode(data: bytes) -> str:
    import base64

    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64u_decode(text: str) -> bytes:
    import base64

    s = str(text or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def parse_seed(token_key: str) -> bytes | None:
    """Sekret TOKEN_KEY: prywatny klucz Ed25519 w JWK (JSON w jednej linii)."""
    raw = str(token_key or "").strip()
    if not raw:
        return None
    try:
        jwk = json.loads(raw)
        if not isinstance(jwk, dict):
            return None
        if jwk.get("kty") != "OKP" or jwk.get("crv") != "Ed25519" or not jwk.get("d"):
            return None
        seed = b64u_decode(str(jwk["d"]))
        if len(seed) != 32:
            return None
        if jwk.get("x") and str(jwk["x"]) != b64u_encode(ed25519_public_from_seed(seed)):
            return None
        return seed
    except Exception:
        return None


def issue_token(seed: bytes | None, instance: str, tg_id: int, days: int, until: int) -> str:
    if not seed:
        return ""
    now = now_sec()
    payload = {
        "v": 1,
        "app": APP_ID,
        "inst": instance,
        "tg": int(tg_id or 0),
        "days": int(days or 0),
        "until": int(until or 0),
        "iat": now,
        "exp": now + TOKEN_TTL_S,
        "n": secrets.token_hex(8),
    }
    body = b64u_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    sig = ed25519_sign(seed, body.encode("ascii"))
    return f"{body}.{b64u_encode(sig)}"


# ------------------------------------------------------------------ aplikacja WSGI
class LicenseApp:
    """Endpointy licencji. ``store`` musi mieć: get/set/delete/list_all/run_transaction."""

    def __init__(self, store: Any, seed: bytes | None = None, admin_token: str = ""):
        self.store = store
        self.seed = seed
        self.admin_token = str(admin_token or "")

    # -------------------------------------------------------------- WSGI
    def __call__(self, environ: dict[str, Any], start_response):
        try:
            status, data = self._dispatch(environ)
        except Exception as exc:  # noqa: BLE001
            log.exception("license server error")
            status, data = 500, {"ok": False, "error": f"błąd serwera: {str(exc)[:160]}"}
        body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        phrase = HTTPStatus(status).phrase
        start_response(
            f"{status} {phrase}",
            [
                ("Content-Type", "application/json; charset=utf-8"),
                ("Content-Length", str(len(body))),
                ("Cache-Control", "no-store"),
            ],
        )
        return [body]

    def _dispatch(self, environ: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        method = str(environ.get("REQUEST_METHOD") or "GET").upper()
        path = str(environ.get("PATH_INFO") or "/").rstrip("/") or "/"

        if method == "GET" and path in ("/", "/health"):
            return 200, {
                "ok": True,
                "service": "VintedBot license server (Google Cloud Run)",
                "version": 1,
                "token_key_ready": bool(self.seed),
            }

        if method == "POST" and path == "/api/request":
            return self._handle_request(self._read_body(environ))
        if method == "POST" and path == "/api/activate":
            return self._handle_activate(self._read_body(environ))
        if method == "POST" and path == "/api/status":
            return self._handle_status(self._read_body(environ))

        if path.startswith("/api/admin/"):
            token = str(environ.get("HTTP_X_ADMIN_TOKEN") or "")
            if not _safe_equal(self.admin_token, token):
                return 401, {"ok": False, "error": "zły admin_token"}
            return self._handle_admin(method, path, self._read_body(environ))

        return 404, {"ok": False, "error": "nie znaleziono"}

    @staticmethod
    def _read_body(environ: dict[str, Any]) -> dict[str, Any]:
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0 or length > MAX_BODY:
            return {}
        raw = environ["wsgi.input"].read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            return {}
        return data if isinstance(data, dict) else {}

    # -------------------------------------------------------------- /api/request
    def _handle_request(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        instance = normalize_instance(body.get("instance"))
        if not instance:
            return 400, {"ok": False, "error": "bad_instance"}
        tg_id = _as_int(body.get("tg_id"), 0) or 0
        if tg_id <= 0:
            return 400, {"ok": False, "error": "bad_user"}
        username = _clean_username(body.get("username"))
        now = now_sec()
        idx_key = f"reqby:{instance}:{tg_id}"

        def tx(tx: Any) -> dict[str, Any]:
            idx = tx.get(idx_key) or {}
            code = normalize_req_code(idx.get("code") if isinstance(idx, dict) else "")
            rec = tx.get(f"req:{code}") if code else None
            if not isinstance(rec, dict) or rec.get("instance") != instance or int(rec.get("expires_ts") or 0) <= now:
                code = f"VB-{rand_code(4)}-{rand_code(4)}"
                rec = {
                    "instance": instance,
                    "tg_id": tg_id,
                    "username": username,
                    "created_at": now_text(),
                    "created_ts": now,
                    "expires_ts": now + REQUEST_TTL_S,
                    "issued_code": "",
                }
                tx.set(f"req:{code}", rec)
                tx.set(idx_key, {"code": code})
            return {
                "ok": True,
                "code": code,
                "expires_at": int(rec.get("expires_ts") or 0),
                "issued": bool(rec.get("issued_code")),
            }

        return 200, self.store.run_transaction(tx)

    # -------------------------------------------------------------- /api/activate
    def _fail_attempt(self, instance: str, error: str) -> dict[str, Any]:
        attempts_key = f"attempts:{instance}"
        now = now_sec()

        def tx(tx: Any) -> dict[str, Any]:
            att = tx.get(attempts_key) or {}
            failed = int((att or {}).get("failed") or 0) + 1 if isinstance(att, dict) else 1
            if failed >= MAX_FAILS:
                tx.set(f"blocked:{instance}", {"blocked_at": now_text(), "failed": failed})
                return {"ok": False, "error": "blocked", "attempts_left": 0}
            tx.set(attempts_key, {"failed": failed, "updated_ts": now})
            return {"ok": False, "error": error, "attempts_left": MAX_FAILS - failed}

        return self.store.run_transaction(tx)

    def _handle_activate(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        instance = normalize_instance(body.get("instance"))
        if not instance:
            return 400, {"ok": False, "error": "bad_instance"}
        tg_id = _as_int(body.get("tg_id"), 0) or 0
        if tg_id <= 0:
            return 400, {"ok": False, "error": "bad_user"}
        username = _clean_username(body.get("username"))
        code = normalize_act_code(body.get("code"))
        if not code:
            return 200, {"ok": False, "error": "bad_code"}

        if self.store.get(f"blocked:{instance}"):
            return 200, {"ok": False, "error": "blocked", "attempts_left": 0}

        now = now_sec()
        code_key = f"code:{code}"
        lic_key = f"lic:{instance}"

        def tx(tx: Any) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
            rec = tx.get(code_key)
            if not isinstance(rec, dict):
                return "bad_code", {}, None
            if rec.get("used_ts"):
                return "used", rec, rec
            if int(rec.get("expires_ts") or 0) <= now:
                return "expired", rec, None
            if rec.get("instance") != instance:
                return "wrong_instance", rec, None
            if int(rec.get("tg_id") or 0) != tg_id:
                return "wrong_user", rec, None

            # Wszystkie odczyty przed zapisami (wymóg transakcji Firestore).
            existing = tx.get(lic_key) or {}
            days = _digits_days(rec.get("days"))
            until = 0
            if days > 0:
                cur = int((existing or {}).get("until") or 0) if isinstance(existing, dict) else 0
                until = (cur if cur > now else now) + days * 86400
            used = dict(rec)
            used.update(
                {
                    "used_ts": now,
                    "used_at": now_text(),
                    "used_by_tg": tg_id,
                    "used_by_username": username,
                    "used_nonce": secrets.token_hex(8),
                }
            )
            licence = {
                "instance": instance,
                "tg_id": tg_id,
                "username": username,
                "days": days,
                "until": until,
                "activated_at": now_text(),
                "activated_ts": now,
                "last_code": code[-4:],
            }
            tx.set(code_key, used)
            tx.set(lic_key, licence)
            tx.delete(f"attempts:{instance}")
            return "ok", licence, used

        status, licence, _used = self.store.run_transaction(tx)
        if status != "ok":
            if status in ("wrong_instance", "wrong_user", "bad_code"):
                return 200, self._fail_attempt(instance, status)
            if status == "used":
                return 200, {"ok": False, "error": "used", "used_at": str((_used or {}).get("used_at") or "")}
            return 200, {"ok": False, "error": status}

        token = issue_token(self.seed, instance, tg_id, int(licence["days"]), int(licence["until"]))
        if not token:
            return 500, {"ok": False, "error": "token_key"}
        return 200, {
            "ok": True,
            "token": token,
            "until": int(licence["until"]),
            "days": int(licence["days"]),
            "instance": instance,
            "activated_at": licence["activated_at"],
        }

    # -------------------------------------------------------------- /api/status
    def _handle_status(self, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        instance = normalize_instance(body.get("instance"))
        if not instance:
            return 400, {"ok": False, "error": "bad_instance"}
        lic = self.store.get(f"lic:{instance}")
        revoked = self.store.get(f"revoked:{instance}")
        blocked = self.store.get(f"blocked:{instance}")
        if blocked:
            return 200, {"ok": True, "active": False, "reason": "blocked"}
        if revoked:
            return 200, {"ok": True, "active": False, "reason": "revoked"}
        if not isinstance(lic, dict):
            return 200, {"ok": True, "active": False, "reason": "none"}

        now = now_sec()
        until = int(lic.get("until") or 0)
        days = int(lic.get("days") or 0)
        if until > 0 and now >= until:
            return 200, {"ok": True, "active": False, "reason": "expired", "until": until, "days": days}
        token = issue_token(self.seed, instance, int(lic.get("tg_id") or 0), days, until)
        if not token:
            return 500, {"ok": False, "error": "token_key"}
        return 200, {"ok": True, "active": True, "token": token, "until": until, "days": days}

    # -------------------------------------------------------------- /api/admin/*
    def _handle_admin(self, method: str, path: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        if method == "GET" and path == "/api/admin/list":
            out: dict[str, Any] = {"ok": True, "lic": {}, "req": {}, "revoked": {}, "blocked": {}}
            for key, value in self.store.list_all().items():
                for name, prefix in (("lic", "lic:"), ("req", "req:"), ("revoked", "revoked:"), ("blocked", "blocked:")):
                    if key.startswith(prefix):
                        out[name][key[len(prefix):]] = value
                        break
            return 200, out

        if method != "POST":
            return 404, {"ok": False, "error": "not_found"}

        if path == "/api/admin/issue":
            req = normalize_req_code(body.get("req"))
            if not req:
                return 200, {"ok": False, "error": "bad_request"}
            req_key = f"req:{req}"
            rec = self.store.get(req_key)
            if not isinstance(rec, dict):
                return 200, {"ok": False, "error": "bad_request"}
            now = now_sec()
            if int(rec.get("expires_ts") or 0) <= now:
                return 200, {"ok": False, "error": "expired"}
            days = _digits_days(body.get("days"))
            code = f"VNT-{rand_code(4)}-{rand_code(4)}-{rand_code(4)}"
            old_code = normalize_act_code(rec.get("issued_code"))
            code_rec = {
                "req": req,
                "instance": rec.get("instance"),
                "tg_id": int(rec.get("tg_id") or 0),
                "username": rec.get("username") or "",
                "days": days,
                "created_at": now_text(),
                "created_ts": now,
                "expires_ts": now + CODE_TTL_S,
            }

            def tx(tx: Any) -> bool:
                current = tx.get(req_key)
                if not isinstance(current, dict):
                    return False
                old = tx.get(f"code:{old_code}") if old_code else None
                if isinstance(old, dict) and not old.get("used_ts"):
                    tx.delete(f"code:{old_code}")
                tx.set(f"code:{code}", code_rec)
                current = dict(current)
                current.update(
                    {
                        "issued_code": code,
                        "issued_at": now_text(),
                        "issued_ts": now,
                        "issued_days": days,
                    }
                )
                tx.set(req_key, current)
                return True

            if not self.store.run_transaction(tx):
                return 200, {"ok": False, "error": "bad_request"}
            return 200, {
                "ok": True,
                "code": code,
                "req": req,
                "instance": rec.get("instance"),
                "tg_id": int(rec.get("tg_id") or 0),
                "username": rec.get("username") or "",
                "days": days,
                "expires_at": code_rec["expires_ts"],
            }

        if path in ("/api/admin/revoke", "/api/admin/block"):
            instance = normalize_instance(body.get("instance"))
            if not instance:
                return 400, {"ok": False, "error": "bad_instance"}
            reason = str(body.get("reason") or "").strip()[:300]
            if path.endswith("/revoke"):
                entry = {"reason": reason, "revoked_at": now_text()}
                self.store.set(f"revoked:{instance}", entry)
                return 200, {"ok": True, "revoked": instance, "entry": entry}
            self.store.set(f"blocked:{instance}", {"reason": reason, "blocked_at": now_text()})
            return 200, {"ok": True, "blocked": instance}

        if path in ("/api/admin/restore", "/api/admin/unblock"):
            instance = normalize_instance(body.get("instance"))
            if not instance:
                return 400, {"ok": False, "error": "bad_instance"}
            if path.endswith("/restore"):
                existed = self.store.get(f"revoked:{instance}") is not None
                self.store.delete(f"revoked:{instance}")
                return 200, {"ok": True, "restored": instance, "existed": existed}
            existed = self.store.get(f"blocked:{instance}") is not None
            self.store.delete(f"blocked:{instance}")
            self.store.delete(f"attempts:{instance}")
            return 200, {"ok": True, "unblocked": instance, "existed": existed}

        return 404, {"ok": False, "error": "not_found"}
