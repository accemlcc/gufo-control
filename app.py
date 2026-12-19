#!/usr/bin/env python3
"""Gufo Control — local web UI for start/stop/status of the gufo serve stack.

Stdlib-only + PyYAML (no pip/build dependencies). Binds loopback only
(127.0.0.1:8788 by default in config.yaml).

Security model
--------------
- Actions only via POST /api/action with confirm=true; the server re-validates
  (whitelist, unit state, port occupancy, RAM/VRAM headroom, stop acknowledgments).
  Every action can be previewed under /api/dryrun.
- Loopback-only Host/Origin validation + mandatory application/json on POST.
- Idempotent: active unit -> no-op; occupied port -> rejected; at most one
  running job per target.
- All actions and errors are written to control.log and stdout (journal).
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import Request, urlopen

import yaml

APP_VERSION = "0.1.0"
BASE = Path(__file__).resolve().parent
CONFIG_PATH = BASE / "config.yaml"
LOG_PATH = BASE / "control.log"
JOBS_DIR = BASE / "jobs"
STATIC_DIR = BASE / "static"

UNIT_RE = re.compile(r"^\S+\.(service|socket|timer|path|mount|slice|target)$")
VER_RE = re.compile(r"(\d+)\.(\d+)(?:\.(\d+))?")


# --------------------------------------------------------------------------- #
# i18n — EN ist Default, DE optional (Client sendet X-Gufo-Lang)
# --------------------------------------------------------------------------- #

def lang_from(headers) -> str:
    v = (headers.get("X-Gufo-Lang") or "").strip().lower()
    return v if v in ("en", "de") else "en"


MSG = {
    "unknown-target": {
        "en": "Unknown target '{target}' (not in config.yaml managed)",
        "de": "Unbekanntes Ziel '{target}' (nicht in config.yaml managed)"},
    "port-scan-partial": {
        "en": "Port scan incomplete: {err}",
        "de": "Port-Scan unvollständig: {err}"},
    "noop-running": {
        "en": "No-op: {unit} is already running ({sub}).",
        "de": "No-op: {unit} läuft bereits ({sub})."},
    "sum-unit": {
        "en": "Unit: {unit} (currently {load}/{active})",
        "de": "Unit: {unit} (derzeit {load}/{active})"},
    "sum-port": {"en": "Port: {port} on {host}", "de": "Port: {port} auf {host}"},
    "sum-model": {"en": "Model: {model}", "de": "Modell: {model}"},
    "script-missing": {
        "en": "Serve script missing/not executable: {script}",
        "de": "Serve-Skript fehlt/nicht ausführbar: {script}"},
    "sum-script": {"en": "Script: {script}{env}", "de": "Skript: {script}{env}"},
    "bin-missing": {
        "en": "gufo binary missing/not executable: {bin}",
        "de": "gufo-Binary fehlt/nicht ausführbar: {bin}"},
    "sum-cmd": {
        "en": "Command: systemd-run --user --unit={unit} + {bin} {args}",
        "de": "Befehl: systemd-run --user --unit={unit} + {bin} {args}"},
    "model-missing": {
        "en": "Model '{id}' not installed ({status}) — run 'Install model' first",
        "de": "Modell '{id}' nicht installiert ({status}) — zuerst 'Modell installieren' ausführen"},
    "model-path-missing": {"en": "Model path missing: {path}", "de": "Modellpfad fehlt: {path}"},
    "sum-modelpath": {"en": "Model path: {path}", "de": "Modellpfad: {path}"},
    "dir-nearly-empty": {
        "en": ("Model directory looks nearly empty ({gib} GiB via du — symlinks not counted). "
               "With symlink layout gufo decides at runtime; otherwise the load will fail."),
        "de": ("Modellverzeichnis wirkt fast leer ({gib} GiB via du — Symlinks zählen nicht mit). "
               "Bei Symlink-Layout entscheidet gufo zur Laufzeit; sonst schlägt der Load fehl.")},
    "port-busy": {
        "en": ("Port {port} occupied by PID {pid} ({proc}) — resolve manually; "
               "the app does not kill processes"),
        "de": ("Port {port} belegt durch PID {pid} ({proc}) — manuell klären; "
               "die App tötet keine Prozesse")},
    "stop-active": {
        "en": "{unit} is ACTIVE and will be stopped by the serve script",
        "de": "{unit} läuft AKTIV und wird vom Serve-Skript gestoppt"},
    "note": {"en": "Note: {note}", "de": "Hinweis: {note}"},
    "gpu-warn": {
        "en": ("GPU usage currently {vp}% (>= {pct}%) — gufo uses GTT (shared RAM); "
               "RAM availability is decisive, but it is tight."),
        "de": ("GPU-Auslastung aktuell {vp}% (>= {pct}%) — gufo nutzt GTT (geteiltes RAM); "
               "maßgebend ist die RAM-Verfügbarkeit, aber die Lage ist knapp.")},
    "mem-fail": {
        "en": ("RAM measurement failed (/proc/meminfo) — headroom check skipped; "
               "the load attempt may still fail."),
        "de": ("RAM-Messung fehlgeschlagen (/proc/meminfo) — Headroom-Check übersprungen; "
               "der Ladeversuch könnte trotzdem fehlschlagen.")},
    "headroom-phys": {
        "en": ("Model resident estimate {res} GiB exceeds the usable limit {ceiling} GiB "
               "(MemTotal {total} GiB + swap {swap} GiB) — strict mode (resources.strict: true) "
               "blocks the load"),
        "de": ("Modell-Resident-Schätzung {res} GiB überschreitet die nutzbare Grenze "
               "{ceiling} GiB (MemTotal {total} GiB + Swap {swap} GiB) — der Strict-Modus "
               "(resources.strict: true) blockiert den Load")},
    "headroom-line": {
        "en": ("Available RAM{swapnote}: {avail} GiB | model resident estimate {res} GiB ({meas}) | "
               "required ~{req} GiB"),
        "de": ("Verfügbar RAM{swapnote}: {avail} GiB | Modell-Resident-Schätzung {res} GiB "
               "({meas}) | erforderlich ~{req} GiB")},
    "headroom-swap": {
        "en": ("Model resident estimate {res} GiB exceeds currently available RAM ({avail} GiB) "
               "by ~{over} GiB — gufo pages weights out to SSD swap (~{swap_free} GiB free). "
               "Designed for tight loads; the system may feel sluggish while swapping."),
        "de": ("Modell-Resident-Schätzung {res} GiB überschreibt den aktuell verfügbaren RAM "
               "({avail} GiB) um ~{over} GiB — gufo lagert Gewichte auf SSD-Swap aus "
               "(~{swap_free} GiB frei). Für knappe Ladevorgänge ausgelegt; das System kann "
               "beim Swappen träge wirken.")},
    "headroom-over-ceiling": {
        "en": ("Resident estimate {res} GiB exceeds RAM+swap ({ceiling} GiB) — the load may end "
               "in the OOM killer. Allowed because resources.strict is off; watch RAM closely "
               "after the load."),
        "de": ("Resident-Schätzung {res} GiB überschreibt RAM+Swap ({ceiling} GiB) — der "
               "Ladeversuch kann im OOM-Killer enden. Erlaubt, weil resources.strict aus ist; "
               "RAM nach dem Load genau beobachten.")},
    "headroom-peak": {
        "en": ("Peak requirement exceeds available RAM+swap ({limit} GiB) — allowed because "
               "resources.strict is off; expect swap thrashing during the load. {line}"),
        "de": ("Spitzenbedarf überschreibt verfügbar RAM+Swap ({limit} GiB) — erlaubt, weil "
               "resources.strict aus ist; mit Swap-Thrashing während des Loads rechnen. {line}")},
    "meas-measured": {"en": "measured", "de": "gemessen"},
    "meas-estimated": {"en": "estimated", "de": "geschätzt"},
    "hint-unload": {
        "en": "Tip: unload active units first (Service card, with confirmation), then load again.",
        "de": "Tipp: zuerst aktive Units entladen (Service-Karte, mit Bestätigung), dann erneut laden."},
    "hint-empty": {
        "en": ("Note: nothing else is loaded right now — the model does not fit even on an "
               "empty stack (~{req} GiB required vs {avail} GiB free). Free RAM on other "
               "processes or choose a smaller model; the app does not force a load with OOM risk."),
        "de": ("Hinweis: Es ist gerade nichts anderes geladen — das Modell passt selbst auf "
               "leeren Stack nicht (~{req} GiB erforderlich vs {avail} GiB frei). Erst RAM bei "
               "anderen Prozessen freischaufeln oder kleineres Modell wählen; die App erzwingt "
               "keinen Load mit OOM-Risiko.")},
    "headroom": {"en": "RAM headroom insufficient: {line} — {hint}",
                 "de": "RAM-Headroom unzureichend: {line} — {hint}"},
    "headroom-ok": {"en": "{line} — OK", "de": "{line} — OK"},
    "tight-margin": {
        "en": ("Tight: only {margin} GiB above the requirement; large contexts (up to 256K "
               "KV cache) could overshoot — keep an eye on RAM after the load."),
        "de": ("Knappheit: nur {margin} GiB über dem Erfordernis; große Kontexte "
               "(bis 256K KV-Cache) könnten das überschießen — RAM nach dem "
               "Load im Auge behalten.")},
    "headroom-unclear": {
        "en": ("RAM headroom unclear, conservatively rejected: model on disk {disk} GiB exceeds "
               "the RAM+swap limit ({avail} GiB); no resident estimate in config.yaml"),
        "de": ("RAM-Headroom unklar, konservativ abgelehnt: Modell auf Platte {disk} GiB überschreibt "
               "das RAM+Swap-Limit ({avail} GiB); keine Resident-Schätzung in config.yaml")},
    "resident-missing-warn": {
        "en": ("No resident value in config.yaml — conservative check only "
               "(disk {disk} GiB vs available {avail} GiB)."),
        "de": ("Kein Resident-Wert in config.yaml — nur konservative Prüfung "
               "(Platte {disk} GiB vs. verfügbar {avail} GiB).")},
    "unload-unknown": {
        "en": "'{target}' is not a managed model — read-only units cannot be stopped",
        "de": "'{target}' ist kein verwaltetes Modell — read-only Units können nicht gestoppt werden"},
    "sum-unload-action": {
        "en": "Action: systemctl --user stop {unit} (only this unit)",
        "de": "Aktion: systemctl --user stop {unit} (nur diese Unit)"},
    "noop-not-running": {"en": "No-op: unit not running.", "de": "No-op: Unit läuft nicht."},
    "label-model": {"en": "Model {target}", "de": "Modell {target}"},
    "models-list-fail": {"en": "gufo model list failed: {err}",
                          "de": "gufo model list fehlgeschlagen: {err}"},
    "unknown-model": {
        "en": ("'{target}' not in 'gufo model list' — only IDs from this discoverable list "
               "are allowed install targets"),
        "de": ("'{target}' nicht in 'gufo model list' — nur IDs aus dieser discoverbaren "
               "Liste sind erlaubte Install-Ziele")},
    "noop-installed": {"en": "No-op: {target} is already installed ({status}).",
                        "de": "No-op: {target} ist bereits installiert ({status})."},
    "sum-inst-id": {"en": "ID: {id} ({size}, extension {ext})",
                    "de": "ID: {id} ({size}, Extension {ext})"},
    "sum-inst-cmd": {
        "en": "Command: gufo model install {target}  (downloads from Hugging Face)",
        "de": "Kommando: gufo model install {target}  (Laedt von Hugging Face)"},
    "sum-inst-target": {"en": "Target: {dir}/{target}", "de": "Ziel: {dir}/{target}"},
    "sum-inst-desc": {"en": "Description: {desc}", "de": "Beschreibung: {desc}"},
    "net-warn": {
        "en": "Network download + disk usage; undo via 'gufo model remove <ID>'.",
        "de": "Netzwerk-Download + Plattenverbrauch; rueckgaengig via 'gufo model remove <ID>'."},
    "label-update": {"en": "gufo update to {tag}", "de": "gufo-Update auf {tag}"},
    "bad-target": {
        "en": ("Unknown release tag '{target}' — allowed: 'latest' or a tag from the "
               "GitHub release list"),
        "de": ("Unbekannter Release-Tag '{target}' — erlaubt sind 'latest' oder ein Tag aus "
               "der GitHub-Release-Liste")},
    "releases-fail": {"en": "GitHub releases unreachable: {err}",
                       "de": "GitHub-Releases nicht erreichbar: {err}"},
    "no-tag": {"en": "No release tag determinable", "de": "Kein Release-Tag ermittelbar"},
    "sum-installed": {
        "en": "Installed (checkout version.txt / state dirs): {list}",
        "de": "Installiert (Checkout version.txt / State-Verzeichnisse): {list}"},
    "sum-latest": {"en": "Latest release: {tag} ({date})", "de": "Neuestes Release: {tag} ({date})"},
    "steps-header": {"en": "Steps:", "de": "Schritte:"},
    "step-verify": {"en": "  5. Verification: {path}/bin/gufo --version",
                    "de": "  5. Verifikation: {path}/bin/gufo --version"},
    "checkout-missing": {
        "en": "gufo git checkout not found: {path} (configure gufo.checkout in config.yaml)",
        "de": "gufo-Git-Checkout nicht gefunden: {path} (gufo.checkout in config.yaml konfigurieren)"},
    "chat-disabled": {"en": "Chat helper is disabled (helper.enabled: false in config.yaml)",
                      "de": "Chat-Helper ist deaktiviert (helper.enabled: false in config.yaml)"},
    "http-chat-empty": {"en": "Empty chat message", "de": "Leere Chat-Nachricht"},
    "http-chat-bad-sid": {"en": "Invalid chat session id", "de": "Ungültige Chat-Session-ID"},
    "chat-llm-fail": {"en": "Chat failed: {err}", "de": "Chat fehlgeschlagen: {err}"},
    "helper-no-endpoint": {
        "en": ("No reachable LLM endpoint for the chat helper (helper.endpoints in "
               "config.yaml; local gufo :8101 or configured fallback)"),
        "de": ("Kein erreichbarer LLM-Endpunkt für den Chat-Helper (helper.endpoints in "
               "config.yaml; lokales gufo :8101 oder konfigurierter Fallback)")},
    "prop-gone": {"en": "Proposal expired or already applied",
                  "de": "Vorschlag abgelaufen oder bereits angewendet"},
    "prop-old-missing": {
        "en": ("Proposal target text no longer present - file changed; ask the helper again"),
        "de": ("Zieltext des Vorschlags nicht mehr vorhanden - Datei geändert; Helper neu fragen")},
    "prop-applied-config": {"en": "Applied (config.yaml, backup {bak}); config hot-reloaded",
                            "de": "Angewendet (config.yaml, Backup {bak}); Config hot-reloadet"},
    "prop-applied-script": {"en": "Applied ({path}, backup {bak}); effective on the next load",
                            "de": "Angewendet ({path}, Backup {bak}); wirksam beim nächsten Load"},
    "dirty": {
        "en": ("Checkout {path} has local changes (git status not empty) — checkout would "
               "endanger them; resolve manually first"),
        "de": ("Checkout {path} hat lokale Aenderungen (git status nicht leer) — Checkout "
               "wuerde sie gefaehrden; erst manuell klaeren")},
    "nix-missing": {
        "en": ("nix not found: neither in PATH nor /nix/var/nix/profiles/default/bin/nix "
               "nor ~/.nix-profile/bin/nix"),
        "de": ("nix nicht gefunden: weder im PATH noch /nix/var/nix/profiles/default/bin/nix "
               "noch ~/.nix-profile/bin/nix")},
    "upd-warn-1": {
        "en": "nix build may take minutes to hours depending on Cachix hits (job log follows live).",
        "de": "nix build kann je nach Cachix-Treffer Minuten bis Stunden dauern (Job-Log folgt live)."},
    "upd-warn-2": {
        "en": ("Existing units keep running with the CURRENT binary — restart units that should "
               "run the new version manually afterwards."),
        "de": ("Bestehende Units laufen mit der BISHERIGEN Binaer weiter — Units, die auf die "
               "neue Version sollen, danach manuell neu starten.")},
    "upd-warn-3": {
        "en": "Extensions are built per gufo version; after the update maybe 'gufo extension update'.",
        "de": "Extensions sind pro gufo-Version gebaut; nach dem Update ggf. 'gufo extension update'."},
    "upd-warn-4": {
        "en": "No automatic rollback — the old state path stays under ~/.local/state/gufo-<old>.",
        "de": "Kein automatischer Rollback — alter State-Pfad bleibt unter ~/.local/state/gufo-<alt>."},
    "upd-warn-nix-untrusted": {
        "en": ("Multi-user nix-daemon does not trust user '{user}' for gufo.cachix.org — "
               "nix build may compile ROCm/Gufo from source (hours)! Fix: add "
               "'trusted-users = root {user}' to /etc/nix/nix.conf and restart nix-daemon."),
        "de": ("Multi-User nix-daemon vertraut Benutzer '{user}' nicht fuer gufo.cachix.org — "
               "nix build koennte ROCm/Gufo komplett aus dem Source bauen (Stunden)! Fix: "
               "'trusted-users = root {user}' in /etc/nix/nix.conf eintragen und nix-daemon neu starten.")},
    "label-ext": {"en": "Extension {target}", "de": "Extension {target}"},
    "ext-list-fail": {"en": "gufo extension list failed: {err}",
                       "de": "gufo extension list fehlgeschlagen: {err}"},
    "unknown-ext-update": {
        "en": ("'{target}' is not an installed extension — only "
               "'gufo extension update <installed>' is allowed"),
        "de": ("'{target}' ist keine installierte Extension — nur "
               "'gufo extension update <installierte>' ist erlaubt")},
    "ext-upd-build": {
        "en": "Builds the extension module against the installed gufo version (Rust compile, minutes possible).",
        "de": "Baut das Extensions-Modul gegen die installierte gufo-Version (Rust-Compile, Minuten moeglich)."},
    "sum-target-bin": {"en": "Target binary: {bin} ({ver})", "de": "Ziel-Binary: {bin} ({ver})"},
    "ext-inst-warn-1": {
        "en": ("Builds the extension module against the target binary (compile; minutes to "
               "hours possible)."),
        "de": ("Baut das Extensions-Modul gegen das Ziel-Binary (Compile; Minuten bis Stunden "
               "moeglich).")},
    "ext-inst-warn-2": {
        "en": ("Writes ~/.local/share/gufo/extensions/installed.json; all gufo commands of "
               "this binary load the extension afterwards. Units with other binaries stay untouched."),
        "de": ("Schreibt ~/.local/share/gufo/extensions/installed.json; alle gufo-Kommandos "
               "dieses Binaries laden die Extension danach. Units mit anderen Binaries bleiben "
               "unberuehrt.")},
    "ext-inst-warn-3": {
        "en": "Undo via '{bin} extension remove {target}' or gufo extension remove.",
        "de": "Rueckgaengig via '{bin} extension remove {target}' bzw. gufo extension remove."},
    "ext-incompatible": {
        "en": ("Registry reports for {target}: {note} — no approved release matches the gufo "
               "API of the target binary; an install would fail"),
        "de": ("Registry meldet fuer {target}: {note} — kein freigegebener Release passt zur "
               "gufo-API des Ziel-Binaries; ein Install wuerde scheitern")},
    "noop-ext-installed": {
        "en": "No-op: {target} is already installed ({ver}).",
        "de": "No-op: {target} ist bereits installiert ({ver})."},
    "unknown-ext-install": {
        "en": ("'{target}' not in 'gufo extension list' — only these names are allowed "
               "install targets"),
        "de": ("'{target}' nicht in 'gufo extension list' — nur diese Namen sind erlaubte "
               "Install-Ziele")},
    "unknown-action": {"en": "Unknown action '{action}'", "de": "Unbekannte Aktion '{action}'"},
    "mon-failed": {
        "en": ("failed: unit {unit} is failed ({sub}). Journal: journalctl --user -u {unit} -n 50 "
               "| serve log: {log}"),
        "de": ("failed: Unit {unit} ist failed ({sub}). Journal: journalctl --user -u {unit} "
               "-n 50 | Serve-Log: {log}")},
    "mon-weak": {
        "en": ("ready-weak: unit active and port listening, /health responds {code} (4xx). "
               "Service is serving; health check unclear. Log: {log}"),
        "de": ("ready-weak: Unit aktiv und Port lauscht, /health antwortet {code} (4xx). "
               "Service hoert; Health-Check unklar. Log: {log}")},
    "mon-timeout": {
        "en": ("timeout: not ready after {t}s (last state {last}, /health {hc}). "
               "Serve log: {log}"),
        "de": ("timeout: nach {t}s nicht bereit (letzter Zustand {last}, /health {hc}). "
               "Serve-Log: {log}")},
    "job-script-fail": {
        "en": "Serve script failed (rc={rc}) — output in job log",
        "de": "Serve-Skript fehlgeschlagen (rc={rc}) — Ausgabe im Job-Log"},
    "job-sd-run-fail": {
        "en": "systemd-run failed (rc={rc}) — job log",
        "de": "systemd-run fehlgeschlagen (rc={rc}) — Job-Log"},
    "job-unload-noop": {
        "en": "No-op: unit was already inactive/not loaded — nothing stopped.",
        "de": "No-op: Unit war bereits nicht aktiv/geladen — nichts gestoppt."},
    "job-stop-fail": {
        "en": "systemctl stop failed (rc={rc}): {out}",
        "de": "systemctl stop fehlgeschlagen (rc={rc}): {out}"},
    "job-port-still": {
        "en": "Unit inactive, but port {port} still occupied — check manually: ss -tlnp",
        "de": "Unit inaktiv, aber Port {port} noch belegt — manuell pruefen: ss -tlnp"},
    "job-model-inst-fail": {
        "en": "gufo model install failed (rc={rc}) — job log",
        "de": "gufo model install fehlgeschlagen (rc={rc}) — Job-Log"},
    "job-upd-step-fail": {
        "en": ("Update step failed — job log shows the failing step. Checkout may sit on the "
               "new tag; revert with 'git -C {checkout} checkout main'."),
        "de": ("Update-Schritt fehlgeschlagen — Job-Log zeigt den fehlerhaften Schritt. "
               "Checkout steht ggf. auf dem neuen Tag; zurueck mit "
               "'git -C {checkout} checkout main'.")},
    "job-upd-warn": {
        "en": ("Units keep running with the old binary — restart affected units. "
               "Extensions maybe 'gufo extension update'."),
        "de": ("Units laufen mit alter Binaer weiter — betroffene Units neu starten. "
               "Extensions ggf. 'gufo extension update'.")},
    "job-ext-upd-fail": {
        "en": "gufo extension update {target} failed (rc={rc}) — job log",
        "de": "gufo extension update {target} fehlgeschlagen (rc={rc}) — Job-Log"},
    "job-sdk-missing": {
        "en": "No extension SDK found (gufo-<ver>-sdk/lib/gufo/sdk)",
        "de": "Kein Extension-SDK gefunden (gufo-<ver>-sdk/lib/gufo/sdk)"},
    "job-ext-no-row": {
        "en": "rc=0, but 'extension list' shows no [installed] line — check job log",
        "de": "rc=0, aber 'extension list' zeigt keine [installed]-Zeile — Job-Log pruefen"},
    "job-ext-inst-fail": {
        "en": "gufo extension install {target} failed (rc={rc})",
        "de": "gufo extension install {target} fehlgeschlagen (rc={rc})"},
    "compiler-prefix": {"en": " — Compiler: ", "de": " — Compiler: "},
    "job-log-suffix": {"en": " — job log", "de": " — Job-Log"},
    "job-unknown-action": {"en": "Internal unknown action", "de": "Interne Unbekannte-Aktion"},
    "job-internal": {"en": "Internal error: {type}: {exc}", "de": "Interner Fehler: {type}: {exc}"},
    "http-confirm-missing": {
        "en": "confirm=true missing — actions require explicit confirmation",
        "de": "confirm=true fehlt — Aktionen erfordern explizite Bestaetigung"},
    "http-json-bad": {"en": "Invalid JSON body", "de": "Ungueltiger JSON-Body"},
    "http-host": {"en": "Host/Origin not allowed (127.0.0.1/localhost only)",
                  "de": "Host/Origin nicht erlaubt (nur 127.0.0.1/localhost)"},
    "http-ct": {"en": "Content-Type must be application/json",
                "de": "Content-Type muss application/json sein"},
    "http-path": {"en": "Unknown path", "de": "Unbekannter Pfad"},
    "http-job": {"en": "Job unknown", "de": "Job unbekannt"},
    "sum-cmd-line": {"en": "Command: {cmd}", "de": "Kommando: {cmd}"},
    "sum-desc": {"en": "Description: {desc}", "de": "Beschreibung: {desc}"},
    "job-busy": {"en": "A job {job} is already running for '{target}'",
                 "de": "Für '{target}' läuft bereits Job {job}"},
    "step-cmd-line": {"en": "$ {cmd}   ({ts}, timeout {t}s)",
                      "de": "$ {cmd}   ({ts}, Timeout {t}s)"},
    "step-timeout": {"en": "[Timeout after {t}s — process killed]",
                     "de": "[Timeout nach {t}s — Prozess getötet]"},
    "http-log-src": {"en": "Not allowed log source: {src!r}",
                     "de": "Nicht erlaubte Log-Quelle: {src!r}"},
    "http-acks-missing": {"en": "Missing confirmations for: {list}",
                          "de": "Fehlende Bestaetigungen fuer: {list}"},
}


def msg(code: str, lang: str = "en", **kw) -> str:
    """Uebersetzte Meldung; Fallback EN, dann Code."""
    ent = MSG.get(code) or {}
    s = ent.get(lang) or ent.get("en") or code
    if kw:
        try:
            s = s.format(**kw)
        except (KeyError, IndexError):
            pass
    return s


# --------------------------------------------------------------------------- #
# Config / Logging
# --------------------------------------------------------------------------- #

def validate_config(raw: dict) -> None:
    """Reject malformed config before it can partially replace live settings."""
    if not isinstance(raw, dict):
        raise ValueError("config.yaml must contain a mapping")
    for section in ("app", "gufo", "update", "resources", "helper", "auto_managed"):
        if not isinstance(raw.get(section, {}), dict):
            raise ValueError(f"{section} must be a mapping")
    for section in ("managed", "readonly"):
        entries = raw.get(section, [])
        if not isinstance(entries, list) or any(not isinstance(e, dict) for e in entries):
            raise ValueError(f"{section} must be a list of mappings")
    resources = raw.get("resources", {})
    for key, default, cast in (
        ("headroom_factor", 1.2, float),
        ("reserve_gib", 8.0, float),
        ("vram_warn_pct", 90, int),
    ):
        try:
            cast(resources.get(key, default))
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"resources.{key} must be numeric") from exc
    for key in ("swap_headroom", "strict"):
        if key in resources and not isinstance(resources[key], bool):
            raise ValueError(f"resources.{key} must be a boolean")
    app = raw.get("app", {})
    if "port" in app:
        try:
            port = int(app["port"])
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("app.port must be a valid port") from exc
        if not 1 <= port <= 65535:
            raise ValueError("app.port must be between 1 and 65535")
    auto = raw.get("auto_managed", {})
    ports = auto.get("ports", {})
    if ports is None:
        ports = {}
    if not isinstance(ports, dict):
        raise ValueError("auto_managed.ports must be a mapping")
    for name, port in ports.items():
        try:
            int(port)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError(f"auto_managed.ports.{name} must be numeric") from exc
    helper = raw.get("helper", {})
    endpoints = helper.get("endpoints", [])
    if endpoints is None:
        endpoints = []
    if not isinstance(endpoints, list) or any(not isinstance(e, dict) for e in endpoints):
        raise ValueError("helper.endpoints must be a list of mappings")
    for key in ("max_tool_rounds", "llm_timeout_s"):
        if key in helper:
            try:
                int(helper[key])
            except (TypeError, ValueError, OverflowError) as exc:
                raise ValueError(f"helper.{key} must be an integer") from exc


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False
        ) as f:
            tmp = Path(f.name)
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        if path.exists():
            os.chmod(tmp, path.stat().st_mode)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass


def load_config() -> dict:
    raw = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
    validate_config(raw)
    def exp(p):
        return os.path.expanduser(p) if isinstance(p, str) else p
    for sec in ("gufo", "update"):
        if sec in raw and isinstance(raw[sec], dict):
            for k, v in raw[sec].items():
                raw[sec][k] = exp(v)
    for lst in ("managed", "readonly"):
        for entry in raw.get(lst, []):
            for k in ("script", "bin", "model_path", "log"):
                if k in entry:
                    entry[k] = exp(entry[k])
            if "args" in entry:
                entry["args"] = [exp(a) for a in entry["args"]]
    if "log_file" in raw.get("app", {}):
        raw["app"]["log_file"] = exp(raw["app"]["log_file"])
    return raw


CFG = load_config()
LOG_PATH = Path(CFG.get("app", {}).get("log_file") or (BASE / "control.log"))
APP_PORT = int(CFG["app"]["port"])
APP_HOST = CFG["app"].get("host", "127.0.0.1")
RES = CFG.get("resources", {})
HEADROOM_FACTOR = float(RES.get("headroom_factor", 1.2))
RESERVE_GIB = float(RES.get("reserve_gib", 8))
VRAM_WARN_PCT = int(RES.get("vram_warn_pct", 90))  # Schwelle fuer GPU-GTT-Anteil
SWAP_HEADROOM = bool(RES.get("swap_headroom", True))
STRICT_HEADROOM = bool(RES.get("strict", False))
HELPER_CFG: dict = CFG.get("helper") or {}
CHAT_DIR = BASE / "chat"
PROPOSALS: dict = {}
PROPOSALS_LOCK = threading.Lock()
_HELPER_PICK: dict = {}
_HELPER_PICK_LOCK = threading.Lock()


def reload_config() -> None:
    """Hot-reload config.yaml after a confirmed proposal (helper/managed/resources)."""
    global CFG, HELPER_CFG, RES, HEADROOM_FACTOR, RESERVE_GIB, VRAM_WARN_PCT
    global SWAP_HEADROOM, STRICT_HEADROOM
    new = load_config()
    new_helper = new.get("helper") or {}
    new_res = new.get("resources", {})
    new_headroom = float(new_res.get("headroom_factor", 1.2))
    new_reserve = float(new_res.get("reserve_gib", 8))
    new_vram_warn = int(new_res.get("vram_warn_pct", 90))
    new_swap = new_res.get("swap_headroom", True)
    new_strict = new_res.get("strict", False)
    CFG = new
    HELPER_CFG = new_helper
    RES = new_res
    HEADROOM_FACTOR = new_headroom
    RESERVE_GIB = new_reserve
    VRAM_WARN_PCT = new_vram_warn
    SWAP_HEADROOM = new_swap
    STRICT_HEADROOM = new_strict
    with _HELPER_PICK_LOCK:
        _HELPER_PICK.clear()


def gufo_bin() -> str:
    """Resolve the active gufo CLI binary: config bin_release -> PATH -> latest state binary."""
    cfg_bin = CFG.get("gufo", {}).get("bin_release") or ""
    if cfg_bin and os.access(cfg_bin, os.X_OK):
        return cfg_bin
    in_path = shutil.which("gufo")
    if in_path:
        return in_path
    state_dir = Path(CFG.get("gufo", {}).get("state_dir") or (Path.home() / ".local/state"))
    if state_dir.is_dir():
        cands = [p for p in state_dir.glob("gufo-*/bin/gufo") if p.is_file() and os.access(p, os.X_OK)]
        if cands:
            cands.sort(key=lambda p: semver(p.parent.parent.name), reverse=True)
            return str(cands[0])
    return cfg_bin or "gufo"

LOG_LOCK = threading.Lock()
ERRORS_LOCK = threading.Lock()
ERRORS: deque = deque(maxlen=30)


def now_ts() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(level: str, msg: str) -> None:
    line = f"{now_ts()} | {level} | {msg}"
    with LOG_LOCK:
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass
    print(line, flush=True)
    if level == "ERROR":
        with ERRORS_LOCK:
            ERRORS.append({"ts": now_ts(), "msg": msg[:300]})


def note_error(msg: str) -> None:
    log("ERROR", msg)


# --------------------------------------------------------------------------- #
# Subprocess / System-Helfer
# --------------------------------------------------------------------------- #

def run(cmd: list, timeout: int = 30, cwd: str | None = None,
        env: dict | None = None) -> tuple:
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           cwd=cwd, env=env)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"Timeout nach {timeout}s: {' '.join(cmd[:4])}"
    except FileNotFoundError as e:
        return 127, "", str(e)
    except OSError as e:
        return 1, "", str(e)


def sysctl(*args: str, timeout: int = 20) -> tuple:
    return run(["systemctl", "--user", *args], timeout=timeout)


def unit_state(unit: str) -> dict:
    rc, out, err = sysctl("show", unit,
                           "-p", "LoadState", "-p", "ActiveState", "-p", "SubState",
                           "-p", "Description", "-p", "MainPID",
                           "-p", "ActiveEnterTimestamp")
    d = {}
    for line in out.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            d[k] = v
    if not d.get("LoadState"):
        d["LoadState"] = "not-found" if rc != 0 else ""
        d.setdefault("ActiveState", "unknown")
    return d


def list_units_gufo() -> list:
    """All loaded/managed gufo* units plus any units explicitly listed in config.yaml."""
    _, out, _ = sysctl("list-units", "--all", "--no-pager", timeout=20)
    _, out2, _ = sysctl("list-unit-files", "--no-pager", timeout=20)
    cfg_units = {e["unit"] for e in all_managed() + CFG.get("readonly", []) if e.get("unit")}
    found: dict = {}
    for text in (out, out2):
        for line in text.splitlines():
            line = line.lstrip("●✗* ").strip()
            if not line or line.startswith(("UNIT", "To show", "N loaded", "N listed")):
                continue
            parts = re.split(r"\s{2,}", line)
            if not parts or not UNIT_RE.match(parts[0]):
                continue
            name = parts[0]
            if not (name.startswith("gufo") or name in cfg_units):
                continue
            e = found.setdefault(name, {"unit": name})
            if len(parts) >= 5:  # list-units: LOAD ACTIVE SUB DESC
                e.update(load=parts[1], active=parts[2], sub=parts[3], desc=parts[4])
            elif len(parts) >= 2:  # list-unit-files: STATE ...
                e.setdefault("state_file", parts[1])
    return sorted(found.values(), key=lambda x: x["unit"])


def mem_info() -> dict | None:
    d: dict = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            k, _, v = line.partition(":")
            m = re.match(r"(\d+)", v.strip())
            if m:
                d[k.strip()] = int(m.group(1))  # kB
    except OSError as e:
        note_error(f"/proc/meminfo unreadable: {e}")
        return None
    gib = lambda kb: round(kb / 1048576, 1)  # noqa: E731
    total, avail = d.get("MemTotal", 0), d.get("MemAvailable", 0)
    st, sf = d.get("SwapTotal", 0), d.get("SwapFree", 0)
    return {"mem_total_gib": gib(total), "mem_available_gib": gib(avail),
            "swap_total_gib": gib(st), "swap_used_gib": gib(st - sf)}


def gpu_mem() -> dict:
    """amdgpu memory pools aus sysfs. VRAM = kleiner dedizierter Sichtbarer-Pool
    (~1 GiB auf diesem Host, naehern konstant -> als Last-Anzeige wertlos);
    GTT = geteiltes System-Memory, in dem gufo-Gewichte/KV tatsächlich liegen
    (daehlt daher im RAM-Budget). rocm-smi 'VRAM%' bezieht sich auf den 1-GiB-Pool."""
    G = 2**30
    for base in sorted(Path("/sys/class/drm").glob("card*/device")):
        try:
            vt = int((base / "mem_info_vram_total").read_text())
            vu = int((base / "mem_info_vram_used").read_text())
            gt = int((base / "mem_info_gtt_total").read_text())
            gu = int((base / "mem_info_gtt_used").read_text())
        except (OSError, ValueError):
            continue
        return {"vram_used_gib": round(vu / G, 1), "vram_total_gib": round(vt / G, 1),
                "vram_pct": round(vu / vt * 100) if vt else None,
                "gtt_used_gib": round(gu / G, 1), "gtt_total_gib": round(gt / G, 1),
                "gtt_pct": round(gu / gt * 100) if gt else None}
    return {"vram_used_gib": None, "vram_total_gib": None, "vram_pct": None,
            "gtt_used_gib": None, "gtt_total_gib": None, "gtt_pct": None}


def gpu_busy_pct() -> tuple:
    """Compute-Last aus sysfs (amdgpu gpu_busy_percent); rocm-smi meldet auf
    diesem System 'Memory Activity: N/A'. (None, None) wenn nicht verfuegbar."""
    for p in sorted(Path("/sys/class/drm").glob("card*/device/gpu_busy_percent")):
        try:
            return int(p.read_text().strip()), None
        except (OSError, ValueError):
            continue
    return None, None


def port_map() -> tuple:
    rc, out, err = run(["ss", "-tlnp"], timeout=10)
    if rc != 0:
        return {}, (err or out).strip()[:200]
    ports: dict = {}
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 4:
            continue
        local = parts[3]
        port_s = local.rsplit(":", 1)[-1]
        if not port_s.isdigit():
            continue
        m = re.search(r'users:\(\("([^"]+)",pid=(\d+)', line)
        ports[int(port_s)] = {
            "pid": int(m.group(2)) if m else None,
            "proc": m.group(1) if m else None,
            "addr": local,
        }
    return ports, None


def health_probe(port: int, timeout: float = 3.0) -> tuple:
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urlopen(url, timeout=timeout) as r:
            return r.status, None
    except HTTPError as e:
        return e.code, None
    except (URLError, OSError, TimeoutError) as e:
        return None, str(e)[:120]


def port_listening(port: int) -> bool:
    return port in port_map()[0]


def proc_rss_gib(pid) -> float | None:
    if not pid:
        return None
    rc, out, _ = run(["ps", "-o", "rss=", "-p", str(pid)], timeout=5)
    if rc != 0 or not out.strip():
        return None
    try:
        return round(int(out.strip()) / 1048576, 1)
    except ValueError:
        return None


def proc_exe(pid) -> str | None:
    if not pid:
        return None
    try:
        return os.path.realpath(f"/proc/{pid}/exe")
    except OSError:
        return None


def semver(tag: str) -> tuple:
    m = VER_RE.search(tag or "")
    if not m:
        return (0, 0, 0)
    g = m.groups()
    return (int(g[0]), int(g[1]), int(g[2] or 0))


# --------------------------------------------------------------------------- #
# Kollektoren (gufo-CLI, GitHub, Disk) — gecacht
# --------------------------------------------------------------------------- #

CACHE_LOCK = threading.Lock()
_CACHE: dict = {}
_REFRESHING: set = set()


def _cache_get(key: str):
    with CACHE_LOCK:
        return _CACHE.get(key)


def cached(key: str, ttl: float, fn):
    """Liefert (daten, loading). Veraltet -> async Refresh + Stale-Daten nutzen."""
    e = _cache_get(key)
    if e and time.time() - e[0] < ttl:
        return e[1], False
    with CACHE_LOCK:
        if key in _REFRESHING:
            return (e[1] if e else None), True
        _REFRESHING.add(key)

    def runner():
        try:
            data = fn()
            with CACHE_LOCK:
                _CACHE[key] = (time.time(), data)
        except Exception as exc:  # noqa: BLE001 — report honestly, do not swallow
            note_error(f"{key}: {type(exc).__name__}: {exc}")
            with CACHE_LOCK:
                _CACHE[key] = (time.time(), {"error": f"{type(exc).__name__}: {exc}"})
        finally:
            with CACHE_LOCK:
                _REFRESHING.discard(key)

    threading.Thread(target=runner, daemon=True, name=f"cache-{key}").start()
    return (e[1] if e else None), True


def refresh_cache_sync(key: str, fn):
    """Synchronously refresh a cache entry and return its fresh value."""
    data = fn()
    with CACHE_LOCK:
        _CACHE[key] = (time.time(), data)
    return data


def collect_models_gufo() -> dict:
    binp = gufo_bin()
    rc, out, err = run([binp, "model", "list"], timeout=120)
    rows = []
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith(("Models (", "Warning:", "Any loom", "https://")):
            continue
        parts = re.split(r"\s{2,}", s)
        if parts[0] == "ID" or len(parts) < 4:
            continue
        rows.append({"id": parts[0], "extension": parts[1], "size": parts[2],
                     "status": parts[3], "desc": parts[4] if len(parts) > 4 else ""})
    if rc != 0 and not rows:
        return {"rows": [], "loaded_at": now_ts(),
                "error": (err or out).strip()[:300] or f"rc={rc}"}
    return {"rows": rows, "loaded_at": now_ts(), "error": None}


def _parse_ext_list(out: str) -> list:
    rows = []
    for line in out.splitlines():
        s = line.strip()
        if not s or s.startswith(("Extensions (", "Warning:")):
            continue
        parts = re.split(r"\s{2,}", s)
        head = parts[0].split()
        name, version = head[0], None
        if len(head) >= 2 and VER_RE.match(head[1]):
            version = head[1]
        rest = parts[1:]
        note, desc = "", ""
        if rest and rest[0].startswith("["):
            note = rest[0]
            desc = " ".join(rest[1:])
        else:
            desc = " ".join(rest)
        rows.append({"name": name, "version": version, "note": note, "desc": desc})
    return rows


def _script_bins() -> list:
    """GUFO_BIN from the serve scripts of the managed units: extensions are
    binary-relative, built-ins differ per build binary."""
    out, seen = [], set()
    for e in CFG.get("managed", []):
        sp = e.get("script")
        if not sp:
            continue
        try:
            txt = Path(sp).expanduser().read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'GUFO_BIN=["\']?([^"\'\s]+)["\']?', txt):
            b = Path(m.group(1)).expanduser()
            if not (b.is_file() and os.access(b, os.X_OK)):
                continue
            rp = str(b.resolve())
            if rp not in seen:
                seen.add(rp)
                out.append(rp)
    return out


def collect_extensions() -> dict:
    """gufo extension list is binary-relative: e.g. kolibri1 is built-in in
    the build/kolibri build, but only registry-available in the 0.40.0
    release. Merge across all relevant binaries (release + script GUFO_Bins +
    collect_versions); priority installed > built-in > registry.
    installed = only [installed] lines (ground truth: installed.json)."""
    primary_bin = gufo_bin()
    bins = [primary_bin] + _script_bins()
    for b in (collect_versions_cached() or {}).get("binaries", []):
        if b["path"] not in bins:
            bins.append(b["path"])
    bins = bins[:12]
    merged: dict = {}
    errors = []
    for idx, binp in enumerate(bins):
        is_primary = (idx == 0)
        rc, out, err = run([binp, "extension", "list"], timeout=60)
        rows = _parse_ext_list(out)
        if rc != 0 and not rows:
            errors.append(f"{Path(binp).name}: {(err or out).strip()[:100] or 'rc=' + str(rc)}")
            continue
        for r in rows:
            e = merged.setdefault(r["name"], {"desc": r["desc"], "installed": False,
                                               "builtin": False, "needs_update": False,
                                               "incompat": False, "primary_incompat": False,
                                               "incompat_note": "", "primary_ver": None,
                                               "inst_ver": None, "bin_ver": None,
                                               "reg_ver": None, "newer": None, "note": ""})
            if not e["desc"] and r["desc"]:
                e["desc"] = r["desc"]
            note, ver = r["note"], r["version"]
            if note.startswith("[installed"):
                e["installed"] = True
                e["inst_ver"] = ver or e["inst_ver"]
                e["needs_update"] = "needs update" in note
                e["note"] = note
            elif note.startswith("[built-in"):
                e["builtin"] = True
                e["bin_ver"] = ver or e["bin_ver"]
                m = re.search(r";\s*([0-9][0-9.]*)\s+available", note)
                if m:
                    e["newer"] = m.group(1)
                e["note"] = note
            elif note.startswith("[no reviewed"):
                e["incompat"] = True
                if is_primary:
                    e["primary_incompat"] = True
                    e["incompat_note"] = note
                elif not e["incompat_note"]:
                    e["incompat_note"] = note
            elif ver and not e["installed"] and not e["builtin"]:
                if is_primary:
                    e["primary_ver"] = ver
                if e["reg_ver"] is None or semver(ver) > semver(e["reg_ver"]):
                    e["reg_ver"] = ver
    rows = []
    for name, e in merged.items():
        if e["installed"] or e["builtin"]:
            ver = e["inst_ver"] or e["bin_ver"]
            incompat = False
            final_note = e["note"]
        elif e["primary_ver"] is not None:
            ver = e["primary_ver"]
            incompat = False
            final_note = ""
        elif e["primary_incompat"]:
            ver = None
            incompat = True
            final_note = e["incompat_note"]
        else:
            ver = e["reg_ver"]
            incompat = e["incompat"] and ver is None
            final_note = e["incompat_note"] if incompat else e["note"]
        rows.append({
            "name": name, "desc": e["desc"], "version": ver,
            "installed": e["installed"], "builtin": e["builtin"],
            "needs_update": e["installed"] and e["needs_update"],
            "newer": e["newer"] if (e["installed"] or e["builtin"]) else None,
            "incompatible": incompat,
            "available": (ver is not None and not e["installed"] and not e["builtin"]
                          and not incompat),
            "note": final_note,
        })
    rows.sort(key=lambda r: r["name"])
    if not rows and errors:
        return {"rows": [], "loaded_at": now_ts(), "error": "; ".join(errors)[:300]}
    return {"rows": rows, "loaded_at": now_ts(),
            "error": "; ".join(errors)[:200] or None}


def nix_path() -> str | None:
    """nix is installed on M1 but not in the PATH of the systemd user units
    (gufo-control has Environment= empty). Candidates in order: PATH,
    default profile, ~/.nix-profile."""
    p = shutil.which("nix")
    if p:
        return p
    for cand in (Path("/nix/var/nix/profiles/default/bin/nix"),
                 Path.home() / ".nix-profile/bin/nix"):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def nix_build_cmd(nixp: str | None, pkg: str) -> list[str]:
    """Always enable nix-command + flakes and accept flake nixConfig (gufo.cachix.org)
    so updates work out of the box even on stock Nix installs without nix.conf tweaks."""
    return [
        nixp or "nix",
        "--extra-experimental-features", "nix-command flakes",
        "build",
        "--accept-flake-config",
        "--print-out-paths",
        f".#{pkg}",
    ]


def check_nix_cachix_warning(nixp: str | None, lang: str = "en") -> str | None:
    """Warn if a multi-user nix-daemon would ignore gufo.cachix.org (untrusted user)."""
    if not nixp or not Path("/nix/var/nix/daemon-socket/socket").exists():
        return None
    rc, out, _ = run([nixp, "--extra-experimental-features", "nix-command flakes",
                      "config", "show"], timeout=8)
    if rc != 0:
        return None
    cfg: dict[str, str] = {}
    for line in out.splitlines():
        if " = " in line:
            k, v = line.split(" = ", 1)
            cfg[k.strip()] = v.strip()
    subs = f"{cfg.get('substituters', '')} {cfg.get('extra-substituters', '')}"
    if "gufo.cachix.org" in subs:
        return None
    trusted = cfg.get("trusted-users", "").split()
    import getpass
    user = getpass.getuser()
    if "*" in trusted or user in trusted:
        return None
    try:
        import grp
        user_groups = {g.gr_name for g in grp.getgrall() if user in g.gr_mem}
        try:
            import pwd
            user_groups.add(grp.getgrgid(pwd.getpwnam(user).pw_gid).gr_name)
        except KeyError:
            pass
        if any(tok.startswith("@") and tok[1:] in user_groups for tok in trusted):
            return None
    except Exception:
        pass
    return msg("upd-warn-nix-untrusted", lang, user=user)


def gufo_sdk_dir() -> str | None:
    """GUFO_SDK_DIR zeigt laut gufo-Doku/.devops-nix auf <sdk-prefix>/lib/gufo/sdk.
    Kandidaten: config gufo.sdk_dir, State-Symlink gufo-<ver>-sdk, /nix-store-Glob.
    ver kommt aus dem bin_release-Verzeichnisnamen."""
    cfgp = CFG["gufo"].get("sdk_dir")
    if cfgp and Path(cfgp).expanduser().is_dir():
        return str(Path(cfgp).expanduser())
    m = re.search(r"gufo-(\d+\.\d+\.\d+)", gufo_bin())
    ver = m.group(1) if m else None
    if ver:
        p = Path(CFG["gufo"]["state_dir"]) / f"gufo-{ver}-sdk" / "lib" / "gufo" / "sdk"
        if p.is_dir():
            return str(p)
        for p in sorted(Path("/nix/store").glob(f"*gufo-{ver}-sdk*/lib/gufo/sdk")):
            if p.is_dir():
                return str(p)
    # Fallback: any sibling sdk/ directory next to the gufo binary (e.g. local build/sdk)
    bp = Path(gufo_bin())
    if bp.is_file():
        for cand in (bp.parent / "sdk", bp.parent.parent / "lib" / "gufo" / "sdk"):
            if cand.is_dir():
                return str(cand)
    return None


def collect_versions() -> dict:
    state_dir = Path(CFG["gufo"]["state_dir"])
    checkout = Path(CFG["gufo"]["checkout"])
    cands: dict = {}
    gb = gufo_bin()
    if gb and os.access(gb, os.X_OK):
        cands.setdefault(os.path.realpath(gb), gb)
    if state_dir.is_dir():
        for p in sorted(state_dir.glob("gufo-*/bin/gufo")):
            cands.setdefault(os.path.realpath(p), str(p))
    bdir = checkout / "build"
    if bdir.is_dir():
        for p in sorted(bdir.glob("*/gufo")):
            cands.setdefault(os.path.realpath(p), str(p))
    res = checkout / "result" / "bin" / "gufo"
    if res.exists():
        cands.setdefault(os.path.realpath(res), str(res))
    bins = []
    for rp, p in sorted(cands.items()):
        rc, out, err = run([p, "--version"], timeout=15)
        txt = (out or err).strip().splitlines()
        raw = txt[0][:100] if txt else None
        vm = re.search(r"gufo-(\d+\.\d+\.\d+)", str(p))
        short = raw.replace("gufo version development", "dev").strip() if raw else None
        label = raw if (vm and vm.group(1) in raw) else ((vm.group(1) + " · ") if vm else "") + (short or "no version output")
        bins.append({"path": p, "realpath": rp, "version": raw,
                     "ver_label": label, "rc": rc})
    info = {"path": str(checkout), "exists": checkout.is_dir()}
    if info["exists"]:
        vt = checkout / "version.txt"
        info["version_txt"] = vt.read_text(encoding="utf-8").strip() if vt.exists() else None
        rc, out, _ = run(["git", "-C", str(checkout), "rev-parse", "--short", "HEAD"], timeout=10)
        info["head"] = out.strip() if rc == 0 else None
        rc, out, _ = run(["git", "-C", str(checkout), "branch", "--show-current"], timeout=10)
        info["branch"] = out.strip() or None
        rc, out, _ = run(["git", "-C", str(checkout), "status", "--porcelain"], timeout=15)
        info["dirty"] = bool(out.strip()) if rc == 0 else None
        rc, out, _ = run(["git", "-C", str(checkout), "remote", "get-url", "origin"], timeout=10)
        info["remote"] = out.strip() if rc == 0 else None
    return {"binaries": bins, "checkout": info, "scanned_at": now_ts()}


def collect_releases() -> dict:
    api = CFG["gufo"]["releases_api"]
    req = Request(api + "?per_page=5", headers={
        "Accept": "application/vnd.github+json", "User-Agent": "gufo-control"})
    try:
        with urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8"))
    except (URLError, HTTPError, TimeoutError, json.JSONDecodeError, OSError) as e:
        return {"error": f"{type(e).__name__}: {e}"[:200], "releases": []}
    rel = []
    for item in data if isinstance(data, list) else []:
        rel.append({"tag": item.get("tag_name"),
                    "date": (item.get("published_at") or "")[:10],
                    "url": item.get("html_url"),
                    "excerpt": (item.get("body") or "")[:1600]})
    return {"error": None, "releases": rel, "fetched_at": now_ts()}


def scan_disk() -> dict:
    rows = []
    roots = [CFG["gufo"].get("manual_models_dir"), CFG["gufo"]["models_dir"],
             CFG["gufo"].get("flux_models_dir")]
    for root in roots:
        if not root:
            continue
        p = Path(root)
        if not p.is_dir():
            continue
        for child in sorted(p.iterdir()):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                rc, out, _ = run(["du", "-sb", str(child)], timeout=180)
                gib = None
                if rc == 0 and out.split():
                    try:
                        gib = round(int(out.split()[0]) / 2**30, 1)
                    except ValueError:
                        pass
                rows.append({"path": str(child), "gib": gib, "kind": "dir"})
            elif child.is_file():
                rows.append({"path": str(child),
                             "gib": round(child.stat().st_size / 2**30, 1), "kind": "file"})
    return {"rows": rows, "scanned_at": now_ts()}


# --------------------------------------------------------------------------- #
# Health-Prober (Hintergrund)
# --------------------------------------------------------------------------- #

HEALTH_LOCK = threading.Lock()
HEALTH: dict = {}
LAST_UNITS: list = []


def _parse_ts(ts: str) -> float:
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").timestamp()
    except ValueError:
        return 0.0


def health_prober() -> None:
    while True:
        try:
            with HEALTH_LOCK:
                targets = [(u["unit"], u.get("port")) for u in LAST_UNITS
                           if u.get("active") == "active" and u.get("port")]
            for unit, port in targets:
                code, err = health_probe(int(port))
                with HEALTH_LOCK:
                    HEALTH[unit] = {"ts": now_ts(), "code": code, "err": err}
        except Exception as exc:  # noqa: BLE001
            note_error(f"health-prober: {exc}")
        time.sleep(15)


# --------------------------------------------------------------------------- #
# Preflight (dry-run) — identical logic for /api/dryrun and /api/action
# --------------------------------------------------------------------------- #

DEFAULT_MODALITY_PORTS = {
    "llm": 8101,
    "image": 8094,
    "embedding": 8095,
    "tts": 8096,
    "asr": 8097,
    "rerank": 8098,
    "video": 8099,
    "decision": 8100,
}

EXT_MODALITIES = {
    "voxcpm": "tts",
    "qwen3_tts": "tts",
    "omnivoice": "tts",
    "qwen3_asr": "asr",
    "nemotron_asr": "asr",
    "cohere_transcribe": "asr",
    "embedding_gemma2": "embedding",
    "qwen3_embedding": "embedding",
    "qwen3_reranker": "rerank",
    "qwen_image_21": "image",
    "flux_klein": "image",
    "krea2": "image",
    "upscale": "image",
    "unlimited_svg": "image",
    "minimax_h3": "video",
    "pplx_decider": "decision",
}


def _infer_modality(extension: str, model_id: str) -> str:
    ext = (extension or "").strip().lower()
    if ext in EXT_MODALITIES:
        return EXT_MODALITIES[ext]
    hay = f"{ext} {model_id or ''}".lower()
    if any(k in hay for k in ("tts", "voxcpm", "voice", "speech")):
        return "tts"
    if any(k in hay for k in ("asr", "transcribe", "whisper")):
        return "asr"
    if "embed" in hay:
        return "embedding"
    if "rerank" in hay:
        return "rerank"
    if "video" in hay:
        return "video"
    if "decider" in hay or "decision" in hay:
        return "decision"
    if any(k in hay for k in ("image", "flux", "krea", "upscale", "svg")):
        return "image"
    return "llm"


def auto_managed_models() -> list[dict]:
    """Auto-discover installed Gufo store models (installed.json) not already
    explicitly configured in config.yaml managed:. Each model gets a dedicated
    per-modality port slot (parallel across modalities, guarded by MemAvailable)."""
    auto_cfg = CFG.get("auto_managed") or {}
    if auto_cfg.get("enabled", True) is False:
        return []
    models_dir = Path(CFG.get("gufo", {}).get("models_dir", "~/.local/share/gufo/models")).expanduser()
    inst_path = models_dir / "installed.json"
    if not inst_path.is_file():
        return []
    try:
        data = json.loads(inst_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []

    cfg_managed = CFG.get("managed", [])
    covered_ids: set[str] = set()
    covered_paths: set[str] = set()
    used_ids: set[str] = set()
    used_units: set[str] = set()
    for e in cfg_managed:
        if e.get("id"):
            used_ids.add(e["id"])
        if e.get("unit"):
            used_units.add(e["unit"])
        if e.get("model_install_id"):
            covered_ids.add(e["model_install_id"])
        mp = e.get("model_path")
        if mp:
            try:
                covered_paths.add(os.path.realpath(os.path.expanduser(mp)))
            except OSError:
                pass

    ports_cfg = dict(DEFAULT_MODALITY_PORTS)
    ports_cfg.update({str(k): int(v) for k, v in (auto_cfg.get("ports") or {}).items()})
    extra_args_cfg = auto_cfg.get("extra_args") or {}
    host = str(auto_cfg.get("host") or "127.0.0.1")
    binp = gufo_bin()

    out: list[dict] = []
    for m in data.get("models", []):
        mid = str(m.get("id") or "").strip()
        if not mid or mid in covered_ids:
            continue
        mdir = models_dir / mid
        try:
            real_mdir = os.path.realpath(str(mdir))
        except OSError:
            real_mdir = str(mdir)
        if real_mdir in covered_paths or not mdir.exists():
            continue

        ext = str(m.get("extension") or "")
        modality = _infer_modality(ext, mid)
        port = int(ports_cfg.get(modality, DEFAULT_MODALITY_PORTS["llm"]))
        safe = re.sub(r"[^A-Za-z0-9._-]+", "-", mid).strip("-") or "model"
        tid = safe if safe not in used_ids else f"store-{safe}"
        unit = f"gufo-auto-{safe}.service"
        if unit in used_units:
            continue
        used_ids.add(tid)
        used_units.add(unit)

        args = ["serve", modality]
        total_bytes = 0
        has_model_arg = False
        for comp in m.get("components") or []:
            opt = str(comp.get("option") or "--model")
            entry = str(comp.get("entry") or ".")
            cpath = mdir if entry in ("", ".") else (mdir / entry)
            args.extend([opt, str(cpath)])
            if opt in ("--model", "-m"):
                has_model_arg = True
            for f in comp.get("files") or []:
                try:
                    total_bytes += int(f.get("size") or 0)
                except (TypeError, ValueError):
                    pass
        if not has_model_arg:
            args.extend(["-m", str(mdir)])
        args.extend(["--served-model-name", mid, "-i", host, "-p", str(port)])
        mod_extra = extra_args_cfg.get(modality) or []
        if isinstance(mod_extra, list):
            args.extend(str(x) for x in mod_extra)

        disk_gib = round(total_bytes / (1024 ** 3), 1) if total_bytes > 0 else 0.0
        res_gib = round(max(1.0, disk_gib * 1.15 + 0.5), 1) if disk_gib > 0 else None
        logf = str(Path.home() / f"gufo-auto-{safe}.log")
        size_txt = f", {disk_gib} GB" if disk_gib > 0 else ""

        out.append({
            "id": tid,
            "label": f"{mid} ({modality}, :{port}, auto)",
            "unit": unit,
            "kind": "direct",
            "bin": binp,
            "args": args,
            "modality": modality,
            "port": port,
            "host": host,
            "model_install_id": mid,
            "model_path": str(mdir),
            "model_label": f"gufo-store: {mid} ({ext or modality}{size_txt})",
            "resident_gib": res_gib,
            "resident_estimated": True,
            "start_timeout_s": 300,
            "log": logf,
            "script_stops": [],
            "auto_discovered": True,
            "side_effects": [
                f"Parallel {modality} slot on :{port} — stops no other units; guarded by live MemAvailable OOM check",
                f"Truncates ~/gufo-auto-{safe}.log on start",
            ],
        })
    return out


def all_managed() -> list[dict]:
    return list(CFG.get("managed", [])) + auto_managed_models()


def managed_by_id(target: str) -> dict | None:
    for e in all_managed():
        if e["id"] == target:
            return e
    return None


def _discovered_units() -> list:
    return cached("discovered_units", 60, list_units_gufo)[0] or []


def collect_versions_cached() -> dict:
    return cached("versions", 600, collect_versions)[0] or {}


def _headroom_check(entry: dict, mem, active_other: list | None = None, lang: str = "en") -> tuple:
    """RAM headroom guard — warning-first by default (resources.strict: false).
    gufo models are designed to use ~full RAM even when tight, and SSD swap
    (resources.swap_headroom: true) absorbs overflow. Hard blocks remain only
    in strict mode, or when the estimate exceeds RAM+swap entirely."""
    blocking, warnings = [], []
    if mem is None:
        warnings.append(msg("mem-fail", lang))
        return blocking, warnings
    avail = mem["mem_available_gib"]
    total = mem["mem_total_gib"]
    swap_free = round(max(0.0, mem.get("swap_total_gib", 0.0) - mem.get("swap_used_gib", 0.0)), 1)
    swap_room = swap_free if SWAP_HEADROOM else 0.0
    limit = round(avail + swap_room, 1)    # allocatable right now (RAM + swap)
    ceiling = round(total + swap_room, 1)  # physically possible maximum (RAM + swap)
    resident = entry.get("resident_gib")
    est = entry.get("resident_estimated", True)
    swapnote = "+swap" if swap_room > 0 else ""
    if resident:
        factor = HEADROOM_FACTOR if est else 1.0
        required = round(resident * factor + RESERVE_GIB, 1)
        if resident > ceiling and STRICT_HEADROOM:
            blocking.append({"code": "headroom",
                             "message": msg("headroom-phys", lang, res=resident, ceiling=ceiling,
                                            total=total, swap=swap_room)})
            return blocking, warnings
        if resident > ceiling:
            warnings.append(msg("headroom-over-ceiling", lang, res=resident, ceiling=ceiling))
        if resident > avail:
            warnings.append(msg("headroom-swap", lang, res=resident, avail=avail,
                                over=round(resident - avail, 1), swap_free=swap_free))
        line = msg("headroom-line", lang, avail=limit, res=resident, swapnote=swapnote,
                   meas=msg("meas-measured" if not est else "meas-estimated", lang), req=required)
        if required > limit:
            if STRICT_HEADROOM:
                hint = msg("hint-unload", lang) if active_other else msg("hint-empty", lang,
                                                                         req=required, avail=limit)
                blocking.append({"code": "headroom",
                                 "message": msg("headroom", lang, line=line, hint=hint)})
            else:
                warnings.append(msg("headroom-peak", lang, line=line, limit=limit))
        else:
            warnings.append(msg("headroom-ok", lang, line=line))
            margin = round(limit - required, 1)
            if margin < 12:
                warnings.append(msg("tight-margin", lang, margin=margin))
    else:
        disk = entry.get("disk_gib")
        if disk and disk > ceiling:
            blocking.append({"code": "headroom",
                             "message": msg("headroom-unclear", lang, disk=disk, avail=ceiling)})
        else:
            warnings.append(msg("resident-missing-warn", lang,
                                disk=disk if disk is not None else "?", avail=avail))
    return blocking, warnings


def _active_stops(entry: dict, lang: str = "en") -> list:
    """Stop-Block of the serve script: which units run right now and would be affected?"""
    states = {u["unit"]: unit_state(u["unit"]) for u in _discovered_units()}
    out = []
    for u in entry.get("script_stops", []):
        st = states.get(u, {})
        if st.get("ActiveState") in ("active", "activating"):
            out.append({"code": "stop-active", "ack": u, "message": msg("stop-active", lang, unit=u)})
    return out


def preflight(action: str, target: str, acks: list | None = None, lang: str = "en") -> dict:
    """Returns {ok, label, summary[], warnings[], blocking[], ack_required[]}.
    acks: stop-active targets confirmed by the client (relevant for /api/action only)."""
    res = {"ok": False, "action": action, "target": target, "label": target,
           "summary": [], "warnings": [], "blocking": [], "ack_required": []}

    if action == "load":
        entry = managed_by_id(target)
        if not entry:
            res["blocking"].append({"code": "unknown",
                                    "message": msg("unknown-target", lang, target=target)})
            return res
        res["label"] = entry.get("label", target)
        unit = entry["unit"]
        st = unit_state(unit)
        ports, perr = port_map()
        if perr:
            res["blocking"].append({"code": "port-scan",
                                    "message": msg("port-scan-partial", lang, err=perr)})
        if st.get("ActiveState") in ("active", "activating"):
            res["ok"] = True
            res["noop"] = True
            res["summary"] = [msg("noop-running", lang, unit=unit, sub=st.get("SubState"))]
            return res
        res["summary"] = [
            msg("sum-unit", lang, unit=unit, load=st.get("LoadState"), active=st.get("ActiveState")),
            msg("sum-port", lang, port=entry.get("port"), host=entry.get("host", "127.0.0.1")),
            msg("sum-model", lang, model=entry.get("model_label", "?")),
        ]
        if entry.get("kind") == "script":
            script = entry.get("script")
            if not script or not os.access(script, os.X_OK):
                res["blocking"].append({"code": "script",
                                        "message": msg("script-missing", lang, script=script)})
            res["summary"].append(msg("sum-script", lang, script=script,
                                      env=(f" (env {entry['env']})" if entry.get("env") else "")))
        else:
            binp = entry.get("bin")
            if not binp or not os.access(binp, os.X_OK):
                res["blocking"].append({"code": "bin",
                                        "message": msg("bin-missing", lang, bin=binp)})
            res["summary"].append(msg("sum-cmd", lang, unit=Path(unit).stem, bin=entry.get("bin"),
                                      args=" ".join(entry.get("args", []))))
            if entry.get("model_install_id"):
                ml = (cached("models", 300, collect_models_gufo)[0] or {}).get("rows", [])
                row = next((r for r in ml if r["id"] == entry["model_install_id"]), None)
                if row and "installed" not in row["status"]:
                    res["blocking"].append({"code": "model-missing",
                                            "message": msg("model-missing", lang,
                                                            id=entry["model_install_id"], status=row["status"])})
        entry_eff = entry
        mp = entry.get("model_path")
        if mp:
            if not Path(mp).exists():
                res["blocking"].append({"code": "model", "message": msg("model-path-missing", lang, path=mp)})
            else:
                res["summary"].append(msg("sum-modelpath", lang, path=mp))
                dk = (cached("disk", 600, scan_disk)[0] or {}).get("rows", [])
                match = next((r for r in dk if r.get("path") == mp), None)
                if match is None and Path(mp).is_dir():
                    match = next((r for r in dk if str(r.get("path", "")).startswith(mp + "/")), None)
                if match and match.get("gib") is not None:
                    entry_eff = dict(entry, disk_gib=match["gib"])
                    if match["gib"] < 0.5 and Path(mp).is_dir():
                        res["warnings"].append(msg("dir-nearly-empty", lang, gib=match["gib"]))
        pm = ports.get(int(entry.get("port", -1)))
        if pm:
            message = msg(
                "port-busy", lang, port=entry["port"],
                pid=pm.get("pid") or "?", proc=pm.get("proc") or "?"
            )
            res["blocking"].append({"code": "port", "message": message})
        for b in _active_stops(entry, lang):
            res["warnings"].append(b["message"])
            res["ack_required"].append(b["ack"])
        for s in entry.get("side_effects", []):
            res["warnings"].append(s)
        if entry.get("note"):
            res["warnings"].append(msg("note", lang, note=entry["note"]))
        active_other = [m["unit"] for m in all_managed()
                        if m.get("unit") and m["unit"] != entry.get("unit")
                        and unit_state(m["unit"]).get("ActiveState") in ("active", "activating")]
        hb, hw = _headroom_check(entry_eff, mem_info(), active_other, lang)
        res["blocking"] += hb
        res["warnings"] += hw
        gm = gpu_mem()
        if gm["gtt_pct"] is not None and gm["gtt_pct"] >= VRAM_WARN_PCT:
            res["warnings"].append(msg("gpu-warn", lang, vp=gm["gtt_pct"], pct=VRAM_WARN_PCT))
        res["ok"] = not res["blocking"]
        return res

    if action == "unload":
        entry = managed_by_id(target)
        if not entry:
            res["blocking"].append({"code": "unknown",
                                    "message": msg("unload-unknown", lang, target=target)})
            return res
        unit = entry["unit"]
        st = unit_state(unit)
        res["label"] = entry.get("label", target)
        res["summary"] = [msg("sum-unit", lang, unit=unit, load=st.get("LoadState"),
                              active=st.get("ActiveState")),
                          msg("sum-unload-action", lang, unit=unit)]
        if entry.get("note"):
            res["warnings"].append(msg("note", lang, note=entry["note"]))
        if st.get("LoadState") == "not-found" or st.get("ActiveState") in ("inactive", "failed"):
            res["ok"] = True
            res["noop"] = True
            res["summary"].append(msg("noop-not-running", lang))
            return res
        res["ok"] = True
        return res

    if action == "install_model":
        ml = cached("models", 300, collect_models_gufo)[0] or {}
        rows = ml.get("rows", [])
        row = next((r for r in rows if r["id"] == target), None)
        res["label"] = msg("label-model", lang, target=target)
        if ml.get("error"):
            res["blocking"].append({"code": "models-unavailable",
                                    "message": msg("models-list-fail", lang, err=ml["error"])})
            return res
        if row is None:
            res["blocking"].append({"code": "unknown-model",
                                    "message": msg("unknown-model", lang, target=target)})
            return res
        if "installed" in row["status"]:
            res["ok"] = True
            res["noop"] = True
            res["summary"] = [msg("noop-installed", lang, target=target, status=row["status"])]
            return res
        res["summary"] = [
            msg("sum-inst-id", lang, id=target, size=row["size"], ext=row["extension"]),
            msg("sum-inst-cmd", lang, target=target),
            msg("sum-inst-target", lang, dir=CFG["gufo"]["models_dir"], target=target),
            msg("sum-desc", lang, desc=row["desc"][:140]),
        ]
        res["warnings"].append(msg("net-warn", lang))
        res["ok"] = True
        return res

    if action == "update_gufo":
        up = CFG.get("update", {})
        rel = cached("releases", 1800, collect_releases)[0] or {}
        releases = rel.get("releases", [])
        tag = target if target and target != "latest" else (releases[0]["tag"] if releases else None)
        allowed_tags = {r["tag"] for r in releases}
        if target and target != "latest" and target not in allowed_tags:
            res["blocking"].append({"code": "bad-target",
                                    "message": msg("bad-target", lang, target=target)})
            return res
        ver = collect_versions_cached()
        chk = ver.get("checkout", {})
        res["label"] = msg("label-update", lang, tag=tag or "?")
        if rel.get("error"):
            res["blocking"].append({"code": "releases",
                                    "message": msg("releases-fail", lang, err=rel["error"])})
        if not tag:
            res["blocking"].append({"code": "no-tag", "message": msg("no-tag", lang)})
            return res
        installed = {chk.get("version_txt")} if chk.get("version_txt") else set()
        for n in Path(CFG["gufo"]["state_dir"]).glob("gufo-*"):
            m = VER_RE.search(n.name)
            if m:
                installed.add(m.group(0))
        installed = sorted(x for x in installed if x)
        nixp = nix_path()
        tagdir = f"{CFG['gufo']['state_dir']}/gufo-{tag.lstrip('v')}"
        res["summary"] = [
            msg("sum-installed", lang, list=", ".join(installed) or "?"),
            msg("sum-latest", lang, tag=tag, date=releases[0]["date"] if releases else "?"),
            msg("steps-header", lang),
            f"  1. git -C {chk.get('path')} fetch --tags origin",
            f"  2. git -C {chk.get('path')} checkout {tag}",
            f"  3. {' '.join(nix_build_cmd(nixp, up.get('nix_package', 'release')))}  (Cachix: gufo.cachix.org)",
            f"  4. ln -sfn <nix-store-path> {tagdir}",
            msg("step-verify", lang, path=tagdir),
        ]
        if not chk.get("exists"):
            res["blocking"].append({"code": "checkout-missing",
                                    "message": msg("checkout-missing", lang, path=chk.get("path"))})
        elif chk.get("dirty"):
            res["blocking"].append({"code": "dirty",
                                    "message": msg("dirty", lang, path=chk.get("path"))})
        if not nixp:
            res["blocking"].append({"code": "nix", "message": msg("nix-missing", lang)})
        else:
            nix_warn = check_nix_cachix_warning(nixp, lang)
            if nix_warn:
                res["warnings"].append(nix_warn)
        res["warnings"] += [msg("upd-warn-1", lang), msg("upd-warn-2", lang),
                            msg("upd-warn-3", lang), msg("upd-warn-4", lang)]
        res["ok"] = not res["blocking"]
        return res

    if action == "update_extension":
        ext = cached("extensions", 60, collect_extensions)[0] or {}
        rows = ext.get("rows", [])
        row = next((r for r in rows if r["name"] == target), None)
        res["label"] = msg("label-ext", lang, target=target)
        if ext.get("error"):
            res["blocking"].append({"code": "ext-unavailable",
                                    "message": msg("ext-list-fail", lang, err=ext["error"])})
            return res
        if row is None or not row["installed"]:
            res["blocking"].append({"code": "unknown-ext",
                                    "message": msg("unknown-ext-update", lang, target=target)})
            return res
        sdk = gufo_sdk_dir()
        if sdk is None:
            res["blocking"].append({"code": "sdk-missing", "message": msg("job-sdk-missing", lang)})
        res["summary"] = [
            f"Extension: {target} {row.get('version') or ''} {row.get('note', '')}".strip(),
            msg("sum-cmd-line", lang, cmd=f"{gufo_bin()} extension update {target}"),
            f"SDK: {sdk or '?'}",
            msg("ext-upd-build", lang),
        ]
        res["ok"] = not res["blocking"]
        return res
    if action == "install_extension":
        ext = cached("extensions", 60, collect_extensions)[0] or {}
        rows = ext.get("rows", [])
        row = next((r for r in rows if r["name"] == target), None)
        res["label"] = msg("label-ext", lang, target=target)
        if ext.get("error"):
            res["blocking"].append({"code": "ext-unavailable",
                                    "message": msg("ext-list-fail", lang, err=ext["error"])})
            return res
        if row is None:
            res["blocking"].append({"code": "unknown-ext",
                                    "message": msg("unknown-ext-install", lang, target=target)})
            return res
        if row["installed"]:
            res["ok"] = True
            res["noop"] = True
            res["summary"] = [msg("noop-ext-installed", lang, target=target,
                                  ver=row.get("version") or "")]
            return res
        if row["incompatible"]:
            res["blocking"].append({"code": "ext-incompatible",
                                    "message": msg("ext-incompatible", lang, target=target,
                                                   note=row.get("note", ""))})
            return res
        binp = gufo_bin()
        bv = cached("versions", 600, collect_versions)[0] or {}
        binver = next((b["ver_label"] for b in bv.get("binaries", [])
                       if os.path.realpath(b["path"]) == os.path.realpath(binp)), "?")
        sdk = gufo_sdk_dir()
        if sdk is None:
            res["blocking"].append({"code": "sdk-missing", "message": msg("job-sdk-missing", lang)})
        res["summary"] = [
            f"Extension: {target} {row.get('version') or ''} (Registry)",
            msg("sum-cmd-line", lang, cmd=f"{binp} extension install {target}"),
            msg("sum-target-bin", lang, bin=binp, ver=binver),
            f"SDK: {sdk or '?'}",
            msg("sum-desc", lang, desc=(row.get("desc") or "")[:140]),
        ]
        res["warnings"] = [
            msg("ext-inst-warn-1", lang),
            msg("ext-inst-warn-2", lang),
            msg("ext-inst-warn-3", lang, bin=binp, target=target),
        ]
        res["ok"] = not res["blocking"]
        return res

    res["blocking"].append({"code": "unknown-action", "message": msg("unknown-action", lang, action=action)})
    return res


# --------------------------------------------------------------------------- #
# Jobs (async actions, with log + verification)
# --------------------------------------------------------------------------- #

JOBS_LOCK = threading.Lock()
JOBS: dict = {}
JOB_ORDER: list = []
ACTIVE_TARGET: dict = {}


def _job_set(jid: str, **kw) -> None:
    with JOBS_LOCK:
        if jid in JOBS:
            JOBS[jid].update(kw)


def _tail(path: str, n: int = 120) -> str:
    if not path or n <= 0:
        return ""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            pos = f.tell()
            chunks = []
            newlines = 0
            while pos > 0 and newlines <= n:
                size = min(8192, pos)
                pos -= size
                f.seek(pos)
                chunk = f.read(size)
                chunks.append(chunk)
                newlines += chunk.count(b"\n")
        data = b"".join(reversed(chunks))
        lines = data.splitlines(keepends=True)
        return b"".join(lines[-n:]).decode("utf-8", "replace")
    except OSError:
        return ""


def _steps_with(jid: str, name: str, rc: int, msg: str) -> list:
    with JOBS_LOCK:
        steps = list(JOBS.get(jid, {}).get("steps", []))
    steps.append({"name": name, "rc": rc, "msg": (msg or "").strip()[-400:], "at": now_ts()})
    return steps


def start_job(action: str, target: str, pre: dict, lang: str = "en"):
    """Creates the job + starts its thread. Error dict if the target is busy."""
    with JOBS_LOCK:
        busy = ACTIVE_TARGET.get(target)
        if busy and JOBS.get(busy, {}).get("state") in ("queued", "running"):
            return {"error": msg("job-busy", lang, target=target, job=busy)}
        slug = re.sub(r"[^A-Za-z0-9._-]", "_", target)[:40] or "none"
        jid = (f"{action}-{slug}-{hashlib.sha1(target.encode()).hexdigest()[:8]}"
               f"-{int(time.time())}")
        JOBS[jid] = {"id": jid, "action": action, "target": target,
                     "label": pre.get("label", target), "state": "queued",
                     "started": now_ts(), "ended": None, "rc": None,
                     "steps": [], "summary": pre.get("summary", []),
                     "warnings": pre.get("warnings", []), "error": None,
                     "warning": None, "lang": lang,
                     "noop": bool(pre.get("noop")),
                     "log": str(JOBS_DIR / f"{jid}.log")}
        JOB_ORDER.append(jid)
        del JOB_ORDER[:-50]
        ACTIVE_TARGET[target] = jid
    log("ACTION", f"{action} {target} job={jid} approved (confirm + preflight ok)")
    threading.Thread(target=_job_runner, args=(jid, action, target, lang),
                     daemon=True, name=f"job-{jid}").start()
    return {"job": jid}


def _step(jid: str, name: str, cmd: list, timeout: int, cwd=None, env=None, logfh=None,
          lang: str = "en") -> tuple:
    if logfh:
        logfh.write(msg("step-cmd-line", lang, cmd=" ".join(cmd), ts=now_ts(), t=timeout) + "\n")
        logfh.flush()
    try:
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, cwd=cwd, env=env)
    except OSError as e:
        _job_set(jid, steps=_steps_with(jid, name, 127, str(e)))
        return 127, str(e)
    t0 = time.time()
    try:
        out, _ = p.communicate(timeout=timeout)
        rc = p.returncode
    except subprocess.TimeoutExpired:
        p.kill()
        out, _ = p.communicate()
        out = (out or "") + "\n" + msg("step-timeout", lang, t=timeout) + "\n"
        rc = 124
    if logfh:
        logfh.write(out or "")
        logfh.write(f"[rc={rc}, {time.time() - t0:.1f}s]\n")
        logfh.flush()
    _job_set(jid, steps=_steps_with(jid, name, rc, out or ""))
    return rc, out or ""


def _dir_alloc_bytes(path: Path) -> int:
    """Really allocated bytes (st_blocks) — gufo preallocates sparse .part files,
    so apparent size would show 100 % immediately."""
    total = 0
    try:
        with os.scandir(path) as it:
            for e in it:
                try:
                    if e.is_file(follow_symlinks=False):
                        total += e.stat(follow_symlinks=False).st_blocks * 512
                except OSError:
                    pass
    except OSError:
        pass
    return total


def _size_text_to_bytes(txt: str) -> int:
    m = re.match(r"\s*([0-9.]+)\s*([KMGT]?)i?B", txt or "", re.I)
    if not m:
        return 0
    mult = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12}[m.group(2).upper()]
    return int(float(m.group(1)) * mult)


def _install_progress_watcher(jid: str, target: str, stop: threading.Event) -> None:
    """Samples the gufo model store while 'gufo model install' runs and publishes
    progress (bytes, percent, MB/s, ETA) into the job dict."""
    models_dir = Path(CFG.get("gufo", {}).get("models_dir", "~/.local/share/gufo/models")).expanduser()
    dl, blobs = models_dir / "downloads", models_dir / "blobs"
    rows = (cached("models", 300, collect_models_gufo)[0] or {}).get("rows", [])
    total = next((_size_text_to_bytes(r.get("size", "")) for r in rows if r.get("id") == target), 0)
    base_blobs = _dir_alloc_bytes(blobs)
    t0 = last_t = time.time()
    last_b, rate = 0, 0.0
    while not stop.wait(3):
        done = max(0, _dir_alloc_bytes(dl) + _dir_alloc_bytes(blobs) - base_blobs)
        now = time.time()
        if now - last_t > 0:
            inst = (done - last_b) / (now - last_t)
            rate = inst if rate == 0 else 0.7 * rate + 0.3 * inst
        last_b, last_t = done, now
        pct = min(99.9, done * 100.0 / total) if total else None
        eta = int((total - done) / rate) if total and rate > 1e5 and done < total else None
        _job_set(jid, progress={"done": done, "total": total, "pct": pct,
                                "mb_s": round(rate / 1e6, 1), "eta_s": eta,
                                "elapsed_s": int(now - t0)})


def _monitor_load(entry: dict, lang: str = "en") -> str:
    """Waits until unit active + port listening + /health. Returns end-state string."""
    unit = entry["unit"]
    port = int(entry["port"])
    deadline = time.time() + float(entry.get("start_timeout_s", 300))
    last = ""
    hc: int | None = None
    while time.time() < deadline:
        st = unit_state(unit)
        act, sub = st.get("ActiveState"), st.get("SubState")
        last = f"{act}/{sub}"
        if act == "failed":
            return msg("mon-failed", lang, unit=unit, sub=sub, log=entry.get("log"))
        if act in ("active", "activating") and port_listening(port):
            code, err = health_probe(port)
            hc = code
            if code == 200:
                return "ready"
            if code is not None and 400 <= code < 500:
                return msg("mon-weak", lang, code=code, log=entry.get("log"))
            # 5xx / no answer: model still loading -> keep polling until 200 or timeout
        time.sleep(3)
    return msg("mon-timeout", lang, t=entry.get("start_timeout_s", 300), last=last,
               hc=hc, log=entry.get("log"))


def _job_runner(jid: str, action: str, target: str, lang: str = "en") -> None:
    _job_set(jid, state="running")
    try:
        if JOBS[jid].get("noop"):
            _job_set(jid, state="done", rc=0, ended=now_ts())
            return
        entry = managed_by_id(target) if action in ("load", "unload") else None
        with open(JOBS[jid]["log"], "w", encoding="utf-8") as logfh:
            if action == "load":
                if entry["kind"] == "script":
                    env = dict(os.environ)
                    env.update({k: str(v) for k, v in (entry.get("env") or {}).items()})
                    rc, _ = _step(jid, "serve-script", [entry["script"]], 180, env=env,
                                  logfh=logfh, lang=lang)
                    if rc != 0:
                        _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                                 error=msg("job-script-fail", lang, rc=rc))
                        log("FAIL", f"load {target}: script rc={rc}")
                        return
                else:
                    unit = Path(entry["unit"]).stem
                    logf = entry.get("log") or str(BASE / f"{unit}.log")
                    try:
                        Path(logf).parent.mkdir(parents=True, exist_ok=True)
                        open(logf, "w", encoding="utf-8").close()
                    except OSError:
                        pass
                    run(["systemctl", "--user", "reset-failed", f"{unit}.service"], timeout=15)
                    cmd = ["systemd-run", "--user", f"--unit={unit}",
                           f"--description=Gufo Control: {entry.get('label', target)}",
                           "--property=Restart=on-failure", "--property=RestartSec=3",
                           "--property=StartLimitBurst=5", "--property=LimitMEMLOCK=infinity",
                           f"--property=StandardOutput=append:{logf}",
                           f"--property=StandardError=append:{logf}",
                           "--", entry["bin"], *entry["args"]]
                    rc, _ = _step(jid, "systemd-run", cmd, 60, logfh=logfh, lang=lang)
                    if rc != 0:
                        _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                                 error=msg("job-sd-run-fail", lang, rc=rc))
                        log("FAIL", f"load {target}: systemd-run rc={rc}")
                        return
                end = _monitor_load(entry, lang)
                if end == "ready":
                    _job_set(jid, state="ready", rc=0, ended=now_ts())
                    log("OK", f"load {target}: ready (unit {entry['unit']}, port {entry['port']})")
                elif end.startswith("ready-weak"):
                    _job_set(jid, state="ready", rc=0, ended=now_ts(), warning=end)
                    log("WARN", f"load {target}: {end}")
                else:
                    _job_set(jid, state="failed", rc=1, ended=now_ts(), error=end)
                    log("FAIL", f"load {target}: {end}")
                return

            if action == "unload":
                unit = entry["unit"]
                st0 = unit_state(unit)
                if st0.get("LoadState") == "not-found" or st0.get("ActiveState") in ("inactive", "dead"):
                    _job_set(jid, state="done", rc=0, ended=now_ts(),
                             warning=msg("job-unload-noop", lang))
                    log("OK", f"unload {target}: No-op ({unit} {st0.get('ActiveState')}/{st0.get('LoadState')})")
                    return
                rc, out = _step(jid, "stop", ["systemctl", "--user", "stop", unit], 180,
                                logfh=logfh, lang=lang)
                if rc != 0:
                    _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                             error=msg("job-stop-fail", lang, rc=rc, out=out[-200:]))
                    log("FAIL", f"unload {target}: {out[-200:]}")
                    return
                deadline = time.time() + 60
                while time.time() < deadline:
                    st = unit_state(unit)
                    if st.get("ActiveState") in ("inactive", "failed") or st.get("LoadState") == "not-found":
                        break
                    time.sleep(2)
                st = unit_state(unit)
                port = entry.get("port")
                freed = (port is None) or (int(port) not in port_map()[0])
                _job_set(jid, state="done", rc=0, ended=now_ts(),
                         warning=None if freed else msg("job-port-still", lang, port=port))
                log("OK", f"unload {target}: {unit} -> {st.get('ActiveState')}, port free: {freed}")
                return

            if action == "install_model":
                binp = gufo_bin()
                stop_ev = threading.Event()
                threading.Thread(target=_install_progress_watcher, args=(jid, target, stop_ev),
                                 daemon=True, name=f"progress-{jid}").start()
                try:
                    rc, out = _step(jid, "gufo-model-install",
                                    [binp, "model", "install", target], 4 * 3600,
                                    logfh=logfh, lang=lang)
                finally:
                    stop_ev.set()
                    _job_set(jid, progress=None)
                refresh_cache_sync("models", collect_models_gufo)
                if rc == 0:
                    _job_set(jid, state="done", rc=0, ended=now_ts())
                    log("OK", f"install_model {target}: done")
                else:
                    _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                             error=msg("job-model-inst-fail", lang, rc=rc))
                    log("FAIL", f"install_model {target}: rc={rc}")
                return

            if action == "update_gufo":
                up = CFG.get("update", {})
                chk = Path(CFG["gufo"]["checkout"])
                tag = target if target and target != "latest" else None
                if not tag:
                    rel = cached("releases", 1800, collect_releases)[0] or {}
                    tag = rel["releases"][0]["tag"] if rel.get("releases") else None
                if not tag:
                    _job_set(jid, state="failed", rc=1, ended=now_ts(), error=msg("no-tag", lang))
                    return
                ver = tag.lstrip("v")
                ok = True
                rc, _ = _step(jid, "git-fetch", ["git", "-C", str(chk), "fetch", "--tags", "origin"],
                              300, logfh=logfh, lang=lang)
                ok &= rc == 0
                if ok:
                    rc, _ = _step(jid, "git-checkout", ["git", "-C", str(chk), "checkout", tag],
                                  60, logfh=logfh, lang=lang)
                    ok &= rc == 0
                if ok:
                    rc, out = _step(jid, "nix-build",
                                    nix_build_cmd(nix_path(), up.get("nix_package", "release")),
                                    7200, cwd=str(chk), logfh=logfh, lang=lang)
                    ok &= rc == 0
                    if ok:
                        store_lines = [l.strip() for l in out.splitlines()
                                       if l.strip().startswith("/nix/store/")]
                        store = store_lines[-1] if store_lines else ""
                        if not store:
                            ok = False
                            log("FAIL", f"update_gufo {tag}: nix-build output unexpected: {out[-160:]}")
                        else:
                            link = Path(CFG["gufo"]["state_dir"]) / f"gufo-{ver}"
                            rc2, _ = _step(jid, "symlink", ["ln", "-sfn", store, str(link)], 30,
                                           logfh=logfh, lang=lang)
                            ok &= rc2 == 0
                            if ok:
                                rc3, _ = _step(jid, "verify",
                                               [str(link / "bin" / "gufo"), "--version"], 30,
                                               logfh=logfh, lang=lang)
                                ok &= rc3 == 0
                if ok:
                    cached("versions", 0, collect_versions)
                    _job_set(jid, state="done", rc=0, ended=now_ts(),
                             warning=msg("job-upd-warn", lang))
                    log("OK", f"update_gufo {tag}: installed + verified")
                else:
                    _job_set(jid, state="failed", rc=1, ended=now_ts(),
                             error=msg("job-upd-step-fail", lang, checkout=str(chk)))
                    log("FAIL", f"update_gufo {tag}: step failed")
                return

            if action == "update_extension":
                binp = gufo_bin()
                sdk = gufo_sdk_dir()
                if sdk is None:
                    _job_set(jid, state="failed", rc=2, ended=now_ts(),
                             error=msg("job-sdk-missing", lang))
                    log("FAIL", "update_extension: SDK missing")
                    return
                rc, out = _step(jid, "gufo-extension-update",
                                [binp, "extension", "update", target], 1800,
                                env={**os.environ, "GUFO_SDK_DIR": sdk}, logfh=logfh, lang=lang)
                refresh_cache_sync("extensions", collect_extensions)
                if rc == 0:
                    _job_set(jid, state="done", rc=0, ended=now_ts())
                    log("OK", f"update_extension {target}: done")
                else:
                    _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                             error=msg("job-ext-upd-fail", lang, target=target, rc=rc))
                    log("FAIL", f"update_extension {target}: rc={rc}")
                return
            if action == "install_extension":
                binp = gufo_bin()
                sdk = gufo_sdk_dir()
                if sdk is None:
                    _job_set(jid, state="failed", rc=2, ended=now_ts(),
                             error=msg("job-sdk-missing", lang))
                    log("FAIL", "install_extension: SDK missing")
                    return
                rc, out = _step(jid, "gufo-extension-install",
                                [binp, "extension", "install", target], 1800,
                                env={**os.environ, "GUFO_SDK_DIR": sdk}, logfh=logfh, lang=lang)
                chk = refresh_cache_sync("extensions", collect_extensions) or {}
                okrow = next((r for r in chk.get("rows", [])
                              if r["name"] == target and r["installed"]), None)
                if rc == 0 and not okrow:
                    time.sleep(2)
                    chk = refresh_cache_sync("extensions", collect_extensions) or {}
                    okrow = next((r for r in chk.get("rows", [])
                                  if r["name"] == target and r["installed"]), None)
                if rc == 0 and okrow:
                    _job_set(jid, state="done", rc=0, ended=now_ts())
                    log("OK", f"install_extension {target}: installed {okrow.get('version')}")
                elif rc == 0:
                    _job_set(jid, state="done", rc=0, ended=now_ts(),
                             warning=msg("job-ext-no-row", lang))
                    log("WARN", f"install_extension {target}: rc=0 without installed line")
                else:
                    merr = re.search(r"error: .{0,200}", out or "")
                    _job_set(jid, state="failed", rc=rc, ended=now_ts(),
                             error=(msg("job-ext-inst-fail", lang, target=target, rc=rc)
                                    + (msg("compiler-prefix", lang) + merr.group(0) if merr else "")
                                    + msg("job-log-suffix", lang)))
                    log("FAIL", f"install_extension {target}: rc={rc}"
                               + (f" | {merr.group(0)}" if merr else ""))
                return

            _job_set(jid, state="failed", rc=2, ended=now_ts(),
                     error=msg("job-unknown-action", lang))
    except Exception as exc:  # noqa: BLE001
        note_error(f"job {jid} ({action} {target}): {type(exc).__name__}: {exc}")
        _job_set(jid, state="failed", rc=1, ended=now_ts(),
                 error=msg("job-internal", lang, type=type(exc).__name__, exc=exc))
    finally:
        with JOBS_LOCK:
            if ACTIVE_TARGET.get(target) == jid:
                ACTIVE_TARGET.pop(target, None)
            j = JOBS.get(jid)
            if j:
                j.setdefault("ended", now_ts())


# --------------------------------------------------------------------------- #
# Status-Assembly
# --------------------------------------------------------------------------- #

def build_status() -> dict:
    global LAST_UNITS
    errors: list = []
    with ERRORS_LOCK:
        errors = list(ERRORS)

    mem = mem_info()
    gm = gpu_mem()
    gp, _ = gpu_busy_pct()
    ports, perr = port_map()
    if perr:
        errors.append({"ts": now_ts(), "msg": f"Ports: {perr}"})

    versions, v_loading = cached("versions", 600, collect_versions)
    models, m_loading = cached("models", 300, collect_models_gufo)
    exts, e_loading = cached("extensions", 60, collect_extensions)
    rels, r_loading = cached("releases", 1800, collect_releases)
    disk, d_loading = cached("disk", 600, scan_disk)
    disc_u, u_loading = cached("discovered_units", 60, list_units_gufo)
    if not isinstance(disc_u, list):
        disc_u = []

    managed_list = all_managed()
    readonly_list = CFG.get("readonly", [])
    units: dict = {}
    for e in managed_list:
        units[e["unit"]] = {"unit": e["unit"], "id": e.get("id"), "managed": True,
                            "readonly": False, "label": e.get("label", e["unit"]),
                            "port": e.get("port"), "model_label": e.get("model_label"),
                            "resident_gib": e.get("resident_gib"),
                            "resident_estimated": e.get("resident_estimated", True),
                            "auto_discovered": bool(e.get("auto_discovered")),
                            "modality": e.get("modality"),
                            "note": e.get("note")}
    for e in readonly_list:
        units[e["unit"]] = {"unit": e["unit"], "id": e.get("id"), "managed": False,
                            "readonly": True, "label": e.get("label", e["unit"]),
                            "port": e.get("port"), "model_label": e.get("model_label"),
                            "note": e.get("note")}
    known = set(units)
    for du in disc_u:
        if du["unit"] not in known:
            units[du["unit"]] = {"unit": du["unit"], "id": None, "managed": False,
                                 "readonly": True, "discovered": True,
                                 "label": du.get("desc") or du["unit"]}
            known.add(du["unit"])

    def fill(u: dict) -> None:
        st = unit_state(u["unit"])
        u["load"] = st.get("LoadState") or u.get("load")
        u["active"] = st.get("ActiveState")
        u["sub"] = st.get("SubState")
        u["desc"] = st.get("Description") or u.get("desc")
        try:
            pid = int(st.get("MainPID") or 0) or None
        except ValueError:
            pid = None
        u["pid"] = pid
        u["rss_gib"] = proc_rss_gib(pid)
        u["bin"] = proc_exe(pid)
        with HEALTH_LOCK:
            h = HEALTH.get(u["unit"])
        u["healthy"] = (h if h and time.time() - _parse_ts(h.get("ts", "")) < 120 else None)

    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(fill, units.values()))
    unit_list = sorted(units.values(), key=lambda x: (not x.get("managed"), x["unit"]))
    with HEALTH_LOCK:
        LAST_UNITS = unit_list

    binaries = (versions or {}).get("binaries", [])
    script_use: dict = {}
    for e in CFG.get("managed", []):
        sp = e.get("script")
        if not sp:
            continue
        try:
            stxt = Path(sp).expanduser().read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r'GUFO_BIN=["\']?([^"\'\s]+)["\']?', stxt):
            script_use.setdefault(os.path.realpath(m.group(1)), set()).add(
                e.get("unit") or e["id"])
    for b in binaries:
        b["in_use_by"] = sorted(
            {u["unit"] for u in unit_list
             if u.get("bin") and os.path.realpath(u["bin"]) == b.get("realpath")}
            | script_use.get(b.get("realpath"), set()))

    chk = (versions or {}).get("checkout", {})
    releases = (rels or {}).get("releases", [])
    release_error = (rels or {}).get("error")
    latest = releases[0]["tag"] if releases else None
    installed_set = set()
    if chk.get("version_txt"):
        installed_set.add(chk["version_txt"])
    for n in Path(CFG["gufo"]["state_dir"]).glob("gufo-*"):
        m = VER_RE.search(n.name)
        if m:
            installed_set.add(m.group(0))
    max_inst = max(installed_set, key=semver) if installed_set else None
    update_avail = bool(latest and (not max_inst or semver(latest) > semver(max_inst)))

    events = _tail(LOG_PATH, 12).splitlines()

    with JOBS_LOCK:
        jobs = [dict(JOBS[j]) for j in JOB_ORDER[-8:]][::-1]
        jobs_active = [{"id": j, "action": JOBS[j].get("action"),
                        "target": JOBS[j].get("target")}
                       for j, e in JOBS.items() if e.get("state") in ("queued", "running")]
    for j in jobs:
        j["log"] = str(JOBS_DIR / f"{j['id']}.log")
        j["log_tail"] = _tail(j["log"], 40) if j["state"] in ("running", "queued") else None

    return {
        "ts": now_ts(),
        "app": {"version": APP_VERSION, "port": APP_PORT, "host": APP_HOST},
        "errors": errors[-10:],
        "resources": {"mem": mem, "gpu": gm, "gpu_busy_pct": gp,
                      "ports": {str(p): v for p, v in sorted(ports.items())
                                if 8000 <= p <= 8999}},
        "gufo": {
            "checkout": chk, "binaries": binaries,
            "latest_release": releases[0] if releases else None,
            "releases": releases,
            "release_error": release_error,
            "update": {"available": update_avail,
                       "installed": sorted(installed_set, key=semver, reverse=True),
                       "latest": latest},
            "loading": {"versions": v_loading, "releases": r_loading},
        },
        "units": unit_list,
        "models_gufo": {"rows": (models or {}).get("rows", []),
                        "loaded_at": (models or {}).get("loaded_at"),
                        "error": (models or {}).get("error"), "loading": m_loading},
        "models_disk": {"rows": (disk or {}).get("rows", []),
                        "scanned_at": (disk or {}).get("scanned_at"), "loading": d_loading},
        "extensions": {"rows": (exts or {}).get("rows", []),
                       "loaded_at": (exts or {}).get("loaded_at"),
                       "error": (exts or {}).get("error"), "loading": e_loading},
        "jobs": jobs,
        "jobs_active": jobs_active,
        "events": [e.rstrip("\n") for e in events],
        "loading_any": any([v_loading, m_loading, e_loading, r_loading, d_loading, u_loading]),
    }


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Chat helper — LLM assistant, read-only tools + confirmed config proposals
# --------------------------------------------------------------------------- #


def _helper_endpoints() -> list:
    return [e for e in (HELPER_CFG.get("endpoints") or []) if e.get("base_url")]


def helper_pick() -> dict | None:
    """First reachable OpenAI-compatible endpoint (probe /v1/models, cached 30 s)."""
    now = time.time()
    with _HELPER_PICK_LOCK:
        hit = _HELPER_PICK.get("v")
        if hit and now - hit[0] < 30:
            return hit[1]
    for ep in _helper_endpoints():
        base = str(ep["base_url"]).rstrip("/")
        model = str(ep.get("model") or "")
        try:
            req = Request(base + "/v1/models", headers={"Accept": "application/json"})
            with urlopen(req, timeout=4) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            ids = [m.get("id") for m in (data.get("data") or []) if m.get("id")]
            chosen = model or (ids[0] if ids else "")
            if chosen:
                val = {"name": str(ep.get("name") or base), "base_url": base, "model": chosen}
                with _HELPER_PICK_LOCK:
                    _HELPER_PICK["v"] = (now, val)
                return val
        except (HTTPError, URLError, OSError, ValueError):
            continue
    with _HELPER_PICK_LOCK:
        _HELPER_PICK["v"] = (now, None)
    return None


def _condensed_status() -> dict:
    st = build_status()
    return {
        "app": st.get("app"),
        "resources": st.get("resources"),
        "gufo": st.get("gufo"),
        "units": [{"unit": u["unit"], "id": u.get("id"), "active": u.get("active"),
                   "port": u.get("port"), "resident_gib": u.get("resident_gib"),
                   "resident_estimated": u.get("resident_estimated"),
                   "auto": bool(u.get("auto_discovered"))}
                  for u in st.get("units", [])],
        "errors": (st.get("errors") or [])[-5:],
    }


def _script_path(name_or_path: str):
    """Resolve a script path only if managed in config.yaml (no arbitrary reads)."""
    cand = Path(str(name_or_path)).expanduser()
    for e in all_managed():
        sp = e.get("script")
        if not sp:
            continue
        p = Path(sp).expanduser()
        if (str(cand) == str(p) or cand.name == p.name
                or str(e.get("id") or "") == str(name_or_path)):
            return p
    return None


def _tool_gufo_status(_args) -> str:
    return json.dumps(_condensed_status(), ensure_ascii=False)[:6000]


def _tool_gufo_dryrun(args) -> str:
    pre = preflight(str(args.get("action") or ""), str(args.get("target") or ""), lang="en")
    keep = {k: pre.get(k) for k in ("ok", "label", "summary", "warnings", "blocking", "ack_required")}
    return json.dumps(keep, ensure_ascii=False)[:6000]


def _tool_gufo_config(_args) -> str:
    try:
        return CONFIG_PATH.read_text(encoding="utf-8", errors="replace")[:12000]
    except OSError as exc:
        return json.dumps({"error": str(exc)})


def _tool_gufo_script(args) -> str:
    p = _script_path(str(args.get("name") or args.get("path") or ""))
    if p is None or not p.is_file():
        return json.dumps({"error": "script not managed in config.yaml or missing"})
    txt = p.read_text(encoding="utf-8", errors="replace")[:8000]
    return f"# gufo-control managed script: {p} (use this path for gufo_propose)\n" + txt


def _log_path_mod(src: str):
    if src == "control" or src == "control.log":
        return LOG_PATH
    if src.startswith("job:"):
        with JOBS_LOCK:
            j = JOBS.get(src[4:])
        return Path(j["log"]) if j and j.get("log") else None
    raw_u = src.removeprefix("unit:")
    unit = raw_u if raw_u.endswith(".service") else (raw_u + ".service")
    if not UNIT_RE.match(unit):
        return None
    for e in all_managed() + CFG.get("readonly", []):
        if e.get("unit") == unit and e.get("log"):
            return Path(e["log"]).expanduser()
    with HEALTH_LOCK:
        known_units = {u["unit"] for u in LAST_UNITS}
    if unit not in known_units:
        return None
    stem = Path(unit).stem
    for c in (Path.home() / f"gufo-{stem}.log", Path.home() / f"{stem}.log"):
        if c.is_file():
            return c
    return None


def _tool_gufo_log(args) -> str:
    p = _log_path_mod(str(args.get("src") or "control"))
    if not p or not p.is_file():
        return "(no log file)"
    n = max(5, min(int(args.get("n") or 80), 400))
    return _tail(str(p), n)


def _tool_gufo_models(_args) -> str:
    rows = (cached("models", 300, collect_models_gufo)[0] or {}).get("rows", [])
    return json.dumps(rows[:40], ensure_ascii=False)[:6000]


def _tool_gufo_extensions(_args) -> str:
    rows = (cached("extensions", 60, collect_extensions)[0] or {}).get("rows", [])
    keep = [{"name": r["name"], "installed": r.get("installed"), "version": r.get("version"),
             "incompatible": r.get("incompatible"), "note": (r.get("note") or "")[:80]}
            for r in rows]
    return json.dumps(keep, ensure_ascii=False)[:6000]


def _hf_resolve_repo(repo_or_id: str) -> str:
    """Resolve a Hugging Face repo id (org/model) from a direct repo name, URL,
    local gufo-store model id (installed.json), or a HF search query."""
    s = (repo_or_id or "").strip()
    if s.startswith("https://huggingface.co/"):
        s = s[len("https://huggingface.co/"):].strip("/")
        parts = s.split("/")
        if len(parts) >= 2:
            s = f"{parts[0]}/{parts[1]}"
    if "/" not in s and s:
        inst = Path(CFG.get("gufo", {}).get("models_dir", "~/.local/share/gufo/models")).expanduser() / "installed.json"
        if inst.is_file():
            try:
                data = json.loads(inst.read_text(encoding="utf-8"))
                for m in data.get("models", []):
                    if m.get("id") == s:
                        for c in m.get("components") or []:
                            if c.get("repo"):
                                return str(c["repo"])
            except (OSError, ValueError):
                pass
    if "/" in s and re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", s):
        return s
    if not s:
        return ""
    q = urlencode({"search": s, "limit": "3", "sort": "downloads", "direction": "-1"})
    req = Request(f"https://huggingface.co/api/models?{q}",
                  headers={"User-Agent": f"gufo-control/{APP_VERSION}", "Accept": "application/json"})
    with urlopen(req, timeout=10) as r:
        hits = json.loads(r.read(65536).decode("utf-8", "replace"))
    if isinstance(hits, list) and hits and isinstance(hits[0], dict) and hits[0].get("id"):
        return str(hits[0]["id"])
    return ""


def _hf_fetch_text(url: str, max_bytes: int = 131072) -> str:
    if not url.startswith("https://huggingface.co/"):
        raise ValueError("URL blocked by domain whitelist")
    req = Request(url, headers={"User-Agent": f"gufo-control/{APP_VERSION}"})
    with urlopen(req, timeout=12) as r:
        return r.read(max_bytes).decode("utf-8", "replace")


def _tool_gufo_hf_model(args) -> str:
    """Fetch a Hugging Face model card (README.md), config.json, generation_config.json,
    or model metadata (strictly whitelisted to https://huggingface.co/)."""
    raw = str(args.get("repo") or args.get("model") or "").strip()
    which = str(args.get("file") or "readme").strip().lower()
    if not raw:
        return json.dumps({"error": "pass 'repo' (e.g. 'org/model', a HF URL, or an installed gufo-store model id)"})
    try:
        repo = _hf_resolve_repo(raw)
    except (HTTPError, URLError, OSError, ValueError) as exc:
        return json.dumps({"error": f"HF search failed: {type(exc).__name__}: {exc}"})
    if not repo or not re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
        return json.dumps({"error": f"could not resolve Hugging Face repo for {raw!r}"})

    file_map = {
        "readme": f"https://huggingface.co/{repo}/raw/main/README.md",
        "config": f"https://huggingface.co/{repo}/raw/main/config.json",
        "generation_config": f"https://huggingface.co/{repo}/raw/main/generation_config.json",
        "info": f"https://huggingface.co/api/models/{repo}",
    }
    url = file_map.get(which)
    if not url:
        return json.dumps({"error": "file must be one of: readme, config, generation_config, info"})

    try:
        txt = _hf_fetch_text(url)
    except HTTPError as exc:
        if exc.code == 404 and which in ("config", "generation_config"):
            # GGUF repos often lack config.json; auto-follow upstream base_model if declared
            try:
                meta = json.loads(_hf_fetch_text(file_map["info"]))
                base = (meta.get("cardData") or {}).get("base_model")
                base_repo = base[0] if isinstance(base, list) and base else (base if isinstance(base, str) else "")
                if base_repo and re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", base_repo):
                    fname = "config.json" if which == "config" else "generation_config.json"
                    btxt = _hf_fetch_text(f"https://huggingface.co/{base_repo}/raw/main/{fname}")
                    return f"# Hugging Face {base_repo} ({which}, via base_model of {repo})\n" + btxt[:5800]
                return json.dumps({
                    "repo": repo, "note": f"{which} not present in {repo} (HTTP 404)",
                    "base_model": base, "tags": (meta.get("tags") or [])[:20],
                    "gguf": meta.get("gguf"),
                }, ensure_ascii=False)[:6000]
            except (HTTPError, URLError, OSError, ValueError):
                pass
        return json.dumps({"error": f"HTTP {exc.code} fetching {url}"})
    except (URLError, OSError, ValueError) as exc:
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})

    if which == "info":
        try:
            meta = json.loads(txt)
            keep = {k: meta.get(k) for k in ("id", "pipeline_tag", "tags", "cardData", "gguf", "config")
                    if meta.get(k) is not None}
            return json.dumps(keep, ensure_ascii=False)[:6000]
        except ValueError:
            return txt[:6000]

    if which == "readme" and len(txt) > 5800:
        # Keep top of model card + any matching section mentioning context/yarn/temperature/sampling
        head = txt[:3200]
        extra = []
        for m in re.finditer(r"(?im)^#{1,4}\s+.*(?:context|yarn|rope|temp|sampl|recommend|usage|setting|param).*$", txt):
            if m.start() >= 3000:
                extra.append(txt[m.start():m.start() + 900])
                if sum(len(x) for x in extra) > 2400:
                    break
        body = head + ("\n\n[... relevant sections ...]\n" + "\n---\n".join(extra) if extra else "\n[... truncated ...]")
        return f"# Hugging Face {repo} ({which})\n" + body[:5900]
    return f"# Hugging Face {repo} ({which})\n" + txt[:5900]


