# Serwer licencji Vinted Finder Bot — Cloudflare Worker

Darmowy serwer licencji działający 24/7 w chmurze Cloudflare (bez Twojego komputera, bez karty).
Ten sam model co serwer Sniper Bot Pro: **Worker + KV + podpisane tokeny Ed25519**.

## Jak działa przepływ (kod zgłoszenia → kod aktywacyjny → dostęp)

```
KUPUJĄCY (jego bot)                       TY (twój bot / Telegram)                WORKER (chmura)
───────────────────                       ────────────────────────                ───────────────
/kod ────────────────────────────────────────────────────────────────────────────► /api/request
  ◄── VB-XXXX-XXXX (ważny 7 dni, przypisany do instalacji bota i konta Telegram)
        │
        └─ wysyła Ci kod zgłoszenia ───► /wydaj VB-XXXX-XXXX [dni] ───────────────► /api/admin/issue
                                          ◄── VNT-XXXX-XXXX-XXXX (ważny 7 dni)        (X-Admin-Token)
        ┌── dostaje kod aktywacyjny ────────┘
/aktywuj VNT-... ─────────────────────────────────────────────────────────────────► /api/activate
  ◄── podpisany token Ed25519 (ważny 1 h) + informacja o terminie ważności
  bot zapisuje token i odblokowuje filtry, alerty, /test
  co 30 min: /api/status ─────────────────────────────────────────────────────────► nowy token
             (gdy serwer niedostępny — bot działa jeszcze LICENSE_GRACE_HOURS, domyślnie 24 h)
```

Zabezpieczenia po stronie serwera:

- **Kod jednorazowy** — po udanym `/aktywuj` kod jest oznaczany jako wykorzystany. Drugie wpisanie
  (na tej samej instalacji, na innym koncie, na innej instalacji) kończy się komunikatem
  „Ten kod został już wykorzystany”.
- **Przypisanie do instalacji** — kod działa tylko w bocie, z którego przyszło zgłoszenie
  (instalacja = losowe 32 znaki hex w bazie bota, `meta.lic_instance`). Skopiowanie kodu do
  innego bota nie działa.
- **Przypisanie do konta Telegram** — kod musi wpisać konto, które wysłało `/kod`.
- **Ważność** — kod zgłoszenia i kod aktywacyjny wygasają po 7 dniach. Ponowne `/wydaj` dla tego samego
  zgłoszenia unieważnia poprzedni niewykorzystany kod.
- **Podpis Ed25519** — token licencji podpisuje tylko serwer (sekret `TOKEN_KEY`). Bot ma wbudowany
  tylko klucz publiczny, więc nie da się wygenerować ważnego tokenu bez serwera.
- **Plany** — `/wydaj VB-... 30` = 30 dni, `/wydaj VB-... 0` = na zawsze. Kolejny kod na tej samej
  instalacji przedłuża obecny okres (albo ustawia „na zawsze”).
- **Wycofanie / blokada** — `/cofnij`, `/przywroc`, `/blokuj`, `/odblokuj` na serwerze; bot sprawdza
  to przy każdym odświeżaniu (co `LICENSE_CHECK_INTERVAL`, domyślnie 30 min).
- **Limit błędnych kodów** — 10 pomyłek blokuje instalację (admin odblokowuje `/odblokuj`).

## Wdrożenie (raz)

1. Wejdź na https://dash.cloudflare.com → **Workers & Pages → Create → Create Worker**
   (nazwa np. `vintedbot-license`) → **Deploy**.
2. **Edit code** → zaznacz całość (Ctrl+A) → wklej **całą** zawartość `worker.js` → **Deploy**.
3. **Storage & Databases → KV → Create a namespace** (np. `vintedbot-license-kv`).
4. W workerze: **Settings → Bindings → Add → KV namespace**:
   - Variable name: `LICENSES`
   - KV namespace: `vintedbot-license-kv`
5. **Settings → Variables and Secrets → Add** (dwa sekrety, typ **Secret**):
   - `TOKEN_KEY` — klucz prywatny Ed25519 (JWK, jedna linia JSON), patrz `.secrets/vintedbot_license.txt`
   - `ADMIN_TOKEN` — długi losowy token administracyjny, patrz `.secrets/vintedbot_license.txt`
6. Otwórz `https://vintedbot-license.<twoj-subdomen>.workers.dev/health` — ma zwrócić:
   ```json
   {"ok":true,"service":"VintedBot license server (Cloudflare Worker)","version":1,"token_key_ready":true}
   ```
   Jeśli `token_key_ready: false` → brak lub zły sekret `TOKEN_KEY`.

> `TOKEN_KEY` i `ADMIN_TOKEN` trzymaj tylko w Cloudflare i w `.env` **swojego** bota.
> Nigdy nie wysyłaj ich kupującym. Klucz publiczny jest wbudowany w `app/license_server.py`
> (`DEFAULT_PUBLIC_KEY`) — bez niego ważny token nie przejdzie weryfikacji.

