#!/usr/bin/env bash
# One-command deploy on a fresh Ubuntu server:  sudo ./deploy/deploy.sh
# Installs Docker if needed, checks .env, builds, starts (app runs 'alembic upgrade head' itself), schedules nightly backups.
set -euo pipefail
cd "$(dirname "$0")/.."
[ -f .env ] || { cp .env.example .env; echo "Created .env - edit it (DOMAIN, secrets, SMTP), then run this again."; exit 1; }
set -a; . ./.env; set +a
for v in DOMAIN DB_PASSWORD TW_SECRET TW_PUBLIC_URL TW_SMTP_HOST; do
  [ -n "${!v:-}" ] || { echo ".env: $v is empty" >&2; exit 1; }
done
[ "${#TW_SECRET}" -ge 32 ] || { echo ".env: TW_SECRET must be 32+ chars (openssl rand -hex 32)" >&2; exit 1; }
command -v docker >/dev/null || { curl -fsSL https://get.docker.com | sh; }
docker compose build
docker compose up -d
echo "waiting for the app..."
for i in $(seq 1 40); do
  docker compose exec -T app python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8000/readyz')" 2>/dev/null && ok=1 && break
  sleep 3
done
[ "${ok:-}" = 1 ] || { docker compose logs --tail=60 app; echo "App did not become ready" >&2; exit 1; }
if [ -d /etc/systemd/system ] && [ "$(id -u)" = 0 ]; then
  sed "s#/opt/tablewatch#$PWD#g" deploy/tablewatch-backup.service > /etc/systemd/system/tablewatch-backup.service
  cp deploy/tablewatch-backup.timer /etc/systemd/system/
  systemctl daemon-reload && systemctl enable --now tablewatch-backup.timer
  echo "nightly backups enabled (see /var/backups/tablewatch)"
fi
echo "Done. Open https://$DOMAIN and register the first owner account."
echo "Update later:  git pull (or copy new files) && ./deploy/deploy.sh"
