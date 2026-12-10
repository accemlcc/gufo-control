# Gufo Control

Lokale Web-App (127.0.0.1:8788) für Start/Stop/Status des gufo-Serve-Stacks auf M1
(Strix Halo, gfx1151). Build: 2026-12-10. Team-Kontext: `/run/media/arnomatic/ssd_ext/opencode/team/`.

Sprache: UI EN (Default) + DE-Schalter im Header; Server-Meldungen folgen dem
`X-Gufo-Lang`-Header (MSG-Tabelle in `app.py`). Config.yaml + Job-Logs englisch.
Diese Datei ist die deutsche Fassung; englisch: `README.md`.

## Installation / Betrieb

```sh
cd ~/gufo-control && ./install.sh          # Unit installieren + starten (idempotent)
# Stoppen:   systemctl --user stop gufo-control.service
# Deaktivieren: systemctl --user disable gufo-control.service
# Logs:      journalctl --user -u gufo-control -f
# Aktionen:  ~/gufo-control/control.log    Job-Logs: ~/gufo-control/jobs/
```

UI: http://127.0.0.1:8788 — Status-Karten, Load/Unload-Buttons, Modell-/Extensions-Listen,
Update-Karte, Log-Pane. Polling 3 s.

## Architektur-Entscheidungen (und warum)

1. **Python 3.14, nur Stdlib + PyYAML (systemweit vorhanden).** Kein FastAPI/Flask:
   das System-Python hat keine pip-Pakete, Python-3.14-Wheels sind ein Risiko, und
   Null-Abhängigkeiten = kein Build-Schritt, funktioniert auch bei PyPI-Ausfall.
   (`import fastapi`/`flask` schlugen am 2026-12-10 fehl; `pyyaml` ok.)
2. **Bestehende Serve-Skripte sind Single Source of Truth.** Die App ruft
   `~/serve-*-m1.sh` (Muster, am 2026-12-10 gelesen und verifiziert) auf und verwaltet
   die daraus entstehenden `systemd-run`-Units via `systemctl --user`. Nur wo kein
   Skript existiert (EmbeddingGemma-Test), baut die App systemd-run selbst — exakt
   nach Muster der Skripte. Begründung: Team-Konvention `skills/model-backends`
   ("Skript-Ordner = SotT, keine Logik duplizieren"); vermeidet Divergenz zwischen
   App und den manuell gepflegten Skripten.
3. **Aktionen: Dry-Run → explizite Bestätigung → Ausführung → Verifikation.**
   `/api/dryrun` zeigt exakt was passiert, inkl. der Stop-Block-Nebeneffekte der
   Skripte (welche aktiven Units gestoppt werden — dynamisch belegt, nicht geraten)
   und Entry-Notizen (z.B. Hermes-Default bei ling32). `/api/action` verlangt
   `confirm:true` + Acknowledgment für jede aktive Unit, die das Skript stoppen
   würde, und validiert server-seitig erneut. Idempotent: aktive Unit → No-Op;
   belegter Port → Ablehnung (App tötet keine Prozesse); pro Ziel max. ein Job.
   Headroom-Guard vor Load: `MemAvailable` + `rocm-smi` VRAM-% + pro Modell
   gemessene/abgeleitete Resident-Werte; erforderlich = Resident × 1.2 + 8 GiB
   Reserve; bei Mangel Ablehnung mit Zahlen + Tipp ("aktive Units zuerst entladen").
   Seit 2026-12-10 zusätzlich physikalische Grenzwert-Logik: Resident > MemTotal −
   Reserve → Ablehnung; Schätzung über der Grenze → Cap-Prüfung mit Hinweis
   (gufo verteilt Gewichte über GTT, maßgebend bleibt MemAvailable beim Start).
