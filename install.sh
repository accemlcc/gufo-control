#!/usr/bin/env bash
# Installs and starts Gufo Control as a systemd user unit (idempotent).
# Usage:
#   ./install.sh              # install / update unit and start service
#   ./install.sh --uninstall  # stop, disable, and remove the systemd unit
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_NAME="gufo-control.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/$UNIT_NAME"

if [ "${1:-}" = "--uninstall" ]; then
  systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
  rm -f "$UNIT_FILE"
  systemctl --user daemon-reload 2>/dev/null || true
  echo "OK: removed ${UNIT_NAME} (config.yaml and logs in ${SRC} were kept)."
  exit 0
fi

# 1. Check prerequisites BEFORE reading config.yaml
PYTHON_BIN="$(command -v python3 || true)"
if [ -z "$PYTHON_BIN" ]; then
  echo "ERROR: python3 not found in PATH." >&2
  exit 1
fi
if ! "$PYTHON_BIN" -c 'import yaml' 2>/dev/null; then
  echo "ERROR: PyYAML is missing." >&2
  echo "Install it via your package manager or pip:" >&2
  echo "  Debian/Ubuntu: sudo apt install python3-yaml" >&2
  echo "  Fedora:        sudo dnf install python3-pyyaml" >&2
  echo "  Arch:          sudo pacman -S python-yaml" >&2
  echo "  pip:           ${PYTHON_BIN} -m pip install --user pyyaml" >&2
  exit 1
fi
command -v systemctl >/dev/null || { echo "ERROR: systemctl not found (systemd user session required)." >&2; exit 1; }
command -v curl >/dev/null || { echo "ERROR: curl not found in PATH." >&2; exit 1; }

# 2. Bootstrap config.yaml from config.example.yaml on first run
if [ ! -f "$SRC/config.yaml" ]; then
  if [ ! -f "$SRC/config.example.yaml" ]; then
    echo "ERROR: neither config.yaml nor config.example.yaml found in ${SRC}." >&2
    exit 1
  fi
  cp "$SRC/config.example.yaml" "$SRC/config.yaml"
  DETECTED_GUFO="$(command -v gufo || true)"
  if [ -z "$DETECTED_GUFO" ]; then
    DETECTED_GUFO="$(ls -1d "$HOME"/.local/state/gufo-*/bin/gufo 2>/dev/null | sort -V | tail -n 1 || true)"
  fi
  if [ -n "$DETECTED_GUFO" ]; then
    "$PYTHON_BIN" -c '
import pathlib, re, sys
p = pathlib.Path(sys.argv[1])
binp = sys.argv[2]
txt = p.read_text(encoding="utf-8")
txt = re.sub(r"^(\s*bin_release:\s*).*$", lambda m: m.group(1) + binp, txt, count=1, flags=re.M)
txt = txt.replace("~/.local/state/gufo-0.41.0/bin/gufo", binp)
p.write_text(txt, encoding="utf-8")
' "$SRC/config.yaml" "$DETECTED_GUFO"
    echo "Created ${SRC}/config.yaml from config.example.yaml (detected gufo: ${DETECTED_GUFO})."
  else
    echo "Created ${SRC}/config.yaml from config.example.yaml (edit gufo.bin_release / managed models as needed)."
  fi
fi

# 3. Read port + check for foreign port conflict
PORT="$("$PYTHON_BIN" -c 'import yaml, sys; print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["app"]["port"])' "$SRC/config.yaml")"
HOST="$("$PYTHON_BIN" -c 'import yaml, sys; print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["app"].get("host", "127.0.0.1"))' "$SRC/config.yaml")"

PORT_PID="$(ss -tlnp 2>/dev/null | awk -v p=":${PORT}$" '$4 ~ p' | grep -oE 'pid=[0-9]+' | head -1 | cut -d= -f2 || true)"
UNIT_PID="$(systemctl --user show "$UNIT_NAME" -p MainPID --value 2>/dev/null || true)"
if [ -n "$PORT_PID" ] && [ "$PORT_PID" != "$UNIT_PID" ]; then
  echo "ERROR: port ${PORT} is occupied (PID ${PORT_PID}) — not held by ${UNIT_NAME}." >&2
  exit 1
fi
if [ -n "$PORT_PID" ]; then
  echo "Note: ${UNIT_NAME} already running (PID ${PORT_PID}) — install is idempotent."
fi

# 4. Install + start/restart systemd user service
mkdir -p "$SRC/jobs" "$UNIT_DIR"
sed -e "s|__BASE__|$SRC|g" -e "s|__PYTHON__|$PYTHON_BIN|g" \
  "$SRC/gufo-control.service.template" > "$UNIT_FILE"
systemctl --user daemon-reload

if systemctl --user is-active --quiet "$UNIT_NAME"; then
  NJ="$(curl -sf "http://${HOST}:${PORT}/api/status" 2>/dev/null | "$PYTHON_BIN" -c 'import json, sys; print(len(json.load(sys.stdin).get("jobs_active", [])))' 2>/dev/null || true)"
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

# 5. Wait for readiness
for _ in $(seq 1 15); do
  if curl -sf "http://${HOST}:${PORT}/api/status" >/dev/null 2>&1; then
    echo ""
    echo "OK: Gufo Control running at http://${HOST}:${PORT}"
    echo "Config:  ${SRC}/config.yaml"
    echo "Journal: journalctl --user -u ${UNIT_NAME} -f"
    echo "Actions: ${SRC}/control.log"
    exit 0
  fi
  sleep 1
done

echo "ERROR: app did not respond on http://${HOST}:${PORT}. Last journal lines:" >&2
journalctl --user -u "$UNIT_NAME" -n 30 --no-pager >&2 || true
exit 1
