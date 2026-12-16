# Gufo Control

Lightweight local web UI (`http://127.0.0.1:8788`) for managing a [Gufo](https://github.com/gufo-org/gufo) serving stack on Linux (`systemd --user`), built with **Python stdlib + PyYAML** and vanilla HTML/JS — no Node, no Docker, no build step.

![Gufo Control — dashboard](screenshot-en.png)

*Deutsche Version: [README.de.md](README.de.md)*

---

## Features

- **Service Dashboard (`systemd --user`):** Live status, port, PID, RSS memory, `/health` probe, and Load / Unload controls for configured services and **auto-discovered Gufo store models** (LLM, image, embedding, TTS, ASR, rerank, video, decision), plus read-only monitoring for companion services.
- **Parallel Modality Slots + OOM Guard:** Models installed via `gufo model install` automatically appear with dedicated per-modality ports (`:8101` LLM, `:8094` image, `:8095` embedding, `:8096` TTS, `:8097` ASR, `:8098` rerank, `:8099` video, `:8100` decision) so TTS/ASR/embeddings can run **in parallel** alongside your LLM or image server — while every load is gated by a swap-aware RAM headroom guard (`resident × 1.2 + reserve` vs available RAM + SSD swap; hard blocks only with `resources.strict: true`) and port-occupancy checks.
- **Dry-Run → Confirm → Verify Workflow:** Every action opens a preflight dialog showing exact commands, RAM headroom (available RAM + swap − reserve − safety factor), active units that a script would stop (with explicit checkboxes), and warnings before anything runs.
- **Models & Disk Overview:** Lists `gufo model list` (with one-click install) and scans your local model directories with sizes.
- **Extensions Manager:** Displays built-in, installed, and registry extensions (`gufo extension list`) with one-click install and update against your Gufo SDK.
- **Gufo Release Checker & Updater:** Checks `gufo-org/gufo` releases on GitHub, lists local `gufo` binaries, and optionally runs a clean `git` + `nix build` update after explicit confirmation.
- **Live Logs & Job History:** View `control.log`, per-unit service logs, and full job logs directly in the browser.
- **Bilingual UI (EN / DE):** English by default with a one-click header toggle (persisted in `localStorage`); server preflight & job messages follow `X-Gufo-Lang`.

---

## Prerequisites

- **Linux** with a `systemd --user` session (`systemctl --user`, `systemd-run`)
- **Python 3.10+** and **PyYAML**
  - Debian / Ubuntu: `sudo apt install python3-yaml`
  - Fedora: `sudo dnf install python3-pyyaml`
  - Arch: `sudo pacman -S python-yaml`
  - pip: `python3 -m pip install --user pyyaml`
- **`gufo`** installed (either in `PATH`, under `~/.local/state/gufo-<version>/bin/gufo`, or configured in `config.yaml`)
- **`iproute2`** (`ss`) and **`curl`**
- *Optional:* `rocm-smi` (for AMD GPU VRAM % display), `nix` + local `gufo` git checkout (for the in-UI Gufo updater), Gufo SDK (for installing/updating extensions)

---

## Quick Start

```bash
# 1. Clone the repository
git clone https://github.com/accemlcc/gufo-control.git ~/gufo-control
cd ~/gufo-control

# 2. Run the guided installer (first-run wizard: system & port scan,
#    optional starter model inkling-2-mini / qwen4, optional desktop
#    app shortcut, systemd user service, and Helper Chat intro)
./install.sh
```

> **Tip:** Re-running `./install.sh` is fast & idempotent (skips the wizard once `config.yaml` exists, and never restarts while a background job is running). Pass `./install.sh --wizard` to run the guided setup again, or `./install.sh --non-interactive` for unattended installs.

Open **http://127.0.0.1:8788** in your browser (or **http://127.0.0.1:8788/?tab=chat&welcome=1** for the Helper Chat introduction).

To add custom models or existing serve scripts, edit `~/gufo-control/config.yaml` and restart the service:

```bash
systemctl --user restart gufo-control.service
```

---

## Configuration (`config.yaml`)

`config.yaml` is intentionally git-ignored so local paths never conflict with updates. Start from [config.example.yaml](config.example.yaml) (copied automatically by `./install.sh`).

### `gufo:` section

| Key | Description |
|---|---|
| `bin_release` | Path to your `gufo` binary. Leave empty to auto-detect from `PATH` or `~/.local/state/gufo-*/bin/gufo`. |
| `sdk_dir` *(optional)* | Path to `<sdk-prefix>/lib/gufo/sdk` for `gufo extension install/update` (auto-detected if omitted). |
| `checkout` | Optional local git clone of `gufo-org/gufo` (used only by the built-in updater). |
| `models_dir` | Gufo model store directory (default `~/.local/share/gufo/models`). |
| `manual_models_dir` | Optional directory of manually downloaded GGUF / Diffusers models to include in the disk table. |

### `managed:` services & `auto_managed:` store discovery

Explicit entries under `managed:` take full precedence (custom scripts, flags, or measured RAM values). In addition, when `auto_managed.enabled: true` (the default), any model installed in Gufo's store (`~/.local/share/gufo/models/installed.json`) that is not already listed under `managed:` is automatically exposed with a `kind: direct` unit on its modality port slot (`script_stops: []`, parallel-safe, OOM-checked). Two launch modes are supported under `managed:`:

1. **`kind: direct` (no wrapper script needed):** Gufo Control launches `gufo serve ...` via `systemd-run --user`.
   ```yaml
   - id: qwen4-35b
     label: "Qwen4 35B-A3B (LLM, :8101)"
     unit: gufo-qwen4.service
     kind: direct
     bin: ~/.local/state/gufo-0.41.0/bin/gufo
     args: [serve, llm, -m, ~/.local/share/gufo/models/qwen4-35b-a3b-q4, -i, 127.0.0.1, -p, "8101"]
     model_install_id: qwen4-35b-a3b-q4
     model_path: ~/.local/share/gufo/models/qwen4-35b-a3b-q4
     port: 8101
     resident_gib: 40
     resident_estimated: true
     log: ~/gufo-qwen4.log
   ```
2. **`kind: script` (keep your existing serve scripts as single source of truth):** Gufo Control calls your launcher script and monitors the resulting systemd user unit.
   ```yaml
   - id: my-flux
     label: "FLUX Klein (image, :8094)"
     unit: gufo-flux-klein.service
     kind: script
     script: ~/serve-flux-klein.sh
     env: {FLUX_MODEL: flux3}
     port: 8094
     resident_gib: 19
     resident_estimated: false
     script_stops: [gufo-qwen4.service, gufo-flux-klein.service]
     log: ~/gufo-flux-klein.log
   ```
   - `script_stops`: list of units that your script stops on launch. If any of them is currently active, Gufo Control requires an explicit checkbox confirmation before running.
   - `resident_gib` + `resident_estimated`: used by the RAM headroom guard (`measured` checks `resident + reserve_gib`; `estimated` checks `resident * headroom_factor + reserve_gib`, compared against available RAM + SSD swap — `resources.swap_headroom: true` by default; hard blocks only with `resources.strict: true`).

### `readonly:` services

Units listed under `readonly:` (plus any discovered `gufo*.service` units) appear in the status table with live health and memory stats, without Load/Unload buttons.

---

## Security & Safety Model

- **Loopback-only (`127.0.0.1`):** No authentication is built in. Do not bind to `0.0.0.0` or expose via a reverse proxy without adding authentication first.
- **DNS-rebinding & CSRF hardening:** All requests validate `Host` and `Origin` against loopback (`127.0.0.1`, `localhost`, `[::1]`) on the configured port; `POST` endpoints require `Content-Type: application/json`.
- **Server-side re-validation:** `POST /api/action` requires `confirm: true`, re-runs the full preflight check, verifies every required `script_stops` acknowledgment, rejects unknown targets, and refuses occupied ports instead of killing unknown processes.
- **Whitelisted log viewer:** `/api/log` only serves `control.log`, session job logs, and logs belonging to configured or discovered `gufo*` units.

---

## Operations & Uninstall

```bash
# Service status & live logs
systemctl --user status gufo-control.service
journalctl --user -u gufo-control.service -f

# Stop / restart
systemctl --user stop gufo-control.service
systemctl --user restart gufo-control.service

# Run directly in foreground (without systemd)
python3 ~/gufo-control/app.py

# Remove systemd unit (keeps config.yaml and logs)
~/gufo-control/install.sh --uninstall
```

---

## Project Layout

```text
app.py                          HTTP server (stdlib + PyYAML), preflight guards, async jobs
static/index.html               Single-page vanilla JS UI (EN / DE)
config.example.yaml             Starter configuration template
install.sh                      Idempotent systemd user-unit installer (--uninstall supported)
gufo-control.service.template   systemd user unit template
README.md / README.de.md        Documentation (English / German)
```

## Helper Chat

Tab **Chat**: an LLM assistant that knows this stack inside-out. Tools are
read-only (live status, dry-run, config.yaml, managed serve scripts, logs,
models, extensions, plus Hugging Face model card / `config.json` lookup via
`gufo_hf_model` to verify native context length, YaRN, and sampling defaults);
config/script changes exist only as proposals (diff → confirm in the UI →
YAML/bash syntax check → timestamped backup; config.yaml hot-reloads). The helper
never starts or stops units itself — that stays on the existing
Dry-Run → Confirm → Acknowledge flow. Endpoints (OpenAI-compatible, first
reachable wins) are configured under `helper:` in `config.yaml`: local
`gufo serve` (:8101) first, external fallback second. Sessions persist as
JSONL under `~/gufo-control/chat/` (git-ignored).

## License

MIT — see [LICENSE](LICENSE).
