"""Testy serwera licencji dla Google Cloud Run (gcp_license/service.py + klient app/license_server.py).

Nie wymagają Google Cloud ani Firestore: używają pamięciowego magazynu i wywołują
prawdziwą aplikację WSGI (te same endpointy, które na Cloud Run obsługuje gunicorn).

Uruchomienie:  python tests/test_gcp_license.py
"""
from __future__ import annotations

import base64
import copy
import io
import json
import re
import secrets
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
from gcp_license import service as svc  # noqa: E402


class MemStore:
    """Pamięciowy odpowiednik FirestoreStore (te same metody)."""

    def __init__(self):
        self.data: dict[str, dict] = {}

    def get(self, key):
        value = self.data.get(key)
        return copy.deepcopy(value) if value is not None else None

    def set(self, key, value):
        self.data[key] = copy.deepcopy(value)

    def delete(self, key):
        self.data.pop(key, None)

    def list_all(self):
        return copy.deepcopy(self.data)

    def run_transaction(self, fn):
        return fn(self)


def call(app, method, path, body=None, admin=None):
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    environ = {
        "REQUEST_METHOD": method,
        "PATH_INFO": path,
        "CONTENT_LENGTH": str(len(raw)),
        "CONTENT_TYPE": "application/json",
        "wsgi.input": io.BytesIO(raw),
        "wsgi.errors": io.StringIO(),
        "wsgi.version": (1, 0),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
        "wsgi.url_scheme": "https",
        "SERVER_NAME": "test",
        "SERVER_PORT": "443",
    }
    if admin is not None:
        environ["HTTP_X_ADMIN_TOKEN"] = admin
    captured = {}

    def start_response(status, headers):
        captured["status"] = status
        captured["headers"] = dict(headers)

    chunks = app(environ, start_response)
    data = b"".join(chunks)
    status_code = int(captured["status"].split()[0])
    return status_code, json.loads(data.decode("utf-8"))


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_dec(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def test_service_flow():
    seed = secrets.token_bytes(32)
    pub = _b64u(svc.ed25519_public_from_seed(seed))
    admin = "test-admin-token"
    app = svc.LicenseApp(MemStore(), seed=seed, admin_token=admin)
    A = admin
    I1, I2, I3, I4, I5 = ("1" * 32, "2" * 32, "3" * 32, "4" * 32, "5" * 32)

    # 1. health
    status, r = call(app, "GET", "/health")
    assert status == 200 and r["ok"] is True and r["version"] == 1 and r["token_key_ready"] is True, r

    # 2. /kod -> kod zgłoszenia (stabilny przy ponownym wywołaniu)
    status, r = call(app, "POST", "/api/request", {"instance": I1, "tg_id": 222, "username": "kupujacy"})
    assert status == 200 and r["ok"] is True, r
    assert re.match(r"^VB-[A-Z2-9]{4}-[A-Z2-9]{4}$", r["code"]), r
    req1 = r["code"]
    status, r = call(app, "POST", "/api/request", {"instance": I1, "tg_id": 222, "username": "kupujacy"})
    assert r["code"] == req1, "drugie /kod zwraca ten sam kod zgłoszenia"
    assert call(app, "POST", "/api/request", {"instance": "zle", "tg_id": 1})[0] == 400

    # 3. admin: bez tokenu 401, z tokenem wydaje kod
    status, r = call(app, "POST", "/api/admin/issue", {"req": req1, "days": 30})
    assert status == 401, (status, r)
    status, r = call(app, "POST", "/api/admin/issue", {"req": "VB-ZZZZ-ZZZZ", "days": 30}, admin=A)
    assert status == 200 and r["ok"] is False, r
    status, r = call(app, "POST", "/api/admin/issue", {"req": req1, "days": 30}, admin=A)
    assert r["ok"] is True, r
    old_code = r["code"]
    assert re.match(r"^VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$", old_code), old_code
    assert r["days"] == 30 and r["instance"] == I1 and r["tg_id"] == 222, r
    # ponowne wydanie unieważnia poprzedni niewykorzystany kod
    status, r = call(app, "POST", "/api/admin/issue", {"req": req1, "days": 30}, admin=A)
    code1 = r["code"]
    assert code1 != old_code
    status, r = call(app, "POST", "/api/activate", {"code": old_code, "instance": I1, "tg_id": 222})
    assert r["ok"] is False and r["error"] == "bad_code", r

    # 4. zła instalacja / złe konto — kod nie działa i nie zużywa się
    stat, r = call(app, "POST", "/api/activate", {"code": code1, "instance": I2, "tg_id": 222})
    assert r["ok"] is False and r["error"] == "wrong_instance" and r["attempts_left"] == 9, r
    stat, r = call(app, "POST", "/api/activate", {"code": code1, "instance": I1, "tg_id": 333})
    assert r["ok"] is False and r["error"] == "wrong_user", r

    # 5. poprawne użycie -> token podpisany Ed25519
    status, r = call(app, "POST", "/api/activate", {"code": code1, "instance": I1, "tg_id": 222, "username": "kupujacy"})
    assert r["ok"] is True, r
    token1 = r["token"]
    until1 = r["until"]
    assert r["days"] == 30 and r["instance"] == I1, r
    assert int(time.time()) + 29 * 86400 < until1 <= int(time.time()) + 30 * 86400 + 5
    payload = json.loads(_b64u_dec(token1.split(".")[0]))
    assert payload["app"] == "vintedbot" and payload["inst"] == I1 and payload["tg"] == 222, payload
    assert payload["days"] == 30 and payload["until"] == until1 and payload["exp"] - payload["iat"] == 3600
    ok, pl, why = ls.verify_token(token1, I1, pub, now=int(payload["iat"]) + 60)
    assert ok and why == "" and pl["days"] == 30, (ok, why)
    ok2, _, why2 = ls.verify_token(token1, I2, pub, now=int(payload["iat"]) + 60)
    assert not ok2 and why2 == "instance", (ok2, why2)
    ok3, _, why3 = ls.verify_token(token1, I1, _b64u(svc.ed25519_public_from_seed(secrets.token_bytes(32))))
    assert not ok3 and why3 == "signature", (ok3, why3)

    # 6. jednorazowość: ta sama instalacja, inne konto, inna instalacja -> "used"
    for body in (
        {"code": code1, "instance": I1, "tg_id": 222},
        {"code": code1, "instance": I1, "tg_id": 333},
        {"code": code1, "instance": I3, "tg_id": 444},
    ):
        status, r = call(app, "POST", "/api/activate", body)
        assert r["ok"] is False and r["error"] == "used", (body, r)

    # 7. status
    status, r = call(app, "POST", "/api/status", {"instance": I1})
    assert r["ok"] is True and r["active"] is True and r["token"] and r["days"] == 30, r
    status, r = call(app, "POST", "/api/status", {"instance": I2})
    assert r["ok"] is True and r["active"] is False and r["reason"] == "none", r

    # 8. plan dożywotni (days=0) na innej instalacji
    r = call(app, "POST", "/api/request", {"instance": I2, "tg_id": 444, "username": "life"})[1]
    req2 = r["code"]
    life_code = call(app, "POST", "/api/admin/issue", {"req": req2, "days": 0}, admin=A)[1]["code"]
    r = call(app, "POST", "/api/activate", {"code": life_code, "instance": I2, "tg_id": 444, "username": "life"})[1]
    assert r["ok"] is True and r["days"] == 0 and r["until"] == 0, r
    r = call(app, "POST", "/api/status", {"instance": I2})[1]
    assert r["active"] is True and r["until"] == 0, r

    # 9. wycofanie / przywrócenie licencji
    assert call(app, "POST", "/api/admin/revoke", {"instance": I1, "reason": "test"}, admin=A)[1]["ok"] is True
    r = call(app, "POST", "/api/status", {"instance": I1})[1]
    assert r["active"] is False and r["reason"] == "revoked", r
    assert call(app, "POST", "/api/admin/restore", {"instance": I1}, admin=A)[1]["ok"] is True
    r = call(app, "POST", "/api/status", {"instance": I1})[1]
    assert r["active"] is True, r

    # 10. blokada / odblokowanie instalacji
    assert call(app, "POST", "/api/admin/block", {"instance": I2, "reason": "test"}, admin=A)[1]["ok"] is True
    r = call(app, "POST", "/api/status", {"instance": I2})[1]
    assert r["active"] is False and r["reason"] == "blocked", r
    assert call(app, "POST", "/api/admin/unblock", {"instance": I2}, admin=A)[1]["ok"] is True
    r = call(app, "POST", "/api/status", {"instance": I2})[1]
    assert r["active"] is True, r

    # 11. wygasły kod (po terminie ważności)
    r = call(app, "POST", "/api/request", {"instance": I4, "tg_id": 555, "username": "exp"})[1]
    exp_code = call(app, "POST", "/api/admin/issue", {"req": r["code"], "days": 30}, admin=A)[1]["code"]
    exp_rec = app.store.get(f"code:{exp_code}")
    exp_rec["expires_ts"] = int(time.time()) - 10
    app.store.set(f"code:{exp_code}", exp_rec)
    r = call(app, "POST", "/api/activate", {"code": exp_code, "instance": I4, "tg_id": 555})[1]
    assert r["ok"] is False and r["error"] == "expired", r

    # 12. wygasła licencja (until w przeszłości)
    r = call(app, "POST", "/api/request", {"instance": I3, "tg_id": 666, "username": "old"})[1]
    old_code3 = call(app, "POST", "/api/admin/issue", {"req": r["code"], "days": 30}, admin=A)[1]["code"]
    assert call(app, "POST", "/api/activate", {"code": old_code3, "instance": I3, "tg_id": 666})[1]["ok"] is True
    lic3 = app.store.get(f"lic:{I3}")
    lic3["until"] = int(time.time()) - 10
    app.store.set(f"lic:{I3}", lic3)
    r = call(app, "POST", "/api/status", {"instance": I3})[1]
    assert r["active"] is False and r["reason"] == "expired", r

    # 13. limit błędnych prób -> blokada instalacji
    r = call(app, "POST", "/api/request", {"instance": I5, "tg_id": 777, "username": "brute"})[1]
    code5 = call(app, "POST", "/api/admin/issue", {"req": r["code"], "days": 30}, admin=A)[1]["code"]
    for i in range(1, 11):
        r = call(app, "POST", "/api/activate", {"code": "VNT-AAAA-AAAA-AAAA", "instance": I5, "tg_id": 777})[1]
        assert r["ok"] is False, r
        if i < 10:
            assert r["attempts_left"] == 10 - i, (i, r)
        else:
            assert r["error"] == "blocked", r
    r = call(app, "POST", "/api/activate", {"code": code5, "instance": I5, "tg_id": 777})[1]
    assert r["ok"] is False and r["error"] == "blocked", r
    assert call(app, "POST", "/api/admin/unblock", {"instance": I5}, admin=A)[1]["ok"] is True
    r = call(app, "POST", "/api/activate", {"code": code5, "instance": I5, "tg_id": 777})[1]
    assert r["ok"] is True and r["days"] == 30, r

    # 14. lista admina
    r = call(app, "GET", "/api/admin/list", admin=A)[1]
    assert r["ok"] is True and all(x in r["lic"] for x in (I1, I2, I3, I5)), list(r["lic"])
    assert req1 in r["req"], r["req"]
    assert call(app, "GET", "/api/admin/list")[0] == 401
    assert call(app, "GET", "/api/nope")[0] == 404

    # 15. token_key / zły klucz w JSON -> health false, aktywacja zwraca token_key
    app2 = svc.LicenseApp(MemStore(), seed=None, admin_token="")
    assert call(app2, "GET", "/health")[1]["token_key_ready"] is False
    assert svc.parse_seed("") is None and svc.parse_seed("nie-json") is None
    jwk = {"kty": "OKP", "crv": "Ed25519", "d": _b64u(seed), "x": pub}
    assert svc.parse_seed(json.dumps(jwk)) == seed
    jwk["x"] = "A" * 43
    assert svc.parse_seed(json.dumps(jwk)) is None


def test_client_integration():
    """Prawdziwy klient app/license_server.py rozmawia z aplikacją WSGI z gcp_license/service.py."""
    names = (
        "LICENSE_SERVER_URL",
        "LICENSE_PUBLIC_KEY",
        "LICENSE_ADMIN_TOKEN",
        "LICENSE_GRACE_HOURS",
    )
    old = tuple(getattr(app_config, n) for n in names)
    orig_post, orig_get = ls._post, ls._get
    seed = secrets.token_bytes(32)
    pub = _b64u(svc.ed25519_public_from_seed(seed))
    admin = "sekret-admina"
    app = svc.LicenseApp(MemStore(), seed=seed, admin_token=admin)
    state = {"down": False}

    def fake_post(path, payload, admin=False, timeout=8.0):
        if state["down"]:
            raise ls.ServerUnavailable("network down")
        header = (app_config.LICENSE_ADMIN_TOKEN or None) if admin else None
        status, data = call(app, "POST", path, payload, admin=header)
        if status >= 500 and data.get("error") != "token_key":
            raise ls.ServerUnavailable(str(data)[:100])
        return data

    def fake_get(path, admin=False, timeout=8.0):
        if state["down"]:
            raise ls.ServerUnavailable("network down")
        header = (app_config.LICENSE_ADMIN_TOKEN or None) if admin else None
        status, data = call(app, "GET", path, None, admin=header)
        return data

    try:
        with tempfile.TemporaryDirectory() as tmp:
            db = DB(Path(tmp) / "t.db")
            inst = ls.instance_id(db)
            assert ls.normalize_instance(inst) == inst and ls.normalize_instance("xyz") == ""
            app_config.LICENSE_PUBLIC_KEY = pub

            app_config.LICENSE_SERVER_URL = ""
            app_config.LICENSE_ADMIN_TOKEN = ""
            assert ls.enabled() is False and ls.admin_configured() is False
            assert ls.request_code(db, 222, "u") == {"ok": False, "error": "network"}
            assert ls.active_state(db)[0] is False and ls.active_state(db)[1]["reason"] == "none"

            app_config.LICENSE_SERVER_URL = "https://vintedbot-license.example.run.app/"
            assert ls._base_url() == "https://vintedbot-license.example.run.app"
            assert ls.enabled() is True and ls.admin_configured() is False
            ls._post, ls._get = fake_post, fake_get

            # /kod
            res = ls.request_code(db, 222, "kupujacy")
            assert res["ok"] and re.match(r"^VB-[A-Z2-9]{4}-[A-Z2-9]{4}$", res["code"]), res
            req = res["code"]

            # zły format kodu -> lokalnie, bez sieci
            assert ls.activate(db, "VNT-BAD", 222) == {"ok": False, "error": "bad_code", "local": True}

            # tylko z tokenem admina można wydać kod
            assert ls.admin_issue(req, 30) == {"ok": False, "error": "zły admin_token"}
            app_config.LICENSE_ADMIN_TOKEN = admin
            assert ls.admin_configured() is True
            r = ls.admin_issue(req, 30)
            assert r["ok"] and re.match(r"^VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$", r["code"]), r
            code = r["code"]
            assert ls.admin_issue("zle", 30) == {"ok": False, "error": "bad_request_code"}

            # aktywacja: token podpisany przez "serwer" przechodzi weryfikację klienta
            res = ls.activate(db, code.lower().replace("-", " "), 222, "kupujacy")
            assert res["ok"] and res["payload"]["inst"] == inst and res["payload"]["days"] == 30, res
            ok, info = ls.active_state(db)
            assert ok and info["days"] == 30 and info["until"] == res["until"], info
            assert ls.instance_active(db) is True
            assert db.get_meta(ls.META_TOKEN)

            # ponowne użycie tego samego kodu -> "used", token zostaje (licencja nadal ważna)
            res = ls.activate(db, code, 999)
            assert res["ok"] is False and res["error"] == "used", res
            assert ls.instance_active(db) is True

            # serwer przysyła token dla innej instalacji (symulacja złego serwera) -> odrzucony
            orig_post_local = ls._post

            def wrong_instance_post(path, payload, admin=False, timeout=8.0):
                if path == "/api/activate":
                    bad = {"v": 1, "app": "vintedbot", "inst": "0" * 32, "tg": 222, "days": 30, "until": 0, "iat": int(time.time()), "exp": int(time.time()) + 3600, "n": "aa"}
                    body = _b64u(json.dumps(bad, separators=(",", ":")).encode())
                    wrong = body + "." + _b64u(svc.ed25519_sign(seed, body.encode("ascii")))
                    return {"ok": True, "token": wrong, "days": 30, "until": 0, "instance": "0" * 32}
                return orig_post_local(path, payload, admin=admin, timeout=timeout)

            ls._post = wrong_instance_post
            with tempfile.TemporaryDirectory() as tmp2:
                db2 = DB(Path(tmp2) / "t2.db")
                ls.instance_id(db2)
                res = ls.activate(db2, "VNT-ABCD-EFGH-JKLM", 222)
                assert res == {"ok": False, "error": "bad_token"}, res
                assert not ls.instance_active(db2)
            ls._post = orig_post_local

            # refresh: aktywna -> nowy token; wycofana -> token czyszczony
            ok, info = ls.refresh(db)
            assert ok and info["days"] == 30, info
            assert ls.admin_action("revoke", inst)["ok"] is True
            ok, info = ls.refresh(db)
            assert not ok and info["reason"] == "revoked", info
            assert db.get_meta(ls.META_TOKEN, "") == ""
            assert not ls.instance_active(db)
            assert ls.admin_action("restore", inst)["ok"] is True
            assert ls.admin_action("hack", inst) == {"ok": False, "error": "bad_action"}

            # ponowna aktywacja po przywróceniu, np. nowym kodem
            req2 = ls.request_code(db, 222, "kupujacy")["code"]
            code2 = ls.admin_issue(req2, 0)["code"]
            res = ls.activate(db, code2, 222, "kupujacy")
            assert res["ok"] and res["payload"]["days"] == 0 and res["payload"]["until"] == 0, res
            assert ls.instance_active(db) is True

            # admin: akcje/list/health
            assert ls.admin_action("block", inst)["ok"] is True
            assert ls.admin_action("unblock", inst)["ok"] is True
            listing = ls.admin_list()
            assert listing["ok"] and inst in listing["lic"] and req in listing["req"], listing.keys()
            assert ls.health().get("ok") is True

            # brak sieci: operacje zwracają "network", a ważny token działa w karencji
            app_config.LICENSE_GRACE_HOURS = 24
            res = ls.activate(db, code2, 222)
            assert res["ok"] or res.get("error") == "used"
            assert ls.instance_active(db) is True
            state["down"] = True
            ok, info = ls.refresh(db)
            assert ok, info
            assert ls.request_code(db, 222) == {"ok": False, "error": "network"}
            assert ls.admin_list() == {"ok": False, "error": "network"}
            assert ls.health() == {"ok": False, "error": "network"}
            assert ls.instance_active(db, now=time.time() + 25 * 3600) is False
            assert ls.active_state(db, now=time.time() + 25 * 3600)[1]["reason"] == "stale"
            state["down"] = False

            # kody serwerowe nie kolidują z kluczami offline (VNT-<b32>-<b32>)
            legacy_key = legacy.generate_key("sekret-offline", "jan")
            assert ls.normalize_activation_code(legacy_key) == ""
            assert ls.normalize_activation_code("VNT-ABCD-EFGH-JKLM") == "VNT-ABCD-EFGH-JKLM"
            assert ls.normalize_activation_code("vntabcdefghjklm") == "VNT-ABCD-EFGH-JKLM"
            assert ls.normalize_request_code("vb abcd efgh") == "VB-ABCD-EFGH"
            assert ls.normalize_request_code("VB-ABCD-EFG") == ""
            assert ls.normalize_request_code("VB-ABCD-EFG1") == ""
    finally:
        ls._post, ls._get = orig_post, orig_get
        for n, v in zip(names, old):
            setattr(app_config, n, v)


def main() -> int:
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    for t in tests:
        t()
        print("OK ", t.__name__)
    print(f"\n{len(tests)} GCP licence server test groups passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
