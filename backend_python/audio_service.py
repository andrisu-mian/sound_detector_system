"""
AudioService — Équivalent Python d'audio.service.ts (NestJS)
=============================================================

Fonctionnalités :
  - Reçoit des chunks PCM bruts (s16le, 16 kHz, mono) depuis /system et /mic
  - Forward le mix temps réel (mic + system) vers Pipecat /ws-monitor
  - Encode chaque flux en MP3 via FFmpeg (session-based)
  - Merge system.mp3 + audio.mp3 → combined.mp3 en fin de session
"""

import asyncio
import array
import logging
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import websockets
import websockets.exceptions

logger = logging.getLogger("AudioService")

SAMPLE_RATE  = 16_000
CHANNELS     = 1
BYTES_SAMPLE = 2              # int16 = 2 bytes
CHUNK_SIZE   = 4096           # bytes (identique à test_devices / backend NestJS)


# ─── Helpers ──────────────────────────────────────────────────────────────────

def _find_ffmpeg(ffmpeg_path: str) -> str:
    if ffmpeg_path and os.path.isfile(ffmpeg_path):
        return ffmpeg_path
    local = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "ffmpeg.exe" if sys.platform == "win32" else "ffmpeg",
    )
    if os.path.isfile(local):
        return local
    found = shutil.which("ffmpeg")
    return found or "ffmpeg"


# ─── Real-time PCM Mixer ──────────────────────────────────────────────────────

class RealtimeMixer:
    """
    Mixe en temps réel deux flux PCM s16le (mic + system) et forward
    le résultat vers le voice-orchestrator via WebSocket.

    Stratégie :
      - Chaque flux (mic / system) des données PCM dans sa propre queue bornée.
      - Un thread dédié (`_mix_loop`) tire un chunk de chaque queue, additionne
        les samples int16 avec saturation (clamp [-32768, 32767]), et envoie
        le résultat via `asyncio.run_coroutine_threadsafe` vers le forwader WS.
      - Si l'un des flux est silencieux (queue vide), on utilise des zéros
        pour ce côté afin de ne pas bloquer l'autre flux.
    """

    MAX_Q    = 60     # ~ 3 s de buffer à 50 chunks/s
    SILENCE  = bytes(CHUNK_SIZE)   # zéros → silence PCM

    def __init__(self, send_fn: Callable[[bytes], None]):
        self._send    = send_fn       # callable(bytes) — appel thread-safe
        self._q_sys   = queue.Queue(maxsize=self.MAX_Q)
        self._q_mic   = queue.Queue(maxsize=self.MAX_Q)
        self._running = False
        self._thread: Optional[threading.Thread] = None

    # Public ──────────────────────────────────────────────────────────────────

    def start(self):
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._mix_loop, daemon=True, name="mixer")
        self._thread.start()
        logger.info("[Mixer] Démarré")

    def stop(self):
        self._running = False
        # Débloquer les queues en envoyant des sentinels
        try: self._q_sys.put_nowait(None)
        except queue.Full: pass
        try: self._q_mic.put_nowait(None)
        except queue.Full: pass
        if self._thread:
            self._thread.join(timeout=2)
        logger.info("[Mixer] Arrêté")

    def push_system(self, chunk: bytes):
        self._push(self._q_sys, chunk)

    def push_mic(self, chunk: bytes):
        self._push(self._q_mic, chunk)

    # Private ─────────────────────────────────────────────────────────────────

    def _push(self, q: queue.Queue, chunk: bytes):
        if q.full():
            try: q.get_nowait()
            except queue.Empty: pass
        try: q.put_nowait(chunk)
        except queue.Full: pass

    def _mix_loop(self):
        """
        Tire un chunk de chaque queue à peu près au même rythme.
        Bloc maximum = 40 ms (soit 1 chunk à 16 kHz / 4096 bytes).
        """
        BLOCK_TIMEOUT = 0.04   # 40 ms

        while self._running:
            # ── Lire chunk système ────────────────────────────────────────────
            try:
                sys_chunk = self._q_sys.get(timeout=BLOCK_TIMEOUT)
                if sys_chunk is None:          # sentinel → arrêt
                    break
            except queue.Empty:
                sys_chunk = self.SILENCE

            # ── Lire chunk micro ──────────────────────────────────────────────
            try:
                mic_chunk = self._q_mic.get_nowait()
                if mic_chunk is None:
                    break
            except queue.Empty:
                mic_chunk = self.SILENCE

            # ── Aligner les longueurs ─────────────────────────────────────────
            # Les chunks peuvent différer légèrement en taille
            min_len = min(len(sys_chunk), len(mic_chunk))
            sys_chunk = sys_chunk[:min_len]
            mic_chunk  = mic_chunk[:min_len]

            if min_len == 0:
                continue

            # ── Mix : addition samples int16 avec saturation ──────────────────
            mixed = self._add_pcm(sys_chunk, mic_chunk)

            # ── Envoi vers voice-orchestrator ─────────────────────────────────
            try:
                self._send(mixed)
            except Exception as exc:
                logger.warning(f"[Mixer] Erreur send : {exc}")

    @staticmethod
    def _add_pcm(a: bytes, b: bytes) -> bytes:
        """Additionne deux buffers PCM int16 avec clamp [-32768, 32767]."""
        arr_a = array.array("h", a)   # signed short
        arr_b = array.array("h", b)
        result = array.array("h", (
            max(-32768, min(32767, x + y))
            for x, y in zip(arr_a, arr_b)
        ))
        return result.tobytes()


