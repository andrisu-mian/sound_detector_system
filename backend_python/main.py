"""
backend_python — Équivalent Python du backend NestJS
======================================================
Reçoit les flux audio PCM bruts depuis test_devices via WebSocket,
les encode en MP3 via FFmpeg, fusionne system.mp3 + audio.mp3 → combined.mp3,
et forward les chunks en temps réel vers le voice-orchestrator (Pipecat)
si PIPECAT_MONITOR_URL est défini.

Endpoints WebSocket :
  ws://<host>:<port>/system  — son système (loopback WASAPI)
  ws://<host>:<port>/mic     — microphone

Variables d'environnement (.env) :
  PORT               = 3000         (port HTTP/WS)
  FFMPEG_PATH        = chemin vers ffmpeg.exe (optionnel)
  OUTPUT_DIR         = répertoire de sortie  (défaut: ./outputs)
  PIPECAT_MONITOR_URL= ws://host:port        (optionnel, sans /ws-monitor)
"""

import logging
import os
from contextlib import asynccontextmanager

import uvicorn
from dotenv import load_dotenv
from fastapi import FastAPI

from audio_service import AudioService
from audio_router import create_audio_router

# ─── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("backend_python")

# ─── Config ───────────────────────────────────────────────────────────────────
load_dotenv()

PORT        = int(os.getenv("PORT", "3000"))
FFMPEG_PATH = os.getenv("FFMPEG_PATH", "")
OUTPUT_DIR  = os.getenv("OUTPUT_DIR", "./outputs")
PIPECAT_URL = os.getenv("PIPECAT_MONITOR_URL", "")

# ─── Application ──────────────────────────────────────────────────────────────

def create_app() -> FastAPI:

    audio_service = AudioService(
        ffmpeg_path=FFMPEG_PATH,
        output_dir=OUTPUT_DIR,
        pipecat_monitor_url=PIPECAT_URL,
    )

    # ── Lifespan (startup / shutdown) — remplace @app.on_event déprécié ───────
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await audio_service.startup()
        yield
        await audio_service.shutdown()

    app = FastAPI(title="Audio Backend Python", version="1.0.0", lifespan=lifespan)

    # Enregistre les routes WebSocket /system et /mic
    app.include_router(create_audio_router(audio_service))

    @app.get("/health")
    def health():
        return {"status": "ok"}

    return app


if __name__ == "__main__":
    logger.info(f"Démarrage backend_python sur le port {PORT}")
    app = create_app()
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
