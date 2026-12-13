#!/usr/bin/env bash
# Installs and starts Gufo Control as a systemd user unit (idempotent).
# Usage:
#   ./install.sh                   # guided setup on first run; fast idempotent update afterwards
#   ./install.sh --wizard          # run the interactive onboarding wizard even if config.yaml exists
#   ./install.sh --non-interactive # skip interactive wizard (also: --yes)
#   ./install.sh --uninstall       # stop, disable, and remove the systemd unit & desktop launcher
set -euo pipefail

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
UNIT_NAME="gufo-control.service"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
UNIT_FILE="$UNIT_DIR/$UNIT_NAME"
DESKTOP_DIR="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
DESKTOP_FILE="$DESKTOP_DIR/gufo-control.desktop"
USER_DESKTOP_DIR="$(command -v xdg-user-dir >/dev/null 2>&1 && xdg-user-dir DESKTOP 2>/dev/null || echo "$HOME/Desktop")"
USER_DESKTOP_FILE=""
if [ -n "$USER_DESKTOP_DIR" ] && [ "$USER_DESKTOP_DIR" != "$HOME" ] && [ -d "$USER_DESKTOP_DIR" ]; then
  USER_DESKTOP_FILE="$USER_DESKTOP_DIR/gufo-control.desktop"
fi

MODE="auto"
for arg in "$@"; do
  case "$arg" in
    --uninstall)       MODE="uninstall" ;;
    --wizard)          MODE="wizard" ;;
    --non-interactive|--yes|-y) MODE="noninteractive" ;;
    -h|--help)
      sed -n '2,7p' "${BASH_SOURCE[0]}" | sed 's/^# \?//'
      exit 0
      ;;
    *)
      echo "Unknown option: $arg (try --help)" >&2
      exit 2
      ;;
  esac
done

if [ "$MODE" = "uninstall" ]; then
  systemctl --user disable --now "$UNIT_NAME" 2>/dev/null || true
  rm -f "$UNIT_FILE" "$DESKTOP_FILE" ${USER_DESKTOP_FILE:+"$USER_DESKTOP_FILE"}
  systemctl --user daemon-reload 2>/dev/null || true
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
  echo "OK: removed ${UNIT_NAME} and desktop shortcut (config.yaml and logs in ${SRC} were kept)."
  exit 0
fi

ask_yn() {
  local prompt="$1" default="${2:-Y}" ans
  if [ "$default" = "Y" ]; then
    read -r -p "${prompt} [Y/n] " ans || ans=""
    case "${ans,,}" in
      n|no) return 1 ;;
      *)    return 0 ;;
    esac
  else
    read -r -p "${prompt} [y/N] " ans || ans=""
    case "${ans,,}" in
      y|yes) return 0 ;;
      *)     return 1 ;;
    esac
  fi
}

detect_gufo_bin() {
  local b
  b="$(command -v gufo || true)"
  if [ -z "$b" ]; then
    b="$(ls -1d "$HOME"/.local/state/gufo-*/bin/gufo 2>/dev/null | sort -V | tail -n 1 || true)"
  fi
  printf '%s' "$b"
}

detect_nix_bin() {
  local b
  b="$(command -v nix || true)"
  if [ -z "$b" ]; then
    for cand in /nix/var/nix/profiles/default/bin/nix "$HOME/.nix-profile/bin/nix"; do
      if [ -x "$cand" ]; then
        b="$cand"
        break
      fi
    done
  fi
  printf '%s' "$b"
}

port_owner() {
  local p="$1"
  ss -tlnp 2>/dev/null | awk -v p=":${p}$" '$4 ~ p' | head -n 1 || true
}

port_pid() {
  local line
  line="$(port_owner "$1")"
  printf '%s' "$line" | grep -oE 'pid=[0-9]+' | head -n 1 | cut -d= -f2 || true
}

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

FIRST_RUN=0
[ ! -f "$SRC/config.yaml" ] && FIRST_RUN=1
RUN_WIZARD=0
if [ "$MODE" = "wizard" ]; then
  RUN_WIZARD=1
elif [ "$MODE" = "auto" ] && [ "$FIRST_RUN" -eq 1 ] && [ -t 0 ]; then
  RUN_WIZARD=1
fi

CUSTOM_PORT=""
WIZARD_OPEN_CHAT=0

