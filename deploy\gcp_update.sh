#!/usr/bin/env bash
# Aktualizacja bota na VM Google Cloud (vinted-bot) do najnowszej wersji z GitHuba.
#
# Uruchomienie w Cloud Shell (jedna linia):
#   gcloud compute ssh vinted-bot --zone=us-west1-b --quiet --command="sudo bash -c 'curl -fsSL https://raw.githubusercontent.com/sbot70033-bot/vinted-bot/main/deploy/gcp_update.sh | bash'"
#
# Opcjonalnie: nadpisz ustawienia platnosci (zapisz a sie w /opt/vinted-bot/.env, .env jest zachowany miedzy aktualizacjami):
#   gcloud compute ssh vinted-bot --zone=us-west1-b --quiet --command="sudo ACCESS_DAYS=30 PLAN_MONTH_LABEL='349,99 zł / 30 dni' PLAN_LIFETIME_LABEL='499,99 zł — na zawsze' PAYMENT_BLIK='+48 600 000 000' PAYMENT_RECEIVER='Jan Kowalski' CONTACT='@nick' bash -c 'curl -fsSL https://raw.githubusercontent.com/sbot70033-bot/vinted-bot/main/deploy/gcp_update.sh | bash'"
#
# Licencja serwerowa (opcjonalnie, patrz worker/vintedbot_license/README.md):
#   LICENSE_SERVER_URL i LICENSE_ADMIN_TOKEN dopisz recznie w /opt/vinted-bot/.env
#   (sekrety lepiej zostawic w .env niz w historii komend Cloud Shell).
#
# Co robi:
#   1. pobiera kod z GitHuba (app/, bot.py, cloud_runner.py, requirements.txt) — NIE rusza data/bot.db ani .env,
#   2. dosypuje brakujace / nadpisane ustawienia w .env (LICENSE_SECRET generuje raz i juz zostaje),
#   3. restartuje usluge vintedbot i pokazuje status + logi.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/vinted-bot}"
REPO_URL="${REPO_URL:-https://github.com/sbot70033-bot/vinted-bot}"
ENV_FILE="$APP_DIR/.env"

if [ ! -d "$APP_DIR" ]; then
  echo "BLAD: brak $APP_DIR — najpierw uruchom deploy/gcp_bootstrap.sh" >&2
  exit 1
fi
cd "$APP_DIR"

# 1) kod z GitHuba (bez data/ i .env)
if [ ! -d .git ]; then
  git init -q
  git remote add origin "$REPO_URL" 2>/dev/null || git remote set-url origin "$REPO_URL"
fi
git fetch -q origin main
git checkout -q FETCH_HEAD -- app bot.py cloud_runner.py requirements.txt Dockerfile docker-compose.yml .env.example
find app -name '__pycache__' -type d -prune -exec rm -rf {} + 2>/dev/null || true
echo "kod zaktualizowany: $(git rev-parse --short FETCH_HEAD)"

# 2) zaleznosci Pythona
if [ ! -x .venv/bin/pip ]; then
  python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
fi
.venv/bin/pip install -q -r requirements.txt
echo "zaleznosci ok"

# 3) .env: brakujace klucze + nadpisania z argumentow (istniejace wartosci zostaja)
touch "$ENV_FILE"
chmod 600 "$ENV_FILE"
python3 - "$ENV_FILE" <<'PY'
import os
import sys

path = sys.argv[1]
keys = ("REQUIRE_LICENSE", "ACCESS_DAYS", "PLAN_MONTH_LABEL", "PLAN_LIFETIME_LABEL", "PAYMENT_BLIK", "PAYMENT_RECEIVER", "PAYMENT_URL", "CONTACT", "LICENSE_SERVER_URL", "LICENSE_PUBLIC_KEY", "LICENSE_ADMIN_TOKEN", "LICENSE_GRACE_HOURS", "LICENSE_CHECK_INTERVAL")
overrides = {k: os.environ[k].strip() for k in keys if os.environ.get(k, "").strip()}
defaults = {"REQUIRE_LICENSE": "1", "ACCESS_DAYS": "30"}

lines, present, changed = [], set(), []
for raw in open(path, encoding="utf-8").read().splitlines():
    if "=" in raw and not raw.lstrip().startswith("#"):
        key, _, val = raw.partition("=")
        key, val = key.strip(), val.strip()
        if key == "LICENSE_SECRET":
            if not val or val == "zmien-mnie-na-dlugi-losowy-ciag":
                raw = "LICENSE_SECRET=" + os.urandom(24).hex()
                changed.append(key)
            lines.append(raw)
            present.add(key)
            continue
        if key in overrides:
            continue  # dopiszemy nizej nowa wartosc
        if key not in present:
            lines.append(raw)
            present.add(key)
    elif raw not in lines:
        lines.append(raw)

if "LICENSE_SECRET" not in present:
    lines.append("LICENSE_SECRET=" + os.urandom(24).hex())
    changed.append("LICENSE_SECRET")

for key, val in {**defaults, **overrides}.items():
    if key in overrides or key not in present:
        lines.append(f"{key}={val}")
        changed.append(key)

open(path, "w", encoding="utf-8").write("\n".join(lines) + "\n")
print("env ok; ustawione:", ", ".join(sorted(set(changed))) or "(bez zmian)")
PY

# 4) restart uslugi
systemctl daemon-reload
systemctl restart vintedbot
sleep 5
systemctl --no-pager --lines=12 status vintedbot || true
