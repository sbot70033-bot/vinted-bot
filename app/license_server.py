"""Licencja serwerowa (parowanie kodem) — część kliencka + weryfikacja tokenów Ed25519.

Przepływ:
  1. Kupujący pisze do bota /kod  ->  bot prosi serwer o kod zgłoszenia (VB-XXXX-XXXX) i pokazuje go.
  2. Kupujący wysyła kod sprzedawcy. Sprzedawca wydaje kod aktywacyjny (VNT-XXXX-XXXX-XXXX)
     przez /wydaj w swoim bocie (żądanie do serwera z ADMIN_TOKEN).
  3. Kupujący wpisuje /aktywuj VNT-...  ->  bot wysyła kod na serwer; serwer sprawdza,
     że kod istnieje, jest nieużyty, nieprzeterminowany i przypisany do TEGO bota (instance),
     oznacza kod jako użyty (jednorazowy) i zwraca podpisany token licencji.

Token jest podpisany kluczem prywatnym Ed25519, który zna tylko serwer; bot ma wbudowany
klucz publiczny (LICENSE_PUBLIC_KEY) i sam sprawdza podpis. Dzięki temu nikt bez serwera
nie wygeneruje ważnego tokenu. Bot łączy się z serwerem co LICENSE_CHECK_INTERVAL s
(/api/status) i działa offline maksymalnie LICENSE_GRACE_HOURS godzin.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
import time
from typing import Any

import requests

from . import config

APP_ID = "vintedbot"
TOKEN_TTL = 3600
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 znaki, bez I/O/0/1 — dzieli 256, więc losowanie bez stronniczości

# Klucz publiczny Ed25519 serwera licencji (para kluczy jest w Cloud Run jako sekret TOKEN_KEY).
# Można go nadpisać zmienną LICENSE_PUBLIC_KEY w .env (np. po rotacji kluczy).
DEFAULT_PUBLIC_KEY = "fB10OAWXMoqOO6nKMRUHTnVH7W-viJqiUmXZioodpfU"

META_INSTANCE = "lic_instance"
META_TOKEN = "lic_token"
META_REASON = "lic_reason"
META_CHECKED = "lic_checked_at"

_REQ_RE = re.compile(r"^VB-[A-Z2-9]{4}-[A-Z2-9]{4}$")
_CODE_RE = re.compile(r"^VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$")
_INST_RE = re.compile(r"^[0-9a-f]{32}$")


class ServerUnavailable(Exception):
    """Serwer licencji nieosiągalny / niepoprawna odpowiedź."""


# --------------------------------------------------------------------- kody
def normalize_request_code(text: Any) -> str:
    """'vb xxxx yyyy' -> 'VB-XXXX-YYYY' (albo '' gdy niepoprawny)."""
    s = re.sub(r"[^A-Z0-9]", "", str(text or "").upper())
    if s.startswith("VB"):
        s = s[2:]
    if len(s) != 8 or any(ch not in ALPHABET for ch in s):
        return ""
    return f"VB-{s[:4]}-{s[4:]}"


def normalize_activation_code(text: Any) -> str:
    """'vnt xxxxxxxxxxxx' -> 'VNT-XXXX-XXXX-XXXX' (albo '' gdy niepoprawny)."""
    s = re.sub(r"[^A-Z0-9]", "", str(text or "").upper())
    if s.startswith("VNT"):
        s = s[3:]
    if len(s) != 12 or any(ch not in ALPHABET for ch in s):
        return ""
    return f"VNT-{s[:4]}-{s[4:8]}-{s[8:]}"


def normalize_instance(text: Any) -> str:
    """Identyfikator instalacji bota: 32 znaki hex (albo '' gdy niepoprawny)."""
    s = str(text or "").strip().lower()
    return s if _INST_RE.match(s) else ""


# ------------------------------------------------------------------ Ed25519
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


def _ed_decode(s: bytes) -> tuple:
    if len(s) != 32:
        raise ValueError("zły punkt")
    y = int.from_bytes(s, "little") & ((1 << 255) - 1)
    sign = s[31] >> 7
    if y >= _P:
        raise ValueError("zły punkt")
    x = _xrecover(y)
    if (x & 1) != sign:
        x = _P - x
    if (-x * x + y * y - 1 - _D * x * x * y * y) % _P != 0:
        raise ValueError("zły punkt")
    return (x, y, 1, (x * y) % _P)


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
    """Podpis Ed25519 (RFC 8032). Używane przez narzędzia sprzedawcy i testy."""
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


def ed25519_verify(public_key: bytes, message: bytes, signature: bytes) -> bool:
    try:
        if len(public_key) != 32 or len(signature) != 64:
            return False
        a_pt = _ed_decode(public_key)
        r_pt = _ed_decode(signature[:32])
        s = int.from_bytes(signature[32:], "little")
        if s >= _L:
            return False
        h = int.from_bytes(hashlib.sha512(signature[:32] + public_key + message).digest(), "little") % _L
        return _ed_encode(_ed_mul(_ED_B, s)) == _ed_encode(_ed_add(r_pt, _ed_mul(a_pt, h)))
    except Exception:
        return False


def b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def b64u_decode(text: str) -> bytes:
    s = str(text or "")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def parse_public_key(text: Any) -> bytes | None:
    """Klucz publiczny: base64 / base64url / hex (32 bajty)."""
    s = str(text or "").strip()
    if not s:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", s):
        return bytes.fromhex(s)
    try:
        raw = b64u_decode(s.replace("+", "-").replace("/", "_"))
        return raw if len(raw) == 32 else None
    except Exception:
        return None


def jwk_from_seed(seed: bytes) -> dict[str, str]:
    """Prywatny klucz JWK (sekret Cloud Run / Secret Manager: TOKEN_KEY)."""
    return {"kty": "OKP", "crv": "Ed25519", "d": b64u_encode(seed), "x": b64u_encode(ed25519_public_from_seed(seed))}


def new_seed() -> bytes:
    return secrets.token_bytes(32)


# ------------------------------------------------------------- weryfikacja tokenu
def _public_key() -> bytes | None:
    """Klucz publiczny serwera: LICENSE_PUBLIC_KEY z .env albo wbudowany DEFAULT_PUBLIC_KEY."""
    return parse_public_key(config.LICENSE_PUBLIC_KEY or DEFAULT_PUBLIC_KEY)


def enabled() -> bool:
    """Czy ten bot korzysta z serwera licencji (LICENSE_SERVER_URL ustawione)."""
    return bool(_base_url())


def verify_token(token: str, instance: str, public_key: str | None = None, now: float | None = None) -> tuple[bool, dict[str, Any], str]:
    """Sprawdza podpis i powiązanie tokenu z instancją. Zwraca (ok, payload, powód).

    Nie sprawdza tu daty wygaśnięcia licencji ani okresu karencji — robi to ``active_state``.
    """
    try:
        parts = str(token or "").split(".")
        if len(parts) != 2:
            return False, {}, "format"
        body_b64, sig_b64 = parts
        body = b64u_decode(body_b64)
        sig = b64u_decode(sig_b64)
        pub = parse_public_key(public_key) if public_key is not None else _public_key()
        if not pub:
            return False, {}, "config"
        if not ed25519_verify(pub, body_b64.encode("ascii"), sig):
            return False, {}, "signature"
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("v") != 1:
            return False, {}, "version"
        if payload.get("app") != APP_ID:
            return False, {}, "app"
        if str(payload.get("inst") or "") != str(instance):
            return False, payload, "instance"
        try:
            iat = int(payload.get("iat") or 0)
            exp = int(payload.get("exp") or 0)
        except (TypeError, ValueError):
            return False, payload, "iat"
        now_ts = time.time() if now is None else float(now)
        if exp < iat or exp - iat > TOKEN_TTL + 120:
            return False, payload, "ttl"
        if iat > now_ts + 300:
            return False, payload, "iat"
        return True, payload, ""
    except Exception as exc:  # noqa: BLE001
        return False, {}, f"error: {str(exc)[:60]}"


# ------------------------------------------------------------------ stan w DB
def instance_id(db) -> str:
    """Stały identyfikator tej instalacji bota (losowy, 32 znaki hex) — zapisany w bazie."""
    cur = (db.get_meta(META_INSTANCE, "") or "").strip()
    if _INST_RE.match(cur):
        return cur
    fresh = secrets.token_hex(16)
    db.set_meta(META_INSTANCE, fresh)
    return fresh


def active_state(db, now: float | None = None) -> tuple[bool, dict[str, Any]]:
    """Czy ta instalacja ma ważną licencję (na podstawie zapisanego tokenu, bez sieci)."""
    now_ts = time.time() if now is None else float(now)
    inst = instance_id(db)
    token = (db.get_meta(META_TOKEN, "") or "").strip()
    if not token:
        return False, {"reason": (db.get_meta(META_REASON, "") or "none")}
    ok, payload, why = verify_token(token, inst, None, now=now_ts)
    if not ok:
        return False, {"reason": why or "token"}
    iat = int(payload.get("iat") or 0)
    until = int(payload.get("until") or 0)
    days = int(payload.get("days") or 0)
    info = {"until": until, "days": days, "last_ok": iat}
    if now_ts - iat > config.LICENSE_GRACE_HOURS * 3600:
        return False, {"reason": "stale", **info}
    if until and now_ts >= until:
        return False, {"reason": "expired", **info}
    return True, info


def instance_active(db, now: float | None = None) -> bool:
    return active_state(db, now)[0]


def _store_token(db, token: str) -> tuple[bool, dict[str, Any]]:
    inst = instance_id(db)
    ok, payload, _why = verify_token(token, inst, None)
    if not ok:
        return False, {}
    db.set_meta(META_TOKEN, token)
    db.set_meta(META_REASON, "")
    db.set_meta(META_CHECKED, str(int(time.time())))
    return True, payload


def _clear_token(db, reason: str) -> None:
    db.set_meta(META_TOKEN, "")
    db.set_meta(META_REASON, reason or "none")
    db.set_meta(META_CHECKED, str(int(time.time())))


# --------------------------------------------------------------- HTTP do serwera
def _base_url() -> str:
    return (config.LICENSE_SERVER_URL or "").strip().rstrip("/")


def _post(path: str, payload: dict[str, Any], admin: bool = False, timeout: float = 8.0) -> dict[str, Any]:
    base = _base_url()
    if not base:
        raise ServerUnavailable("brak LICENSE_SERVER_URL")
    headers = {"User-Agent": "VintedBot-license-client/1"}
    if admin:
        headers["X-Admin-Token"] = config.LICENSE_ADMIN_TOKEN or ""
    try:
        resp = requests.post(base + path, json=payload, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise ServerUnavailable(str(exc)[:200]) from exc
    try:
        data = resp.json()
    except ValueError as exc:
        raise ServerUnavailable(f"HTTP {resp.status_code}") from exc
    if not isinstance(data, dict):
        raise ServerUnavailable(f"HTTP {resp.status_code}")
    return data


def _get(path: str, admin: bool = False, timeout: float = 8.0) -> dict[str, Any]:
    base = _base_url()
    if not base:
        raise ServerUnavailable("brak LICENSE_SERVER_URL")
    headers = {"User-Agent": "VintedBot-license-client/1"}
    if admin:
        headers["X-Admin-Token"] = config.LICENSE_ADMIN_TOKEN or ""
    try:
        resp = requests.get(base + path, headers=headers, timeout=timeout)
    except requests.RequestException as exc:
        raise ServerUnavailable(str(exc)[:200]) from exc
    try:
        data = resp.json()
    except ValueError as exc:
        raise ServerUnavailable(f"HTTP {resp.status_code}") from exc
    if not isinstance(data, dict):
        raise ServerUnavailable(f"HTTP {resp.status_code}")
    return data


def request_code(db, tg_id: int, username: str | None = None) -> dict[str, Any]:
    """Prosi serwer o kod zgłoszenia dla tej instalacji (VB-XXXX-XXXX)."""
    try:
        return _post("/api/request", {"instance": instance_id(db), "tg_id": int(tg_id), "username": username or ""})
    except ServerUnavailable:
        return {"ok": False, "error": "network"}


def activate(db, code: str, tg_id: int, username: str | None = None) -> dict[str, Any]:
    """Wpisanie kodu aktywacyjnego (/aktywuj VNT-...). Kod jest jednorazowy."""
    norm = normalize_activation_code(code)
    if not norm:
        return {"ok": False, "error": "bad_code", "local": True}
    try:
        data = _post(
            "/api/activate",
            {"code": norm, "instance": instance_id(db), "tg_id": int(tg_id), "username": username or ""},
        )
    except ServerUnavailable:
        return {"ok": False, "error": "network"}
    if data.get("ok") and data.get("token"):
        ok, payload = _store_token(db, str(data["token"]))
        if not ok:
            return {"ok": False, "error": "bad_token"}
        data["payload"] = payload
    return data


def refresh(db) -> tuple[bool, dict[str, Any]]:
    """Odpytuje serwer o stan licencji (/api/status). Przy braku sieci zostaje ważny token z karencją."""
    try:
        data = _post("/api/status", {"instance": instance_id(db)})
    except ServerUnavailable:
        ok, info = active_state(db)
        return ok, info
    if data.get("ok") and data.get("active") and data.get("token"):
        ok, payload = _store_token(db, str(data["token"]))
        if ok:
            until = int(payload.get("until") or 0)
            days = int(payload.get("days") or 0)
            return True, {"until": until, "days": days, "last_ok": int(payload.get("iat") or 0)}
        _clear_token(db, "bad_token")
        return False, {"reason": "bad_token"}
    if data.get("ok"):
        reason = str(data.get("reason") or "none")
        _clear_token(db, reason)
        return False, {"reason": reason}
    return False, {"reason": str(data.get("error") or "server")}


# -------------------------------------------------------------- narzędzia admina (sprzedawca)
def admin_configured() -> bool:
    return bool(_base_url() and (config.LICENSE_ADMIN_TOKEN or "").strip())


def admin_issue(req_code: str, days: int = 0) -> dict[str, Any]:
    req = normalize_request_code(req_code)
    if not req:
        return {"ok": False, "error": "bad_request_code"}
    try:
        return _post("/api/admin/issue", {"req": req, "days": int(days)}, admin=True)
    except ServerUnavailable:
        return {"ok": False, "error": "network"}


def admin_list() -> dict[str, Any]:
    try:
        return _get("/api/admin/list", admin=True)
    except ServerUnavailable:
        return {"ok": False, "error": "network"}


def admin_action(action: str, instance: str) -> dict[str, Any]:
    if action not in ("revoke", "restore", "block", "unblock"):
        return {"ok": False, "error": "bad_action"}
    try:
        return _post(f"/api/admin/{action}", {"instance": (instance or "").strip()}, admin=True)
    except ServerUnavailable:
        return {"ok": False, "error": "network"}


def health() -> dict[str, Any]:
    try:
        return _get("/health")
    except ServerUnavailable:
        return {"ok": False, "error": "network"}