if [ "$RUN_WIZARD" -eq 1 ]; then
  echo ""
  echo "============================================================"
  echo "  Welcome to Gufo Control"
  echo "============================================================"
  echo ""
  echo "  Gufo is a fast native AI inference engine for AMD Strix Halo"
  echo "  (LLMs, image generation, TTS, ASR, and embeddings)."
  echo ""
  echo "  Gufo Control gives you a local web dashboard (127.0.0.1 only)"
  echo "  to install, load, unload, and monitor models safely with live"
  echo "  RAM/OOM protection — plus a built-in AI Helper Chat."
  echo ""
  if ! ask_yn "Continue with guided setup?" "Y"; then
    echo "Setup cancelled."
    exit 0
  fi

  DETECTED_GUFO="$(detect_gufo_bin)"
  UNIT_PID_PRE="$(systemctl --user show "$UNIT_NAME" -p MainPID --value 2>/dev/null || true)"

  echo ""
  if ask_yn "Run a quick local system & port scan (RAM, GPU, gufo CLI, ports)?" "Y"; then
    echo ""
    echo "--- System Scan ---"
    MEM_TOTAL_GIB="$(awk '/MemTotal:/ {printf "%.1f", $2/1048576}' /proc/meminfo 2>/dev/null || echo "?")"
    MEM_AVAIL_GIB="$(awk '/MemAvailable:/ {printf "%.1f", $2/1048576}' /proc/meminfo 2>/dev/null || echo "?")"
    echo "  RAM:      ${MEM_TOTAL_GIB} GiB total (${MEM_AVAIL_GIB} GiB available)"

    GPU_INFO=""
    if command -v rocminfo >/dev/null 2>&1; then
      GPU_INFO="$(rocminfo 2>/dev/null | grep -E 'Marketing Name:|Name:\s+gfx' | head -n 2 | tr '\n' ' ' | sed 's/  */ /g' || true)"
    fi
    if [ -z "$GPU_INFO" ] && command -v lspci >/dev/null 2>&1; then
      GPU_INFO="$(lspci 2>/dev/null | grep -iE 'VGA|Display|3D' | head -n 1 | cut -d: -f3- | sed 's/^ //' || true)"
    fi
    echo "  GPU:      ${GPU_INFO:-not detected (rocm/lspci unavailable)}"

    if [ -n "$DETECTED_GUFO" ]; then
      GUFO_VER="$("$DETECTED_GUFO" --version 2>/dev/null | head -n 1 || echo "installed")"
      echo "  Gufo CLI: ${DETECTED_GUFO} (${GUFO_VER})"
    else
      echo "  Gufo CLI: NOT FOUND in PATH or ~/.local/state/gufo-*/bin/gufo"
      echo "            You can still install Gufo Control now, then install Gufo from:"
      echo "            https://github.com/gufo-org/gufo"
    fi

    DETECTED_NIX="$(detect_nix_bin)"
    if [ -n "$DETECTED_NIX" ]; then
      NIX_VER="$("$DETECTED_NIX" --version 2>/dev/null | head -n 1 || echo "installed")"
      echo "  Nix:      ${DETECTED_NIX} (${NIX_VER})"
      NIX_CFG_DUMP="$("$DETECTED_NIX" --extra-experimental-features "nix-command flakes" config show 2>/dev/null || true)"
      NIX_EXP="$(printf '%s\n' "$NIX_CFG_DUMP" | awk -F' = ' '/^experimental-features = / {print $2; exit}')"
      if [[ "$NIX_EXP" != *"nix-command"* || "$NIX_EXP" != *"flakes"* ]]; then
        echo "            Note: 'nix-command flakes' is not enabled in nix.conf (Gufo Control passes"
        echo "            the flags automatically, but manual 'nix' commands need it in nix.conf)."
        if ask_yn "            Enable 'nix-command flakes' in ~/.config/nix/nix.conf?" "Y"; then
          mkdir -p "$HOME/.config/nix"
          if ! grep -qE '^\s*experimental-features\s*=' "$HOME/.config/nix/nix.conf" 2>/dev/null; then
            printf '\nexperimental-features = nix-command flakes\n' >> "$HOME/.config/nix/nix.conf"
            echo "            Added experimental-features to ~/.config/nix/nix.conf"
          fi
        fi
      fi
      if [ -S /nix/var/nix/daemon-socket/socket ]; then
        NIX_SUBS="$(printf '%s\n' "$NIX_CFG_DUMP" | awk -F' = ' '/^(extra-)?substituters = / {printf "%s ", $2}')"
        NIX_TRUSTED="$(printf '%s\n' "$NIX_CFG_DUMP" | awk -F' = ' '/^trusted-users = / {print $2; exit}')"
        CUR_USER="$(id -un)"
        if [[ "$NIX_SUBS" != *"gufo.cachix.org"* && " $NIX_TRUSTED " != *" $CUR_USER "* && " $NIX_TRUSTED " != *" * "* ]]; then
          echo "            WARNING: Multi-user nix-daemon does not trust '${CUR_USER}' for gufo.cachix.org."
          echo "            To avoid hours-long source builds on Gufo updates, add to /etc/nix/nix.conf:"
          echo "              trusted-users = root ${CUR_USER}"
          echo "            then run: sudo systemctl restart nix-daemon"
        fi
      fi
    else
      echo "  Nix:      not found (optional — only needed for built-in Gufo self-updates)"
    fi

    INSTALLED_MODELS="$("$PYTHON_BIN" -c '
