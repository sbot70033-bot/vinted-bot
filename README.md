# Vinted Finder Bot — bot okazji Vinted na Telegramie

Bot, który **24/7 przeszukuje Vinted** według filtrów ustawionych w czacie Telegrama
(fraza, kategoria, cena od–do, rozmiar, stan, serwis Vinted, częstotliwość) i przy każdej
nowej pasującej ofercie wysyła wiadomość: zdjęcie, tytuł, cena (z opłatą ochrony
kupującego), rozmiar, stan, marka i przycisk **„Otwórz na Vinted”**.

Kod jest kompletny i produkcyjny: long polling Telegrama, skaner z własnym tempem zapytań,
SQLite, kreator filtrów, obsługa limitów Vinted, testy offline, wdrożenia (Windows / VPS /
Docker) oraz moduł licencji do sprzedaży za **499,99 zł** (szczegóły: `sell/oferta.md`).

---

## 1. Szybki start

### Windows
1. Zainstaluj Python 3.10+ (python.org, zaznacz „Add to PATH”).
2. Utwórz bota w **@BotFather** → skopiuj token.
3. Dwuklik na `run.bat` → przy pierwszym uruchomieniu otworzy `.env` → wklej `BOT_TOKEN` i zapisz → uruchom `run.bat` ponownie.
4. W Telegramie napisz do bota: `/start`, `/nowy`.

### Linux / VPS (Ubuntu 22.04+)
```bash
sudo apt update && sudo apt install -y python3 python3-venv
sudo mkdir -p /opt/vinted-bot && sudo chown $USER /opt/vinted-bot
# skopiuj pliki projektu do /opt/vinted-bot
cd /opt/vinted-bot
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env          # wpisz BOT_TOKEN (i resztę)
sudo cp deploy/vintedbot.service /etc/systemd/system/vintedbot.service
sudo systemctl daemon-reload && sudo systemctl enable --now vintedbot
journalctl -u vintedbot -f
```

### Docker
```bash
cp .env.example .env && nano .env
docker compose up -d --build
docker compose logs -f
```

### Autostart na Windows (24/7 bez otwartej konsoli)
Uruchom raz `deploy/windows_autostart.bat` (utworzy zadanie harmonogramu przy logowaniu).
Logi trafiają do `data/bot.log`.

### VPS 24/7 (bot działa bez Twojego komputera)
Działa na każdej maszynie z Ubuntu 22.04/24.04 (amd64 lub arm64), także na darmowych:
Oracle Cloud Always Free (ARM 4 OCPU / 24 GB RAM albo AMD micro), Google Cloud e2-micro (Always Free, regiony USA),
stary laptop / Raspberry Pi z Ubuntu. Instalator sam tworzy 1 GB swap, więc 1 GB RAM wystarczy.

1. Wynajmij VPS z Ubuntu 22.04/24.04 (1 vCPU / 1 GB RAM w zupełności wystarczy).
2. Skopiuj cały folder projektu na serwer (np. `scp -r "BOT FINDER" root@IP_SERWERA:/root/vinted-bot`).
3. Na serwerze:
   ```bash
   cd /root/vinted-bot && sudo bash deploy/install_vps.sh
   ```
   Skrypt instaluje Pythona, zależności, Chromium dla Playwright (rozwiązywanie challenge
   Cloudflare), kopiuje `.env` i `data/bot.db`, rejestruje usługę `vintedbot` w systemd
   (autostart po restarcie serwera + restart po awarii) i ją uruchamia.
4. Logi na żywo: `journalctl -u vintedbot -f`.

Ważne: gdy bot działa na VPS, **wyłącz go na swoim PC** — dwie instancje z tym samym tokenem
walczą o `getUpdates` (błąd 409 w logu). Po migracji wszystko (filtry, użytkownicy, ciasteczka)
jest w `data/bot.db`, więc przenosisz się bez konfigurowania od nowa.

#### Google Cloud e2-micro (Always Free) — jeden skrypt

- Instalacja od zera: `deploy/gcp_bootstrap.sh` (tworzy `/opt/vinted-bot`, venv, Chromium, usługę `vintedbot`).
- Aktualizacja kodu z GitHuba bez ruszania bazy i `.env`: `deploy/gcp_update.sh` — w Cloud Shell:
  ```bash
  gcloud compute ssh vinted-bot --zone=us-west1-b --quiet --command="sudo bash -c 'curl -fsSL https://raw.githubusercontent.com/sbot70033-bot/vinted-bot/main/deploy/gcp_update.sh | bash'"
  ```
  Skrypt pobiera `app/`, `bot.py`, `requirements.txt`, dopisuje brakujące zmienne do `.env`
  (m.in. losowy `LICENSE_SECRET` — generowany raz i zachowywany) i restartuje usługę.
  Ustawienia płatności można nadpisać przy okazji aktualizacji: `sudo PLAN_MONTH_LABEL='349,99 zł / 30 dni' PLAN_LIFETIME_LABEL='499,99 zł — na zawsze' PAYMENT_BLIK='+48 ...' CONTACT='@nick' bash -c '...'`.

