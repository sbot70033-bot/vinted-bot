// Cloudflare Worker: serwer licencji Vinted Finder Bot (darmowy plan, bez karty).
//
// Binding KV: LICENSES
// Sekrety Workera (Settings -> Variables and Secrets -> Secret / Encrypt):
//   ADMIN_TOKEN  - token administracyjny (ten sam w .env bota sprzedawcy jako LICENSE_ADMIN_TOKEN)
//   TOKEN_KEY    - klucz prywatny Ed25519 w formacie JWK (JSON w jednej linii) do podpisywania tokenów
//                  licencji; klucz publiczny jest wbudowany w app/license_server.py (DEFAULT_PUBLIC_KEY)
//
// Zasada: serwer jest jedynym źródłem prawdy.
//   /kod  -> /api/request  : kupujący dostaje kod zgłoszenia VB-XXXX-XXXX (ważny 7 dni, przypisany do
//                            instalacji bota = instance + konta Telegram kupującego)
//   /wydaj-> /api/admin/issue : sprzedawca wydaje kod aktywacyjny VNT-XXXX-XXXX-XXXX (ważny 7 dni);
//                            ponowne wydanie dla tego samego zgłoszenia unieważnia poprzedni niewykorzystany
//   /aktywuj -> /api/activate : kod jest JEDNORAZOWY — po użyciu zostaje oznaczony jako wykorzystany;
//                            działa tylko w instalacji i na koncie, dla których go wydano
//   /api/status            : odświeżanie podpisanego tokenu (ważny 1 h, bot dociąga co 30 min)
//
// Endpointy:
//   GET  /health
//   POST /api/request        {"instance":"32hex","tg_id":123,"username":"..."} -> {ok, code, expires_at}
//   POST /api/activate       {"code":"VNT-...","instance":"32hex","tg_id":123,"username":"..."} -> {ok, token, until, days}
//   POST /api/status         {"instance":"32hex"} -> {ok, active, token?, until?, days?, reason?}
//   POST /api/admin/issue    {"req":"VB-...","days":30}        (nagłówek X-Admin-Token) -> {ok, code, ...}
//   POST /api/admin/revoke|restore|block|unblock {"instance":"32hex"}
//   GET  /api/admin/list     -> {ok, lic, req, revoked, blocked}

const ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"; // 32 znaki, bez I/O/0/1 — 5 bitów na znak
const APP_ID = "vintedbot";
const TOKEN_TTL_S = 3600;
const REQUEST_TTL_S = 7 * 86400;
const CODE_TTL_S = 7 * 86400;
const MAX_FAILS = 10;
const MAX_DAYS = 36500;

function json(data, status = 200) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

function nowSec() {
  return Math.floor(Date.now() / 1000);
}

function nowText() {
  return new Date().toISOString().replace("T", " ").slice(0, 19);
}

function safeEqual(a, b) {
  const sa = String(a || "");
  const sb = String(b || "");
  if (!sa || sa.length !== sb.length) return false;
  let diff = 0;
  for (let i = 0; i < sa.length; i++) diff |= sa.charCodeAt(i) ^ sb.charCodeAt(i);
  return diff === 0;
}

function tokenOk(request, env) {
  const expected = String(env.ADMIN_TOKEN || "");
  const got = String(request.headers.get("X-Admin-Token") || "");
  return Boolean(expected) && safeEqual(expected, got);
}

async function readJson(request) {
  try {
    const text = await request.text();
    if (!text || text.length > 65536) return {};
    const data = JSON.parse(text);
    return data && typeof data === "object" ? data : {};
  } catch {
    return {};
  }
}

function parseObj(raw) {
  if (raw === null || raw === undefined) return null;
  try {
    const v = JSON.parse(raw);
    return v && typeof v === "object" ? v : null;
  } catch {
    return null;
  }
}

async function getJson(env, key) {
  try {
    return parseObj(await env.LICENSES.get(key));
  } catch {
    return null;
  }
}

async function putJson(env, key, value) {
  await env.LICENSES.put(key, JSON.stringify(value));
}

async function delKey(env, key) {
  try {
    await env.LICENSES.delete(key);
  } catch {
    /* ignore */
  }
}

// ------------------------------------------------------------------ kody
function normalizeInstance(value) {
  const s = String(value || "").trim().toLowerCase();
  return /^[0-9a-f]{32}$/.test(s) ? s : "";
}

