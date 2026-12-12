#!/usr/bin/env bash
# TableWatch camera-box installer (Ubuntu/Debian). Installs the edge software as a service that
#   * starts on boot, * restarts itself if it crashes, * updates itself from your server.
#
#   sudo ./install.sh --api https://app.example.com --key <edge key from Settings> [--no-ai] [--gpu] [--dry-run]
set -euo pipefail

API=""; KEY=""; WITH_AI=1; GPU=0; DRY=0; EXTRA=""
ROOT=/opt/tablewatch-edge; ENVFILE=/etc/tablewatch/edge.env; UNIT=/etc/systemd/system/tablewatch-edge.service
SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --api) API="${2%/}"; shift 2;;
    --key) KEY="$2"; shift 2;;
    --no-ai) WITH_AI=0; shift;;
    --gpu) GPU=1; shift;;
    --extra) EXTRA="$2"; shift 2;;      # extra edge.py flags, e.g. "--model /opt/tablewatch-edge/models/mine.pt"
    --dry-run) DRY=1; shift;;
    -h|--help) sed -n '2,6p' "$0"; exit 0;;
    *) echo "Unknown option: $1"; exit 2;;
  esac
done
[[ -n "$API" && -n "$KEY" ]] || { echo "Need --api and --key (see Settings -> Camera box connection in the app)"; exit 2; }

run() { if [[ $DRY == 1 ]]; then echo "[dry-run] $*"; else "$@"; fi; }
[[ $DRY == 1 || $EUID -eq 0 ]] || { echo "Run with sudo."; exit 1; }
command -v python3 >/dev/null || { echo "python3 is required"; exit 1; }
python3 - <<'PY' || { echo "Python 3.10 or newer is required"; exit 1; }
import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)
PY

echo "==> Checking the server and the key"
if curl -fsS --max-time 10 -H "X-Edge-Key: $KEY" "$API/edge/config" >/dev/null 2>&1; then echo "    OK: server reachable, key accepted"
else echo "    WARNING: could not reach $API with this key. Installing anyway; check the address/key in $ENVFILE later."; fi

echo "==> Creating service user and folders"
id tablewatch >/dev/null 2>&1 || run useradd --system --home "$ROOT" --shell /usr/sbin/nologin tablewatch
run usermod -aG video tablewatch || true   # USB webcams
run mkdir -p "$ROOT/releases" "$ROOT/models" /etc/tablewatch

VERSION="$(python3 "$SRC/updater.py" --version)"
REL="$ROOT/releases/$VERSION"
echo "==> Installing edge software $VERSION"
run rm -rf "$REL"; run mkdir -p "$REL"
run cp -r "$SRC"/*.py "$SRC"/requirements.txt "$REL"/
[[ -d "$SRC/tools" ]] && run cp -r "$SRC/tools" "$REL"/
run ln -sfn "$REL" "$ROOT/current"

echo "==> Python environment"
run apt-get install -y -qq python3-venv python3-pip >/dev/null 2>&1 || true
[[ -d "$ROOT/venv" ]] || run python3 -m venv "$ROOT/venv"
run "$ROOT/venv/bin/pip" install -q --upgrade pip
run "$ROOT/venv/bin/pip" install -q -r "$REL/requirements.txt"
if [[ $WITH_AI == 1 ]]; then
  echo "==> Installing the AI (PyTorch + ultralytics) - this is a large download"
  if [[ $GPU == 1 ]]; then run "$ROOT/venv/bin/pip" install -q torch torchvision
  else run "$ROOT/venv/bin/pip" install -q torch torchvision --index-url https://download.pytorch.org/whl/cpu; fi
  run "$ROOT/venv/bin/pip" install -q ultralytics
  echo "==> Fetching the default model"
  [[ $DRY == 1 ]] || (cd "$ROOT/models" && "$ROOT/venv/bin/python" -c "from ultralytics import YOLO; YOLO('yolov8n.pt')") || echo "    (model download failed; it will be retried on first start)"
  MODEL_ARG="--model $ROOT/models/yolov8n.pt"
else
  MODEL_ARG="--detector none"
fi

echo "==> Writing configuration ($ENVFILE)"
if [[ $DRY == 1 ]]; then echo "[dry-run] write $ENVFILE with TW_API / TW_KEY"; else
  umask 077
  cat > "$ENVFILE" <<ENV
TW_API=$API
TW_KEY=$KEY
TW_EXTRA_ARGS=$MODEL_ARG $EXTRA
ENV
  chown tablewatch:tablewatch "$ENVFILE"
fi

echo "==> Installing the service"
UNIT_TEXT="[Unit]
Description=TableWatch camera box
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=0

[Service]
User=tablewatch
WorkingDirectory=$ROOT
EnvironmentFile=$ENVFILE
ExecStartPre=$ROOT/venv/bin/python $ROOT/current/updater.py --guard
ExecStart=$ROOT/venv/bin/python $ROOT/current/edge.py --api \${TW_API} --key \${TW_KEY} \${TW_EXTRA_ARGS}
Restart=always
RestartSec=5
Nice=5
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=$ROOT
PrivateTmp=true
ProtectHome=true

[Install]
WantedBy=multi-user.target
"
if [[ $DRY == 1 ]]; then echo "[dry-run] write $UNIT:"; echo "$UNIT_TEXT"; else
  echo "$UNIT_TEXT" > "$UNIT"; chown -R tablewatch:tablewatch "$ROOT"
  systemctl daemon-reload; systemctl enable --now tablewatch-edge
  sleep 3; systemctl --no-pager --lines=8 status tablewatch-edge || true
fi
echo
echo "Done. The camera box now starts on boot, restarts if it crashes, and updates itself."
echo "  Logs:      journalctl -u tablewatch-edge -f"
echo "  Status:    systemctl status tablewatch-edge"
echo "  Settings:  $ENVFILE"