def _tool_gufo_propose(args) -> str:
    kind = str(args.get("kind") or "")
    old = str(args.get("old") or "")
    new = str(args.get("new") or "")
    reason = str(args.get("reason") or "")
    if kind == "config":
        path = CONFIG_PATH
    elif kind == "script":
        path = _script_path(str(args.get("path") or args.get("name") or ""))
        if path is None:
            hits = []
            for e in all_managed():
                sp = e.get("script")
                if not sp:
                    continue
                p = Path(sp).expanduser()
                try:
                    if p.is_file() and old and old in p.read_text(encoding="utf-8"):
                        hits.append(p)
                except OSError:
                    continue
            if len(hits) == 1:
                path = hits[0]
            else:
                return json.dumps({"error": "script not resolved - pass name or path, or quote old "
                                             f"verbatim from exactly one managed script ({len(hits)} hits)"})
    else:
        return json.dumps({"error": "kind must be 'config' or 'script'"})
    try:
        txt = path.read_text(encoding="utf-8")
    except OSError as exc:
        return json.dumps({"error": str(exc)})
    if not old or old not in txt:
        return json.dumps({"error": "old text not found verbatim - read the file first and quote exactly"})
    pid = f"{int(time.time())}-{hashlib.sha1((str(path) + old + new).encode()).hexdigest()[:8]}"
    now = time.time()
    with PROPOSALS_LOCK:
        for k in [k for k, v in PROPOSALS.items() if now - v["ts_epoch"] > 900]:
            PROPOSALS.pop(k, None)
        PROPOSALS[pid] = {"ts_epoch": now, "kind": kind, "path": str(path),
                          "old": old, "new": new, "reason": reason, "used": False}
    return json.dumps({"proposal_id": pid, "kind": kind, "path": str(path),
                       "reason": reason, "old": old, "new": new}, ensure_ascii=False)