### GitHub Actions — wersja „cloud" (0 zł, bez karty, nic nie chodzi u Ciebie)
Od 2026 Hugging Face wymaga płatnego PRO dla Docker Spaces na cpu-basic (API zwraca 402), więc
darmowym „serwerem" w chmurze bez karty jest harmonogram **GitHub Actions**:

- workflow `.github/workflows/bot.yml` budzi `cloud_runner.py` co 5 minut (repo publiczne — darmowe
  bez limitu minut; repo prywatne — 2000 min/mies. → cron co 30 min),
- `cloud_runner.py` robi jeden „tick": odbiera zaległe aktualizacje z Telegrama (komendy, kreator
  `/nowy`, `/test`, przyciski), sprawdza filtry, którym minął interwał (max 4 na tick), wysyła
  powiadomienia, a workflow commit-uje z powrotem `data/bot.db` (stan: filtry, `seen`, offset),
- na runnerze `ubuntu-latest` jest już Chrome, więc bootstrap Cloudflare działa bez pobierania
  przeglądarki (`browser_cookies` → `channel="chrome"`),
- `/test` i `/katalog` działają (krótkie wątki są dołączane przed wyjściem),
- komendy w Telegramie mają opóźnienie do ~5–10 min (GitHub cron bywa spóźniony), alerty o nowych
  ofertach przychodzą w rytmie ticków.

Konfiguracja (raz):
1. Konto GitHub + **classic PAT** z zakresami `repo` i `workflow`: https://github.com/settings/tokens/new
2. `$env:GH_TOKEN="ghp_..."; .venv\Scripts\python.exe tools\gh_setup.py` (albo `--private`)
   — tworzy repo `<user>/vinted-bot`, wgrywa pliki i migawkę bazy, ustawia sekret `BOT_TOKEN`
   i zmienną `ADMIN_IDS`, uruchamia pierwszy tick.
3. Wyłącz bota na PC (dwie instancje z tym samym tokenem → 409).
4. Podgląd: zakładka **Actions** w repo; logi ticku widać w uruchomieniu workflow.

### Hugging Face Spaces (od 2026 wymaga PRO dla Docker — zostawione na przyszłość)
Hugging Face daje darmowe konto i darmowy kontener Docker (CPU basic: 2 vCPU, 16 GB RAM, 50 GB
dysku, bez karty). Ograniczenia: dysk jest ulotny, a Space usypia po 48 h bezczynności — dlatego
baza jest kopiowana do prywatnego repo datasetów (`HF_SYNC_REPO` + `HF_TOKEN`), a Space jest
budzony darmowym pingerem (cron-job.org / UptimeRobot, co 20 min).

Kroki (ręcznie):
1. Konto na https://huggingface.co (e-mail, bez karty).
2. Token: https://huggingface.co/settings/tokens → **New token** → typ **Write** → skopiuj (`hf_...`).
3. Dane: https://huggingface.co/new-dataset → nazwa `vinted-bot-data`, **Private** → Create.
4. Space: https://huggingface.co/new-space → nazwa `vinted-finder-bot`, **SDK: Docker**, szablon
   **Blank** → Create (Private, a jeśli HF nie pozwoli — Public; token i baza nie są w kodzie).
5. **Files → Add file → Upload files**: wgraj `bot.py`, `requirements.txt`, `Dockerfile`, foldery
   `app/`, `deploy/`, `tests/`, `tools/`, `README.md` (bez `.venv`, `data/`, `.env`, `sell/`).
6. **Settings → Variables and secrets**:
   - Secrets: `BOT_TOKEN` = token bota, `HF_TOKEN` = token z pkt 2,
   - Variables: `HF_SYNC_REPO` = `twoj_nick/vinted-bot-data`, `ADMIN_IDS` = Twoje ID (opcjonalnie).
7. Space zbuduje obraz (2–4 min). W **Logs** powinno być `Bot started … health port=7860` oraz
   `Telegram polling started`. Publiczny adres: `https://<user>-<space>.hf.space/` (zwraca `ok`).
8. **Pinger**: https://cron-job.org (darmowe konto) → Create cronjob → URL Space'a → co 20 min, GET.
9. Wyłącz bota na PC (żeby nie było 409) — bot żyje w chmurze, filtry zostają (baza zsynchronizowana).

