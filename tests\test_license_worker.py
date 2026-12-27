"""Test serwera licencji: Worker (Node, WebCrypto Ed25519) <-> klient Python (app/license_server.py).

Uruchomienie:  python tests/test_license_worker.py
Czesc 1 odpala tests/test_worker_license.mjs (prawdziwy worker.js w pamieci) i sprawdza w Pythonie,
czy podpisany przez Worker token przechodzi verify_token() (międzyjezykowa zgodność Ed25519).
Czesc 2 sprawdza warstwę klienta (payloady, nagłówki, zapis tokenu, karencja offline, błędy sieci).
"""
from __future__ import annotations

import base64
import json
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config as app_config  # noqa: E402
from app import license as legacy  # noqa: E402
from app import license_server as ls  # noqa: E402
from app.db import DB  # noqa: E402


def _b64u_decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_worker_token_verified_in_python():
    node = shutil.which("node")
    if not node:
        print("SKIP: brak node — pomijam test worker.js")
        return
    proc = subprocess.run(
        [node, str(ROOT / "tests" / "test_worker_license.mjs")],
        capture_output=True,
        text=True,
        timeout=180,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr[-2000:] or proc.stdout[-2000:]
    data = json.loads(proc.stdout.strip().splitlines()[-1])
    assert data["ok"] is True, data
    token, inst, tg, pub = data["token"], data["instance"], int(data["tg_id"]), data["public_key"]

    body_b64 = token.split(".")[0]
    payload = json.loads(_b64u_decode(body_b64))
    assert payload["app"] == "vintedbot" and payload["inst"] == inst and payload["tg"] == tg
    now = int(payload["iat"]) + 60

    ok, pl, why = ls.verify_token(token, inst, pub, now=now)
    assert ok and why == "", (ok, why)
    assert pl["days"] == 30 and pl["until"] > now and pl["exp"] - pl["iat"] == 3600, pl

    # token związany z instalacją
    ok2, _, why2 = ls.verify_token(token, "f" * 32, pub, now=now)
    assert not ok2 and why2 == "instance", (ok2, why2)
    # zmanipulowany token
    tampered = body_b64[:-2] + ("AA" if not body_b64.endswith("AA") else "BB") + "." + token.split(".")[1]
    ok3, _, _ = ls.verify_token(tampered, inst, pub, now=now)
    assert not ok3
    # inny klucz publiczny
    other_pub = ls.b64u_encode(ls.ed25519_public_from_seed(ls.new_seed()))
    ok4, _, why4 = ls.verify_token(token, inst, other_pub, now=now)
    assert not ok4 and why4 == "signature", (ok4, why4)


class _FakeTransport:
    """Podmienia _post/_get — sprawdza, co klient wysyła i jak obrabia odpowiedzi."""

    def __init__(self, seed: bytes, instance: str):
        self.seed = seed
        self.instance = instance
        self.posts: list[tuple[str, dict, bool]] = []
        self.gets: list[tuple[str, bool]] = []
        self.mode = "ok"
        self.next_days = 30
        self.next_until = 0

    def token(self, inst: str, tg: int, days: int, until: int, iat: int | None = None) -> str:
        now = int(time.time()) if iat is None else int(iat)
        payload = {"v": 1, "app": "vintedbot", "inst": inst, "tg": tg, "days": days, "until": until, "iat": now, "exp": now + 3600, "n": "aa"}
        body = ls.b64u_encode(json.dumps(payload, separators=(",", ":")).encode())
        return body + "." + ls.b64u_encode(ls.ed25519_sign(self.seed, body.encode("ascii")))

    def post(self, path, payload, admin=False, timeout=8.0):
        self.posts.append((path, dict(payload), admin))
        if self.mode == "down":
            raise ls.ServerUnavailable("network down")
        if path == "/api/request":
            return {"ok": True, "code": "VB-ABCD-EFGH", "expires_at": int(time.time()) + 3600, "issued": False}
        if path == "/api/activate":
            if self.mode == "wrong_instance":
                return {"ok": True, "token": self.token("0" * 32, 222, 30, 0)}
            if self.mode == "used":
                return {"ok": False, "error": "used"}
            return {"ok": True, "token": self.token(self.instance, 222, self.next_days, self.next_until), "until": self.next_until, "days": self.next_days, "instance": self.instance}
        if path == "/api/status":
            if self.mode == "inactive":
                return {"ok": True, "active": False, "reason": "revoked"}
            if self.mode == "ok":
                return {"ok": True, "active": True, "token": self.token(self.instance, 222, self.next_days, self.next_until), "until": self.next_until, "days": self.next_days}
        if path == "/api/admin/issue":
            return {"ok": True, "code": "VNT-ABCD-EFGH-JKLM", "req": payload["req"], "days": payload["days"]}
        if path.startswith("/api/admin/"):
            return {"ok": True, path.rsplit("/", 1)[1]: payload.get("instance")}
        return {"ok": False, "error": "not_found"}

    def get(self, path, admin=False, timeout=8.0):
        self.gets.append((path, admin))
        if self.mode == "down":
            raise ls.ServerUnavailable("network down")
        return {"ok": True, "lic": {}, "req": {}}


def test_client_layer():
    saved_cfg = {k: getattr(app_config, k) for k in ("LICENSE_SERVER_URL", "LICENSE_PUBLIC_KEY", "LICENSE_ADMIN_TOKEN", "LICENSE_GRACE_HOURS")}
    orig_post, orig_get = ls._post, ls._get
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(Path(tmp) / "t.db")
            inst = ls.instance_id(db)
            assert ls.normalize_instance(inst) == inst and ls.normalize_instance("xyz") == ""
            seed = ls.new_seed()
            pub = ls.b64u_encode(ls.ed25519_public_from_seed(seed))
            app_config.LICENSE_PUBLIC_KEY = pub
            tr = _FakeTransport(seed, inst)

            # brak URL -> tryb offline
            app_config.LICENSE_SERVER_URL = ""
            app_config.LICENSE_ADMIN_TOKEN = ""
            assert ls.enabled() is False and ls.admin_configured() is False
            assert ls.request_code(db, 222, "u") == {"ok": False, "error": "network"}
            assert ls.active_state(db)[0] is False and ls.active_state(db)[1]["reason"] == "none"

            app_config.LICENSE_SERVER_URL = "https://example.workers.dev/"
            app_config.LICENSE_ADMIN_TOKEN = ""
            assert ls._base_url() == "https://example.workers.dev"
            assert ls.enabled() is True and ls.admin_configured() is False
            ls._post, ls._get = tr.post, tr.get

            # /kod
            res = ls.request_code(db, 222, "kupujacy")
            assert res["ok"] and res["code"] == "VB-ABCD-EFGH"
            assert tr.posts[-1][0] == "/api/request" and tr.posts[-1][1]["instance"] == inst and tr.posts[-1][1]["tg_id"] == 222 and not tr.posts[-1][2]

            # zły format kodu -> lokalnie, bez sieci
            n = len(tr.posts)
            assert ls.activate(db, "VNT-BAD", 222)["error"] == "bad_code"
            assert len(tr.posts) == n

            # aktywacja: serwer zwraca token podpisany dla TEJ instalacji
            tr.next_days, tr.next_until = 30, int(time.time()) + 30 * 86400
            res = ls.activate(db, "vnt abcd efgh jklm", 222, "kupujacy")
            assert res["ok"] and res["payload"]["inst"] == inst and res["payload"]["days"] == 30, res
            assert tr.posts[-1][1]["code"] == "VNT-ABCD-EFGH-JKLM" and tr.posts[-1][1]["instance"] == inst
            ok, info = ls.active_state(db)
            assert ok and info["until"] == tr.next_until and info["days"] == 30, info
            assert ls.instance_active(db) is True
            assert db.get_meta(ls.META_TOKEN)

            # ponowne użycie tego samego kodu -> "used", token zostaje (licencja nadal ważna)
            tr.mode = "used"
            res = ls.activate(db, "VNT-ABCD-EFGH-JKLM", 999)
            assert res == {"ok": False, "error": "used"}
            assert ls.instance_active(db) is True
            tr.mode = "ok"

            # serwer przysyła token dla innej instalacji -> odrzucony, nie zapisany
            with tempfile.TemporaryDirectory() as tmp2:
                db2 = DB(Path(tmp2) / "t2.db")
                ls.instance_id(db2)
                tr.mode = "wrong_instance"
                res = ls.activate(db2, "VNT-ABCD-EFGH-JKLM", 222)
                assert res == {"ok": False, "error": "bad_token"}, res
                assert not ls.instance_active(db2)
                tr.mode = "ok"

            # refresh: aktywna -> nowy token; nieaktywna (revoked) -> token czyszczony
            tr.mode = "ok"
            ok, info = ls.refresh(db)
            assert ok and info["days"] == 30
            assert tr.posts[-1][0] == "/api/status"
            tr.mode = "inactive"
            ok, info = ls.refresh(db)
            assert not ok and info["reason"] == "revoked", info
            assert db.get_meta(ls.META_TOKEN, "") == ""
            assert not ls.instance_active(db)
            tr.mode = "ok"

            # brak sieci: refresh zostawia ważny token (karencja), a po przekroczeniu karencji licencja gaśnie
            res = ls.activate(db, "VNT-ABCD-EFGH-JKLM", 222)
            assert res["ok"]
            app_config.LICENSE_GRACE_HOURS = 24
            tr.mode = "down"
            ok, info = ls.refresh(db)
            assert ok, info
            assert ls.request_code(db, 222) == {"ok": False, "error": "network"}
            assert ls.instance_active(db) is True
            assert ls.instance_active(db, now=time.time() + 25 * 3600) is False
            assert ls.active_state(db, now=time.time() + 25 * 3600)[1]["reason"] == "stale"
            tr.mode = "ok"

            # admin: bez tokenu admin_configured False; z tokenem issue/akcje/list
            assert ls.admin_configured() is False
            app_config.LICENSE_ADMIN_TOKEN = "sekret"
            assert ls.admin_configured() is True
            r = ls.admin_issue("vb abcdefgh", 30)
            assert r["ok"] and r["code"] == "VNT-ABCD-EFGH-JKLM"
            assert tr.posts[-1][0] == "/api/admin/issue" and tr.posts[-1][1] == {"req": "VB-ABCD-EFGH", "days": 30} and tr.posts[-1][2] is True
            assert ls.admin_issue("zle", 30) == {"ok": False, "error": "bad_request_code"}
            for act in ("revoke", "restore", "block", "unblock"):
                r = ls.admin_action(act, inst)
                assert r["ok"] and tr.posts[-1][0] == f"/api/admin/{act}" and tr.posts[-1][2] is True
            assert ls.admin_action("hack", inst) == {"ok": False, "error": "bad_action"}
            r = ls.admin_list()
            assert r["ok"] and tr.gets[-1] == ("/api/admin/list", True)
            tr.mode = "down"
            assert ls.admin_list() == {"ok": False, "error": "network"}
            assert ls.health() == {"ok": False, "error": "network"}
            tr.mode = "ok"
            assert ls.health().get("ok") is True

            # kody nie kolidują z kluczami offline (VNT-<b32>-<b32>)
            legacy_key = legacy.generate_key("sekret-offline", "jan")
            assert ls.normalize_activation_code(legacy_key) == ""
            assert ls.normalize_activation_code("VNT-ABCD-EFGH-JKLM") == "VNT-ABCD-EFGH-JKLM"
            assert ls.normalize_activation_code("vntabcdefghjklm") == "VNT-ABCD-EFGH-JKLM"
            assert ls.normalize_request_code("vb abcd efgh") == "VB-ABCD-EFGH"
            assert ls.normalize_request_code("VB-ABCD-EFG") == ""
            assert ls.normalize_request_code("VB-ABCD-EFG1") == ""
    finally:
        ls._post, ls._get = orig_post, orig_get
        for k, v in saved_cfg.items():
            setattr(app_config, k, v)


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} licence server test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
