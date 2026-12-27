# Vinted Finder Bot — pakiet sprzedażowy (499,99 zł)

Wszystko, co potrzebne, żeby sprzedawać bota za **499,99 zł jednorazowo**:
strona sprzedażowa (`index.html`), generator kluczy (`keys.py`) i gotowe teksty.

---

## 1. Cena i model

| Pozycja | Wartość |
|---|---|
| Cena | **499,99 zł** jednorazowo |
| Licencja | bezterminowa, 1 klucz = 1 wdrożenie |
| Płatność | BLIK / przelew / Przelewy24 (link w `index.html`) |
| Dostawa | paczka ZIP z kodem + klucz licencyjny + instrukcja, do 24 h |
| Wsparcie | 7 dni wdrożeniowe |
| Aktualizacje parsera Vinted | w cenie |

Marża: przy 10 sprzedażach ≈ 5 000 zł, przy 20 ≈ 10 000 zł. Koszt po Twojej stronie to hosting strony (może być darmowy: GitHub Pages / Netlify) i czas na wdrożenia.

## 2. Jak włączyć sprzedażową wersję bota (licencje)

### Tryb polecany: serwer licencji (Google Cloud Run + Firestore, darmowy próg, 24/7)

Kod aktywacyjny jest jednorazowy i przypisany do instalacji bota kupującego — nie da się go skopiować do drugiego bota ani użyć ponownie. Pełna instrukcja wdrożenia: `gcp_license/README.md` (Cloud Run + Firestore + Secret Manager: sekrety `TOKEN_KEY` i `ADMIN_TOKEN`).

1. Wdróż `gcp_license/` na Google Cloud Run + Firestore (Cloud Shell, komendy w `gcp_license/README.md`) i zanotuj adres usługi, np. `https://vintedbot-license-xxxxx-uw.a.run.app`.
2. W `.env` swojego (sprzedażowego) bota ustaw:
   ```
   REQUIRE_LICENSE=1
   LICENSE_SERVER_URL=https://vintedbot-license-xxxxx-uw.a.run.app
   LICENSE_ADMIN_TOKEN=<ADMIN_TOKEN z Google Secret Manager — TYLKO u Ciebie>
   ACCESS_DAYS=30
   PLAN_MONTH_LABEL=349,99 zł / 30 dni
   PLAN_LIFETIME_LABEL=499,99 zł — na zawsze
   PAYMENT_URL=https://twoj-sklep.pl/platnosc
   CONTACT=@twoj_telegram
   ADMIN_IDS=<twoje id Telegram>
   ```
3. W paczce kupującego ustaw `REQUIRE_LICENSE=1` i ten sam `LICENSE_SERVER_URL` — **bez** `LICENSE_ADMIN_TOKEN`. Kupujący nie potrzebuje też `LICENSE_SECRET` (chyba że chcesz zostawić awaryjny tryb offline).
4. Przepływ: kupujący pisze w swoim bocie `/kod` → dostaje kod zgłoszenia `VB-XXXX-XXXX` i wysyła go Tobie. Ty w swoim bocie piszesz `/wydaj VB-XXXX-XXXX 30` (plan miesięczny) albo `/wydaj VB-XXXX-XXXX 0` (na zawsze). Odsyłasz kupującemu kod `VNT-XXXX-XXXX-XXXX`, on wpisuje `/aktywuj VNT-XXXX-XXXX-XXXX` i bot od razu się odblokowuje.
5. Kody są jednorazowe, ważne 7 dni i przypisane do instalacji oraz konta Telegram kupującego. Ponowne `/wydaj` dla tego samego zgłoszenia unieważnia poprzedni niewykorzystany kod. `/licencje` pokazuje aktywne licencje i zgłoszenia; `/cofnij` / `/przywroc` wycofują i przywracają licencję, `/blokuj` / `/odblokuj` blokują instalację (np. po 10 błędnych kodach).

### Tryb offline (bez serwera — słabszy, zostawiony awaryjnie)

1. W `.env` swojego wdrożenia i w paczce kupującego ustaw ten sam `LICENSE_SECRET` (długi losowy ciąg) oraz `REQUIRE_LICENSE=1`.
2. Klucze generujesz komendą:
   ```
   python sell/keys.py new jan-kowalski 1
   ```
   → wypisuje klucz w formacie `VNT-XXXX-YYYY`. Jedna notatka = jeden klucz, prowadź listę sprzedaży (arkusz: data, kupujący, notatka, klucz).
3. Klient wpisuje w Telegramie `/aktywuj VNT-XXXX-YYYY` i bot odblokowuje kreator filtrów.
4. Weryfikacja klucza: `python sell/keys.py verify VNT-XXXX-YYYY`.

> Uwaga: w trybie offline `LICENSE_SECRET` musi być w paczce kupującego, więc znający się na rzeczy kupujący może wygenerować sobie klucz. Do realnej sprzedaży używaj trybu z serwerem licencji.
>
> Dopóki `REQUIRE_LICENSE=0`, bot działa bez aktywacji — tak wysyłasz go do testów lub używasz sam.

## 3. Strona sprzedażowa

`sell/index.html` to kompletna, samodzielna strona (zero zewnętrznych zależności). Wystarczy:

1. Na dole pliku podmienić dwie linie:
   ```js
   const PAYMENT_URL = "https://twoj-sklep.pl/platnosc";
   const CONTACT = "@twoj_telegram";
   ```