# ─── Pipecat WebSocket Forwarder ──────────────────────────────────────────────

class PipecatForwarder:
    """
    Connexion WebSocket sortante vers le voice-orchestrator /ws-monitor.
    Unidirectionnelle : on envoie des chunks PCM binaires, on ne lit rien.
    Auto-reconnect toutes les RECONNECT_DELAY secondes en cas d'échec.
    """

    RECONNECT_DELAY = 3.0

    def __init__(self, base_url: str, loop: asyncio.AbstractEventLoop):
        url = base_url.replace("http://", "ws://").replace("https://", "wss://")
        self._url       = f"{url}/ws-monitor"
        self._loop      = loop
        self._ws        = None
        self._running   = False
        self._connected = False
        self._ws_lock   = asyncio.Lock()

    def start(self):
        self._running = True
        asyncio.run_coroutine_threadsafe(self._connect_loop(), self._loop)

    async def _connect_loop(self):
        while self._running:
            try:
                logger.info(f"[Pipecat] Connexion à {self._url}…")
                async with websockets.connect(
                    self._url,
                    ping_interval=20,
                    ping_timeout=10,
                    close_timeout=5,
                ) as ws:
                    async with self._ws_lock:
                        self._ws        = ws
                        self._connected = True
                    logger.info("[Pipecat] Connecté au voice-orchestrator ✓")

                    # Maintient la connexion — ignore les messages entrants
                    while self._running:
                        try:
                            await asyncio.wait_for(ws.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            continue
                        except websockets.exceptions.ConnectionClosed:
                            break

            except Exception as exc:
                logger.warning(
                    f"[Pipecat] Connexion échouée : {exc}. "
                    f"Réessai dans {self.RECONNECT_DELAY} s…"
                )
            finally:
                async with self._ws_lock:
                    self._connected = False
                    self._ws        = None

            if self._running:
                await asyncio.sleep(self.RECONNECT_DELAY)

    def send(self, chunk: bytes):
        """Envoie un chunk PCM (thread-safe, fire-and-forget)."""
        if not self._connected:
            return
        ws = self._ws
        if ws is None:
            return
        asyncio.run_coroutine_threadsafe(ws.send(chunk), self._loop)

    def stop(self):
        self._running = False
        ws = self._ws
        if ws:
            asyncio.run_coroutine_threadsafe(ws.close(), self._loop)


# ─── FFmpeg pipe encoder ──────────────────────────────────────────────────────

class FfmpegEncoder:
    """
    Sous-processus FFmpeg qui lit du PCM s16le sur stdin → écrit MP3 sur disque.
    Thread-safe : write() peut être appelé depuis n'importe quel thread.
    """

    def __init__(
        self,
        label: str,
        output_path: str,
        ffmpeg_bin: str,
        volume_boost: float = 1.0,
        on_end: Optional[Callable] = None,
    ):
        self.label        = label
        self.output_path  = output_path
        self.ffmpeg_bin   = ffmpeg_bin
        self.volume_boost = volume_boost
        self.on_end       = on_end

        self._proc: Optional[subprocess.Popen] = None
        self._stdin_lock  = threading.Lock()
        self._running     = False
        self._ended       = threading.Event()

    def start(self) -> bool:
        if self._running:
            return True

        cmd = [
            self.ffmpeg_bin, "-y", "-loglevel", "error",
            "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", str(CHANNELS),
            "-i", "pipe:0",
            "-af", f"volume={self.volume_boost}",
            "-acodec", "libmp3lame", "-b:a", "128k",
            self.output_path,
        ]
        flags = 0x08000000 if sys.platform == "win32" else 0
        try:
            self._proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                creationflags=flags,
            )
        except FileNotFoundError:
            logger.error(f"[{self.label}] ffmpeg introuvable → {self.ffmpeg_bin}")
            return False
        except Exception as exc:
            logger.error(f"[{self.label}] spawn error : {exc}")
            return False

        self._running = True
        self._ended.clear()
        logger.info(f"[{self.label}] FFmpeg démarré → {self.output_path}  (pid={self._proc.pid})")
        threading.Thread(target=self._log_stderr, daemon=True).start()
        threading.Thread(target=self._wait_end,   daemon=True).start()
        return True

    def write(self, chunk: bytes):
        with self._stdin_lock:
            if self._proc and self._proc.stdin and self._running:
                try:
                    self._proc.stdin.write(chunk)
                except (BrokenPipeError, OSError):
                    pass

    def stop(self, wait: bool = True):
        self._running = False
        with self._stdin_lock:
            if self._proc and self._proc.stdin:
                try:
                    self._proc.stdin.flush()
                    self._proc.stdin.close()
                except Exception:
                    pass
        if wait and self._proc:
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    def _log_stderr(self):
        try:
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", errors="replace").strip()
                if line:
                    logger.debug(f"[{self.label}][ffmpeg] {line}")
        except Exception:
            pass

    def _wait_end(self):
        try:
            if self._proc:
                self._proc.wait()
        except Exception:
            pass
        logger.info(f"[{self.label}] FFmpeg terminé → {self.output_path}")
        self._running = False
        self._ended.set()
        if callable(self.on_end):
            try:
                self.on_end()
            except Exception as exc:
                logger.error(f"[{self.label}] on_end error : {exc}")

    @property
    def is_running(self) -> bool:
        return self._running


