# Gufo Control

Local web app (127.0.0.1:8788) for start/stop/status of the gufo serve stack on M1
(Strix Halo, gfx1151). Build: 2026-12-10. Team context: `/run/media/arnomatic/ssd_ext/opencode/team/`.

## Languages

The UI ships in English (default) and German (header toggle, persisted in localStorage).
The client sends `X-Gufo-Lang: en|de` on every API call; server messages (dry-run
summary, blocking/warnings, job errors/warnings, HTTP guard messages) are translated
per that header from a message table in `app.py`. Operator data (`config.yaml`:
labels, side effects, notes) and job logs are English-only. Team wiki and skills stay
German per team convention. German copy of this README: `README.de.md`.

## Installation / operation

```sh
cd ~/gufo-control && ./install.sh          # install + start the unit (idempotent)
# stop:      systemctl --user stop gufo-control.service
# disable:   systemctl --user disable gufo-control.service
# logs:      journalctl --user -u gufo-control -f
# actions:   ~/gufo-control/control.log    job logs: ~/gufo-control/jobs/
```

UI: http://127.0.0.1:8788 — status cards, load/unload buttons, model/extension
lists, update card, log pane. Polling 3 s.

## Architecture decisions (and why)

1. **Python 3.14, stdlib + PyYAML only (system-wide available).** No FastAPI/Flask:
   the system Python has no pip packages, Python 3.14 wheels are a risk, and
   zero dependencies = no build step, works even if PyPI is down.
   (`import fastapi`/`flask` failed on 2026-12-10; `pyyaml` ok.)
2. **Existing serve scripts are the single source of truth.** The app calls
   `~/serve-*-m1.sh` (patterns, read and verified on 2026-12-10) and manages the
   resulting `systemd-run` units via `systemctl --user`. Only where no script
   exists (EmbeddingGemma test) does the app build systemd-run itself — exactly
   following the script pattern. Reason: team convention `skills/model-backends`
   ("script folder = SotT, don't duplicate logic"); avoids divergence between
   the app and the manually maintained scripts.
