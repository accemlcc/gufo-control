# Gufo Control

Schlanke lokale Web-Oberfläche (`http://127.0.0.1:8788`) zur Steuerung eines [Gufo](https://github.com/gufo-org/gufo)-Serve-Stacks unter Linux (`systemd --user`) — gebaut mit **Python-Stdlib + PyYAML** und reinem HTML/JS, ohne Node, ohne Docker und ohne Build-Schritt.

![Gufo Control — Dashboard](screenshot-en.png)

*English version: [README.md](README.md)*

---

## Funktionen

- **Service-Dashboard (`systemd --user`):** Live-Status, Port, PID, RSS-Speicher, `/health`-Probe sowie Load-/Unload-Buttons für konfigurierte Dienste und **automatisch erkannte Gufo-Store-Modelle** (LLM, Bild, Embeddings, TTS, ASR, Rerank, Video, Decision) plus Read-Only-Überwachung für Begleit-Services.
- **Parallele Modality-Slots + OOM-Schutz:** Per `gufo model install` installierte Modelle erscheinen automatisch mit eigenen Modality-Ports (`:8101` LLM, `:8094` Bild, `:8095` Embedding, `:8096` TTS, `:8097` ASR, `:8098` Rerank, `:8099` Video, `:8100` Decision), sodass z. B. TTS, ASR und Embeddings **parallel** zu LLM oder Bildserver laufen können — jeder Start bleibt durch den swap-bewussten RAM-Headroom-Check (`verfügbarer RAM + SSD-Swap − Reserve − Sicherheitsfaktor`; harte Blocks nur bei `resources.strict: true`) und Port-Prüfung abgesichert.
- **Dry-Run → Bestätigen → Verifizieren:** Vor jeder Aktion zeigt ein Preflight-Dialog exakte Kommandos, freien RAM-Headroom (verfügbarer RAM + Swap − Reserve − Sicherheitsfaktor), aktive Units, die ein Skript stoppen würde (mit expliziten Checkboxen), sowie Hinweise.
- **Modelle & Plattenübersicht:** Zeigt `gufo model list` (mit Ein-Klick-Installation) und scannt lokale Modellordner inkl. Größenangabe.
- **Extensions-Manager:** Listet eingebaute, installierte und Registry-Extensions (`gufo extension list`) mit Ein-Klick-Install und Update gegen das Gufo-SDK.
- **Gufo-Update-Prüfung:** Prüft neue Releases von `gufo-org/gufo` auf GitHub, zeigt lokale `gufo`-Binaries und führt auf Wunsch ein sauberes `git` + `nix build`-Update nach expliziter Bestätigung aus.
- **Live-Logs & Job-Verlauf:** `control.log`, Service-Logs und vollständige Job-Logs direkt im Browser.
- **Zweisprachiges UI (EN / DE):** Standardmäßig Englisch mit Umschalter im Header (`localStorage`); Server-Meldungen folgen dem `X-Gufo-Lang`-Header.

---

## Voraussetzungen

- **Linux** mit aktiver `systemd --user`-Session (`systemctl --user`, `systemd-run`)
- **Python 3.10+** und **PyYAML**
  - Debian / Ubuntu: `sudo apt install python3-yaml`
  - Fedora: `sudo dnf install python3-pyyaml`
  - Arch: `sudo pacman -S python-yaml`
  - pip: `python3 -m pip install --user pyyaml`
- **`gufo`** installiert (entweder im `PATH`, unter `~/.local/state/gufo-<version>/bin/gufo` oder in `config.yaml` eingetragen)
- **`iproute2`** (`ss`) und **`curl`**
- *Optional:* `rocm-smi` (für AMD-GPU-VRAM-%-Anzeige), `nix` + lokaler `gufo`-Git-Checkout (für den eingebauten Updater), Gufo-SDK (für `extension install/update`)

---

## Schnellstart

```bash
# 1. Repository klonen
git clone https://github.com/accemlcc/gufo-control.git ~/gufo-control
cd ~/gufo-control

# 2. Geführten Installer starten (Erststart-Assistent: System- & Port-Scan,
#    optionales Starter-Modell inkling-2-mini / qwen4, optionale Desktop-
#    Menüverknüpfung, systemd-User-Service & Helper-Chat-Einführung)
./install.sh
```

> **Tipp:** Ein erneutes `./install.sh` ist schnell und idempotent (überspringt den Assistenten, sobald `config.yaml` existiert, und startet bei laufenden Jobs nicht neu). Mit `./install.sh --wizard` lässt sich der Assistent jederzeit erneut starten, mit `./install.sh --non-interactive` komplett ohne Rückfragen.

Danach **http://127.0.0.1:8788** im Browser öffnen (oder **http://127.0.0.1:8788/?tab=chat&welcome=1** für die Helper-Chat-Einführung).

Für eigene Modelle oder vorhandene Serve-Skripte einfach `~/gufo-control/config.yaml` anpassen und neu starten:

```bash
systemctl --user restart gufo-control.service
```

---

## Konfiguration (`config.yaml`)

`config.yaml` ist bewusst in `.gitignore`, damit lokale Pfade bei `git pull` keine Konflikte verursachen. Vorlage ist [config.example.yaml](config.example.yaml) (wird von `./install.sh` beim ersten Start automatisch kopiert).

### Abschnitt `gufo:`

| Schlüssel | Beschreibung |
|---|---|
| `bin_release` | Pfad zum `gufo`-Binary. Leer lassen für automatische Erkennung über `PATH` oder `~/.local/state/gufo-*/bin/gufo`. |
| `sdk_dir` *(optional)* | Pfad zu `<sdk-prefix>/lib/gufo/sdk` für `gufo extension install/update` (wird sonst automatisch gesucht). |
| `checkout` | Optionaler lokaler Git-Klon von `gufo-org/gufo` (nur für den eingebauten Updater nötig). |
| `models_dir` | Gufo-Modell-Store (Standard `~/.local/share/gufo/models`). |
| `manual_models_dir` | Optionaler Ordner für manuell geladene GGUF-/Diffusers-Modelle (erscheint in der Platten-Tabelle). |

### Abschnitt `managed:` & `auto_managed:` (Store-Erkennung)

Explizite Einträge unter `managed:` haben immer Vorrang (eigene Skripte, Flags oder gemessene RAM-Werte). Zusätzlich werden bei `auto_managed.enabled: true` (Standard) alle im Gufo-Store installierten Modelle (`~/.local/share/gufo/models/installed.json`), die noch nicht unter `managed:` stehen, automatisch als parallele `kind: direct`-Units auf dem passenden Modality-Port eingeblendet (`script_stops: []`, inkl. OOM-Prüfung). Unter `managed:` gibt es zwei Modi:

1. **`kind: direct` (ohne eigene Startskripte):** Gufo Control startet `gufo serve ...` direkt über `systemd-run --user`.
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
2. **`kind: script` (bestehende Serve-Skripte weiterverwenden):** Gufo Control ruft dein vorhandenes Skript auf und überwacht die gestartete systemd-Unit.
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
   - `script_stops`: Units, die dein Skript beim Start beendet. Ist eine davon aktiv, verlangt Gufo Control vorab eine explizite Checkbox-Bestätigung.
   - `resident_gib` + `resident_estimated`: Basis für den RAM-Headroom-Guard (`gemessen`: `resident + reserve_gib`; `geschätzt`: `resident * headroom_factor + reserve_gib`, gegen verfügbaren RAM + SSD-Swap geprüft — `resources.swap_headroom: true` per Default; hart blockiert nur bei `resources.strict: true`).

### Abschnitt `readonly:`

Units unter `readonly:` (sowie automatisch entdeckte `gufo*.service`-Units) erscheinen mit Status, Speicher und `/health`-Anzeige, aber ohne Start/Stop-Buttons.

---

## Sicherheitsmodell

- **Nur Loopback (`127.0.0.1`):** Es gibt keine eingebaute Authentifizierung. Nicht an `0.0.0.0` binden und nicht ohne vorgeschaltete Auth über einen Reverse-Proxy freigeben.
- **DNS-Rebinding- & CSRF-Schutz:** Jeder Request prüft `Host` und `Origin` strikt gegen Loopback (`127.0.0.1`, `localhost`, `[::1]`) auf dem App-Port; `POST`-Endpunkte verlangen `Content-Type: application/json`.
- **Serverseitige Re-Validierung:** `POST /api/action` verlangt `confirm: true`, führt den gesamten Preflight erneut aus, prüft alle nötigen `script_stops`-Bestätigungen, lehnt unbekannte Ziele ab und tötet niemals fremde Prozesse auf belegten Ports.
- **Whitelist im Log-Viewer:** `/api/log` liest ausschließlich `control.log`, Job-Logs der Session sowie Logs konfigurierter oder erkannter `gufo*`-Units.

---

## Betrieb & Deinstallation

```bash
# Status & Live-Logs
systemctl --user status gufo-control.service
journalctl --user -u gufo-control.service -f

# Stoppen / Neustarten
systemctl --user stop gufo-control.service
systemctl --user restart gufo-control.service

# Direkt im Vordergrund starten (ohne systemd)
python3 ~/gufo-control/app.py

# systemd-Unit entfernen (config.yaml und Logs bleiben erhalten)
~/gufo-control/install.sh --uninstall
```

---

## Dateien

```text
app.py                          HTTP-Server (Stdlib + PyYAML), Preflight-Guards, Async-Jobs
static/index.html               Single-Page Vanilla-JS-UI (EN / DE)
config.example.yaml             Beispiel-Konfiguration
install.sh                      Idempotenter systemd-Installer (inkl. --uninstall)
gufo-control.service.template   systemd-User-Unit-Vorlage
README.md / README.de.md        Dokumentation (Englisch / Deutsch)
```

## Helper-Chat

Tab **Chat**: LLM-Assistent, der den Stack in- und auswendig kennt. Tools nur
lesend (Live-Status, Dry-Run, config.yaml, verwaltete Serve-Skripte, Logs,
Modelle, Extensions sowie Hugging-Face-Modellkarten- & `config.json`-Abruf per
`gufo_hf_model`, um natives Kontextfenster, YaRN und Sampling-Empfehlungen zu
prüfen); Config-/Skript-Änderungen existieren nur als Vorschläge (Diff →
Bestätigung im UI → YAML/Bash-Syntaxprüfung → Backup mit Zeitstempel;
config.yaml wird hot-reloadet). Der Helper startet/stoppt keine Units selbst — das bleibt beim
bestehenden Dry-Run → Confirm → Acknowledge. Endpunkte (OpenAI-kompatibel,
erster erreichbarer gewinnt) unter `helper:` in `config.yaml`: erst lokales
`gufo serve` (:8101), dann externer Fallback. Sessions persistent als JSONL
unter `~/gufo-control/chat/` (git-ignored).

## Lizenz

MIT — siehe [LICENSE](LICENSE).