# ─── AudioService ─────────────────────────────────────────────────────────────

class AudioService:
    """
    Orchestre :
      1. Deux sessions d'encodage MP3 (system + mic) via FFmpeg
      2. Un mixeur temps réel (RealtimeMixer) qui combine mic + system en PCM
      3. Un forwarder WebSocket (PipecatForwarder) vers /ws-monitor
      4. Un merge final des deux MP3 → combined.mp3
    """

    def __init__(self, ffmpeg_path: str, output_dir: str, pipecat_monitor_url: str):
        self._ffmpeg_bin  = _find_ffmpeg(ffmpeg_path)
        self._output_dir  = Path(output_dir).resolve()
        self._pipecat_url = pipecat_monitor_url.strip()

        self._system_encoder: Optional[FfmpegEncoder] = None
        self._mic_encoder:    Optional[FfmpegEncoder] = None

        self._system_active   = False
        self._mic_active      = False
        self._system_finished = False
        self._mic_finished    = False

        self._pipecat: Optional[PipecatForwarder] = None
        self._mixer:   Optional[RealtimeMixer]    = None
        self._loop:    Optional[asyncio.AbstractEventLoop] = None

        self._system_clients = 0
        self._mic_clients    = 0
        self._lock = threading.Lock()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def startup(self):
        self._loop = asyncio.get_running_loop()
        self._output_dir.mkdir(parents=True, exist_ok=True)
        logger.info(f"Output directory : {self._output_dir}")
        logger.info(f"FFmpeg binary    : {self._ffmpeg_bin}")

        if self._pipecat_url:
            self._pipecat = PipecatForwarder(self._pipecat_url, self._loop)
            self._pipecat.start()

            # Le mixer envoie ses chunks mixés directement via le forwarder
            self._mixer = RealtimeMixer(send_fn=self._pipecat.send)
            self._mixer.start()
            logger.info(f"[Pipecat] Forwarder → {self._pipecat_url}/ws-monitor")
            logger.info("[Mixer] Mix temps réel mic+system activé")
        else:
            logger.warning("PIPECAT_MONITOR_URL non défini — forward et mix désactivés")

    async def shutdown(self):
        self.finalize_system_audio()
        self.finalize_mic_audio()
        if self._mixer:
            self._mixer.stop()
        if self._pipecat:
            self._pipecat.stop()

    # ── Connexion / déconnexion ───────────────────────────────────────────────

    def on_system_connect(self):
        with self._lock:
            self._system_clients += 1
            cnt   = self._system_clients
            start = cnt == 1 and not self._system_active
        logger.info(f"[/system] Client connecté (total: {cnt})")
        if start:
            self._start_system_session()

    def on_system_disconnect(self):
        with self._lock:
            self._system_clients = max(0, self._system_clients - 1)
            cnt  = self._system_clients
            stop = cnt == 0 and self._system_active
        logger.info(f"[/system] Client déconnecté (restants: {cnt})")
        if stop:
            self.finalize_system_audio()

    def on_mic_connect(self):
        with self._lock:
            self._mic_clients += 1
            cnt   = self._mic_clients
            start = cnt == 1 and not self._mic_active
        logger.info(f"[/mic] Client connecté (total: {cnt})")
        if start:
            self._start_mic_session()

    def on_mic_disconnect(self):
        with self._lock:
            self._mic_clients = max(0, self._mic_clients - 1)
            cnt  = self._mic_clients
            stop = cnt == 0 and self._mic_active
        logger.info(f"[/mic] Client déconnecté (restants: {cnt})")
        if stop:
            self.finalize_mic_audio()

    # ── Sessions FFmpeg ───────────────────────────────────────────────────────

    def _start_system_session(self):
        with self._lock:
            if self._system_active:
                return
            self._system_active   = True
            self._system_finished = False

        enc = FfmpegEncoder(
            label="system",
            output_path=str(self._output_dir / "system.mp3"),
            ffmpeg_bin=self._ffmpeg_bin,
            volume_boost=1.0,
            on_end=self._on_system_end,
        )
        if enc.start():
            self._system_encoder = enc
            logger.info("Session audio système démarrée")
        else:
            with self._lock:
                self._system_active = False

    def _start_mic_session(self):
        with self._lock:
            if self._mic_active:
                return
            self._mic_active   = True
            self._mic_finished = False

        enc = FfmpegEncoder(
            label="mic",
            output_path=str(self._output_dir / "audio.mp3"),
            ffmpeg_bin=self._ffmpeg_bin,
            volume_boost=5.0,
            on_end=self._on_mic_end,
        )
        if enc.start():
            self._mic_encoder = enc
            logger.info("Session audio micro démarrée")
        else:
            with self._lock:
                self._mic_active = False

    def finalize_system_audio(self):
        with self._lock:
            if not self._system_active:
                return
            self._system_active = False
            enc = self._system_encoder
            self._system_encoder = None
        if enc:
            enc.stop(wait=False)
        logger.info("Session système finalisée → attente flush FFmpeg…")

    def finalize_mic_audio(self):
        with self._lock:
            if not self._mic_active:
                return
            self._mic_active = False
            enc = self._mic_encoder
            self._mic_encoder = None
        if enc:
            enc.stop(wait=False)
        logger.info("Session micro finalisée → attente flush FFmpeg…")

    # ── Ingestion données ─────────────────────────────────────────────────────

    def process_system_audio(self, chunk: bytes):
        """
        Reçoit un chunk PCM système :
          1. Alimente l'encodeur MP3 système
          2. L'injecte dans le mixer temps réel (→ voice-orchestrator)
        """
        enc = self._system_encoder
        if enc and enc.is_running:
            enc.write(chunk)

        if self._mixer:
            self._mixer.push_system(chunk)

    def process_mic_audio(self, chunk: bytes):
        """
        Reçoit un chunk PCM micro :
          1. Alimente l'encodeur MP3 micro
          2. L'injecte dans le mixer temps réel (→ voice-orchestrator)
        """
        enc = self._mic_encoder
        if enc and enc.is_running:
            enc.write(chunk)

        if self._mixer:
            self._mixer.push_mic(chunk)

    # ── Merge MP3 ─────────────────────────────────────────────────────────────

    def _on_system_end(self):
        with self._lock:
            self._system_finished = True
            both = self._system_finished and self._mic_finished
        if both:
            threading.Thread(target=self._merge_audio_files, daemon=True).start()

    def _on_mic_end(self):
        with self._lock:
            self._mic_finished = True
            both = self._system_finished and self._mic_finished
        if both:
            threading.Thread(target=self._merge_audio_files, daemon=True).start()

    def _merge_audio_files(self):
        time.sleep(1)

        system_path   = str(self._output_dir / "system.mp3")
        mic_path      = str(self._output_dir / "audio.mp3")
        combined_path = str(self._output_dir / "combined.mp3")

        sys_ok = os.path.exists(system_path)
        mic_ok = os.path.exists(mic_path)

        if not sys_ok or not mic_ok:
            logger.warning(
                f"[Merge] Annulé — fichier(s) manquant(s) : "
                f"system={sys_ok}, mic={mic_ok}"
            )
            with self._lock:
                self._system_finished = False
                self._mic_finished    = False
            return

        logger.info(f"[Merge] {system_path} + {mic_path} → {combined_path}")

        cmd = [
            self._ffmpeg_bin, "-y", "-loglevel", "error",
            "-i", system_path,
            "-i", mic_path,
            "-filter_complex", "amix=inputs=2:duration=longest:weights=1 1",
            "-acodec", "libmp3lame", "-b:a", "128k",
            combined_path,
        ]
        flags = 0x08000000 if sys.platform == "win32" else 0
        try:
            result = subprocess.run(cmd, creationflags=flags, capture_output=True, timeout=120)
            if result.returncode == 0:
                size_kb = os.path.getsize(combined_path) // 1024
                logger.info(f"[Merge] ✓ combined.mp3  ({size_kb} KB)")
            else:
                err = result.stderr.decode("utf-8", errors="replace")
                logger.error(f"[Merge] FFmpeg erreur : {err}")
        except subprocess.TimeoutExpired:
            logger.error("[Merge] FFmpeg timeout (120 s)")
        except Exception as exc:
            logger.error(f"[Merge] Exception : {exc}")
        finally:
            with self._lock:
                self._system_finished = False
                self._mic_finished    = False