CHAT_TOOLS = {
    "gufo_status": ("Current live status: units, resources, gufo binary, recent errors.", {}),
    "gufo_dryrun": ("Preview an action (load/unload/install_model/update_gufo/...) exactly as the UI would run it.",
                     {"action": ("string", True), "target": ("string", True)}),
    "gufo_config": ("Full current config.yaml text - use for verbatim change proposals.", {}),
    "gufo_script": ("Serve script content of a managed model (context size, temperature are hardcoded there).",
                     {"name": ("string", True)}),
    "gufo_log": ("Tail of control.log, unit:<name>.log or job:<id> log.",
                 {"src": ("string", True), "n": ("number", False)}),
    "gufo_models": ("Installed gufo-store models.", {}),
    "gufo_extensions": ("Installed/available extensions with install status.", {}),
    "gufo_hf_model": ("Fetch official Hugging Face model card (README.md), config.json, generation_config.json, "
                      "or API metadata (strictly https://huggingface.co/) to verify native context length, "
                      "YaRN/RoPE scaling, and recommended sampling parameters (temperature, top_p, presence_penalty). "
                      "Accepts 'org/model', a HF URL, a search query, or an installed gufo-store model id.",
                      {"repo": ("string", True), "file": ("string", False)}),
    "gufo_propose": ("Propose a verbatim old->new replacement in config.yaml or a managed serve script; "
                     "the user confirms in the UI. Nothing is written yet. For kind=script pass name "
                     "(model id) or path; if omitted, the single managed script containing old verbatim is used.",
                     {"kind": ("string", True), "old": ("string", True),
                      "new": ("string", True), "reason": ("string", False),
                      "name": ("string", False), "path": ("string", False)}),
}