import json, pathlib
p = pathlib.Path.home() / ".local/share/gufo/models/installed.json"
if p.is_file():
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        ids = [m.get("id","") for m in d.get("models", []) if m.get("id")]
        print(", ".join(ids) if ids else "none")
    except Exception:
        print("unreadable")
else:
    print("none")
' 2>/dev/null || echo "none")"
    echo "  Store:    installed models: ${INSTALLED_MODELS}"

    echo ""
    echo "--- Default Local Ports (127.0.0.1 loopback only; editable in config.yaml) ---"
    for spec in "8788:Gufo Control UI" "8101:LLM" "8094:Image" "8095:Embedding" "8096:TTS" "8097:ASR"; do
      p="${spec%%:*}"
      lbl="${spec#*:}"
      pid="$(port_pid "$p")"
      if [ -z "$pid" ]; then
        printf "  :%-4s  %-16s  free\n" "$p" "$lbl"
      elif [ "$p" = "8788" ] && [ "$pid" = "$UNIT_PID_PRE" ]; then
        printf "  :%-4s  %-16s  in use by %s (PID %s)\n" "$p" "$lbl" "$UNIT_NAME" "$pid"
      else
        proc="$(ps -p "$pid" -o comm= 2>/dev/null || echo "process")"
        printf "  :%-4s  %-16s  IN USE by %s (PID %s)\n" "$p" "$lbl" "$proc" "$pid"
        if [ "$p" = "8788" ]; then
          echo ""
          echo "  Warning: Default UI port 8788 is already used by ${proc} (PID ${pid})."
          read -r -p "  Enter an alternative port for Gufo Control (e.g. 8789) or press Enter to abort: " CUSTOM_PORT || CUSTOM_PORT=""
          if [ -z "$CUSTOM_PORT" ] || ! [[ "$CUSTOM_PORT" =~ ^[0-9]+$ ]] || [ "$CUSTOM_PORT" -lt 1024 ] || [ "$CUSTOM_PORT" -gt 65535 ]; then
            echo "Aborting so we do not clash with port 8788." >&2
            exit 1
          fi
        fi
      fi
    done
    echo "  Note: Different modalities (LLM, Image, TTS, ASR, Embedding) can run in parallel"
    echo "        as long as your free RAM passes the automatic OOM headroom check."
  fi

  # Optional starter model install (only if gufo CLI is available)
  if [ -n "$DETECTED_GUFO" ]; then
    echo ""
    echo "--- Optional Starter Model ---"
    echo "  To use the built-in Helper Chat right away, you need at least one local LLM."
    echo "    1) inkling-2-mini    (~18.6 GB) — Recommended starter: fast, compact, vision + tools"
    echo "    2) qwen4-35b-a3b-q4  (~37.4 GB) — Stronger reasoning & multilingual (64–128 GB RAM)"
    echo "    3) Skip for now                 — Install any model later inside Gufo Control"
    read -r -p "  Choose [1/2/3] (default 3): " MODEL_CHOICE || MODEL_CHOICE="3"
    STARTER_ID=""
    STARTER_GB=""
    case "${MODEL_CHOICE:-3}" in
      1) STARTER_ID="inkling-2-mini"; STARTER_GB="~18.6 GB" ;;
      2) STARTER_ID="qwen4-35b-a3b-q4"; STARTER_GB="~37.4 GB" ;;
      *) STARTER_ID="" ;;
    esac
    if [ -n "$STARTER_ID" ]; then
      echo ""
      echo "  Download notice: '${STARTER_ID}' downloads ${STARTER_GB} into ~/.local/share/gufo/models/."
      echo "  Depending on your internet speed this can take several minutes (Ctrl+C is safe)."
      if ask_yn "  Start downloading '${STARTER_ID}' now?" "Y"; then
        "$DETECTED_GUFO" model install "$STARTER_ID" || echo "  Note: model install did not complete — you can retry later inside Gufo Control."
      fi
    fi
  fi

  # Optional XDG desktop & app-menu shortcut (works on KDE, GNOME, XFCE, Cinnamon, MATE)
  if [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] || [ -d "$DESKTOP_DIR" ]; then
    echo ""
    echo "--- Desktop & Menu Shortcut ---"
    echo "  Creates an app-menu entry (${DESKTOP_FILE})"
    if [ -n "$USER_DESKTOP_FILE" ]; then
      echo "  and a clickable desktop icon (${USER_DESKTOP_FILE})."
    else
      echo "  supported by KDE, GNOME, XFCE, Cinnamon, and MATE (skipped on headless systems)."
    fi
    if ask_yn "  Create a 'Gufo Control' desktop/menu shortcut?" "Y"; then
      CREATE_DESKTOP=1
    else
      CREATE_DESKTOP=0
    fi
  else
    CREATE_DESKTOP=0
  fi

  WIZARD_OPEN_CHAT=1