Alternatywnie z CLI (katalog `worker/vintedbot_license/`):

```bash
npx wrangler kv namespace create LICENSES   # id wklej do wrangler.toml
npx wrangler secret put TOKEN_KEY
npx wrangler secret put ADMIN_TOKEN
npx wrangler deploy
```

## Konfiguracja: Twój bot (sprzedawca) vs paczka dla kupującego

**Twój bot** (ten, w którym wydajesz kody) — `.env`:

```
REQUIRE_LICENSE=0                # Twój własny bot nie musi się blokować; jeśli ma sprzedawać dostęp — zostaw 1
LICENSE_SERVER_URL=https://vintedbot-license.<twoj-subdomen>.workers.dev
LICENSE_ADMIN_TOKEN=<ADMIN_TOKEN z Cloudflare>
CONTACT=@h_t3ic
ACCESS_DAYS=30
```

Komendy sprzedawcy (tylko `ADMIN_IDS`):

| Komenda | Działanie |
|---|---|
| `/wydaj VB-XXXX-XXXX` | kod aktywacyjny na `ACCESS_DAYS` dni (domyślnie 30) |
| `/wydaj VB-XXXX-XXXX 0` | kod na zawsze (plan dożywotni) |
| `/wydaj VB-XXXX-XXXX 90` | kod na 90 dni |
| `/licencje` | aktywne licencje, zgłoszenia, wycofane/zablokowane |
| `/cofnij INSTANCE` | wycofuje licencję instalacji (bot kupującego traci dostęp po odświeżeniu) |
| `/przywroc INSTANCE` | przywraca wycofaną licencję |
| `/blokuj INSTANCE` / `/odblokuj INSTANCE` | blokada/odblokowanie instalacji |

**Paczka dla kupującego** — `.env` kupującego:

```
REQUIRE_LICENSE=1
LICENSE_SERVER_URL=https://vintedbot-license.<twoj-subdomen>.workers.dev
# LICENSE_ADMIN_TOKEN — NIE DAWAJ kupującemu
CONTACT=@h_t3ic
ACCESS_DAYS=30
```

Kupujący uruchamia bota i pisze do niego `/kod` → dostaje `VB-XXXX-XXXX` → wysyła Tobie →
Ty `/wydaj VB-XXXX-XXXX 30` (albo `0`) → wysyłasz mu `VNT-...` → kupujący wpisuje `/aktywuj VNT-...`
i bot działa (do wygaśnięcia albo na zawsze). Kody są jednorazowe i działają tylko w jego instalacji.

## Endpointy (do wglądu)

| Metoda | Ścieżka | Body | Wynik |
|---|---|---|---|
| GET | `/health` | — | `{ok, version, token_key_ready}` |
| POST | `/api/request` | `{instance, tg_id, username}` | `{ok, code:"VB-...", expires_at, issued}` |
| POST | `/api/activate` | `{code:"VNT-...", instance, tg_id, username}` | `{ok, token, until, days, instance}` albo `{ok:false, error}` |
| POST | `/api/status` | `{instance}` | `{ok, active, token?, until?, days?, reason?}` |
| POST | `/api/admin/issue` | `{req:"VB-...", days}` + `X-Admin-Token` | `{ok, code:"VNT-...", req, instance, tg_id, days, expires_at}` |
| POST | `/api/admin/revoke\|restore\|block\|unblock` | `{instance}` + `X-Admin-Token` | `{ok, ...}` |
| GET | `/api/admin/list` | `+ X-Admin-Token` | `{ok, lic, req, revoked, blocked}` |

Błędy `/api/activate`: `bad_code`, `used`, `expired`, `wrong_instance`, `wrong_user`, `blocked` (+ `attempts_left`).

## Limity darmowego planu Cloudflare

- 100 000 zapytań dziennie, KV: 100 000 odczytów / **1 000 zapisów** / 1 000 list dziennie.
- Zapis KV zużywają: nowe `/kod` (2 zapisy), `/wydaj` (3 zapisy), `/aktywuj` (2 zapisy), `/status` — 0 zapisów.
  Odświeżanie tokenu i sprawdzanie stanu to same odczyty, więc 1000 zapisów dziennie wystarcza na
  setki aktywacji. Nie usuwaj namespace `LICENSES`.

## Test lokalny (bez Cloudflare)

```bash
node tests/test_worker_license.mjs     # worker.js w pamięci (WebCrypto Ed25519), cały scenariusz
python tests/test_license_worker.py    # token z Workera weryfikowany w Pythonie + warstwa klienta
python tests/test_chat.py              # symulacja rozmowy: /kod → /wydaj → /aktywuj, jednorazowość, wycofanie
```