_CHAT_TOOL_FN = {
    "gufo_status": _tool_gufo_status,
    "gufo_dryrun": _tool_gufo_dryrun,
    "gufo_config": _tool_gufo_config,
    "gufo_script": _tool_gufo_script,
    "gufo_log": _tool_gufo_log,
    "gufo_models": _tool_gufo_models,
    "gufo_extensions": _tool_gufo_extensions,
    "gufo_hf_model": _tool_gufo_hf_model,
    "gufo_propose": _tool_gufo_propose,
}


def _tool_schemas() -> list:
    out = []
    for name, (desc, params) in CHAT_TOOLS.items():
        props = {k: {"type": t} for k, (t, _req) in params.items()}
        req = [k for k, (_t, r) in params.items() if r]
        out.append({"type": "function", "function": {
            "name": name, "description": desc,
            "parameters": {"type": "object", "properties": props, "required": req}}})
    return out


def _helper_prompt(lang: str) -> str:
    st = _condensed_status()
    man = []
    for e in all_managed():
        man.append(f"- {e['id']}: unit {e['unit']}, port {e.get('port')}, "
                   f"resident {e.get('resident_gib')} GiB"
                   f"{' (estimated)' if e.get('resident_estimated') else ''}, "
                   f"script {e.get('script') or '-'}")
    eps = "; ".join(f"{e.get('name')}={e.get('base_url')}" for e in _helper_endpoints())
    res = st.get("resources") or {}
    return (f"You are the Gufo Control Helper: an assistant inside Gufo Control ({APP_VERSION}, "
            f"loopback-only) for the gufo serve stack on this host. Reply in "
            f"{'German' if lang == 'de' else 'English'}.\n"
            f"Current facts: gufo binary {gufo_bin()}; headroom factor {HEADROOM_FACTOR}, "
            f"reserve {RESERVE_GIB} GiB; swap-as-headroom {SWAP_HEADROOM}; "
            f"strict mode {STRICT_HEADROOM}; RAM free {res.get('mem', {}).get('mem_available_gib')} GiB; "
                    f"GPU GTT {res['gpu'].get('gtt_used_gib')}/{res['gpu'].get('gtt_total_gib')} GiB "
                    f"({res['gpu'].get('gtt_pct')}%), busy {res.get('gpu_busy_pct')}%; "
                    f"helper endpoints: {eps}.\n"
            f"Managed models:\n" + "\n".join(man) + "\n"
            "STRIX HALO RAM/VRAM & BIOS REFERENCE (verified facts):\n"
            "- Direct reboot into UEFI/BIOS without key-mashing: Linux: `systemctl reboot --firmware-setup` | Windows (Admin terminal): `shutdown /r /fw /t 0`.\n"
            "- On Linux (recommended for Gufo): keep BIOS UMA frame buffer small (e.g. 512 MB–4 GB) and raise Linux GTT via kernel parameters (`amdgpu.gttsize` / `ttm.pages_limit`, run `gufo diagnose` to see exact recommended values). That lets Gufo dynamically use ~90–95% of Unified Memory while keeping full RAM for normal apps when idle.\n"
            "- On Windows / dual-boot: Windows WDDM caps shared GPU memory at 50% unless you raise BIOS UMA (e.g. 64–96 GB), which permanently hides that RAM from the OS — dual-boot users should watch out for that trade-off (Gufo Control itself runs on Linux `systemd --user`).\n"
            "RULES:\n"
            "1. Answer ONLY from tool results (gufo_status, gufo_dryrun, gufo_config, gufo_script, "
            "gufo_log, gufo_models, gufo_extensions, gufo_hf_model) or the verified facts above. Never guess; "
            "when checking native context limits, YaRN/RoPE scaling, or recommended sampling params (temp, top_p, "
            "presence_penalty), call gufo_hf_model on the model's Hugging Face card/config first.\n"
            "2. You cannot start/stop units or install anything yourself - those run through the "
            "existing Dry-Run -> Confirm -> Acknowledge flow in the UI. Explain and point the user "
            "to the card.\n"
            "3. Config or serve-script changes: propose with gufo_propose (old/new verbatim from "
            "gufo_config/gufo_script); the user confirms in the UI. Never claim something is applied.\n"
            "4. Serve scripts are the source of truth for serve logic (context size, temperature "
            "are hardcoded there).\n"
            "5. Keep answers short; quote numbers exactly from the tools.\n"
            "6. The conversation history may contain messages in other languages; always "
            "reply in the requested language regardless of the history language.")