2. Wrzucić plik na dowolny hosting statyczny (GitHub Pages, Netlify, Firebase Hosting) albo sprzedawać link bezpośrednio.

## 4. Co wysyłasz kupującemu (paczka ZIP)

- `bot.py`, `app/`, `requirements.txt`, `.env.example`, `run.bat`, `Dockerfile`, `docker-compose.yml`, `deploy/`, `README.md`, `tests/`, `tools/`, `sell/keys.py` (bez `sell/index.html` i bez Twojego `.env`!)
- osobno: **klucz licencyjny** + krótka instrukcja aktywacji (`/aktywuj KLUCZ`).

Spakowanie (Windows PowerShell):
```powershell
Compress-Archive -Path bot.py,app,requirements.txt,.env.example,run.bat,Dockerfile,docker-compose.yml,deploy,README.md,tests,tools -DestinationPath "VintedFinderBot.zip" -Force
```

## 5. Gotowe teksty

### Ogłoszenie (OLX / Vinted / grupy FB)

> **Bot na Telegramie, który 24/7 szuka okazji na Vinted — 499,99 zł**
>
> Ustawiasz filtry (fraza, kategoria, cena od–do, rozmiar, stan, serwis Vinted), a bot sam przeszukuje Vinted non stop i wysyła Ci na Telegram zdjęcie, cenę, rozmiar, stan i przycisk „Otwórz na Vinted". Pierwsze sprawdzenie nie spamuje starymi ofertami — dostajesz tylko nowe.
>
> ✔️ kreator filtrów w czacie (/nowy) — bez panelu i bez kodowania
> ✔️ 18 serwisów Vinted (PL, DE, FR, UK, …)
> ✔️ działa 24/7: Windows, VPS, Docker (instrukcja w paczce)
> ✔️ kod źródłowy (Python) + klucz bezterminowy + wsparcie 7 dni
> ✔️ płatność jednorazowa 499,99 zł, bez abonamentu
>
> Po opłaceniu wysyłam paczkę i klucz w ciągu 24 h. Pytania → [kontakt].

### Wiadomość do kupującego po opłacie

> Dzięki za płatność! 🎉
> W załączniku: paczka z botem (ZIP) i instrukcja. Twój klucz licencyjny:
> `VNT-XXXX-YYYY`
>
> Start w 3 krokach:
> 1. Rozpakuj paczkę, skopiuj `.env.example` → `.env` i wklej `BOT_TOKEN` z @BotFather.
> 2. Windows: dwuklik na `run.bat`. VPS/Linux: `docker compose up -d` albo systemd (instrukcja w README).
> 3. W Telegramie napisz do swojego bota: `/start`, potem `/aktywuj VNT-XXXX-YYYY` i `/nowy`.
>
> Masz 7 dni wsparcia wdrożeniowego — pisz śmiało, jeśli coś nie zagraża.

### Follow-up po 3 dniach

> Hej! Jak bot się sprawuje? Jeśli chcesz, podpowiem, jak ustawić filtr pod Twoje łowy (np. zawężenie do kategorii albo kilka rozmiarów naraz). Miłych okazji! 🛍

## 6. Warunki do umieszczenia w ofercie (szkic)

- Przedmiotem sprzedaży jest kod źródłowy bota i bezterminowa licencja na własny użytek (1 wdrożenie na kupującego). Odsprzedaż kodu lub kluczy jest zabroniona.
- Narzędzie korzysta wyłącznie z publicznie dostępnych stron Vinted i nie jest powiązane z Vinted.
- Vinted może zmieniać układ stron; aktualizacje parsera są świadczone w cenie, o ile kupujący zgłosi problem.
- Zwroty: cyfrowy towar dostarczany natychmiast — zwrot niewykorzystanego klucza w ciągu 24 h od dostawy, jeśli kod nie został uruchomiony.
- Faktura na życzenie.

## 7. Checklista przed pierwszą sprzedażą

- [ ] Wdrożona usługa licencji na Google Cloud Run (`gcp_license/`) i `/health` zwraca `token_key_ready: true`.
- [ ] W Twoim `.env`: `REQUIRE_LICENSE=1`, `LICENSE_SERVER_URL`, `LICENSE_ADMIN_TOKEN` (sekret zostaje tylko u Ciebie), `LICENSE_SECRET` (awaryjnie), `ADMIN_IDS`.
- [ ] W paczce kupującego: `REQUIRE_LICENSE=1`, `LICENSE_SERVER_URL`, `CONTACT`, `ACCESS_DAYS=30` — **bez** `LICENSE_ADMIN_TOKEN` i bez Twojego `.env`.
- [ ] Podmienione `PAYMENT_URL` i `CONTACT` w `sell/index.html`.
- [ ] Przetestowany zakup „na sucho": `/kod` → `/wydaj VB-… 30` → `/aktywuj VNT-…` → `/nowy` → filtr działa; ponowne użycie tego samego kodu daje „Ten kod został już wykorzystany”.
- [ ] ZIP nie zawiera Twojego `.env`, `data/`, `.secrets/`, `worker/` ani `sell/index.html`.
- [ ] Arkusz sprzedaży: data, kupujący, kod zgłoszenia `VB-…`, data ważności licencji.
