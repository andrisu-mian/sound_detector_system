# Audio Streamer — Multiplateforme

Client Python qui capture le son système + micro via **FFmpeg** et le stream
en PCM s16le vers un backend **NestJS / Socket.IO**.

---

## Différences Linux vs Windows

| | Linux | Windows |
|---|---|---|
| Backend FFmpeg système | `-f pulse` (PulseAudio) | `-f wasapi -loopback 1` |
| Backend FFmpeg micro | `-f pulse` | `-f dshow` (DirectShow) |
| Lister les devices | `pactl list short sources` | `ffmpeg -list_devices true -f dshow -i dummy` |
| Nom des sources système | `*.monitor` | Nom du device ex: `"Speakers (Realtek)"` |
| Nom des micros | `alsa_input.xxx` | `"Microphone (Realtek Audio)"` |
| Config sauvegardée | à côté de l'exe | `%APPDATA%\AudioStreamer\config.json` |

L'UI détecte automatiquement la plateforme et adapte les commandes FFmpeg.
Le bouton **↺ DÉTECTER DEVICES** remplit les listes déroulantes automatiquement.

---

## Prérequis

### Linux
```bash
sudo apt install ffmpeg pulseaudio-utils   # pactl pour lister les sources
```

### Windows
- Télécharger FFmpeg : https://ffmpeg.org/download.html → ajouter au PATH
- Ou embarquer ffmpeg dans l'exe via `FFMPEG_PATH` (voir section compilation)

---

## Lancer en développement

```bash
python3 -m venv .venv

# Linux
source .venv/bin/activate

# Windows
.venv\Scripts\activate

pip install -r requirements.txt
python main.py
```

---

## Compiler en .exe (Windows)

> PyInstaller génère un exécutable pour la plateforme **courante**.
> Pour un `.exe` Windows il faut compiler **sous Windows** (VM, CI, etc.)

### Méthode 1 — Sans ffmpeg embarqué (ffmpeg requis dans le PATH cible)

```bat
pip install pyinstaller
pyinstaller audio_streamer.spec
```

→ `dist\AudioStreamer.exe`

### Méthode 2 — Avec ffmpeg embarqué (tout-en-un, recommandé)

```bat
set FFMPEG_PATH=C:\chemin\vers\ffmpeg.exe
pyinstaller audio_streamer.spec
```

→ `dist\AudioStreamer.exe` (include ffmpeg, ~80 Mo)

### Méthode 3 — GitHub Actions (cross-compile depuis Linux)

Créer `.github/workflows/build.yml` :

```yaml
name: Build Windows exe

on:
  push:
    branches: [main]

jobs:
  build-windows:
    runs-on: windows-latest
    steps:
      - uses: actions/checkout@v4

      - uses: actions/setup-python@v5
        with:
          python-version: "3.11"

      - name: Install FFmpeg
        run: choco install ffmpeg -y

      - name: Install deps
        run: pip install -r requirements.txt pyinstaller

      - name: Build exe (with embedded ffmpeg)
        run: |
          $ffmpeg = (Get-Command ffmpeg).Source
          $env:FFMPEG_PATH = $ffmpeg
          pyinstaller audio_streamer.spec
        shell: pwsh

      - name: Upload artifact
        uses: actions/upload-artifact@v4
        with:
          name: AudioStreamer-Windows
          path: dist\AudioStreamer.exe
```

---

## Compiler pour Linux (binaire)

```bash
pip install pyinstaller
pyinstaller audio_streamer.spec
```

→ `dist/AudioStreamer` (ELF, dépend de ffmpeg dans le PATH)

---

## Lister les devices manuellement

### Linux
```bash
pactl list short sources
# Sources *.monitor  → son système
# Autres             → microphones
```

### Windows (PowerShell)
```powershell
# Micros (DirectShow)
ffmpeg -list_devices true -f dshow -i dummy 2>&1

# Son système (WASAPI)
ffmpeg -list_devices true -f wasapi -i dummy 2>&1
```

---

## Troubleshooting

| Symptôme | Cause probable | Solution |
|---|---|---|
| "ffmpeg introuvable" | ffmpeg absent du PATH | Installer ffmpeg ou utiliser `FFMPEG_PATH` |
| Liste devices vide sous Windows | dshow ou wasapi non dispo | Vérifier drivers audio |
| Stream silencieux sous Linux | Mauvaise source monitor | `pactl list short sources` → chercher `*.monitor` |
| Loopback vide sous Windows | WASAPI loopback désactivé | Activer dans Paramètres son → Propriétés du périphérique |
| Socket.IO ne se connecte pas | URL incorrecte ou serveur éteint | Vérifier l'URL et le backend NestJS |


## flux de données actuel
test_devices
    ├── ws://:3001/system → process_system_audio()
    │       ├── FfmpegEncoder "system" → system.mp3
    │       └── RealtimeMixer.push_system()
    │                       │
    └── ws://:3001/mic   → process_mic_audio()
            ├── FfmpegEncoder "mic"    → audio.mp3
            └── RealtimeMixer.push_mic()
                            │
                     mix int16 (clamp)
                            │
                    PipecatForwarder
                            │
              ws://localhost:7861/ws-monitor  →  voice-orchestrator
              (UNIDIRECTIONNEL — aucun retour)

