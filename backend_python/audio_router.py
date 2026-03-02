"""
audio_router.py — Équivalent Python d'audio.gateway.ts (NestJS)
================================================================

Expose deux endpoints WebSocket natifs (RFC-6455) :
  ws://<host>:<port>/system  — son système
  ws://<host>:<port>/mic     — microphone

Chaque endpoint :
  - Gère plusieurs clients simultanés
  - Lance la session d'encodage dès le 1er client connecté
  - Finalise la session (flush + close ffmpeg) quand le dernier client quitte
  - Passe chaque frame binaire reçue à AudioService
"""

import logging
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from audio_service import AudioService

logger = logging.getLogger("AudioRouter")


def create_audio_router(audio_service: AudioService) -> APIRouter:
    router = APIRouter()

    # ─── /system Endpoint ─────────────────────────────────────────────────────

    @router.websocket("/system")
    async def ws_system(websocket: WebSocket):
        """
        Endpoint WebSocket : ws://<host>:<port>/system
        Accepte du PCM s16le binaire (son système / loopback WASAPI).
        """
        await websocket.accept()
        audio_service.on_system_connect()
        logger.info("[/system] Client accepté")

        try:
            while True:
                # Attend un frame binaire pur (pas de texte)
                data = await websocket.receive_bytes()
                if data:
                    audio_service.process_system_audio(data)
        except WebSocketDisconnect:
            logger.info("[/system] Client déconnecté")
        except Exception as exc:
            logger.error(f"[/system] Erreur WebSocket : {exc}")
        finally:
            audio_service.on_system_disconnect()

    # ─── /mic Endpoint ────────────────────────────────────────────────────────

    @router.websocket("/mic")
    async def ws_mic(websocket: WebSocket):
        """
        Endpoint WebSocket : ws://<host>:<port>/mic
        Accepte du PCM s16le binaire (microphone via dshow/pulse).
        """
        await websocket.accept()
        audio_service.on_mic_connect()
        logger.info("[/mic] Client accepté")

        try:
            while True:
                data = await websocket.receive_bytes()
                if data:
                    audio_service.process_mic_audio(data)
        except WebSocketDisconnect:
            logger.info("[/mic] Client déconnecté")
        except Exception as exc:
            logger.error(f"[/mic] Erreur WebSocket : {exc}")
        finally:
            audio_service.on_mic_disconnect()

    return router