else
  CREATE_DESKTOP=0
fi

# 2. Bootstrap config.yaml from config.example.yaml on first run
if [ ! -f "$SRC/config.yaml" ]; then
  if [ ! -f "$SRC/config.example.yaml" ]; then
    echo "ERROR: neither config.yaml nor config.example.yaml found in ${SRC}." >&2
    exit 1
  fi
  cp "$SRC/config.example.yaml" "$SRC/config.yaml"
  DETECTED_GUFO="$(detect_gufo_bin)"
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

if [ -n "$CUSTOM_PORT" ]; then
  "$PYTHON_BIN" -c '
import pathlib, re, sys
p = pathlib.Path(sys.argv[1])
port = sys.argv[2]
txt = p.read_text(encoding="utf-8")
txt = re.sub(r"^(\s*port:\s*)[0-9]+", lambda m: m.group(1) + port, txt, count=1, flags=re.M)
p.write_text(txt, encoding="utf-8")
' "$SRC/config.yaml" "$CUSTOM_PORT"
  echo "Configured Gufo Control port: ${CUSTOM_PORT} in ${SRC}/config.yaml."
fi

# 3. Read port + check for foreign port conflict
PORT="$("$PYTHON_BIN" -c 'import yaml, sys; print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["app"]["port"])' "$SRC/config.yaml")"
HOST="$("$PYTHON_BIN" -c 'import yaml, sys; print(yaml.safe_load(open(sys.argv[1], encoding="utf-8"))["app"].get("host", "127.0.0.1"))' "$SRC/config.yaml")"

PORT_PID="$(port_pid "$PORT")"
UNIT_PID="$(systemctl --user show "$UNIT_NAME" -p MainPID --value 2>/dev/null || true)"
if [ -n "$PORT_PID" ] && [ "$PORT_PID" != "$UNIT_PID" ]; then
  echo "ERROR: port ${PORT} is occupied (PID ${PORT_PID}) — not held by ${UNIT_NAME}." >&2
  exit 1
fi
if [ -n "$PORT_PID" ]; then
  echo "Note: ${UNIT_NAME} already running (PID ${PORT_PID}) — install is idempotent."
fi

# Create XDG .desktop shortcut if requested in wizard
if [ "${CREATE_DESKTOP:-0}" -eq 1 ]; then
  mkdir -p "$DESKTOP_DIR"
  ICON_PATH="$SRC/static/icon.svg"
  [ -f "$ICON_PATH" ] || ICON_PATH="utilities-system-monitor"
  cat > "$DESKTOP_FILE" <<EOF
[Desktop Entry]
Type=Application
Name=Gufo Control
Comment=Local Web UI & Helper Chat for Gufo AI Models
Exec=xdg-open http://${HOST}:${PORT}
Icon=${ICON_PATH}
Terminal=false
Categories=Development;System;Utility;
EOF
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" 2>/dev/null || true
  echo "Created app-menu launcher: ${DESKTOP_FILE}"
  if [ -n "$USER_DESKTOP_FILE" ]; then
    cp "$DESKTOP_FILE" "$USER_DESKTOP_FILE"
    chmod +x "$USER_DESKTOP_FILE"
    command -v gio >/dev/null 2>&1 && gio set "$USER_DESKTOP_FILE" metadata::trusted true 2>/dev/null || true
    echo "Created desktop icon: ${USER_DESKTOP_FILE}"
  fi
fi

# 4. Install + start/restart systemd user service
mkdir -p "$SRC/jobs" "$SRC/chat" "$UNIT_DIR"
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
    if [ "$WIZARD_OPEN_CHAT" -eq 1 ] && [ -n "${DISPLAY:-}${WAYLAND_DISPLAY:-}" ] && command -v xdg-open >/dev/null 2>&1; then
      echo ""
      if ask_yn "Open Gufo Control in your browser now (lands in the Helper Chat intro)?" "Y"; then
        nohup xdg-open "http://${HOST}:${PORT}/?tab=chat&welcome=1" >/dev/null 2>&1 &
      fi
    fi
    exit 0
  fi
  sleep 1
done

echo "ERROR: app did not respond on http://${HOST}:${PORT}. Last journal lines:" >&2
journalctl --user -u "$UNIT_NAME" -n 30 --no-pager >&2 || true
exit 1