4. **Updates: GitHub-Releases-API + host-konformer Install-Pfad.** Quelle
   `github.com/gufo-org/gufo` (git-Remote im Checkout ~/work/gufo; Releases-API live
   geprüft). Install nur nach Confirm-Click: `git fetch --tags` → `checkout <tag>`
   (verweigert bei dirty Checkout) → `nix build .#release` (Cachix gufo.cachix.org,
   in flake.nix verdrahtet) → Symlink `~/.local/state/gufo-<ver>` (Host-Muster seit
   04.12.) → `--version`-Verifikation. Offizieller Alternative (`nix profile install
   github:gufo-org/gufo#release`, docs/install.md) nicht genutzt, weil der Host
   bisher keine nix-Profile nutzt (`nix profile list` leer) und die State-Symlink-
   Konvention etabliert ist. Extensions: `gufo extension list/update` (Registry
   github.com/gufo-org/gufo-extension, 27 Einträge).
5. **Eine Seite, Vanilla-JS, Polling 3 s.** Kein React/npm. Alle Aktionen und Fehler
   landen in `control.log` + Journal; Fehler werden im UI-Banner gezeigt, nicht
   verschluckt. Bindung nur 127.0.0.1 (kein Remote-Zugriff, daher keine Auth).

**ling32:** im ersten Build read-only (Briefing-Constraint "nicht versehentlich
anfassen"); auf expliziten Wunsch (Mike, 2026-12-10) als verwaltbar umgestellt —
Load/Unload nur mit Confirm, Unload-Dry-Run warnt, dass der Hermes-Default
("Ling 3.2 Air") dann auf einen toten Port zeigt.

## Belegte Fakten (2026-12-10, eigene Messungen)

| Sachverhalt | Beleg |
|---|---|
| gufo-Checkout ~/work/gufo: version.txt 0.40.0, HEAD c9edbdc = Release-Commit v0.40.0, main, sauber | `git -C ~/work/gufo …`, CHANGELOG.md |
| Neuestes Release v0.41.0 (2026-12-08); main-Tip 50cfab7 (10.12.) | GitHub-Releases-API, Commits-API |
| Aktive gufo-Binaries: build/ling32-release (gufo-ling32.service, :8101); gufo-0.40.0 = nix-store 37f2000; gufo-main-sdk = f816a9b | `/api/status`, `ps`, `readlink /proc/*/exe` |
| gufo-ling32 (vor Unload) aktiv, /health 200, RSS ~11.3 GiB, GTT-Belegung ~94 % × 120 GiB ≈ 113 GiB; RAM frei damals 11.8 GiB | `curl :8101/health`, `free -g`, `rocm-smi`, sysfs `mem_info_gtt_total` |
| gufo.service (Qwen3.8 Flash Next 0.34.0, podman) FAILED | `systemctl --user list-units` |
| gufo-image-studio aktiv :8787 (keine /health-Antwort → 404); hermes-gateway aktiv; Hermes model.default = "Ling 3.2 Air" | `systemctl`, `curl`, `hermes config get` |
| `gufo model list`: 13 Modelle; qwen4-35b-a3b-q4 + qwen-image-2.1-turbo installiert | `~/.local/state/gufo-0.40.0/bin/gufo model list` |
| `gufo extension list`: 39 Zeilen; flint 0.5.0 "[installed, needs update]" | dito `extension list` |
| FLUX.2-klein-4B resident 15224 MiB (gemessen im Lauf vom 10.12. 08:57) | `~/gufo-flux-klein.log` |
| Krea-2-Lustify-v10: Symlink-Layout auf Krea-2-Turbo (du 20 KB) | `ls -la`, `du` |
| Port 8788 frei; 8094–8099 frei | `ss -tln` |

## Test-Evidenz (2026-12-10, diese Sitzung)

- **Guard-Ablehnung:** `load flux-klein-4b` → blocking: Headroom (11.8 GiB frei vs
  ~26 GiB erforderlich, Resident 15 GiB gemessen) + Ack nötig für gufo-ling32
  (aktiv). `load qwen4-35b` → zusätzlich Port 8101 belegt durch PID 1538137 (gufo).
- **Ling32-Unload + Flux-Start (auf expliziten Wunsch):** `unload ling32` → done,
  Port 8101 frei, RAM frei 12 → 108 GiB; danach `load flux-klein-4b` → ready,
  /health 200, /v1/models → "FLUX.2-klein-4B". Hermes-Default bleibt "Ling 3.2 Air"
  → Sarah-LLM bis Reload offline (im Dry-Run sichtbar gewarnt).
- **Install:** `install_model embeddinggemma-2` → rc=0, 1.53 GB in 22 s (69 MB/s).
- **Load/Unload Zyklus:** `load embeddinggemma2` → ready ~3 s, /health 200,
  Embedding-Request 768 dims; `unload` → Port 8095 frei; zweiter Unload →
  done + No-op-Warnung.
- **Fehlerpfade:** ohne `confirm` → 400; unbekanntes Ziel (`../../etc`) → blocking
  "unknown"; read-only-Unload (gufo-image-studio u.a.) → blocking.
- **UI:** Screenshot `test-screenshot.png` (vollständige Seite, alle Sektionen).
- **Guard-Kalibrierung (10.12., nach User-Report):** ling32-Resident stand auf 113 GiB (rocm-smi-Proxy
  94 % × 120 GiB GTT) → Load wurde bei 108 GiB frei blockiert, obwohl das Modell exakt damit lief.
  Neu gemessen via MemAvailable-Delta beim Unload (11.8 → 108.3 GiB = 96.5 GiB freigegeben) →
  `config.yaml: 97 GiB, resident_estimated: false`. Formel: gemessen → ×1.0 + Reserve 8 GiB,
  geschätzt → ×1.2 + 8 GiB (Clamp an physikalischer Grenze). Der Tipp „zuerst aktive Units entladen"
  erscheint nur noch, wenn aktive Units existieren; sonst ehrliche Meldung „passt selbst auf leeren
  Stack nicht". Margin < 12 GiB → Knappheits-Warnung (KV-Cache bis 256K). Verifikation: Dry-Run ok
  (Margin 3.0 GiB gemeldet), Load → /health 200, /v1/models „Ling 3.2 Air", RAM frei 20 GiB.
- **Extensions-Scanner-Fix (10.12., nach User-Report):** `gufo extension list` mischt drei Gruppen
  (built-in `[built-in]`, installiert `[installed, …]`, registry-verfügbar mit nackter Version).
  Der Scanner markierte jede Zeile mit nackter Version als installiert → UI zeigte ~20 Registry-Einträge
  als installiert. Ground-Truth: `~/.local/share/gufo/extensions/installed.json` enthält nur flint 0.5.0
  (Quelle ~/work/flint-gufo-extension); gufo list hat genau eine `[installed`-Zeile. Scanner jetzt
  installiert = nur `[installed…`; neue Zeilen-Kategorie „verfügbar vX" (grau) für Registry;
  Update-Button bleibt nur bei `[installed, needs update]` (flint).
  Nachzugeloggt (gleicher Bug-Klasse): built-in-Marker kommt auch als `[built-in; X.Y.Z available]`
  vor (kolibri-Build) — Substring-Check `"[built-in]"` verfehlte das; jetzt `startswith("[built-in")`.
  kolibri1 korrekt: built-in 0.1.0 im Build-Binary + Hinweis „neuere 0.1.1 verfügbar" aus dem Registry.
- **Update-Karte/Binaries (10.12., nach User-Report):** alle gufo-Binaries melden nur
  `gufo version development (<commit>)` — Release-Version steht nur im State-Verzeichnisnamen
  und in `version.txt`. Tabelle zeigt jetzt `ver_label` (z.B. `0.40.0 · dev (37f2000)` für
  state-Binaries, `dev (f816a9b)` für SDK-Builds; roher --version-Output im Tooltip) und
  `in_use_by` zusätzlich aus den `GUFO_BIN=`-Referenzen der managed Serve-Skripte (vorher nur
  laufende Prozesse → alles „–"). Beleg: gufo-0.40.0-Service-Units qwen4/qwen-image referenzieren
  das state-Binary, kolibri/flux/krea2/ling32 ihre Build-Binaries, flint gufo-main-sdk.
- **nix-PATH-Fix (10.12., nach User-Report):** die gufo-control-Unit hat `Environment=` leer,
  damit schlug `command -v nix` im Service fehl und blockierte das Update-Dialog mit
  „nix nicht im PATH" — obwohl nix installiert ist (`/nix/var/nix/profiles/default/bin/nix`,
  Determinate Nix 3.24.0; Beleg: hy4-Serve-Script läuft über /nix/store-Binaries, Login-Shell
  findet nix). Fix: `nix_path()` mit Kandidaten PATH → Default-Profil → ~/.nix-profile;
  Schritte-Text und Job nutzen den absoluten Pfad. Verifikation: Dry-Run `update_gufo` ok=true,
  Schritt 3 = `/nix/var/nix/profiles/default/bin/nix build …`. Der eigentliche Update-Run
  bleibt dem Bestätigen-Click vorbehalten (nix build: Minuten bis Stunden, Checkout wandert).
- **Extension-Install (10.12., auf User-Wunsch):** Button „Installieren" pro Registry-
  Extension. Test mit qwen3_embedding 0.1.0: App-Dry-Run ok=true (SDK-Zeile im
  Summary), Job `done rc=0` in ~10 s, `gufo extension list` → `[installed, ready]`,
  danach per CLI entfernt (Machine wieder im Ausgangszustand, nur flint installiert).
  Semantik laut gufo-Doku/.devops-nix: `GUFO_SDK_DIR` zeigt auf
  `<sdk-prefix>/lib/gufo/sdk`; State-Symlink `~/.local/state/gufo-0.41.0-sdk` angelegt,
  Helper `gufo_sdk_dir()` löst Config-Override → State-Symlink → /nix-store-Glob auf;
  ohne SDK Blocking `sdk-missing` statt kryptischem Build-Fehler. Zwei dabei gefundene
  Bugs: (1) Job-Env ersetzte die Umgebung komplett → PATH weg →
  „missing build tooling: Git"; jetzt `os.environ` + SDK gemerged. (2) Extensions-Cache
  300 s → 60 s, damit install/remove außerhalb der App nicht fünf Minuten spukhaft
  zurückgemeldet werden (No-op „bereits installiert" nach CLI-Remove).
- **gemma4-Install-Fail (10.12., User-Screenshot):** kein App-Fehler, sondern
  Upstream-Inkompatibilität: gufo 0.41.0 hat die Quant-Typen von `gufo::quant`
  nach `gufo::core` verschoben; gemma4 (Registry-Pin 0.2.0, „Built on Gufo
  0.35.0"; auch aktuelles Upstream-Release v0.2.2 vom 23.11.2026 nutzt weiterhin
  `gufo::quant::`) compilert deshalb gegen das 0.41.0-SDK mit
  „no member named 'QuantizedBlockElements' in namespace 'gufo::quant'".
  Ein 0.40.0-SDK mit Headern existiert nicht (State-Verzeichnis nur `bin/`) →
  auch der Fallback-Build ist unmöglich; Fix kann nur upstream kommen (neues
  gemma4-Release für 0.41). UI-Fix dabei: failed-Jobs zeigen jetzt die erste
  Compiler-Zeile direkt im Error-Feld + control.log statt nur Log-Tail.
- **DeepSeek-Review-Hardening (10.12.):** (1) `update_gufo` akzeptiert nur `latest`
  oder Tags aus der GitHub-Release-Liste (Blocking `bad-target` statt
  `git checkout ../../etc`); Job-IDs zusaetzlich gehasht. (2) Host/Origin-Guard
  (nur 127.0.0.1/localhost auf App-Port) + Content-Type-Pflicht `application/json`
  auf POST → Rebinding/CSRF-Simple-Request trifft 403/415 (per curl verifiziert).
  (3) Load-Monitoring: 5xx/keine Antwort = „startet noch" (Poll bis 200 oder
  Timeout), nur 4xx = ready-weak (Throwaway-Test: 503-Server → weiterpollen,
    danach 200 → ready).
  (4) install.sh idempotent (Port-Inhaber = eigene Unit → Hinweis; try-restart nur
  ohne laufenden Jobs (Guard liest `jobs_active` aus dem kompletten Job-Dict,
  nicht das 8er-Statusfenster; fail-closed bei unlesbarem Status),
  PID-Extraktion BRE→`grep -oE` nach DeepSeek-Review), `Documentation=` im Template auf `__BASE__`.
  (5) Extension-Version im UI escaped; stale Open-Points bereinigt. Hinweis:
  direkt nach Service-Start zeigt die erste(n) Statusantwort(en) health „–",
  bis der Health-Prober seinen ersten Lauf beendet (Zyklus 15 s); Units werden
  pro Status-Call live gebaut, health pro Call aus dem 120-s-Prober-Fenster.
- **i18n (10.12., auf User-Wunsch):** UI EN (Default) + DE-Schalter; Server-Meldungen
  via MSG-Tabelle per `X-Gufo-Lang`-Header; config.yaml + Job-Logs englisch;
  deutsche Fassung dieser README: `README.de.md`.
- **Log:** `control.log` enthält die komplette Sitzung inkl. zweier gefundener
  Bugs (systemd-run ohne bin-Präfix rc=1; Unload-No-op via `systemctl stop` rc=5)
  und deren Fixes.

## Offene Punkte

- **gufo-0.41.0 installiert + verifiziert** (10.12. 18:23); Extensions muessen pro
  Version neu gebaut werden — gemma4 wartet auf Upstream-Fix fuer gufo 0.41
  (siehe Test-Evidenz oben).
- **Sarah-LLM:** ling32 wieder aktiv mit /health 200 (Stand 10.12. 18:34).
- **krea2-lustify:** Modellpfad ist ein Symlink-Layout (du zeigt 20 KB) — Load zur
  Laufzeit ungetestet; Guard warnt sichtbar, gufo entscheidet zur Laufzeit.
- **gufo.service FAILED** (0.34.0/podman): bewusst nicht repariert (außerhalb Scope);
  UI zeigt failed + Hinweis auf `scripts/gufo.sh`.
- **gufo-image-studio** hat keinen /health-Endpoint (404) → UI zeigt Warnung statt
  grün; read-only.
- **Keine Auth** (Loopback-only). Falls die App je über einen Proxy exponiert wird,
  zuerst Auth nachrüsten.
- **TUI-Alternative** nicht gebaut (Task sagt "Buttons" → Web bevorzugt).
- **Resident-Schätzungen** für qwen4-35b/qwen-image/kolibri/flint sind Schätzungen
  (Disk-Größe + Puffer), keine Messungen — im UI als "geschätzt" markiert;
  ling32-Wert ist aus rocm-smi × GTT abgeleitet. Bei Bedarf nachmessen und
  config.yaml nachziehen.

## Dateien

```
~/gufo-control/app.py                     Server (stdlib), Preflight, Jobs, Status
~/gufo-control/config.yaml                Whitelist: Units ↔ Skripte ↔ Modelle ↔ Ports
~/gufo-control/static/index.html          UI (eine Seite)
~/gufo-control/gufo-control.service.template
~/gufo-control/install.sh                 Unit installieren + starten
~/gufo-control/control.log, jobs/         Aktionen + Job-Logs
~/gufo-control/test-screenshot.png        UI-Evidenz 2026-12-10 (Layout-Feinschliff)
~/gufo-control/README.de.md               deutsche Fassung dieser README
```