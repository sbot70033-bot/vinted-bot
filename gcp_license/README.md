# Serwer licencji Vinted Finder Bot — Google Cloud Run + Firestore

Darmowy (w ramach progów Always Free) serwer licencji działający 24/7 w Google Cloud:
**Cloud Run** (HTTPS, skaluje się do zera) + **Firestore** (dane) + **Secret Manager** (klucze).
Nic nie działa na Twoim komputerze ani na VM bota.

## Przepływ

```
KUPUJĄCY (jego bot)                       TY (twój bot / Telegram)                CLOUD RUN
───────────────────                       ────────────────────────                ─────────
/kod ────────────────────────────────────────────────────────────────────────────► /api/request
  ◄── VB-XXXX-XXXX (ważny 7 dni, przypisany do instalacji bota i konta Telegram)
        │
        └─ wysyła Ci kod zgłoszenia ───► /wydaj VB-XXXX-XXXX [dni] ───────────────► /api/admin/issue
                                          ◄── VNT-XXXX-XXXX-XXXX (ważny 7 dni)        (X-Admin-Token)
        ┌── dostaje kod aktywacyjny ────────┘
/aktywuj VNT-... ─────────────────────────────────────────────────────────────────► /api/activate
  ◄── podpisany token Ed25519 (ważny 1 h) + termin ważności
  bot zapisuje token i odblokowuje filtry, alerty, /test
  co 30 min: /api/status ─────────────────────────────────────────────────────────► nowy token
             (gdy serwer niedostępny — bot działa jeszcze LICENSE_GRACE_HOURS, domyślnie 24 h)
```

Zabezpieczenia po stronie serwera:

- **Kod jednorazowy** — `/api/activate` w transakcji Firestore sprawdza kod, oznacza go jako użyty
  i zapisuje licencję. Drugie użycie (ta sama instalacja, inne konto, inna instalacja) kończy się
  komunikatem „Ten kod został już wykorzystany”.
- **Przypisanie do instalacji** — kod działa tylko w bocie, z którego przyszło zgłoszenie
  (instalacja = losowe 32 znaki hex w bazie bota, `meta.lic_instance`).
- **Przypisanie do konta Telegram** — kod musi wpisać konto, które wysłało `/kod`.
- **Ważność** — kod zgłoszenia i kod aktywacyjny wygasają po 7 dniach. Ponowne `/wydaj` dla tego samego
  zgłoszenia unieważnia poprzedni niewykorzystany kod.
- **Podpis Ed25519** — token licencji podpisuje tylko usługa w chmurze (sekret `TOKEN_KEY`). Bot ma
  wbudowany tylko klucz publiczny, więc bez serwera nie wygeneruje ważnego tokenu.
- **Plany** — `/wydaj VB-... 30` = 30 dni, `/wydaj VB-... 0` = na zawsze. Kolejny kod na tej samej
  instalacji przedłuża obecny okres (albo ustawia „na zawsze”).
- **Wycofanie / blokada** — `/cofnij`, `/przywroc`, `/blokuj`, `/odblokuj`; bot sprawdza to przy
  każdym odświeżaniu (co `LICENSE_CHECK_INTERVAL`, domyślnie 30 min).
- **Limit błędnych kodów** — 10 pomyłek blokuje instalację (`/odblokuj` cofa blokadę).

## Wdrożenie (raz) — Google Cloud Shell

Wymagany projekt Google Cloud z włączonym rozliczaniem (e2-micro i tak go wymaga). Region
`us-west1` jest tym samym regionem co VM bota; możesz użyć innego, byle wszędzie ten sam.

Krok 1 — projekt, API, Firestore:

```bash
export PROJECT_ID="twoj-projekt-gcp"
export REGION="us-west1"
gcloud config set project "$PROJECT_ID"

gcloud services enable \
  run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  firestore.googleapis.com secretmanager.googleapis.com

gcloud firestore databases create --location="$REGION" --type=firestore-native
```

Krok 2 — sekrety w Secret Manager (podmień wartości; są też w `.secrets/vintedbot_license.txt`):

```bash
printf '%s' '{"kty":"OKP","crv":"Ed25519","d":"...","x":"..."}' \
  | gcloud secrets create vintedbot-token-key --data-file=-

printf '%s' 'twoj-dlugi-losowy-admin-token' \
  | gcloud secrets create vintedbot-admin-token --data-file=-
```

Jeśli sekret już istnieje, dodaj nową wersję:
`gcloud secrets versions add NAZWA --data-file=-`.

Krok 3 — uprawnienia dla konta usługi Cloud Run (domyślne konto compute):

```bash
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"
SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"

gcloud projects add-iam-policy-binding "$PROJECT_ID" \
  --member="serviceAccount:$SA" --role="roles/datastore.user" --condition=None

for s in vintedbot-token-key vintedbot-admin-token; do
  gcloud secrets add-iam-policy-binding "$s" \
    --member="serviceAccount:$SA" --role="roles/secretmanager.secretAccessor" --condition=None
done
```

Krok 4 — wdrożenie z kodu (`gcp_license/` z repo):

