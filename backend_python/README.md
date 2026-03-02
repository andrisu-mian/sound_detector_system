# Backend Python — Audio Receiver

Équivalent Python du backend NestJS (`backend/`). Reçoit les flux audio PCM depuis `test_devices`, les encode en MP3, fusionne les deux pistes, et forward optionnellement vers Pipecat.

## Architecture

```
test_devices (main.py)
    │
    ├── ws://backend:3000/system  →  PCM s16le (son système/loopback WASAPI)
    └── ws://backend:3000/mic     →  PCM s16le (microphone)
                    │
             backend_python
                    │
          ┌─────────┴──────────┐
          │   FFmpegEncoder    │
          │  system → system.mp3
          │  mic    → audio.mp3
          │  merge  → combined.mp3
          └─────────┬──────────┘
                    │ (optionnel)
          ┌─────────▼──────────┐
          │  PipecatForwarder  │
          │  ws://localhost:7861/ws-monitor
          └────────────────────┘
```

## Installation

```bash
cd backend_python

# Créer un environnement virtuel
python -m venv .venv
.venv\Scripts\activate        # Windows
# source .venv/bin/activate   # Linux/macOS

# Installer les dépendances
pip install -r requirements.txt
```

## Configuration (.env)

| Variable              | Défaut           | Description                              |
|-----------------------|------------------|------------------------------------------|
| `PORT`                | `3000`           | Port HTTP/WebSocket                      |
| `FFMPEG_PATH`         | *(PATH système)* | Chemin vers `ffmpeg.exe`                 |
| `OUTPUT_DIR`          | `./outputs`      | Répertoire des fichiers MP3              |
| `PIPECAT_MONITOR_URL` | *(désactivé)*    | `ws://host:port` du voice-orchestrator   |

## Lancement

```bash
python main.py
```

Le serveur démarre sur `http://0.0.0.0:3000`.

## Endpoints

| Endpoint            | Protocole | Description                          |
|---------------------|-----------|--------------------------------------|
| `ws://.../system`   | WebSocket | Reçoit PCM système (loopback WASAPI) |
| `ws://.../mic`      | WebSocket | Reçoit PCM microphone                |
| `GET /health`       | HTTP      | Health check                         |

## Format audio attendu

PCM brut (identique au NestJS backend) :
- Format : `s16le` (signed 16-bit little-endian)
- Fréquence : 16 000 Hz
- Canaux : 1 (mono)

## Fichiers produits

| Fichier              | Description                              |
|----------------------|------------------------------------------|
| `outputs/system.mp3` | Son système encodé en MP3                |
| `outputs/audio.mp3`  | Microphone encodé en MP3 (boost ×5)      |
| `outputs/combined.mp3`| Mix des deux pistes (amix 1:1)          |

## Connexion depuis test_devices

Dans `test_devices/.env`, pointer l'URL vers ce backend :

```env
SERVER_URL=http://127.0.0.1:3000
```

Le client `main.py` de `test_devices` se connecte automatiquement à `/system` et `/mic`.
