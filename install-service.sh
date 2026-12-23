#!/bin/sh
# EAS Bridge — install as a systemd service so it survives reboots,
# desktop freezes, and crash-loops instead of dying with its terminal.
# Run from inside your eas-bridge folder:  sudo sh install-service.sh
set -eu

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
RUN_USER="${SUDO_USER:-$(id -un)}"
SYSTEMD_DIR="${EAS_SYSTEMD_DIR:-/etc/systemd/system}"
UNIT="$SYSTEMD_DIR/eas-bridge.service"
PYTHON="$(command -v python3)"

if [ ! -f "$APP_DIR/app.py" ]; then
  echo "app.py not found in $APP_DIR — run this from inside the eas-bridge folder." >&2
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "WARNING: ffmpeg is not installed. EAS Bridge will start, but alerts"
  echo "cannot render until you run: sudo apt install -y ffmpeg python3-pil fonts-dejavu-core"
fi

# If a terminal copy is already holding port 8090, the service copy would
# crash-loop on 'address already in use'. Make the user stop it first.
if [ -z "${EAS_SKIP_SYSTEMCTL:-}" ] && ! systemctl is-active --quiet eas-bridge 2>/dev/null; then
  if command -v curl >/dev/null 2>&1 && curl -sf -m 2 http://127.0.0.1:8090/status.json >/dev/null 2>&1; then
    echo "EAS Bridge is already running (probably 'bash run.sh' in a terminal)." >&2
    echo "Ctrl+C that terminal first, then re-run: sudo sh install-service.sh" >&2
    exit 1
  fi
fi

mkdir -p "$SYSTEMD_DIR"
cat > "$UNIT" <<EOF
[Unit]
Description=EAS Bridge - emergency alerts for Threadfin/Jellyfin
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$APP_DIR
ExecStart=$PYTHON -u $APP_DIR/app.py
Environment=PYTHONUNBUFFERED=1
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

echo "Wrote $UNIT (runs as $RUN_USER from $APP_DIR)"

if [ -n "${EAS_SKIP_SYSTEMCTL:-}" ]; then
  echo "EAS_SKIP_SYSTEMCTL set — skipping daemon-reload/enable (test mode)."
  exit 0
fi

systemctl daemon-reload
systemctl enable --now eas-bridge
sleep 2
systemctl --no-pager --lines=5 status eas-bridge || true

if command -v curl >/dev/null 2>&1 && curl -sf -m 3 http://127.0.0.1:8090/status.json >/dev/null 2>&1; then
  echo "EAS Bridge is up: http://$(hostname -I | awk '{print $1}'):8090"
  echo "It now starts on boot and restarts itself if it ever crashes."
  echo "Logs any time: journalctl -u eas-bridge -f"
else
  echo "Service installed but :8090 did not answer yet. Check: journalctl -u eas-bridge -n 30" >&2
  exit 1
fi
