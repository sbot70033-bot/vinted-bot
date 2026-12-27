#!/usr/bin/env bash
# Jednorazowa instalacja bota na swiezej VM Google Cloud (Ubuntu 24.04).
# Uruchamiane zdalnie:  gcloud compute ssh vinted-bot --zone=us-west1-b --command="sudo BOT_TOKEN=... bash -c 'curl -fsSL .../deploy/gcp_bootstrap.sh | bash'"
set -euo pipefail

BOT_TOKEN="${BOT_TOKEN:?brak BOT_TOKEN w srodowisku}"
ADMIN_IDS="${ADMIN_IDS:-}"
REPO_URL="${REPO_URL:-https://github.com/sbot70033-bot/vinted-bot}"
APP_DIR="/opt/vinted-bot"

export DEBIAN_FRONTEND=noninteractive
export NEEDRESTART_MODE=a

# Jesli poprzednia instalacja zostawila proces apt/dpkg trzymajacy blokade:
# poczekaj (max 3 min), potem ubij i wyczysc blokady.
for i in $(seq 1 36); do
  if ! pgrep -x apt-get >/dev/null 2>&1 && ! pgrep -x dpkg >/dev/null 2>&1 && ! pgrep -x unattended-upgr >/dev/null 2>&1; then
    break
  fi
  echo "apt/dpkg zajete - czekam 5s (prob $i)..."
  sleep 5
done
systemctl stop unattended-upgrades 2>/dev/null || true
pkill -9 -x apt-get 2>/dev/null || true
pkill -9 -x dpkg 2>/dev/null || true
pkill -9 -x unattended-upgr 2>/dev/null || true
sleep 1
rm -f /var/lib/dpkg/lock-frontend /var/lib/dpkg/lock /var/cache/apt/archives/lock /var/lib/apt/lists/lock /var/lib/dpkg/updates/* 2>/dev/null || true
dpkg --configure -a || true
apt-get update -y
apt-get install -y python3 python3-venv python3-pip git ca-certificates

# 1 GB swap (e2-micro ma 1 GB RAM)
if ! swapon --show 2>/dev/null | grep -q .; then
  fallocate -l 1G /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=1024 status=none
  chmod 600 /swapfile
  mkswap /swapfile >/dev/null
  swapon /swapfile
  grep -q '/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab
fi

# kod bota + baza (data/bot.db z filtrami) juz sa w repo
rm -rf "$APP_DIR"
git clone -q "$REPO_URL" "$APP_DIR"
cd "$APP_DIR"

cat > .env <<EOF
BOT_TOKEN=$BOT_TOKEN
ADMIN_IDS=$ADMIN_IDS
MIN_REQUEST_GAP=10
DEFAULT_INTERVAL=120
BROWSER_HEADLESS=1
EOF
chmod 600 .env

python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt
.venv/bin/python -m playwright install --with-deps chromium

cat > /etc/systemd/system/vintedbot.service <<'EOF'
[Unit]
Description=Vinted Finder Bot
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
WorkingDirectory=/opt/vinted-bot
ExecStart=/opt/vinted-bot/.venv/bin/python bot.py
EnvironmentFile=/opt/vinted-bot/.env
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable --now vintedbot
sleep 4
systemctl --no-pager --lines=10 status vintedbot