def _chat_path(sid: str) -> Path:
    return CHAT_DIR / f"{sid}.jsonl"


def _chat_history(sid: str, limit: int = 40) -> list:
    p = _chat_path(sid)
    if not p.is_file():
        return []
    out = []
    for ln in p.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]:
        try:
            m = json.loads(ln)
        except ValueError:
            continue
        if m.get("role") in ("user", "assistant"):
            out.append({"role": m["role"], "content": m.get("content", "")})
    return out


def _chat_append(sid: str, role: str, content: str) -> None:
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    with open(_chat_path(sid), "a", encoding="utf-8") as f:
        f.write(json.dumps({"ts": now_ts(), "role": role, "content": content},
                           ensure_ascii=False) + "\n")


def _chat_sessions() -> list:
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    out = []
    for p in sorted(CHAT_DIR.glob("*.jsonl"), key=lambda x: x.stat().st_mtime, reverse=True)[:10]:
        last = ""
        try:
            for ln in reversed(p.read_text(encoding="utf-8", errors="replace").splitlines()):
                m = json.loads(ln)
                if m.get("role") == "user":
                    last = m.get("content", "")[:80]
                    break
        except (OSError, ValueError):
            pass
        out.append({"id": p.stem, "last": last})
    return out


def _llm_call(ep: dict, msgs: list, tools: list, timeout: int) -> dict:
    body = {"model": ep["model"], "messages": msgs}
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    req = Request(ep["base_url"] + "/v1/chat/completions",
                  data=json.dumps(body).encode(),
                  headers={"Content-Type": "application/json", "Accept": "application/json"},
                  method="POST")
    with urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def chat_turn(sid: str, text: str, lang: str, emit) -> None:
    ep = helper_pick()
    if ep is None:
        emit({"ev": "error", "error": msg("helper-no-endpoint", lang)})
        return
    _chat_append(sid, "user", text)
    msgs = [{"role": "system", "content": _helper_prompt(lang)}] + _chat_history(sid)
    final = ""
    timeout = int(HELPER_CFG.get("llm_timeout_s", 90))
    for _ in range(int(HELPER_CFG.get("max_tool_rounds", 6))):
        try:
            resp = _llm_call(ep, msgs, _tool_schemas(), timeout)
        except (HTTPError, URLError, OSError, ValueError) as exc:
            emit({"ev": "error", "error": msg("chat-llm-fail", lang,
                                               err=f"{type(exc).__name__}: {exc}")})
            return
        msgm = ((resp.get("choices") or [{}])[0]).get("message") or {}
        txt = str(msgm.get("content") or "")
        tcs = msgm.get("tool_calls") or []
        if txt:
            final = txt
            emit({"ev": "delta", "text": txt})
        msgs.append({"role": "assistant", "content": txt, "tool_calls": tcs} if tcs
                    else {"role": "assistant", "content": txt})
        if not tcs:
            break
        for tc in tcs:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            try:
                args = json.loads(fn.get("arguments") or "{}")
            except ValueError:
                args = {}
            emit({"ev": "tool", "name": name, "args": args})
            if name not in _CHAT_TOOL_FN:
                res = json.dumps({"error": f"unknown tool {name}"})
            else:
                try:
                    res = _CHAT_TOOL_FN[name](args)
                except Exception as exc:  # noqa: BLE001
                    res = json.dumps({"error": f"{type(exc).__name__}: {exc}"})
                    note_error(f"chat tool {name}: {exc}")
            emit({"ev": "toolres", "name": name,
                  "ok": not res.startswith('{"error"'),
                  "result": res if name == "gufo_propose" else res[:1500]})
            msgs.append({"role": "tool", "tool_call_id": tc.get("id"), "content": res})
    if final:
        _chat_append(sid, "assistant", final)
    emit({"ev": "done", "session": sid})