Aktualizacja kodu: podmień pliki w **Files** (albo `git push` do Space'a) — przebuduje się sam,
a bazę odzyska z datasetu (`app/hf_sync.py`).

---

## 2. Konfiguracja (`.env`)

| Zmienna | Domyślnie | Znaczenie |
|---|---|---|
| `BOT_TOKEN` | — | token bota z @BotFather (wymagany) |
| `ADMIN_IDS` | puste | Twoje ID Telegram (po przecinku); admin ma aktywną licencję i `/admin` |
| `DEFAULT_INTERVAL` | `120` | domyślne sprawdzanie filtru w sekundach |
| `MIN_INTERVAL` | `60` | minimalna częstotliwość, jaką można ustawić |
| `MIN_REQUEST_GAP` | `10` | globalny odstęp między zapytaniami do Vinted (sekundy) — kluczowy dla limitu |
| `MAX_ALERTS_PER_RUN` | `15` | maks. powiadomień w jednym przebiegu (reszta = link „zobacz wszystkie”) |
| `SEEN_TTL_DAYS` | `30` | po ilu dniach czyścić pamięć widzianych ofert |
| `VINTED_COOKIE` | puste | opcjonalnie własne ciasteczka przeglądarki (nadpisują bootstrap) |
| `PROXY_URL` | puste | opcjonalne proxy HTTP/S |
| `BROWSER_BOOTSTRAP` | `1` | `1` = przy 403 bot otwiera Chrome/Edge w tle, rozwiązuje challenge Cloudflare i zapisuje ciasteczka; `0` = wyłączone |
| `BROWSER_HEADLESS` | `1` | `0` = pokazuj okno przeglądarki podczas rozwiązywania challenge (przydatne do debugowania) |
| `BROWSER_BOOTSTRAP_TIMEOUT` | `45` | ile sekund czekać na przejście challenge w przeglądarce |
| `REQUIRE_LICENSE` | `0` | `1` = bot wymaga opłaconego/aktywowanego dostępu (paywall) |
| `LICENSE_SECRET` | — | sekret do podpisywania kluczy (generuje go `deploy/gcp_update.sh`; klucze offline: `python sell/keys.py new`) |
| `PLAN_MONTH_LABEL` | `349,99 zł / 30 dni` | cena planu miesięcznego pokazywana w bocie (dowolny tekst) |
| `PLAN_LIFETIME_LABEL` | `499,99 zł — na zawsze` | cena planu dożywotniego pokazywana w bocie (dowolny tekst) |
| `ACCESS_DAYS` | `30` | ile dni dostępu daje plan miesięczny (`0` = bez terminu); admin może nadpisać `/nadaj ID [dni]` |
| `PAYMENT_BLIK`, `PAYMENT_RECEIVER` | puste | numer BLIK / przelew i odbiorca pokazywani przy aktywacji |
| `PAYMENT_URL` | puste | link do płatności online (przycisk „Zapłać online” w bocie) |
| `CONTACT` | puste | kontakt do admina pokazywany przy aktywacji |
| `LICENSE_SERVER_URL` | puste | adres Workera licencji (np. `https://vintedbot-license.<subdomena>.workers.dev`); puste = tryb offline z kluczami `VNT-…` |
| `LICENSE_PUBLIC_KEY` | wbudowany | klucz publiczny Ed25519 serwera (base64url); puste = `DEFAULT_PUBLIC_KEY` z `app/license_server.py` |
| `LICENSE_ADMIN_TOKEN` | puste | sekret `ADMIN_TOKEN` Workera — **tylko w bocie sprzedawcy** (wydawanie kodów `/wydaj`) |
| `LICENSE_GRACE_HOURS` | `24` | ile godzin bez połączenia z serwerem licencja jeszcze działa (karencja offline) |
| `LICENSE_CHECK_INTERVAL` | `1800` | co ile sekund bot odświeża token licencji na serwerze |
| `LOG_LEVEL` | `INFO` | poziom logowania (log też w `data/bot.log`) |

---

## 3. Komendy w Telegramie

| Komenda | Działanie |
|---|---|
| `/start` | powitanie + menu przycisków (Nowy filtr / Moje filtry / Ustawienia / Pomoc) |
| `/nowy` | kreator filtru: fraza → kategoria → cena → rozmiar → stan → serwis → częstotliwość → podsumowanie |
| `/filtry` | lista filtrów z przyciskami: 🔎 Test, ⏸ Pauza / ▶️ Wznów, 🗑 Usuń |
| `/usun [ID]` | usuwa filtr (z potwierdzeniem); bez ID pokazuje listę z przyciskami „🗑 Usuń”. Np. 3 filtry → `/usun 2` → zostają 2 |
| `/test ID` | natychmiastowe sprawdzenie filtru (5 przykładowych ofert, nic nie oznacza jako wysłane) |
| `/katalog nazwa` | wyszukiwanie kategorii Vinted (ID + pełna ścieżka); pierwszy raz pobiera drzewo z Vinted |
| `/ustawienia` | domyślna częstotliwość + pauza/wznowienie powiadomień |
| `/stop`, `/wznow` | wstrzymanie / wznowienie wszystkich powiadomień |
| `/status` | liczba filtrów, stan dostępu, limity Vinted, częstotliwość |
| `/anuluj` | przerwanie kreatora |
| `/kup` (też `/oplata`, `/zaplac`) | cennik (plan miesięczny + dożywotni), sposoby płatności, status dostępu |
| `/kod` | kod zgłoszenia `VB-XXXX-XXXX` do aktywacji licencji serwerowej (ważny 7 dni) |
| `/aktywuj KOD` | wpisanie kodu aktywacyjnego od sprzedawcy (`VNT-XXXX-XXXX-XXXX` — serwerowo; `VNT-…` offline — bez serwera) |
| `/admin` | statystyki + płatności (tylko `ADMIN_IDS`) |
| `/wydaj VB-XXXX-XXXX [dni]` (admin) | wydaje kod aktywacyjny `VNT-…` dla zgłoszenia (bez dni = `ACCESS_DAYS`, `0` = na zawsze) |
| `/licencje` (admin) | aktywne licencje, zgłoszenia, wycofane/zablokowane instalacje (z serwera) |
| `/cofnij INSTANCE` / `/przywroc INSTANCE` (admin) | wycofuje / przywraca licencję instalacji |
| `/blokuj INSTANCE` / `/odblokuj INSTANCE` (admin) | blokuje / odblokowuje instalację |
| `/platnosci` (admin) | oczekujące płatności z przyciskami dopasowanymi do planu: ✅ Aktywuj / ♾ Na zawsze / 📅 +30 dni / ❌ Odrzuć |
| `/klucz [ile] [notatka]` (admin) | generuje klucze licencyjne (np. `/klucz 3 jan`) |
| `/nadaj ID\|@nick [dni]` (admin) | nadaje dostęp (bez dni = `ACCESS_DAYS`, `0` = na zawsze) |
| `/odbierz ID\|@nick` (admin) | wyłącza dostęp użytkownikowi |

### Płatny dostęp (jak działa paywall)

`REQUIRE_LICENSE=1` → nowy użytkownik dostaje od razu cennik (plan miesięczny i dożywotni, BLIK/link, `/aktywuj`), a bez aktywacji nie może dodać filtru i jego filtry nie są sprawdzane. Gdy wygaśnie `activated_until`, skaner sam przestaje sprawdzać filtry tego użytkownika.

1. Użytkownik klika **💳 Kup dostęp** (albo pisze `/kup`) → widzi dwa plany: **📅 Miesięczny — `PLAN_MONTH_LABEL`** (domyślnie 349,99 zł / 30 dni) i **♾ Dożywotni — `PLAN_LIFETIME_LABEL`** (domyślnie 499,99 zł — na zawsze), numer BLIK / link (`PAYMENT_BLIK`, `PAYMENT_URL`).
2. Klika wybrany plan → dostaje kwotę i tytuł płatności (`VintedBot <jego ID>` dla miesięcznego, `VintedBot <jego ID> LIFE` dla dożywotniego) oraz przycisk **✅ Zapłaciłem — <kwota>**.
3. Po opłaceniu klika ten przycisk → w bazie powstaje zgłoszenie `P<nr>` (zmiana planu przed potwierdzeniem aktualizuje to samo zgłoszenie), a **wszyscy admini** dostają wiadomość z przyciskami dopasowanymi do planu: przy miesięcznym **✅ Aktywuj 30 dni / ♾ Na zawsze / ❌ Odrzuć**, przy dożywotnim **✅ Aktywuj na zawsze / 📅 +30 dni / ❌ Odrzuć**.
4. Admin klika przycisk → użytkownik dostaje dostęp (30 dni liczony od teraz lub od końca obecnego okresu; „na zawsze” = `activated_until=0`) i wiadomość „🎉 Płatność potwierdzona! Dostęp aktywny do …”.
5. Alternatywnie admin może: `/klucz 3 jan` (3 klucze, które sprzedaje się np. przez stronę `sell/`) → kupujący wpisuje `/aktywuj KLUCZ` (dostęp bezterminowy); albo ręcznie `/nadaj 123456789 30` / `/nadaj @nick 0`.

Ważne: płatność nie jest weryfikowana automatycznie przez bank — admin potwierdza ją jednym kliknięciem (albo odrzuca). Klucze offline generujesz też `python sell/keys.py new` (ten sam `LICENSE_SECRET`).

### Licencja serwerowa (kod zgłoszenia → kod aktywacyjny → dostęp)

Tryb dla paczki sprzedawanej kupującemu, który uruchamia własną kopię bota. Zamiast klucza offline
(który da się podrobić, bo `LICENSE_SECRET` jedzie w paczce) licencję wydaje serwer
**Cloudflare Worker** (`worker/vintedbot_license/` — darmowy, 24/7, bez Twojego komputera).
Włącza się go, ustawiając `LICENSE_SERVER_URL` (szczegóły wdrożenia: `worker/vintedbot_license/README.md`).

1. Kupujący (jego bot, `REQUIRE_LICENSE=1`, `LICENSE_SERVER_URL=…`) pisze `/kod` → bot dostaje z serwera
   **kod zgłoszenia** `VB-XXXX-XXXX` (ważny 7 dni, przypisany do jego instalacji bota i konta Telegram).
2. Kupujący wysyła kod zgłoszenia sprzedawcy. Sprzedawca (w swoim bocie z `LICENSE_ADMIN_TOKEN`) pisze
   `/wydaj VB-XXXX-XXXX` (kod na `ACCESS_DAYS` dni) albo `/wydaj VB-XXXX-XXXX 0` (na zawsze) → dostaje
   **kod aktywacyjny** `VNT-XXXX-XXXX-XXXX` (ważny 7 dni) i odsyła go kupującemu.
3. Kupujący wpisuje `/aktywuj VNT-XXXX-XXXX-XXXX` → bot wysyła kod na serwer, serwer sprawdza instalację
   i konto, **oznacza kod jako wykorzystany** (jednorazowy) i zwraca podpisany token Ed25519. Bot weryfikuje
   podpis wbudowanym kluczem publicznym i się odblokowuje.
4. Co `LICENSE_CHECK_INTERVAL` (30 min) bot odświeża token (`/api/status`) — bez połączenia z serwerem działa
   jeszcze `LICENSE_GRACE_HOURS` (24 h). `/cofnij INSTANCE`, `/blokuj INSTANCE` na serwerze odbierają dostęp
   przy najbliższym odświeżeniu; `/licencje` pokazuje aktywne licencje i zgłoszenia; `/przywroc`, `/odblokuj` cofają.

W trybie serwerowym licencja należy do **instalacji** bota (nie do pojedynczego użytkownika): po aktywacji
wszyscy użytkownicy tego bota mają dostęp i skaner sprawdza wszystkie filtry; admin nie omija bramki.
Kody są przypisane do instalacji i konta — ten sam kod w innym bocie albo na innym koncie nie zadziała,
a drugie wpisanie użytego kodu kończy się „Ten kod został już wykorzystany”. Ponowne `/wydaj` dla tego
samego zgłoszenia unieważnia poprzedni niewykorzystany kod. Po 10 błędnych kodach instalacja zostaje
zablokowana (`/odblokuj INSTANCE`).

Bez `LICENSE_SERVER_URL` bot działa jak dotychczas (klucze offline `VNT-…` z `/klucz` / `sell/keys.py`).

W kreatorze: `/pomiń` (albo „pomiń”) pomija pytanie, przyciski wybierają serwis i częstotliwość.
Kategorie można wpisać nazwą (np. `bluzy`, `buty męskie`) albo ID.

---

## 4. Jak to działa w środku

```
Telegram getUpdates (wątek 1)          Skaner (wątek 2)
  komendy / kreator / przyciski           pętla: następny filtr, którego czas minął
  zapis do SQLite (WAL)                   VintedClient.search() → HTML katalogu → parser flight
  Notifier.send_item()  ◄───────────────  nowe oferty → powiadomienia → seen
```

### Pobieranie danych z Vinted (`app/vinted.py`)
- Vinted to dziś aplikacja Next.js — strona `/catalog?...` zawiera dane w chunkach
  `self.__next_f.push([1,"..."])` (payload RSC). Bot pobiera tę stronę zwykłym HTTP
  (bez przeglądarki, bez headless, bez prywatnego API, bez logowania) i wyciąga z payloadu:
  listę ofert (`items.items`), paginację (`pagination`) oraz drzewo kategorii (`catalogTree`, ~2950 kategorii).
- Zapytanie do katalogu to zwykłe parametry URL: `search_text`, `price_from`, `price_to`,
  `size_ids`, `catalog_ids`, `brand_ids`, `order`, `page`, `currency` — działają po stronie Vinted.
- Oferta jest normalizowana do: `id, title, url, price, currency, total_price, photo, brand, size, condition, promoted`.
  `size` i `condition` pochodzą z `itemBox.secondLine` (format „M · Bardzo dobry”).

### Rozmiary i stan
- **Rozmiar** jest dopasowywany lokalnie po etykiecie rozmiaru, którą Vinted pokazuje przy ofercie
  (`M`, `S/M`, `M/L`, `38`, `36/38`, `158 cm / 13 lat`, `Uniwersalny`…). Dopasowanie działa na tokenach
  (`M` trafia w `M`, `S/M`, `M/L`; `38` w `38`, `36/38`; `158` w `158 cm / 13 lat`).
- Dlaczego nie po stronie Vinted? Zweryfikowane na żywo ID rozmiarów (`206–214` = XS…XXXL, Uniwersalny, Inne,
  `VINTED_SIZE_IDS` w `app/vinted.py`) obejmują tylko **jedną** taksonomię rozmiarów. Zapytanie
  `catalog_ids=4&size_ids=207,208` („bluza”, Kobiety > Ubrania) zwróciło **2 z 960** ofert — damskie
  bluzy mają rozmiary z innej taksonomii (`S/M`, `M/L`, `EU 36`…). Dlatego filtr serwerowy po rozmiarze
  gubiłby większość ofert.
- **Zaawansowane:** token `id:NNN` (np. `id:208`) włącza twardy filtr rozmiaru po stronie Vinted
  (przydatny, gdy ktoś chce dokładnie tę taksonomię).
- **Stan** (`nowy z metką`, `nowy bez metki`, `bardzo dobry`, `dobry`, `zadowalający`) również jest
  dopasowywany lokalnie po tekście z oferty (`itemBox.secondLine`).

### Challenge Cloudflare (HTTP 403) — automatyczne rozwiązywanie
Vinted stoi za Cloudflare. Gdy adres IP zostanie oflagowany, zamiast strony katalogu przychodzi
`403` z nagłówkiem `Cf-Mitigated: challenge` („Please wait… Enable JavaScript and cookies”).
Sam `requests` z ciasteczkami nie wystarcza — Cloudflare sprawdza też odcisk TLS przeglądarki.
Dlatego klient (`VintedClient`) robi tak:

1. przy pierwszym zapytaniu (lub po 403) **otwiera Chrome/Edge w tle** przez Playwright
   (`channel="chrome"`, potem `"msedge"` — używana jest przeglądarka już zainstalowana w systemie,
   nic nie jest pobierane), ładuje `https://<serwis>/` i czeka, aż Cloudflare przepuści stronę
   (pojawia się ciasteczko `cf_clearance`, brak treści challenge),
2. zapisuje komplet ciasteczek w bazie (`meta.vinted_cookie`) i w pamięci,
3. zapytania do katalogu idą przez **`curl_cffi`** z `impersonate="chrome"` (odcisk TLS jak w Chrome)
   i tym samym `User-Agent` + ciasteczkami → strona wraca z kodem 200,
4. jeśli 403 wróci mimo to: ciasteczka są wyrzucane, bootstrap powtarzany raz, a gdy i to nie pomoże —
   dopiero wtedy wchodzi cooldown 120→240→480→900 s i komunikat do użytkownika.

Wymagania: w systemie musi być Chrome albo Edge (na Windowsie jest domyślnie), a w `.venv`
zainstalowane `curl_cffi` i `playwright` (są w `requirements.txt`). Gdy `curl_cffi`/`playwright`
brak — bot działa po staremu (ciepły GET `/`, limiter, cooldown), tylko bez automatycznego wyjścia z challenge.

### Tempo zapytań
- wszystkie zapytania przechodzą przez jeden `RateLimiter` (`MIN_REQUEST_GAP`, domyślnie 10 s + jitter),
- cooldown po nieudanym bootstrapie: 120 s → 240 s → 480 s → 900 s (zapisany w `meta`, przetrwa restart),
- `/test` i `/katalog` korzystają z tego samego limitera.

Przepustowość przy `MIN_REQUEST_GAP=10`: ok. **6 zapytań/min**. Planując filtry:
`liczba_filtrów × 60 / interwał_sekund ≤ 6`. Np. 6 filtrów co 60 s, 12 filtrów co 120 s, 30 filtrów
co 300 s. Gdy filtrów jest za dużo, każdy po prostu sprawdzany jest rzadziej (kolejka wg `last_run_at`).
Dla większego wolumenu: mniejsza liczba filtrów, dłuższy interwał albo `PROXY_URL`.

### Pierwszy przebieg filtru
Przy pierwszym sprawdzeniu bot zapamiętuje wszystkie obecne wyniki (baseline) i nie wysyła
starych ofert — dostajesz jedną wiadomość „Filtr #X działa…”. Od następnego przebiegu
powiadamiane są tylko nowe oferty (sortowanie `newest_first`). Widziane ID trzymane są
w tabeli `seen` (`SEEN_TTL_DAYS=30`).

### Baza (SQLite, `data/bot.db`)
`users`, `filters`, `seen`, `wizard`, `meta`, `catalogs`. Każda operacja to osobne krótkie
połączenie (WAL), więc wątki Telegrama i skanera się nie blokują. Plik blokady `data/bot.lock`
chroni przed uruchomieniem dwóch instancji.

---

## 5. Testy

```bash
python tests/test_core.py          # parser flight (fixture), parametry zapytań, rozmiary/stany, licencje, DB
python tests/test_scanner.py       # baseline, wysyłka nowych, limit na przebieg, filtry lokalne, cooldown 403
python tests/test_chat.py          # symulacja całej rozmowy: /start, /f, kreator, /filtry, /test, pauza, usuwanie,
                                   #   licencja offline i serwerowa (/kod → /wydaj → /aktywuj, jednorazowość, cofnięcie)
python tests/test_license_worker.py  # serwer licencji: worker.js w Node (Ed25519) → token weryfikowany w Pythonie + klient HTTP
node tests/test_worker_license.mjs   # sam scenariusz Workera (wywoływany też przez test_license_worker.py; wymaga Node 20+)
```

`tests/fixture_flight.html` to wycięty fragment prawdziwej strony katalogu Vinted — jeśli Vinted
zmieni układ, testy pokażą to od razu, a poprawki robi się w `extract_*`/`_normalize_item` w `app/vinted.py`.

---

## 6. Struktura projektu

```
bot.py                  # start: logi (konsola + data/bot.log), blokada, skaner + bot
cloud_runner.py         # wersja "cloud": jeden tick dla GitHub Actions (getUpdates + due filtry + seen)
app/config.py           # .env + zmienne
app/db.py               # SQLite (users, filters, seen, wizard, meta, catalogs)
app/vinted.py           # klient (curl_cffi + bootstrap), parser HTML/flight, limiter, rozmiary/stany, parametry
app/browser_cookies.py  # rozwiazywanie challenge Cloudflare w Chrome/Edge (Playwright), zwraca ciasteczka
app/hf_sync.py          # kopia bazy do prywatnego repo datasetow HF (przetrwa restarty Space'a)
app/telegram_api.py     # minimalne Bot API (getUpdates, sendMessage/Photo, callback)
app/notifier.py         # format powiadomień i wysyłka (zdjęcie → fallback tekst)
app/wizard.py           # kreator filtru (/nowy): kroki, walidacja, podsumowanie
app/scanner.py          # pętla skanera, baseline, powiadomienia, cooldown
app/telegram_bot.py     # long polling, komendy, menu, callbacki, licencja (offline + serwerowa)
app/license.py          # klucze HMAC (VNT-…), bez serwera (tryb offline)
app/license_server.py   # klient serwera licencji: kody VB-/VNT-, tokeny Ed25519, karencja offline
worker/vintedbot_license/# serwer licencji na Cloudflare Workers (worker.js + instrukcja wdrożenia)
.secrets/               # (lokalnie, w .gitignore) sekrety Workera: TOKEN_KEY, ADMIN_TOKEN
sell/index.html         # strona sprzedażowa 499,99 zł (podmień PAYMENT_URL i CONTACT)
sell/keys.py            # generowanie/weryfikacja kluczy: new / verify
sell/oferta.md          # teksty sprzedażowe, wdrożenie licencji, checklist
deploy/                 # systemd, autostart Windows, install_vps.sh (instalator VPS jednym poleceniem)
tests/, tools/          # testy offline; tools/gh_push.py (wgrywanie zmian do repo), tools/gh_set_cron.py (harmonogram)
```

---

## 7. Sprzedaż (499,99 zł)

Skrót (pełna instrukcja w `sell/oferta.md`):
1. `sell/index.html` — podmień na dole `PAYMENT_URL` i `CONTACT`, wrzuć na hosting statyczny.
2. W wersji sprzedażowej `.env`: `REQUIRE_LICENSE=1`, długi `LICENSE_SECRET`, `PLAN_LIFETIME_LABEL=499,99 zł — na zawsze` (pakiet `sell/` bez zmian; `PRICE_LABEL` nie jest już używany).
3. Klucz dla kupującego (tryb offline): `python sell/keys.py new jan-kowalski 1`, albo — bezpieczniej — licencja serwerowa: wdróż `worker/vintedbot_license/`, w paczce kupującego ustaw `REQUIRE_LICENSE=1` i `LICENSE_SERVER_URL=…`, a kod wydawaj komendą `/wydaj` (patrz „Licencja serwerowa” wyżej).
4. Kupujący: `/start` → płatność → `/aktywuj VNT-…` → `/nowy` (offline) albo `/kod` → `/wydaj` u sprzedawcy → `/aktywuj VNT-…` (serwerowo).

---

## 8. Rozwiązywanie problemów

| Objaw | Co zrobić |
|---|---|
| `BLAD: brak BOT_TOKEN` | uzupełnij `.env` (skopiuj z `.env.example`) |
| `BLAD: bot juz dziala` | inna instancja używa tego samego `data/bot.lock` — zamknij ją |
| W logu `getUpdates failed: ... 409` / `terminated by other getUpdates request` | ten sam token odpytuje druga kopia bota (np. PC + VPS) — zostaw tylko jedną |
| Komunikat „Vinted chwilowo ograniczył zapytania” | bot próbował rozwiązać challenge w przeglądarce i nie wyszedł z 403 (albo `BROWSER_BOOTSTRAP=0`/brak Chrome/Edge/playwright). Sprawdź log (`Cookie bootstrap …`), zainstaluj `requirements.txt`, ew. ustaw `BROWSER_HEADLESS=0` i podejrzyj okno; bot i tak wznowi sam po cooldownie |
| `Cookie bootstrap failed` w logu | brak Chrome/Edge, challenge nie przeszedł w 45 s (słabe łącze) — zwiększ `BROWSER_BOOTSTRAP_TIMEOUT`; ostatecznie `VINTED_COOKIE` z przeglądarki |
| Brak powiadomień po dodaniu filtru | pierwszy przebieg tylko zapamiętuje oferty (baseline); sprawdź `/test ID` i `/status` |
| `/test` nic nie znajduje, choć na Vinted są oferty | zawęź frazę lub użyj `/katalog`, sprawdź rozmiar (etykieta musi zawierać podany token, np. `M` nie trafi w `EU 38`) i zakres ceny |
| Brak kategorii w `/katalog` | pierwsze wyszukiwanie pobiera drzewo z Vinted (1 zapytanie); potem działa z bazy |
| „Nieprawidłowy klucz” | klucz musi pochodzić z tego samego `LICENSE_SECRET`; przepisz cały, z prefiksem `VNT-` |
| „Ten kod został już wykorzystany” | kod aktywacyjny jest jednorazowy — sprzedawca musi wydać nowy (`/wydaj` dla tego samego kodu zgłoszenia, `/kod` u kupującego) |
| „Ten kod wydano dla innej instalacji bota” | kod z innego zgłoszenia — kupujący ma wysłać `/kod` w tym bocie, w którym chce aktywować |
| „Serwer licencji nie odpowiada” / „Nie mogę połączyć się z serwerem licencji” | sprawdź `LICENSE_SERVER_URL` i `/health` Workera; przy ważnym tokenie bot działa jeszcze `LICENSE_GRACE_HOURS` |
| Worker: `token_key_ready: false` | w Cloudflare brakuje sekretu `TOKEN_KEY` (albo zły JSON JWK) — dodaj sekret i Deploy |
| `/wydaj` → „Brak LICENSE_ADMIN_TOKEN” | dodaj `LICENSE_ADMIN_TOKEN` (sekret `ADMIN_TOKEN` Workera) do `.env` swojego bota i zrestartuj |
| Powiadomienie bez zdjęcia | bot automatycznie wysyła wersję tekstową z linkiem, gdy Vinted nie ma zdjęcia lub Telegram odrzuci URL |
| Bot nie odpowiada | sprawdź `data/bot.log`; upewnij się, że token jest ważny i tylko jedna instancja działa |

---

## 9. Ograniczenia (uczciwie)

- Bot czyta **publiczne strony** Vinted. Jeśli Vinted zmieni strukturę strony albo zaostrzy ochronę
  antybotową, może być potrzebna aktualizacja parsera (`app/vinted.py`) lub dłuższy `MIN_REQUEST_GAP`.
- Filtry obsługiwane bezpośrednio: fraza, kategoria, cena, rozmiar, stan, serwis, sortowanie, częstotliwość.
  Marka jest najprościej częścią frazy (`nike bluza`); `brand_ids` działa tylko ze znanymi ID.
  Koloru i materiału nie ma w filtrze (brak w danych oferty na stronie katalogu).
- Filtry rozmiaru i stanu działają **lokalnie** na stronie wyników, którą Vinted zwraca (do 96
  najnowszych ofert zapytania na przebieg). Przy alertowaniu o nowych ofertach to w zupełności
  wystarcza (między przebiegami pojawia się znacznie mniej niż 96 pozycji), ale jeśli filtr jest
  bardzo wąski przy szerokim zapytaniu (np. rozmiar buta wśród 960 ofert zmieniających się co
  minutę), część starszych nowych ofert może umknąć — wtedy zawęź frazę/kategorię albo użyj `id:NNN`.
  To samo dotyczy `brand_ids` (tylko jawne ID).
- Narzędzie jest niezależne i niepowiązane z Vinted; korzystaj zgodnie z regulaminem serwisu.