function normalizeReqCode(value) {
  let s = String(value || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  if (s.startsWith("VB")) s = s.slice(2);
  if (s.length !== 8) return "";
  for (const ch of s) if (!ALPHABET.includes(ch)) return "";
  return `VB-${s.slice(0, 4)}-${s.slice(4, 8)}`;
}

function normalizeActCode(value) {
  let s = String(value || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  if (s.startsWith("VNT")) s = s.slice(3);
  if (s.length !== 12) return "";
  for (const ch of s) if (!ALPHABET.includes(ch)) return "";
  return `VNT-${s.slice(0, 4)}-${s.slice(4, 8)}-${s.slice(8, 12)}`;
}

function randCode(len) {
  const b = new Uint8Array(len);
  crypto.getRandomValues(b);
  let out = "";
  for (let i = 0; i < len; i++) out += ALPHABET[b[i] & 31]; // 32 dzieli 256 -> rozkład równomierny
  return out;
}

function randHex(nBytes) {
  const b = new Uint8Array(nBytes);
  crypto.getRandomValues(b);
  let s = "";
  for (const x of b) s += x.toString(16).padStart(2, "0");
  return s;
}

// ------------------------------------------------------------------ tokeny Ed25519
function bytesToB64Url(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

let _tokenKeyPromise = null;
let _tokenKeySource = "";

async function tokenKey(env) {
  const raw = String(env.TOKEN_KEY || "");
  if (!raw) return null;
  if (_tokenKeyPromise && _tokenKeySource === raw) return _tokenKeyPromise;
  _tokenKeySource = raw;
  _tokenKeyPromise = (async () => {
    try {
      const jwk = JSON.parse(raw);
      if (!jwk || jwk.kty !== "OKP" || jwk.crv !== "Ed25519" || !jwk.d || !jwk.x) return null;
      return await crypto.subtle.importKey("jwk", jwk, { name: "Ed25519" }, false, ["sign"]);
    } catch {
      return null;
    }
  })();
  return _tokenKeyPromise;
}

async function issueToken(env, instance, tgId, days, until) {
  const key = await tokenKey(env);
  if (!key) return "";
  const now = nowSec();
  const payload = {
    v: 1,
    app: APP_ID,
    inst: instance,
    tg: Number(tgId || 0),
    days: Number(days || 0),
    until: Number(until || 0),
    iat: now,
    exp: now + TOKEN_TTL_S,
    n: randHex(8),
  };
  const body = bytesToB64Url(new TextEncoder().encode(JSON.stringify(payload)));
  const sig = new Uint8Array(await crypto.subtle.sign({ name: "Ed25519" }, key, new TextEncoder().encode(body)));
  return `${body}.${bytesToB64Url(sig)}`;
}

// ------------------------------------------------------------------ /api/request
async function handleRequest(body, env) {
  const instance = normalizeInstance(body.instance);
  if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
  const tgId = Number(body.tg_id);
  if (!Number.isInteger(tgId) || tgId <= 0) return json({ ok: false, error: "bad_user" }, 400);
  const username = String(body.username || "").slice(0, 64);
  const now = nowSec();

  const idxKey = `reqby:${instance}:${tgId}`;
  let code = normalizeReqCode(await env.LICENSES.get(idxKey).catch(() => ""));
  let rec = code ? await getJson(env, `req:${code}`) : null;
  if (!rec || rec.instance !== instance || Number(rec.expires_ts || 0) <= now) {
    code = `VB-${randCode(4)}-${randCode(4)}`;
    rec = {
      instance,
      tg_id: tgId,
      username,
      created_at: nowText(),
      created_ts: now,
      expires_ts: now + REQUEST_TTL_S,
      issued_code: "",
    };
    await putJson(env, `req:${code}`, rec);
    await env.LICENSES.put(idxKey, code);
  }
  return json({
    ok: true,
    code,
    expires_at: rec.expires_ts,
    issued: Boolean(rec.issued_code),
  });
}

// ------------------------------------------------------------------ /api/activate
async function failAttempt(env, instance, error, extra = {}) {
  const key = `attempts:${instance}`;
  const att = (await getJson(env, key)) || {};
  const failed = Number(att.failed || 0) + 1;
  if (failed >= MAX_FAILS) {
    await putJson(env, `blocked:${instance}`, { blocked_at: nowText(), failed });
    return json({ ok: false, error: "blocked", attempts_left: 0 });
  }
  await putJson(env, key, { failed, updated_ts: nowSec() });
  return json({ ok: false, error, attempts_left: MAX_FAILS - failed, ...extra });
}

async function handleActivate(body, env) {
  const instance = normalizeInstance(body.instance);
  if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
  const tgId = Number(body.tg_id);
  if (!Number.isInteger(tgId) || tgId <= 0) return json({ ok: false, error: "bad_user" }, 400);
  const username = String(body.username || "").slice(0, 64);
  const code = normalizeActCode(body.code);
  if (!code) return json({ ok: false, error: "bad_code" });

  if (await getJson(env, `blocked:${instance}`)) {
    return json({ ok: false, error: "blocked", attempts_left: 0 });
  }

  const rec = await getJson(env, `code:${code}`);
  if (!rec) return await failAttempt(env, instance, "bad_code");

  const now = nowSec();
  if (rec.used_ts) {
    // Kod już wykorzystany. Jeśli to ta sama instalacja i to samo konto, które go użyło, nie liczymy
    // tego jako błędnej próby — po prostu informujemy, że kod jest jednorazowy.
    return json({ ok: false, error: "used", used_at: rec.used_at || "" });
  }
  if (Number(rec.expires_ts || 0) <= now) return json({ ok: false, error: "expired" });
  if (rec.instance !== instance) return await failAttempt(env, instance, "wrong_instance");
  if (Number(rec.tg_id) !== tgId) return await failAttempt(env, instance, "wrong_user");

  // Jednorazowość: oznaczamy kod jako użyty i sprawdzamy, czy nikt nas nie wyprzedził.
  const nonce = randHex(8);
  const used = { ...rec, used_ts: now, used_at: nowText(), used_by_tg: tgId, used_by_username: username, used_nonce: nonce };
  await putJson(env, `code:${code}`, used);
  const check = await getJson(env, `code:${code}`);
  if (!check || check.used_nonce !== nonce) {
    return json({ ok: false, error: "used" });
  }

  // Licencja instalacji: nowy kod przedłuża obecną licencję (albo ustawia bezterminową przy days=0).
  const existing = (await getJson(env, `lic:${instance}`)) || {};
  const days = Math.max(0, Math.min(MAX_DAYS, Math.floor(Number(rec.days || 0))));
  let until = 0;
  if (days > 0) {
    const cur = Number(existing.until || 0);
    const base = cur > now ? cur : now;
    until = base + days * 86400;
  }
  const licence = {
    instance,
    tg_id: tgId,
    username,
    days,
    until,
    activated_at: nowText(),
    activated_ts: now,
    last_code: code.slice(-4),
  };
  await putJson(env, `lic:${instance}`, licence);
  await delKey(env, `attempts:${instance}`);

  const token = await issueToken(env, instance, tgId, days, until);
  if (!token) return json({ ok: false, error: "token_key" }, 500);
  return json({
    ok: true,
    token,
    until,
    days,
    instance,
    activated_at: licence.activated_at,
  });
}

// ------------------------------------------------------------------ /api/status
async function handleStatus(body, env) {
  const instance = normalizeInstance(body.instance);
  if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
  const [lic, revoked, blocked] = await Promise.all([
    getJson(env, `lic:${instance}`),
    getJson(env, `revoked:${instance}`),
    getJson(env, `blocked:${instance}`),
  ]);
  if (blocked) return json({ ok: true, active: false, reason: "blocked" });
  if (revoked) return json({ ok: true, active: false, reason: "revoked" });
  if (!lic) return json({ ok: true, active: false, reason: "none" });

  const now = nowSec();
  const until = Number(lic.until || 0);
  const days = Number(lic.days || 0);
  if (until > 0 && now >= until) {
    return json({ ok: true, active: false, reason: "expired", until, days });
  }
  const token = await issueToken(env, instance, lic.tg_id, days, until);
  if (!token) return json({ ok: false, error: "token_key" }, 500);
  return json({ ok: true, active: true, token, until, days });
}

// ------------------------------------------------------------------ /api/admin/*
async function handleAdmin(request, env, path) {
  const method = request.method;

  if (method === "GET" && path === "/api/admin/list") {
    const out = { ok: true };
    for (const [name, prefix] of [
      ["lic", "lic:"],
      ["req", "req:"],
      ["revoked", "revoked:"],
      ["blocked", "blocked:"],
    ]) {
      const map = {};
      let cursor;
      for (let i = 0; i < 20; i++) {
        const res = await env.LICENSES.list({ prefix, cursor });
        for (const k of res.keys) {
          const v = await env.LICENSES.get(k.name);
          if (v !== null) map[k.name.slice(prefix.length)] = parseObj(v) || {};
        }
        if (res.list_complete) break;
        cursor = res.cursor;
      }
      out[name] = map;
    }
    return json(out);
  }

  if (method !== "POST") return json({ ok: false, error: "not_found" }, 404);
  const body = await readJson(request);

  if (path === "/api/admin/issue") {
    const req = normalizeReqCode(body.req);
    if (!req) return json({ ok: false, error: "bad_request" });
    const rec = await getJson(env, `req:${req}`);
    if (!rec) return json({ ok: false, error: "bad_request" });
    const now = nowSec();
    if (Number(rec.expires_ts || 0) <= now) return json({ ok: false, error: "expired" });

    const days = Math.max(0, Math.min(MAX_DAYS, Math.floor(Number(body.days || 0))));

    // Ponowne wydanie dla tego samego zgłoszenia unieważnia poprzedni niewykorzystany kod.
    if (rec.issued_code) {
      const old = await getJson(env, `code:${rec.issued_code}`);
      if (old && !old.used_ts) await delKey(env, `code:${rec.issued_code}`);
    }

    const code = `VNT-${randCode(4)}-${randCode(4)}-${randCode(4)}`;
    const codeRec = {
      req,
      instance: rec.instance,
      tg_id: rec.tg_id,
      username: rec.username || "",
      days,
      created_at: nowText(),
      created_ts: now,
      expires_ts: now + CODE_TTL_S,
    };
    await putJson(env, `code:${code}`, codeRec);
    rec.issued_code = code;
    rec.issued_at = nowText();
    rec.issued_ts = now;
    rec.issued_days = days;
    await putJson(env, `req:${req}`, rec);
    return json({
      ok: true,
      code,
      req,
      instance: rec.instance,
      tg_id: rec.tg_id,
      username: rec.username || "",
      days,
      expires_at: codeRec.expires_ts,
    });
  }

  if (path === "/api/admin/revoke") {
    const instance = normalizeInstance(body.instance);
    if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
    const entry = {
      reason: String(body.reason || "").trim().slice(0, 300),
      revoked_at: nowText(),
    };
    await putJson(env, `revoked:${instance}`, entry);
    return json({ ok: true, revoked: instance, entry });
  }

  if (path === "/api/admin/restore") {
    const instance = normalizeInstance(body.instance);
    if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
    const existed = (await getJson(env, `revoked:${instance}`)) !== null;
    await delKey(env, `revoked:${instance}`);
    return json({ ok: true, restored: instance, existed });
  }

  if (path === "/api/admin/block") {
    const instance = normalizeInstance(body.instance);
    if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
    await putJson(env, `blocked:${instance}`, {
      reason: String(body.reason || "").trim().slice(0, 300),
      blocked_at: nowText(),
    });
    return json({ ok: true, blocked: instance });
  }

  if (path === "/api/admin/unblock") {
    const instance = normalizeInstance(body.instance);
    if (!instance) return json({ ok: false, error: "bad_instance" }, 400);
    const existed = (await getJson(env, `blocked:${instance}`)) !== null;
    await delKey(env, `blocked:${instance}`);
    await delKey(env, `attempts:${instance}`);
    return json({ ok: true, unblocked: instance, existed });
  }

  return json({ ok: false, error: "not_found" }, 404);
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const path = url.pathname.replace(/\/+$/, "") || "/";
    try {
      if (request.method === "GET" && (path === "/" || path === "/health")) {
        return json({
          ok: true,
          service: "VintedBot license server (Cloudflare Worker)",
          version: 1,
          token_key_ready: Boolean(await tokenKey(env)),
        });
      }
      if (request.method === "POST" && path === "/api/request") {
        return await handleRequest(await readJson(request), env);
      }
      if (request.method === "POST" && path === "/api/activate") {
        return await handleActivate(await readJson(request), env);
      }
      if (request.method === "POST" && path === "/api/status") {
        return await handleStatus(await readJson(request), env);
      }
      if (path.startsWith("/api/admin/")) {
        if (!tokenOk(request, env)) return json({ ok: false, error: "zły admin_token" }, 401);
        return await handleAdmin(request, env, path);
      }
      return json({ ok: false, error: "nie znaleziono" }, 404);
    } catch (e) {
      return json({ ok: false, error: `błąd serwera: ${String(e).slice(0, 160)}` }, 500);
    }
  },
};