def _sse_begin(h) -> None:
    h.send_response(200)
    h.send_header("Content-Type", "text/event-stream; charset=utf-8")
    h.send_header("Cache-Control", "no-store")
    h.send_header("Connection", "close")
    h.end_headers()


def _sse_event(h, obj) -> None:
    h.wfile.write(("data: " + json.dumps(obj, ensure_ascii=False) + "\n\n").encode("utf-8"))
    h.wfile.flush()


def apply_proposal(pid: str, lang: str) -> dict:
    now = time.time()
    with PROPOSALS_LOCK:
        p = PROPOSALS.get(pid)
        if not p or p.get("used") or now - p["ts_epoch"] > 900:
            return {"ok": False, "error": msg("prop-gone", lang)}
        path = Path(p["path"])
        try:
            txt = path.read_text(encoding="utf-8")
        except OSError as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if p["old"] not in txt:
            return {"ok": False, "error": msg("prop-old-missing", lang)}
        new_txt = txt.replace(p["old"], p["new"], 1)
        if p["kind"] == "config":
            try:
                parsed = yaml.safe_load(new_txt)
                if not isinstance(parsed, dict):
                    return {"ok": False, "error": "Proposed config.yaml did not parse as a YAML mapping"}
                validate_config(parsed)
            except (yaml.YAMLError, ValueError, TypeError) as exc:
                return {"ok": False, "error": f"Proposed config.yaml is invalid: {exc}"}
        elif p["kind"] == "script":
            try:
                chk = subprocess.run(["bash", "-n"], input=new_txt, capture_output=True, text=True, timeout=10)
                if chk.returncode != 0:
                    err_s = (chk.stderr or chk.stdout or "").strip()[:240]
                    return {"ok": False, "error": f"Proposed script failed bash -n syntax check: {err_s}"}
            except OSError:
                pass
        bak = path.with_name(path.name + ".bak-" + datetime.now().strftime("%Y%m%d-%H%M%S"))
        try:
            bak.write_text(txt, encoding="utf-8")
            _atomic_write_text(path, new_txt)
        except OSError as exc:
            return {"ok": False, "error": f"Could not write proposal: {exc}"}
        if p["kind"] == "config":
            try:
                reload_config()
            except (OSError, ValueError, TypeError, KeyError, yaml.YAMLError) as exc:
                try:
                    _atomic_write_text(path, txt)
                except OSError as restore_exc:
                    return {"ok": False, "error": f"Could not reload config ({exc}); restore failed ({restore_exc})"}
                return {"ok": False, "error": f"Could not reload config: {exc}"}
        p["used"] = True
        kind, ppath = p["kind"], str(path)
    if kind == "config":
        note = msg("prop-applied-config", lang, bak=str(bak))
    else:
        note = msg("prop-applied-script", lang, path=ppath, bak=str(bak))
    log("ACTION", f"chat proposal {pid} applied ({kind} {ppath})")
    return {"ok": True, "proposal_id": pid, "path": ppath, "backup": str(bak), "note": note}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = f"gufo-control/{APP_VERSION}"

    def log_message(self, fmt, *args):  # keep journal quiet
        pass

    def _send(self, code: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, text: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 65536:
            return None
        try:
            obj = json.loads(self.rfile.read(n).decode("utf-8"))
            return obj if isinstance(obj, dict) else None
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def _log_path(self, src: str):
        if src == "control":
            return str(LOG_PATH)
        if src.startswith("job:"):
            jid = src[4:]
            with JOBS_LOCK:
                if jid in JOBS:
                    return JOBS[jid].get("log")
            return None
        if src.startswith("unit:"):
            unit = src[5:]
            if not UNIT_RE.match(unit):
                return None
            for e in all_managed() + CFG.get("readonly", []):
                if e["unit"] == unit and e.get("log"):
                    return e["log"]
            with HEALTH_LOCK:
                known_units = {u["unit"] for u in LAST_UNITS}
            if unit not in known_units:
                return None
            stem = Path(unit).stem
            for cand in (Path.home() / f"gufo-{stem}.log", Path.home() / f"{stem}.log"):
                if cand.is_file():
                    return str(cand)
            return None
        return None

    def _host_ok(self) -> bool:
        """DNS-rebinding/CSRF hardening: Host + Origin only on local app addresses."""
        port = CFG.get("app", {}).get("port", 8788)
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if (self.headers.get("Host") or "").strip().lower() not in allowed:
            return False
        origin = (self.headers.get("Origin") or "").strip()
        return not origin or origin in {f"http://{h}" for h in allowed}

    def do_GET(self):
        lang = lang_from(self.headers)
        if not self._host_ok():
            self._send(403, {"ok": False, "error": msg("http-host", lang)})
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                try:
                    self._send_html((STATIC_DIR / "index.html").read_text(encoding="utf-8"))
                except OSError as e:
                    self._send(500, {"ok": False, "error": f"index.html: {e}"})
                return
            if u.path == "/api/status":
                try:
                    self._send(200, build_status())
                except (BrokenPipeError, ConnectionResetError):
                    # client aborts mid-response (e.g. browser tab closed) — not an app error
                    pass
                except Exception as exc:  # noqa: BLE001
                    note_error(f"/api/status: {type(exc).__name__}: {exc}")
                    self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            if u.path == "/api/job":
                jid = (q.get("id") or [""])[0]
                with JOBS_LOCK:
                    j = JOBS.get(jid)
                    if j is None:
                        self._send(404, {"ok": False, "error": msg("http-job", lang)})
                        return
                    j = dict(j)
                j["log_tail"] = _tail(j.get("log", ""), 120)
                j.pop("log", None)
                self._send(200, {"ok": True, "job": j})
                return
            if u.path == "/api/log":
                src = (q.get("src") or [""])[0]
                path = self._log_path(src)
                if not path:
                    self._send(400, {"ok": False, "error": msg("http-log-src", lang, src=src)})
                    return
                self._send(200, {"ok": True, "src": src, "tail": _tail(path, 300)})
                return
            if u.path == "/api/chat/sessions":
                self._send(200, {"ok": True, "sessions": _chat_sessions()})
                return
            if u.path == "/api/chat/history":
                sid = (q.get("id") or [""])[0]
                if not re.fullmatch(r"[a-z0-9-]{1,40}", sid):
                    self._send(400, {"ok": False, "error": msg("http-chat-bad-sid", lang)})
                    return
                self._send(200, {"ok": True, "session": sid, "messages": _chat_history(sid)})
                return
            self._send(404, {"ok": False, "error": msg("http-path", lang)})
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_POST(self):
        lang = lang_from(self.headers)
        if not self._host_ok():
            self._send(403, {"ok": False, "error": msg("http-host", lang)})
            return
        ct = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ct != "application/json":
            self._send(415, {"ok": False, "error": msg("http-ct", lang)})
            return
        u = urlparse(self.path)
        body = self._read_json()
        if body is None:
            self._send(400, {"ok": False, "error": msg("http-json-bad", lang)})
            return
        action = body.get("action")
        target = str(body.get("target") or "")
        if u.path == "/api/dryrun":
            try:
                pre = preflight(action, target, lang=lang)
            except Exception as exc:  # noqa: BLE001
                note_error(f"/api/dryrun: {type(exc).__name__}: {exc}")
                self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            self._send(200, {"ok": True, "dryrun": pre})
            return
        if u.path == "/api/action":
            if body.get("confirm") is not True:
                self._send(400, {"ok": False, "error": msg("http-confirm-missing", lang)})
                return
            try:
                pre = preflight(action, target, acks=body.get("acks") or [], lang=lang)
            except Exception as exc:  # noqa: BLE001
                note_error(f"/api/action: {type(exc).__name__}: {exc}")
                self._send(500, {"ok": False, "error": f"{type(exc).__name__}: {exc}"})
                return
            if not pre["ok"]:
                self._send(409, {"ok": False, "dryrun": pre})
                return
            acks = set(body.get("acks") or [])
            missing = [u for u in pre.get("ack_required", []) if u not in acks]
            if missing:
                self._send(409, {"ok": False, "dryrun": pre,
                                 "error": msg("http-acks-missing", lang,
                                              list=", ".join(missing))})
                return
            r = start_job(action, target, pre, lang)
            if r and r.get("error"):
                self._send(409, {"ok": False, "error": r["error"]})
                return
            self._send(200, {"ok": True, **r})
            return
        if u.path == "/api/chat":
            if not HELPER_CFG.get("enabled", True):
                self._send(400, {"ok": False, "error": msg("chat-disabled", lang)})
                return
            text = str(body.get("message") or "").strip()
            if not text:
                self._send(400, {"ok": False, "error": msg("http-chat-empty", lang)})
                return
            sid = str(body.get("session_id") or "")
            if not re.fullmatch(r"[a-z0-9-]{1,40}", sid):
                sid = f"c{int(time.time())}-{hashlib.sha1(text.encode()).hexdigest()[:6]}"
            _sse_begin(self)
            try:
                chat_turn(sid, text, lang, lambda o: _sse_event(self, o))
            except (BrokenPipeError, ConnectionResetError):
                pass
            except Exception as exc:  # noqa: BLE001
                note_error(f"/api/chat: {type(exc).__name__}: {exc}")
                try:
                    _sse_event(self, {"ev": "error",
                                       "error": msg("chat-llm-fail", lang,
                                                    err=f"{type(exc).__name__}: {exc}")})
                except (BrokenPipeError, ConnectionResetError):
                    pass
            return
        if u.path == "/api/chat/apply":
            if body.get("confirm") is not True:
                self._send(400, {"ok": False, "error": msg("http-confirm-missing", lang)})
                return
            self._send(200, apply_proposal(str(body.get("proposal_id") or ""), lang))
            return
        self._send(404, {"ok": False, "error": msg("http-path", lang)})


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

def main() -> int:
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    CHAT_DIR.mkdir(parents=True, exist_ok=True)
    LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    pm, _ = port_map()
    if APP_PORT in pm:
        occ = pm[APP_PORT]
        log("ERROR", f"Port {APP_PORT} occupied by PID {occ.get('pid')} ({occ.get('proc')}) — aborting")
        return 1
    log("START", f"Gufo Control {APP_VERSION} on http://{APP_HOST}:{APP_PORT} (PID {os.getpid()})")
    for key, ttl, fn in (("versions", 600, collect_versions),
                          ("models", 300, collect_models_gufo),
                          ("extensions", 60, collect_extensions),
                          ("releases", 1800, collect_releases),
                          ("disk", 600, scan_disk),
                          ("discovered_units", 60, list_units_gufo)):
        cached(key, ttl, fn)
    threading.Thread(target=health_prober, daemon=True, name="health-prober").start()
    srv = ThreadingHTTPServer((APP_HOST, APP_PORT), Handler)
    srv.daemon_threads = True
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("STOP", "KeyboardInterrupt")
    finally:
        srv.server_close()
        log("STOP", f"Gufo Control stopped (PID {os.getpid()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())