3. **Actions: dry-run → explicit confirmation → execution → verification.**
   `/api/dryrun` shows exactly what will happen, incl. the stop-block side
   effects of the scripts (which active units get stopped — proven dynamically,
   not guessed) and entry notes (e.g. Hermes default for ling32). `/api/action`
   requires `confirm:true` + acknowledgment for every active unit the script
   would stop, and re-validates server-side. Idempotent: active unit → no-op;
   occupied port → rejection (the app kills no processes); at most one job per
   target. Headroom guard before load: `MemAvailable` + `rocm-smi` VRAM % +
   measured/derived resident values per model; required = resident × 1.2 +
   8 GiB reserve; on shortfall rejection with numbers + tip ("unload active
   units first"). Since 2026-12-10 additionally physical-limit logic: resident >
   MemTotal − reserve → rejection; estimate above the limit → capped check with
   note (gufo spreads weights over GTT, MemAvailable at start remains decisive).
4. **Updates: GitHub releases API + host-conform install path.** Source
   `github.com/gufo-org/gufo` (git remote in checkout ~/work/gufo; releases API
   checked live). Install only after confirm click: `git fetch --tags` →
   `checkout <tag>` (refuses dirty checkout) → `nix build .#release` (Cachix
   gufo.cachix.org, wired in flake.nix) → symlink `~/.local/state/gufo-<ver>`
   (host pattern since 04.12.) → `--version` verification. The official
   alternative (`nix profile install github:gufo-org/gufo#release`, docs/install.md)
   is not used because the host has no nix profiles yet (`nix profile list`
   empty) and the state-symlink convention is established. Extensions:
   `gufo extension list/update` (registry github.com/gufo-org/gufo-extension,
   27 entries).
5. **One page, vanilla JS, polling 3 s.** No React/npm. All actions and errors
   land in `control.log` + journal; errors are shown in a UI banner, not
   swallowed. Bind only 127.0.0.1 (no remote access, therefore no auth).

**ling32:** read-only in the first build (briefing constraint "do not touch
accidentally"); switched to manageable on explicit request (Mike, 2026-12-10) —
load/unload only with confirmation, unload dry-run warns that the Hermes default
("Ling 3.2 Air") then points at a dead port.

## Evidence (2026-12-10, own measurements)

| Fact | Evidence |
|---|---|
| gufo checkout ~/work/gufo: version.txt 0.40.0, HEAD c9edbdc = release commit v0.40.0, main, clean | `git -C ~/work/gufo …`, CHANGELOG.md |
| Latest release v0.41.0 (2026-12-08); main tip 50cfab7 (10.12.) | GitHub releases API, commits API |
| Active gufo binaries: build/ling32-release (gufo-ling32.service, :8101); gufo-0.40.0 = nix-store 37f2000; gufo-main-sdk = f816a9b | `/api/status`, `ps`, `readlink /proc/*/exe` |
| gufo-ling32 (before unload) active, /health 200, RSS ~11.3 GiB, GTT usage ~94 % × 120 GiB ≈ 113 GiB; RAM free then 11.8 GiB | `curl :8101/health`, `free -g`, `rocm-smi`, sysfs `mem_info_gtt_total` |
| gufo.service (Qwen3.8 Flash Next 0.34.0, podman) FAILED | `systemctl --user list-units` |
| gufo-image-studio active :8787 (no /health answer → 404); hermes-gateway active; Hermes model.default = "Ling 3.2 Air" | `systemctl`, `curl`, `hermes config get` |
| `gufo model list`: 13 models; qwen4-35b-a3b-q4 + qwen-image-2.1-turbo installed | `~/.local/state/gufo-0.40.0/bin/gufo model list` |
| `gufo extension list`: 39 lines; flint 0.5.0 "[installed, needs update]" | ditto `extension list` |
| FLUX.2-klein-4B resident 15224 MiB (measured in the run of 10.12. 08:57) | `~/gufo-flux-klein.log` |
| Krea-2-Lustify-v10: symlink layout onto Krea-2-Turbo (du 20 KB) | `ls -la`, `du` |
| Port 8788 free; 8094–8099 free | `ss -tln` |

## Test evidence (2026-12-10, this session)

- **Guard rejection:** `load flux-klein-4b` → blocking: headroom (11.8 GiB free vs
  ~26 GiB required, resident 15 GiB measured) + ack required for gufo-ling32
  (active). `load qwen4-35b` → additionally port 8101 occupied by PID 1538137 (gufo).
- **Ling32 unload + flux start (on explicit request):** `unload ling32` → done,
  port 8101 free, RAM free 12 → 108 GiB; then `load flux-klein-4b` → ready,
  /health 200, /v1/models → "FLUX.2-klein-4B". Hermes default stays "Ling 3.2 Air"
  → Sarah LLM offline until reload (warned visibly in the dry-run).
- **Install:** `install_model embeddinggemma-2` → rc=0, 1.53 GB in 22 s (69 MB/s).
- **Load/unload cycle:** `load embeddinggemma2` → ready ~3 s, /health 200,
  embedding request 768 dims; `unload` → port 8095 free; second unload →
  done + no-op warning.
- **Error paths:** without `confirm` → 400; unknown target (`../../etc`) → blocking
  "unknown"; read-only unload (gufo-image-studio etc.) → blocking.
- **UI:** screenshot `test-screenshot.png` (full page, all sections).
- **Guard calibration (10.12., after user report):** ling32 resident stood at 113 GiB
  (rocm-smi proxy 94 % × 120 GiB GTT) → load was blocked at 108 GiB free although
  the model ran with exactly that. Remasured via MemAvailable delta on unload
  (11.8 → 108.3 GiB = 96.5 GiB freed) → `config.yaml: 97 GiB, resident_estimated: false`.
  Formula: measured → ×1.0 + reserve 8 GiB, estimated → ×1.2 + 8 GiB (clamped at
  the physical limit). The tip "unload active units first" now appears only when
  active units exist; otherwise the honest message "does not fit even on an empty
  stack". Margin < 12 GiB → tightness warning (KV cache up to 256K). Verification:
  dry-run ok (margin 3.0 GiB reported), load → /health 200, /v1/models "Ling 3.2 Air",
  RAM free 20 GiB.
- **Extension scanner fix (10.12., after user report):** `gufo extension list` mixes
  three groups (built-in `[built-in]`, installed `[installed, …]`, registry-available
  with bare version). The scanner marked every line with a bare version as installed
  → UI showed ~20 registry entries as installed. Ground truth:
  `~/.local/share/gufo/extensions/installed.json` contains only flint 0.5.0
  (source ~/work/flint-gufo-extension); gufo list has exactly one `[installed` line.
  Scanner now: installed = `[installed…` only; new line category "available vX"
  (grey) for registry; update button only for `[installed, needs update]` (flint).
  Follow-up fix (same bug class): the built-in marker also appears as
  `[built-in; X.Y.Z available]` (kolibri build) — substring check `"[built-in]"`
  missed it; now `startswith("[built-in")`. kolibri1 correct: built-in 0.1.0 in the
  build binary + note "newer 0.1.1 available" from the registry.
- **Update card/binaries (10.12., after user report):** all gufo binaries report only
  `gufo version development (<commit>)` — the release version lives only in the
  state directory name and in `version.txt`. The table now shows `ver_label`
  (e.g. `0.40.0 · dev (37f2000)` for state binaries, `dev (f816a9b)` for SDK
  builds; raw --version output in the tooltip) and `in_use_by` additionally from
  the `GUFO_BIN=` references of the managed serve scripts (previously only running
  processes → all "–"). Evidence: gufo-0.40.0 service units qwen4/qwen-image
  reference the state binary, kolibri/flux/krea2/ling32 their build binaries,
  flint gufo-main-sdk.
- **nix PATH fix (10.12., after user report):** the gufo-control unit has
  `Environment=` empty, so `command -v nix` failed inside the service and blocked
  the update dialog with "nix not in PATH" — although nix is installed
  (`/nix/var/nix/profiles/default/bin/nix`, Determinate Nix 3.24.0; evidence:
  hy4 serve script runs over /nix/store binaries, login shell finds nix). Fix:
  `nix_path()` with candidates PATH → default profile → ~/.nix-profile; step text
  and job use the absolute path. Verification: dry-run `update_gufo` ok=true,
  step 3 = `/nix/var/nix/profiles/default/bin/nix build …`. The actual update run
  remains reserved for the confirm click (nix build: minutes to hours, checkout moves).
- **Extension install (10.12., on user request):** "Install" button per registry
  extension. Test with qwen3_embedding 0.1.0: app dry-run ok=true (SDK line in
  summary), job `done rc=0` in ~10 s, `gufo extension list` → `[installed, ready]`,
  then removed via CLI (machine back to initial state, only flint installed).
  Semantics per gufo docs/.devops-nix: `GUFO_SDK_DIR` points at
  `<sdk-prefix>/lib/gufo/sdk`; state symlink `~/.local/state/gufo-0.41.0-sdk`
  created, helper `gufo_sdk_dir()` resolves config override → state symlink →
  /nix-store glob; without SDK blocking `sdk-missing` instead of a cryptic build
  error. Two bugs found along the way: (1) job env replaced the environment
  completely → PATH gone → "missing build tooling: Git"; now `os.environ` + SDK
  merged. (2) Extension cache 300 s → 60 s, so install/remove outside the app are
  not reported ghost-like five minutes later (no-op "already installed" after
  CLI remove).
- **gemma4 install fail (10.12., user screenshot):** not an app error but
  upstream incompatibility: gufo 0.41.0 moved the quant types from `gufo::quant`
  to `gufo::core`; gemma4 (registry pin 0.2.0, "Built on Gufo 0.35.0"; also the
  current upstream release v0.2.2 of 23.11.2026 still uses `gufo::quant::`)
  therefore compiles against the 0.41.0 SDK with "no member named
  'QuantizedBlockElements' in namespace 'gufo::quant'". A 0.40.0 SDK with headers
  does not exist (state dir only `bin/`) → the fallback build is impossible too;
  the fix can only come upstream (new gemma4 release for 0.41). UI fix along the
  way: failed jobs now show the first compiler line directly in the error field +
  control.log instead of only the log tail.
- **DeepSeek review hardening (10.12.):** (1) `update_gufo` accepts only `latest`
  or tags from the GitHub release list (blocking `bad-target` instead of
  `git checkout ../../etc`); job IDs additionally hashed. (2) Host/origin guard
  (only 127.0.0.1/localhost on the app port) + mandatory Content-Type
  `application/json` on POST → rebinding/CSRF simple request hits 403/415
  (verified per curl). (3) Load monitoring: 5xx/no answer = "still starting"
  (poll until 200 or timeout), only 4xx = ready-weak (throwaway test: 503 server
  → keep polling, then 200 → ready). (4) install.sh idempotent (port holder =
  own unit → note; try-restart only without running jobs (guard reads `jobs_active`
  from the full job dict, not the 8-entry status window; fail-closed on unreadable
  status), PID extraction BRE→`grep -oE` after DeepSeek review), `Documentation=`
  in the template on `__BASE__`. (5) Extension version escaped in UI; stale open
  points cleaned. Note: right after service start the first status answer(s) show
  health "–" until the health prober finishes its first run (cycle 15 s); units
  are built live per status call, health per call from the 120 s prober window.
- **i18n (10.12., on user request):** UI EN default + DE toggle; server messages
  via `MSG` table keyed by `X-Gufo-Lang`; config.yaml and job logs English;
  German README kept as `README.de.md`.
- **Log:** `control.log` contains the complete session incl. two found bugs
  (systemd-run without bin prefix rc=1; unload no-op via `systemctl stop` rc=5)
  and their fixes.

## Open points

- **gufo-0.41.0 installed + verified** (10.12. 18:23); extensions must be rebuilt
  per version — gemma4 waits for an upstream fix for gufo 0.41 (see test evidence).
- **Sarah LLM:** ling32 active again with /health 200 (as of 10.12. 18:34).
- **krea2-lustify:** model path is a symlink layout (du shows 20 KB) — load at
  runtime untested; guard warns visibly, gufo decides at runtime.
- **gufo.service FAILED** (0.34.0/podman): deliberately not repaired (out of
  scope); UI shows failed + note pointing to `scripts/gufo.sh`.
- **gufo-image-studio** has no /health endpoint (404) → UI shows a warning
  instead of green; read-only.
- **No auth** (loopback-only). If the app is ever exposed via a proxy, add auth
  first.
- **TUI alternative** not built (task says "buttons" → web preferred).
- **Resident estimates** for qwen4-35b/qwen-image/kolibri/flint are estimates
  (disk size + buffer), not measurements — marked "estimated" in the UI;
  ling32 value derived from rocm-smi × GTT. Remasure and update config.yaml if needed.

## Files

```
~/gufo-control/app.py                     server (stdlib), preflight, jobs, status
~/gufo-control/config.yaml                whitelist: units ↔ scripts ↔ models ↔ ports
~/gufo-control/static/index.html          UI (one page)
~/gufo-control/gufo-control.service.template
~/gufo-control/install.sh                 install + start the unit
~/gufo-control/control.log, jobs/         actions + job logs
~/gufo-control/test-screenshot.png        UI evidence 2026-12-10 (layout polish)
~/gufo-control/README.de.md               German copy of this README
```