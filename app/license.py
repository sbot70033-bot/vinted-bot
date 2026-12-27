"""Offline licence keys for the paid edition (HMAC-signed, no server needed).

Key format:  VNT-<base32 payload>-<base32 hmac>
Example:     VNT-MVYxfQTExMzk1ZmYy-7K3Q0A2B
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

PREFIX = "VNT"
VERSION = "V1"


def _b32encode(raw: bytes) -> str:
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def _b32decode(text: str) -> bytes:
    pad = "=" * ((8 - len(text) % 8) % 8)
    return base64.b32decode(text + pad, casefold=True)


def _sign(payload: bytes, secret: str) -> bytes:
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest()[:8]


def generate_key(secret: str, note: str = "") -> str:
    """Create a new key. ``note`` is stored inside the key (e.g. buyer name or order id)."""
    clean = "".join(ch for ch in note if ch.isalnum() or ch in "-_")[:20]
    payload = f"{VERSION}|{clean}|{secrets.token_hex(4)}".encode("utf-8")
    return f"{PREFIX}-{_b32encode(payload)}-{_b32encode(_sign(payload, secret))}"


def normalize_key(key: str) -> str:
    return "".join((key or "").strip().upper().split())


def verify_key(key: str, secret: str) -> str | None:
    """Return the note stored in the key when the signature is valid, otherwise None."""
    norm = normalize_key(key)
    parts = norm.split("-")
    if len(parts) < 3 or parts[0] != PREFIX:
        return None
    sig_part = parts[-1]
    payload_part = "".join(parts[1:-1])
    try:
        payload = _b32decode(payload_part)
        sig = _b32decode(sig_part)
    except Exception:
        return None
    if not hmac.compare_digest(sig, _sign(payload, secret)):
        return None
    try:
        version, note, _nonce = payload.decode("utf-8").split("|")
    except ValueError:
        return None
    if version != VERSION:
        return None
    return note