```bash
git clone --depth 1 https://github.com/sbot70033-bot/vinted-bot.git
cd vinted-bot/gcp_license

gcloud run deploy vintedbot-license \
  --source . \
  --region "$REGION" \
  --platform managed \
  --allow-unauthenticated \
  --set-secrets "TOKEN_KEY=vintedbot-token-key:latest,ADMIN_TOKEN=vintedbot-admin-token:latest" \
  --min-instances 0 --max-instances 2 --memory 512Mi --cpu 1 --concurrency 8 --timeout 30
```

Krok 5 — adres i test:

```bash
URL="$(gcloud run services describe vintedbot-license --region "$REGION" --format='value(status.url)')"
echo "LICENSE_SERVER_URL=$URL"
curl -fsS "$URL/health"; echo
```

Ma zwrócić:

```json
{"ok":true,"service":"VintedBot license server (Google Cloud Run)","version":1,"token_key_ready":true}
```

Jeśli `token_key_ready: false` — sprawdź, czy sekret `vintedbot-token-key` jest poprawnym JSON-em JWK
i czy usługa ma `--set-secrets TOKEN_KEY=...`.

## Konfiguracja: Twój bot (sprzedawca) vs paczka dla kupującego

**Twój bot** (ten, w którym wydajesz kody) — `.env`:

```
REQUIRE_LICENSE=0                # Twój własny bot roboczy; jeśli ma się też blokować — ustaw 1
LICENSE_SERVER_URL=https://vintedbot-license-xxxxx-uw.a.run.app
LICENSE_ADMIN_TOKEN=<ADMIN_TOKEN z Secret Manager>
CONTACT=@h_t3ic
ACCESS_DAYS=30
ADMIN_IDS=<twoje id Telegram>
```

Jeśli używasz `deploy/gcp_update.sh`, dopisz `LICENSE_SERVER_URL` i `LICENSE_ADMIN_TOKEN` ręcznie
w `/opt/vinted-bot/.env` i zrestartuj usługę: `sudo systemctl restart vintedbot`.

Komendy sprzedawcy (tylko `ADMIN_IDS`):

| Komenda | Działanie |
|---|---|
| `/wydaj VB-XXXX-XXXX` | kod aktywacyjny na `ACCESS_DAYS` dni (domyślnie 30) |
| `/wydaj VB-XXXX-XXXX 0` | kod na zawsze (plan dożywotni) |
| `/wydaj VB-XXXX-XXXX 90` | kod na 90 dni |
| `/licencje` | aktywne licencje, zgłoszenia, wycofane/zablokowane |
| `/cofnij INSTANCE` | wycofuje licencję instalacji (bot kupującego traci dostęp po odświeżeniu) |
| `/przywroc INSTANCE` | przywraca wycofaną licencję |
| `/blokuj INSTANCE` / `/odblokuj INSTANCE` | blokada / odblokowanie instalacji |

**Paczka dla kupującego** — `.env` kupującego:

```
REQUIRE_LICENSE=1
LICENSE_SERVER_URL=https://vintedbot-license-xxxxx-uw.a.run.app
# LICENSE_ADMIN_TOKEN — NIE DAWAJ kupującemu
CONTACT=@h_t3ic
ACCESS_DAYS=30
```

Kupujący uruchamia bota i pisze `/kod` → dostaje `VB-XXXX-XXXX` → wysyła Tobie → Ty
`/wydaj VB-XXXX-XXXX 30` (albo `0`) → wysyłasz mu `VNT-...` → kupujący wpisuje `/aktywuj VNT-...`
i bot działa.

## Endpointy (te same co w kliencie `app/license_server.py`)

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
Dane w Firestore: kolekcja `kv`, dokument ID = klucz (`lic:<instance>`, `req:VB-...`, `code:VNT-...`,
`reqby:<instance>:<tg_id>`, `attempts:<instance>`, `revoked:<instance>`, `blocked:<instance>`).

## Darmowe limity (wystarczają z zapasem)

- **Cloud Run**: 2 mln żądań / miesiąc, 180 tys. vCPU-s, 360 tys. GiB-s pamięci (regiony w USA).
  Usługa skaluje się do zera (`--min-instances 0`), więc płacisz 0 za bezczynność.
- **Firestore**: 50 tys. odczytów, 20 tys. zapisów, 20 tys. usunięć, 1 GiB danych / miesiąc.
  Każde `/api/status` to 3 odczyty, `/api/request` to 2 odczyty + 0–2 zapisy, `/aktywuj` to 2 odczyty + 3 zapisy.

Firestore i Secret Manager są w ramach Always Free tylko do limitów; po ich przekroczeniu mogą pojawić
się drobne opłaty. Ustaw budżet alertowy w Billing, jeśli chcesz mieć pewność.

## Test lokalny (bez Google Cloud)

```bash
python tests/test_gcp_license.py    # aplikacja WSGI w pamięci + klient z app/license_server.py
python tests/test_chat.py           # symulacja rozmowy: /kod → /wydaj → /aktywuj, jednorazowość, cofnięcie
```
