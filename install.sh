#!/usr/bin/env bash
# Installs + starts Gufo Control as a systemd user unit (idempotent).
# Usage: ./install.sh   (app source already lives under ~/gufo-control)
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_NAME="gufo-control.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
PORT="$(python3 -c 'import yaml,sys; print(yaml.safe_load(open(sys.argv[1]))["app"]["port"])' "$SRC/config.yaml")"

PORT_PID="$(ss -tlnp 2>/dev/null | awk -v p=":${PORT}$" '$4 ~ p' | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2 || true)"
UNIT_PID="$(systemctl --user show "$UNIT_NAME" -p MainPID --value 2>/dev/null || true)"
if [ -n "$PORT_PID" ] && [ "$PORT_PID" != "$UNIT_PID" ]; then
  echo "ERROR: port ${PORT} is occupied (PID ${PORT_PID}) — not held by ${UNIT_NAME}." >&2
  exit 1
fi
if [ -n "$PORT_PID" ]; then
  echo "Note: ${UNIT_NAME} already running (PID ${PORT_PID}) — install is idempotent."
fi
command -v python3 >/dev/null || { echo "ERROR: python3 missing" >&2; exit 1; }
python3 -c 'import yaml' 2>/dev/null || {
  echo "ERROR: PyYAML missing: python3 -m pip install --user pyyaml" >&2; exit 1; }

mkdir -p "$SRC/jobs" "$UNIT_DIR"
sed "s|__BASE__|$SRC|g" "$SRC/gufo-control.service.template" > "$UNIT_DIR/$UNIT_NAME"
systemctl --user daemon-reload
if systemctl --user is-active --quiet "$UNIT_NAME"; then
  NJ="$(curl -sf "http://127.0.0.1:${PORT}/api/status" 2>/dev/null | python3 -c 'import json,sys; print(len(json.load(sys.stdin).get("jobs_active",[])))' 2>/dev/null || true)"
  if [ -z "$NJ" ]; then
    echo "Note: /api/status unreadable while unit active — restart skipped (fail-closed)." >&2
    exit 0
  fi
  if [ "$NJ" -gt 0 ]; then
    echo "Note: ${NJ} job(s) running — restart skipped; unit file update applies at next start." >&2
    exit 0
  fi
  systemctl --user try-restart "$UNIT_NAME"
else
  systemctl --user enable --now "$UNIT_NAME"
fi

for _ in $(seq 1 15); do
  if curl -sf "http://127.0.0.1:${PORT}/api/status" >/dev/null 2>&1; then
    echo "OK: Gufo Control running on http://127.0.0.1:${PORT}"
    echo "Journal:  journalctl --user -u ${UNIT_NAME} -f"
    echo "Actions: ${SRC}/control.log"
    exit 0
  fi
  sleep 1
done
echo "ERROR: app not answering. Last journal lines:" >&2
journalctl --user -u "$UNIT_NAME" -n 30 --no-pager >&2 || true
exit 1