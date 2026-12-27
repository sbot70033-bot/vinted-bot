// Test serwera licencji (Cloudflare Worker) bez Cloudflare: w pamięci, z prawdziwym WebCrypto Ed25519.
// Uruchomienie:  node tests/test_worker_license.mjs
// Na końcu wypisuje JSON z podpisanym tokenem — tests/test_license_worker.py sprawdza go w Pythonie.
import assert from "node:assert/strict";
import { webcrypto } from "node:crypto";
import worker from "../worker/vintedbot_license/worker.js";

const { subtle } = webcrypto;

class MemKV {
  constructor() {
    this.m = new Map();
  }
  async get(k) {
    return this.m.has(k) ? this.m.get(k) : null;
  }
  async put(k, v) {
    this.m.set(k, String(v));
  }
  async delete(k) {
    this.m.delete(k);
  }
  async list({ prefix = "" } = {}) {
    const keys = [...this.m.keys()].filter((k) => k.startsWith(prefix)).sort().map((name) => ({ name }));
    return { keys, list_complete: true, cursor: undefined };
  }
}

async function call(env, method, path, body, headers = {}) {
  const req = new Request("https://vintedbot-license.example" + path, {
    method,
    headers: { "Content-Type": "application/json", ...headers },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const res = await worker.fetch(req, env);
  const text = await res.text();
  let data;
  try {
    data = JSON.parse(text);
  } catch {
    data = { raw: text };
  }
  return { status: res.status, data };
}

const b64u = (buf) => Buffer.from(buf).toString("base64url");
const txt = (s) => new TextEncoder().encode(s);

async function main() {
  const kp = await subtle.generateKey({ name: "Ed25519" }, true, ["sign", "verify"]);
  const jwk = await subtle.exportKey("jwk", kp.privateKey);
  const pubKey = await subtle.importKey("jwk", { kty: "OKP", crv: "Ed25519", x: jwk.x }, { name: "Ed25519" }, false, ["verify"]);
  const env = { LICENSES: new MemKV(), ADMIN_TOKEN: "test-admin-token", TOKEN_KEY: JSON.stringify(jwk) };
  const admin = { "X-Admin-Token": "test-admin-token" };

  const I1 = "1".repeat(32);
  const I2 = "2".repeat(32);
  const I3 = "3".repeat(32);
  const I4 = "4".repeat(32);
  const I5 = "5".repeat(32);

  // 1. health
  let r = await call(env, "GET", "/health");
  assert.equal(r.status, 200);
  assert.equal(r.data.ok, true);
  assert.equal(r.data.version, 1);
  assert.equal(r.data.token_key_ready, true);

  // 2. /kod -> kod zgłoszenia (stabilny przy ponownym wywołaniu)
  r = await call(env, "POST", "/api/request", { instance: I1, tg_id: 222, username: "kupujacy" });
  assert.equal(r.data.ok, true, JSON.stringify(r.data));
  assert.match(r.data.code, /^VB-[A-Z2-9]{4}-[A-Z2-9]{4}$/);
  const req1 = r.data.code;
  r = await call(env, "POST", "/api/request", { instance: I1, tg_id: 222, username: "kupujacy" });
  assert.equal(r.data.code, req1, "drugie /kod zwraca ten sam kod zgłoszenia");

  // 3. admin: bez tokenu 401, z tokenem wydaje kod
  r = await call(env, "POST", "/api/admin/issue", { req: req1, days: 30 });
  assert.equal(r.status, 401);
  r = await call(env, "POST", "/api/admin/issue", { req: "VB-ZZZZ-ZZZZ", days: 30 }, admin);
  assert.equal(r.data.ok, false);
  r = await call(env, "POST", "/api/admin/issue", { req: req1, days: 30 }, admin);
  assert.equal(r.data.ok, true, JSON.stringify(r.data));
  const oldCode = r.data.code;
  assert.match(oldCode, /^VNT-[A-Z2-9]{4}-[A-Z2-9]{4}-[A-Z2-9]{4}$/);
  assert.equal(r.data.days, 30);
  assert.equal(r.data.instance, I1);
  assert.equal(r.data.tg_id, 222);
  // ponowne wydanie unieważnia poprzedni niewykorzystany kod
  r = await call(env, "POST", "/api/admin/issue", { req: req1, days: 30 }, admin);
  const code1 = r.data.code;
  assert.notEqual(code1, oldCode);
  r = await call(env, "POST", "/api/activate", { code: oldCode, instance: I1, tg_id: 222 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "bad_code");

  // 4. zła instalacja / złe konto — kod nie działa i nie zużywa się
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I2, tg_id: 222 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "wrong_instance");
  assert.equal(r.data.attempts_left, 9);
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I1, tg_id: 333 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "wrong_user");

  // 5. poprawne użycie -> token
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I1, tg_id: 222, username: "kupujacy" });
  assert.equal(r.data.ok, true, JSON.stringify(r.data));
  const token1 = r.data.token;
  const until1 = r.data.until;
  assert.equal(r.data.days, 30);
  assert.ok(until1 > Math.floor(Date.now() / 1000) + 29 * 86400);
  assert.ok(until1 <= Math.floor(Date.now() / 1000) + 30 * 86400 + 5);

  // 6. jednorazowość: drugi raz ten sam kod (ta sama instalacja, inne konto, inna instalacja) -> "used"
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I1, tg_id: 222 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "used");
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I1, tg_id: 333 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "used");
  r = await call(env, "POST", "/api/activate", { code: code1, instance: I3, tg_id: 444 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "used");

  // 7. token: podpis Ed25519, payload zgodny z tym co sprawdza Python
  const [bodyB64, sigB64] = token1.split(".");
  const sigOk = await subtle.verify({ name: "Ed25519" }, pubKey, Buffer.from(sigB64, "base64url"), txt(bodyB64));
  assert.equal(sigOk, true, "podpis tokenu");
  const payload = JSON.parse(Buffer.from(bodyB64, "base64url").toString("utf8"));
  assert.equal(payload.app, "vintedbot");
  assert.equal(payload.inst, I1);
  assert.equal(payload.tg, 222);
  assert.equal(payload.days, 30);
  assert.equal(payload.until, until1);
  assert.equal(payload.exp - payload.iat, 3600);
  const tampered = bodyB64.slice(0, -2) + (bodyB64.endsWith("AA") ? "BB" : "AA");
  const badSig = await subtle.verify({ name: "Ed25519" }, pubKey, Buffer.from(sigB64, "base64url"), txt(tampered)).catch(() => false);
  assert.equal(badSig, false, "zmanipulowany token odrzucony");

  // 8. status
  r = await call(env, "POST", "/api/status", { instance: I1 });
  assert.equal(r.data.ok, true);
  assert.equal(r.data.active, true);
  assert.ok(r.data.token);
  assert.equal(r.data.days, 30);
  r = await call(env, "POST", "/api/status", { instance: I2 });
  assert.equal(r.data.ok, true);
  assert.equal(r.data.active, false);
  assert.equal(r.data.reason, "none");

  // 9. plan dożywotni (days=0) na innej instalacji
  r = await call(env, "POST", "/api/request", { instance: I2, tg_id: 444, username: "life" });
  const req2 = r.data.code;
  r = await call(env, "POST", "/api/admin/issue", { req: req2, days: 0 }, admin);
  const lifeCode = r.data.code;
  r = await call(env, "POST", "/api/activate", { code: lifeCode, instance: I2, tg_id: 444, username: "life" });
  assert.equal(r.data.ok, true, JSON.stringify(r.data));
  assert.equal(r.data.days, 0);
  assert.equal(r.data.until, 0);
  r = await call(env, "POST", "/api/status", { instance: I2 });
  assert.equal(r.data.active, true);
  assert.equal(r.data.until, 0);

  // 10. wycofanie / przywrócenie licencji
  r = await call(env, "POST", "/api/admin/revoke", { instance: I1, reason: "test" }, admin);
  assert.equal(r.data.ok, true);
  r = await call(env, "POST", "/api/status", { instance: I1 });
  assert.equal(r.data.active, false);
  assert.equal(r.data.reason, "revoked");
  r = await call(env, "POST", "/api/admin/restore", { instance: I1 }, admin);
  assert.equal(r.data.ok, true);
  r = await call(env, "POST", "/api/status", { instance: I1 });
  assert.equal(r.data.active, true);

  // 11. blokada / odblokowanie instalacji
  r = await call(env, "POST", "/api/admin/block", { instance: I2, reason: "test" }, admin);
  assert.equal(r.data.ok, true);
  r = await call(env, "POST", "/api/status", { instance: I2 });
  assert.equal(r.data.active, false);
  assert.equal(r.data.reason, "blocked");
  r = await call(env, "POST", "/api/admin/unblock", { instance: I2 }, admin);
  assert.equal(r.data.ok, true);
  r = await call(env, "POST", "/api/status", { instance: I2 });
  assert.equal(r.data.active, true);

  // 12. wygasły kod (po terminie ważności)
  r = await call(env, "POST", "/api/request", { instance: I4, tg_id: 555, username: "exp" });
  r = await call(env, "POST", "/api/admin/issue", { req: r.data.code, days: 30 }, admin);
  const expCode = r.data.code;
  const expRec = JSON.parse(await env.LICENSES.get(`code:${expCode}`));
  expRec.expires_ts = Math.floor(Date.now() / 1000) - 10;
  await env.LICENSES.put(`code:${expCode}`, JSON.stringify(expRec));
  r = await call(env, "POST", "/api/activate", { code: expCode, instance: I4, tg_id: 555 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "expired");

  // 13. wygasła licencja (until w przeszłości)
  r = await call(env, "POST", "/api/request", { instance: I3, tg_id: 666, username: "old" });
  r = await call(env, "POST", "/api/admin/issue", { req: r.data.code, days: 30 }, admin);
  r = await call(env, "POST", "/api/activate", { code: r.data.code, instance: I3, tg_id: 666 });
  assert.equal(r.data.ok, true);
  const lic3 = JSON.parse(await env.LICENSES.get(`lic:${I3}`));
  lic3.until = Math.floor(Date.now() / 1000) - 10;
  await env.LICENSES.put(`lic:${I3}`, JSON.stringify(lic3));
  r = await call(env, "POST", "/api/status", { instance: I3 });
  assert.equal(r.data.active, false);
  assert.equal(r.data.reason, "expired");

  // 14. limit błędnych prób -> blokada instalacji
  r = await call(env, "POST", "/api/request", { instance: I5, tg_id: 777, username: "brute" });
  r = await call(env, "POST", "/api/admin/issue", { req: r.data.code, days: 30 }, admin);
  const code5 = r.data.code;
  for (let i = 1; i <= 10; i++) {
    r = await call(env, "POST", "/api/activate", { code: "VNT-AAAA-AAAA-AAAA", instance: I5, tg_id: 777 });
    assert.equal(r.data.ok, false);
    if (i < 10) assert.equal(r.data.attempts_left, 10 - i);
    else assert.equal(r.data.error, "blocked");
  }
  r = await call(env, "POST", "/api/activate", { code: code5, instance: I5, tg_id: 777 });
  assert.equal(r.data.ok, false);
  assert.equal(r.data.error, "blocked");
  r = await call(env, "POST", "/api/admin/unblock", { instance: I5 }, admin);
  r = await call(env, "POST", "/api/activate", { code: code5, instance: I5, tg_id: 777 });
  assert.equal(r.data.ok, true, JSON.stringify(r.data));
  assert.equal(r.data.days, 30);
  const token5 = r.data.token;

  // 15. lista admina
  r = await call(env, "GET", "/api/admin/list", undefined, admin);
  assert.equal(r.data.ok, true);
  assert.ok(r.data.lic[I1] && r.data.lic[I2] && r.data.lic[I3] && r.data.lic[I5], Object.keys(r.data.lic));
  assert.ok(r.data.req[req1]);
  r = await call(env, "GET", "/api/admin/list");
  assert.equal(r.status, 401);

  // 16. nieznana ścieżka
  r = await call(env, "GET", "/api/nope");
  assert.equal(r.status, 404);

  // wynik dla części pythonowej (weryfikacja tokenu wygenerowanego przez Worker)
  process.stdout.write(JSON.stringify({ ok: true, token: token5, public_key: jwk.x, instance: I5, tg_id: 777 }) + "\n");
}

main().catch((e) => {
  console.error("WORKER TEST FAILED:", e && e.stack ? e.stack : e);
  process.exit(1);
});
