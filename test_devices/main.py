"""
Audio Streamer — Multiplateforme (Linux + Windows)
Capture audio système + micro via FFmpeg et stream en PCM s16le
vers un backend NestJS Socket.IO.

Linux  : FFmpeg backend "pulse" (PulseAudio)
Windows: FFmpeg backend "dshow" (DirectShow) pour le micro
                        "wasapi" en loopback pour le son système
"""

import os
import sys
import json
import queue
import re
import subprocess
import threading
import tkinter as tk
from tkinter import ttk, messagebox
import websocket
import logging
import datetime
import signal

# ─── Signal Handling Patch ──────────────────────────────────────────────────
# Empêche les bibliothèques tierces (socketio/engineio) de détourner les signaux
# système, ce qui cause des KeyboardInterrupt intempestifs.
_true_signal = signal.signal
def _dummy_signal(sig, handler):
    if sig in (signal.SIGINT, signal.SIGTERM):
        # On peut logguer si on veut voir qui essaie de voler le signal
        return signal.getsignal(sig)
    return _true_signal(sig, handler)

# On neutralise signal.signal avant que les clients socketio ne soient créés
signal.signal = _dummy_signal

# ─── Logging configuration ────────────────────────────────────────────────────

class TkLogHandler(logging.Handler):
    """Redirige les logs vers la console Tkinter de l'application."""
    def __init__(self, log_fn):
        super().__init__()
        self.log_fn = log_fn

    def emit(self, record):
        msg = self.format(record)
        self.log_fn(msg)

logger = logging.getLogger("AudioStreamer")
logger.setLevel(logging.DEBUG)

# ─── Platform detection ───────────────────────────────────────────────────────

IS_WINDOWS = sys.platform == "win32"
IS_LINUX   = sys.platform.startswith("linux")

# ─── Audio config ────────────────────────────────────────────────────────────

SAMPLE_RATE    = 16_000
CHANNELS       = 1
MAX_QUEUE_SIZE = 50

# ─── Config persistence ──────────────────────────────────────────────────────

def _config_path() -> str:
    """
    Stocke la config à côté de l'exe (PyInstaller) ou du script.
    Sur Windows, utilise %APPDATA%/AudioStreamer/ pour éviter les problèmes
    de droits dans Program Files.
    """
    if getattr(sys, "frozen", False):
        # Compilé avec PyInstaller
        base = os.path.dirname(sys.executable)
    else:
        base = os.path.dirname(os.path.abspath(__file__))

    if IS_WINDOWS:
        appdata = os.environ.get("APPDATA", base)
        base = os.path.join(appdata, "AudioStreamer")
        os.makedirs(base, exist_ok=True)

    return os.path.join(base, "config.json")

CONFIG_FILE = _config_path()

def _default_config() -> dict:
    if IS_WINDOWS:
        return {
            "server_url":     os.environ.get("SERVER_URL", "http://192.168.142.138:3000"),
            "system_source":  os.environ.get("SYSTEM_SOURCE", ""),   # vide -> sera auto-détecté
            "mic_source":     os.environ.get("MIC_SOURCE",    ""),
            "platform":       "windows",
        }
    else:
        return {
            "server_url":     os.environ.get("SERVER_URL", "http://192.168.142.138:3000"),
            "system_source":  os.environ.get(
                "SYSTEM_SOURCE",
                "alsa_output.pci-0000_00_1b.0.analog-stereo.monitor"
            ),
            "mic_source":     os.environ.get(
                "MIC_SOURCE",
                "alsa_input.pci-0000_00_1b.0.analog-stereo"
            ),
            "platform":       "linux",
        }

def load_config() -> dict:
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                stored = json.load(f)
                defaults = _default_config()
                defaults.update(stored)
                return defaults
        except Exception:
            pass
    return _default_config()

def save_config(cfg: dict):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2, ensure_ascii=False)
    except Exception as e:
        print(f"[Config] Save error: {e}")

# ─── Device discovery ───────────────────────────────────────────────────────

def _ffmpeg_bin() -> str:
    """
    Retourne le chemin de ffmpeg.
    Ordre de recherche :
      1. Bundle PyInstaller (_MEIPASS)
      2. Variable d'env FFMPEG_PATH
      3. Même dossier que le script / exe
      4. PATH système
    """
    import shutil

    # 1. Bundle PyInstaller
    if getattr(sys, "frozen", False):
        candidate = os.path.join(sys._MEIPASS, "ffmpeg.exe" if IS_WINDOWS else "ffmpeg")
        if os.path.isfile(candidate):
            return candidate

    # 2. Variable d'env FFMPEG_PATH (pratique en dev)
    env = os.environ.get("FFMPEG_PATH", "")
    if env and os.path.isfile(env):
        return env

    # 3. Même dossier que le script
    script_dir = os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                                 else os.path.abspath(__file__))
    local = os.path.join(script_dir, "ffmpeg.exe" if IS_WINDOWS else "ffmpeg")
    if os.path.isfile(local):
        return local

    # 4. PATH systÃ¨me
    found = shutil.which("ffmpeg")
    if found:
        return found

    # Fallback — laisse le système échouer avec un message clair
    return "ffmpeg.exe" if IS_WINDOWS else "ffmpeg"


def _wasapi_capture_bin() -> str:
    """
    Retourne le chemin de wasapi_capture.exe (Windows uniquement).
    Cherche dans l'ordre :
      1. Bundle PyInstaller (_MEIPASS)
      2. Même dossier que l'exe / script
      3. PATH système
    TÃ©lÃ©charger depuis : https://github.com/huxinhai/audiotee-wasapi/releases
    """
    if not IS_WINDOWS:
        return ""
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(os.path.join(sys._MEIPASS, "wasapi_capture.exe"))
        candidates.append(os.path.join(os.path.dirname(sys.executable), "wasapi_capture.exe"))
    else:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "wasapi_capture.exe"))
    import shutil
    found = shutil.which("wasapi_capture") or shutil.which("wasapi_capture.exe")
    if found:
        candidates.append(found)
    for c in candidates:
        if os.path.isfile(c):
            return c
    return "wasapi_capture.exe"  # laisse le système le trouver


def _wasapi_capture_available() -> bool:
    """VÃ©rifie si wasapi_capture.exe est accessible."""
    bin_path = _wasapi_capture_bin()
    if os.path.isfile(bin_path):
        return True
    import shutil
    return bool(shutil.which("wasapi_capture") or shutil.which("wasapi_capture.exe"))


def list_devices_linux() -> tuple[list[str], list[str]]:
    """
    Retourne (sources_système, sources_micro) en interrogeant pactl.
    sources_système = toutes les sources dont le nom finit par .monitor
    sources_micro   = toutes les autres
    """
    try:
        result = subprocess.run(
            ["pactl", "list", "short", "sources"],
            capture_output=True, text=True, timeout=5
        )
        sources = []
        for line in result.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                sources.append(parts[1])

        system_sources = [s for s in sources if s.endswith(".monitor")]
        mic_sources    = [s for s in sources if not s.endswith(".monitor")]
        return system_sources, mic_sources
    except Exception as e:
        return [], []


def _run_ffmpeg_list(args: list[str]) -> str:
    """
    Lance une commande ffmpeg et retourne le stderr décodé.
    ffmpeg écrit toujours en UTF-8 sur stdout/stderr, quelle que soit
    la locale Windows — on décode donc directement en UTF-8.
    cp1252 / cp850 ne sont utilisés qu'en fallback strict.
    """
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            timeout=10,
            creationflags=0x08000000 if IS_WINDOWS else 0,
        )
        raw = result.stderr
        # ffmpeg produit du UTF-8 — essai strict en premier
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            pass
        # Fallbacks pour environnements exotiques
        for enc in ("cp1252", "cp850", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        # Dernier recours : UTF-8 avec remplacement des caractères invalides
        return raw.decode("utf-8", errors="replace")
    except Exception as e:
        return f"__ERROR__: {e}"


def _parse_dshow_audio(output: str) -> list[str]:
    """
    Parse la sortie de ffmpeg -list_devices -f dshow.
    Ne garde QUE les lignes marquées explicitement (audio).
    Exclut les caméras vidéo et les chemins @device_xxx.
    """
    devices = []
    for line in output.splitlines():
        if "(audio)" not in line:
            continue
        m = re.search(r'"([^"]+)"', line)
        if not m:
            continue
        name = m.group(1)
        if name.startswith("@") or "\\" in name:
            continue
        if name not in devices and len(name) > 1:
            devices.append(name)
    return devices


def _backend_available(ffmpeg: str, backend: str) -> bool:
    """VÃ©rifie si un backend ffmpeg est disponible sur cette machine."""
    out = _run_ffmpeg_list([ffmpeg, "-f", backend, "-list_devices", "true", "-i", "dummy"])
    return "Unknown input format" not in out and "__ERROR__" not in out


# Cache global du backend système détecté (évite de re-tester à chaque appel)
_SYSTEM_BACKEND: str | None = None   # "wasapi" | "dshow" | "mediafoundation"


def _detect_system_backend(ffmpeg: str) -> str:
    """
    Détecte le meilleur backend disponible pour la capture du son système.

    Priorité :
    1. wasapi      — loopback natif, le meilleur (souvent absent de gyan.dev)
    2. dshow       — universel, nécessite Mixage Stéréo ou VB-Cable activé
    3. mediafoundation — fallback Microsoft natif
    """
    global _SYSTEM_BACKEND
    if _SYSTEM_BACKEND is not None:
        return _SYSTEM_BACKEND

    for backend in ("wasapi", "dshow", "mediafoundation"):
        if _backend_available(ffmpeg, backend):
            _SYSTEM_BACKEND = backend
            return backend

    _SYSTEM_BACKEND = "dshow"  # ultime fallback
    return _SYSTEM_BACKEND


def list_devices_windows() -> tuple[list[str], list[str]]:
    """
    Retourne (system_sources, mic_sources) pour Windows.

    Son système -> wasapi_capture.exe si disponible (recommandé)
                  sinon dshow avec Mixage Stéréo / VB-Cable
    Micros      -> dshow (universel)
    """
    ffmpeg = _ffmpeg_bin()

    # ─── Micros via dshow ──────────────────────────────────────────────────
    dshow_out   = _run_ffmpeg_list([ffmpeg, "-list_devices", "true", "-f", "dshow", "-i", "dummy"])
    all_audio   = _parse_dshow_audio(dshow_out)
    mic_devices = list(all_audio)

    # ─── Son système ──────────────────────────────────────────────────────
    if _wasapi_capture_available():
        # wasapi_capture.exe présent -> loopback natif, pas besoin de device name
        # On utilise le sentinel "__wasapi_capture__" pour indiquer ce mode
        system_devices = ["[WASAPI] Son système (loopback natif)"]
    else:
        # Cherche loopback dshow (Mixage Stéréo, VB-Cable, etc.)
        loopback_kw = ("mixage", "stereo mix", "stereomix", "what u hear",
                       "cable output", "cable", "loopback", "wave out", "mix")
        system_devices = [d for d in all_audio if any(kw in d.lower() for kw in loopback_kw)]
        if not system_devices:
            system_devices = list(all_audio)  # fallback : tous les devices

    return system_devices, mic_devices


def list_devices() -> tuple[list[str], list[str]]:
    """Retourne (system_devices, mic_devices) selon la plateforme."""
    if IS_WINDOWS:
        return list_devices_windows()
    else:
        return list_devices_linux()

# Sentinel indiquant que la capture système passe par wasapi_capture.exe
WASAPI_CAPTURE_SENTINEL = "[WASAPI] Son système (loopback natif)"


def build_ffmpeg_args(source: str, capture_type: str) -> list[str]:
    """
    Construit les arguments ffmpeg (micro uniquement sous Windows).
    Le son système Windows est géré par WasapiCapture, pas ffmpeg.
    """
    base_out = ["-ac", str(CHANNELS), "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"]

    if IS_LINUX:
        return ["-loglevel", "quiet", "-f", "pulse", "-i", source] + base_out
    elif IS_WINDOWS:
        # On ajoute un filtre de volume (2.0 = +6dB) pour booster le signal à la source
        return ["-loglevel", "quiet", "-f", "dshow", "-i", f"audio={source}", "-af", "volume=2.0"] + base_out
    else:
        return ["-loglevel", "quiet", "-f", "pulse", "-i", source] + base_out


def build_wasapi_capture_args() -> list[str]:
    """
    Arguments pour wasapi_capture.exe — son système Windows via WASAPI loopback.
    Sort du PCM s16le sur stdout, format identique à ffmpeg.
    Télécharger : https://github.com/huxinhai/audiotee-wasapi/releases
    """
    return [
        _wasapi_capture_bin(),
        "--sample-rate",    str(SAMPLE_RATE),
        "--channels",       str(CHANNELS),
        "--bit-depth",      "16",
        "--chunk-duration", "0.1",
    ]


# ─── Socket.IO sender with backpressure ─────────────────────────────────────

class AudioSender:
    """Envoie des chunks audio via WebSocket brut avec queue bornée."""

    def __init__(self, url: str, label: str, log_fn):
        self.url        = url
        self.label      = label
        self.log        = log_fn
        self._q         = queue.Queue(maxsize=MAX_QUEUE_SIZE)
        self._dropped   = 0
        self._ws        = None
        self._connected = False
        self._running   = True

        # Thread de connexion et d'envoi
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self):
        while self._running:
            try:
                self.log(f"[{self.label}] tentative de connexion à {self.url}...")
                self._ws = websocket.create_connection(self.url, timeout=5)
                self._connected = True
                self.log(f"[{self.label}] connecté")

                while self._running:
                    try:
                        # On attend un chunk de la queue
                        chunk = self._q.get(timeout=1)
                        self._ws.send_binary(chunk)
                    except queue.Empty:
                        continue
                    except Exception as e:
                        self.log(f"[{self.label}] erreur d'envoi: {e}")
                        break
            except Exception as e:
                self._connected = False
                self.log(f"[{self.label}] connexion impossible: {e}")
                # Attendre avant de re-tester
                for _ in range(30):
                    if not self._running: break
                    threading.Event().wait(0.1)

            finally:
                self._connected = False
                if self._ws:
                    try: self._ws.close()
                    except: pass
                    self._ws = None

    def send(self, chunk: bytes):
        """Ajoute un chunk à la queue avec gestion du backpressure."""
        if self._q.full():
            try:
                self._q.get_nowait()
            except queue.Empty:
                pass
            self._dropped += 1
            if self._dropped % 20 == 1:
                logger.warning(f"[{self.label}] Queue pleine — {self._dropped} chunk(s) ignoré(s)")
        try:
            self._q.put_nowait(chunk)
        except queue.Full:
            pass

    def stop(self):
        self._running = False
        if self._ws:
            try: self._ws.close()
            except: pass

# ─── FFmpeg capture process ──────────────────────────────────────────────────

class FFmpegCapture:
    """Lance et gère un processus FFmpeg de capture audio."""

    def __init__(self, label: str, source: str, capture_type: str, on_chunk, log_fn):
        self.label        = label
        self.source       = source
        self.capture_type = capture_type   # "system" | "mic"
        self.on_chunk     = on_chunk
        self.log          = log_fn
        self._proc        = None
        self._thread      = None
        self._running     = False

    def start(self):
        if self._running:
            return
        self._running = True

        args = [_ffmpeg_bin()] + build_ffmpeg_args(self.source, self.capture_type)
        logger.info(f"[{self.label}] Lancement FFmpeg: {' '.join(args)}")

        creationflags = 0x08000000 if IS_WINDOWS else 0  # CREATE_NO_WINDOW

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=creationflags,
            )
            logger.info(f"[{self.label}] Processus démarré (pid={self._proc.pid})")
        except FileNotFoundError:
            logger.error(f"[{self.label}] ERREUR: ffmpeg introuvable dans le PATH")
            self._running = False
            return
        except Exception as e:
            logger.error(f"[{self.label}] ERREUR spawn: {e}")
            self._running = False
            return

        # Thread de lecture stdout
        self._thread = threading.Thread(target=self._read_loop, daemon=True)
        self._thread.start()

        # Thread de log stderr (pour debug)
        threading.Thread(target=self._log_stderr, daemon=True).start()

        self.log(f"[{self.label}] ffmpeg démarré (pid={self._proc.pid})")

    def _read_loop(self):
        try:
            while self._running and self._proc:
                chunk = self._proc.stdout.read(4096)
                if not chunk:
                    break
                self.on_chunk(chunk)
        except Exception as e:
            if self._running:
                self.log(f"[{self.label}] read error: {e}")
        self._running = False
        self.log(f"[{self.label}] ffmpeg arrêté")

    def _log_stderr(self):
        """Log les erreurs ffmpeg pour faciliter le debug."""
        try:
            for line in self._proc.stderr:
                decoded = line.decode("utf-8", errors="replace").strip()
                if decoded and self._running:
                    # Seulement les lignes d'erreur importantes
                    low = decoded.lower()
                    if any(k in low for k in ("error", "invalid", "no such", "failed", "cannot")):
                        self.log(f"[{self.label}] ffmpeg: {decoded}")
        except Exception:
            pass

    def stop(self):
        self._running = False
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    @property
    def is_running(self) -> bool:
        return self._running


# ─── WASAPI Capture (Windows system audio via wasapi_capture.exe) ─────────────

class WasapiCapture:
    """
    Capture le son système Windows via wasapi_capture.exe (loopback WASAPI natif).
    Interface identique à FFmpegCapture — sort du PCM s16le brut.

    Télécharger wasapi_capture.exe :
    https://github.com/huxinhai/audiotee-wasapi/releases
    Placer à côté de AudioStreamer.exe ou dans le PATH.
    """

    def __init__(self, on_chunk, log_fn):
        self.on_chunk = on_chunk
        self.log      = log_fn
        self._proc    = None
        self._thread  = None
        self._running = False

    def start(self):
        if self._running:
            return
        self._running = True

        args = build_wasapi_capture_args()
        logger.info(f"[System] Lancement wasapi_capture: {' '.join(args)}")

        try:
            self._proc = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                creationflags=0x08000000,  # CREATE_NO_WINDOW
            )
        except FileNotFoundError:
            logger.error("[System] ERREUR: wasapi_capture.exe introuvable")
            logger.info("[System]   -> Télécharger : https://github.com/huxinhai/audiotee-wasapi/releases")
            logger.info("[System]   -> Placer wasapi_capture.exe à côté de AudioStreamer.exe")
            self._running = False
            return
        except Exception as e:
            logger.error(f"[System] ERREUR spawn: {e}")
            self._running = False
            return

        threading.Thread(target=self._read_loop, daemon=True).start()
        threading.Thread(target=self._log_stderr, daemon=True).start()
        logger.info(f"[System] wasapi_capture démarré (pid={self._proc.pid})")

    def _read_loop(self):
        try:
            while self._running and self._proc:
                chunk = self._proc.stdout.read(4096)
                if not chunk:
                    break
                self.on_chunk(chunk)
        except Exception as e:
            if self._running:
                logger.error(f"[System] read error: {e}")
        self._running = False
        logger.info("[System] wasapi_capture arrêté")

    def _log_stderr(self):
        try:
            for line in self._proc.stderr:
                decoded = line.decode("utf-8", errors="replace").strip()
                if decoded and self._running:
                    low = decoded.lower()
                    if any(k in low for k in ("error", "failed", "denied", "not found")):
                        logger.error(f"[System] wasapi: {decoded}")
                    elif "output audio format" in low or "sample rate" in low:
                        logger.info(f"[System] {decoded}")
        except Exception:
            pass

    def stop(self):
        self._running = False
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None

    @property
    def is_running(self) -> bool:
        return self._running

# ─── Streaming backend ────────────────────────────────────────────────────────

class StreamerBackend:
    """Orchestre les deux connexions WebSocket et les deux captures (FFmpeg/Wasapi)."""

    def __init__(self, config: dict, log_fn):
        self.config  = config
        self.log     = log_fn
        self._active = False
        self._cap_system = self._cap_mic = None
        self._cap_system_sender = self._cap_mic_sender = None

    def start(self):
        if self._active:
            return
        self._active = True

        platform_label = "Windows/wasapi_capture+dshow" if IS_WINDOWS else "Linux/pulse"
        self.log(f"[Main] Plateforme: {platform_label}")

        # Conversion de l'URL http:// en ws://
        base_url = self.config["server_url"].replace("http://", "ws://").replace("https://", "wss://")

        # ─── System capture ────────────────────────────────────────────────────────
        url_system = f"{base_url}/system"
        self._cap_system_sender = AudioSender(url_system, "System", self.log)

        sys_src = self.config["system_source"]
        if IS_WINDOWS and (sys_src == WASAPI_CAPTURE_SENTINEL or _wasapi_capture_available()):
            self.log("[Main] Son système : wasapi_capture.exe (WASAPI loopback natif)")
            self._cap_system = WasapiCapture(self._cap_system_sender.send, self.log)
        else:
            self.log(f"[Main] Son système : dshow -> {sys_src}")
            self._cap_system = FFmpegCapture("System", sys_src, "system", self._cap_system_sender.send, self.log)

        # ─── Mic capture ───────────────────────────────────────────────────────────
        url_mic = f"{base_url}/mic"
        self._cap_mic_sender = AudioSender(url_mic, "Mic", self.log)
        self._cap_mic  = FFmpegCapture(
            "Mic", self.config["mic_source"], "mic", self._cap_mic_sender.send, self.log,
        )

        self._cap_system.start()
        self._cap_mic.start()
        self.log("[Main] Streaming démarré")

    def stop(self):
        if not self._active:
            return
        self._active = False

        if self._cap_system: self._cap_system.stop()
        if self._cap_mic:    self._cap_mic.stop()
        
        if self._cap_system_sender: self._cap_system_sender.stop()
        if self._cap_mic_sender:    self._cap_mic_sender.stop()

        self._cap_system = self._cap_mic = None
        self._cap_system_sender = self._cap_mic_sender = None
        self.log("[Main] Streaming arrêté")

    @property
    def is_active(self) -> bool:
        return self._active

# ─── GUI ───────────────────────────────────────────────────────────────────────

C = {
    "bg":             "#00377D",
    "bg2":            "#00306E",
    "card":           "#4D73A4",
    "card_hover":     "#5A82B3",
    "border":         "#A6B9D2",
    "border_soft":    "#809BBE",
    "primary":        "#FFD100",
    "primary_80":     "#FFDA37",
    "primary_15":     "#FFF8DA",
    "text":           "#FFFFFF",
    "text_on_yellow": "#00377D",
    "muted":          "#A6B9D2",
    "success":        "#22c55e",
    "error":          "#ef4444",
    "warn":           "#f59e0b",
    "connecting":     "#FFD100",
    "console_bg":     "#002D68",
    "tag_ok":         "#4ade80",
    "tag_warn":       "#fbbf24",
    "tag_err":        "#f87171",
    "tag_muted":      "#809BBE",
    "tag_info":       "#e2e8f0",
}

FONT_TITLE  = ("Segoe UI", 13, "bold")
FONT_LABEL  = ("Segoe UI", 9)
FONT_SMALL  = ("Segoe UI", 8)
FONT_MONO   = ("Consolas", 8)
FONT_BTN    = ("Segoe UI", 9, "bold")
FONT_STATUS = ("Segoe UI", 8, "bold")


class StatusBadge(tk.Frame):
    def __init__(self, parent, label: str, **kw):
        super().__init__(parent, bg=C["bg2"],
                         highlightbackground=C["border_soft"],
                         highlightthickness=1, **kw)
        self._dot = tk.Label(self, text="●", font=("Segoe UI", 11),
                             fg=C["muted"], bg=C["bg2"])
        self._dot.pack(side="left", padx=(8, 2), pady=4)
        tk.Label(self, text=label, font=FONT_SMALL,
                 fg=C["muted"], bg=C["bg2"]).pack(side="left", pady=4)
        self._val = tk.Label(self, text="—", font=FONT_STATUS,
                             fg=C["muted"], bg=C["bg2"])
        self._val.pack(side="left", padx=(4, 10), pady=4)

    def set_state(self, state: str):
        colors = {
            "idle":       (C["muted"],      "—"),
            "connecting": (C["connecting"], "CONNEXION…"),
            "ok":         (C["success"],    "CONNECTÉ"),
            "error":      (C["error"],      "ERREUR"),
        }
        color, text = colors.get(state, (C["muted"], "—"))
        self._dot.config(fg=color)
        self._val.config(fg=color, text=text)


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Audio Streamer")
        self.configure(bg=C["bg"])
        self.resizable(False, False)

        self._config  = load_config()
        self._backend: StreamerBackend | None = None
        self._status_system = "idle"
        self._status_mic    = "idle"

        # Initialisation du logging vers la console UI
        self._setup_logging()

        self._build_ui()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(300, self._refresh_devices)

    def _build_ui(self):
        self._build_header()
        self._build_status_bar()
        self._build_config_card()
        self._build_controls()
        self._build_console()
        self.geometry("700x620")

    def _build_header(self):
        hdr = tk.Frame(self, bg=C["bg"])
        hdr.pack(fill="x", padx=20, pady=(16, 8))
        tk.Label(hdr, text="◉", font=("Segoe UI", 22, "bold"),
                 fg=C["primary"], bg=C["bg"]).pack(side="left")
        titl = tk.Frame(hdr, bg=C["bg"])
        titl.pack(side="left", padx=(10, 0))
        tk.Label(titl, text="Audio Streamer",
                 font=FONT_TITLE, fg=C["text"], bg=C["bg"]).pack(anchor="w")
        platform_txt = "Windows · WASAPI + DirectShow" if IS_WINDOWS else "Linux · PulseAudio"
        tk.Label(titl, text=platform_txt,
                 font=FONT_SMALL, fg=C["muted"], bg=C["bg"]).pack(anchor="w")

    def _build_status_bar(self):
        bar = tk.Frame(self, bg=C["bg2"],
                       highlightbackground=C["border"], highlightthickness=1)
        bar.pack(fill="x", padx=20, pady=(0, 8))
        left = tk.Frame(bar, bg=C["bg2"])
        left.pack(side="left", padx=12, pady=8)
        self._global_dot = tk.Label(left, text="●", font=("Segoe UI", 14),
                                    fg=C["muted"], bg=C["bg2"])
        self._global_dot.pack(side="left")
        self._global_lbl = tk.Label(left, text="Inactif",
                                    font=("Segoe UI", 10, "bold"),
                                    fg=C["muted"], bg=C["bg2"])
        self._global_lbl.pack(side="left", padx=(6, 0))
        tk.Frame(bar, bg=C["border"], width=1).pack(side="left", fill="y", pady=6, padx=8)
        self._badge_system = StatusBadge(bar, "Son système")
        self._badge_system.pack(side="left", padx=(0, 6), pady=6)
        self._badge_mic = StatusBadge(bar, "Micro")
        self._badge_mic.pack(side="left", pady=6)

    def _build_config_card(self):
        card = tk.Frame(self, bg=C["card"],
                        highlightbackground=C["border"], highlightthickness=1)
        card.pack(fill="x", padx=20, pady=(0, 8))
        card_hdr = tk.Frame(card, bg=C["primary"])
        card_hdr.pack(fill="x")
        tk.Label(card_hdr, text="  Configuration",
                 font=("Segoe UI", 9, "bold"),
                 fg=C["text_on_yellow"], bg=C["primary"]).pack(side="left", pady=6)
        body = tk.Frame(card, bg=C["card"])
        body.pack(fill="x", padx=14, pady=10)
        self._entries: dict[str, tk.Entry] = {}
        self._make_entry_row(body, "server_url", "Serveur URL")
        sys_lbl = "Son système" + (" (WASAPI)" if IS_WINDOWS else " (monitor)")
        self._combo_system = self._make_combo_row(body, "system_source", sys_lbl)
        mic_lbl = "Microphone" + (" (DirectShow)" if IS_WINDOWS else " (PulseAudio)")
        self._combo_mic = self._make_combo_row(body, "mic_source", mic_lbl)
        btn_row = tk.Frame(card, bg=C["card"])
        btn_row.pack(anchor="e", padx=14, pady=(0, 10))
        self._refresh_btn = self._make_btn(
            btn_row, "↺  Détecter", C["border_soft"], C["text"],
            self._refresh_devices, side="left", padx=4)
        self._save_btn = self._make_btn(
            btn_row, "Sauvegarder", C["border_soft"], C["text"],
            self._save_config, side="left", padx=4)

    def _build_controls(self):
        ctrl = tk.Frame(self, bg=C["bg"])
        ctrl.pack(fill="x", padx=20, pady=(0, 8))
        self._start_btn = tk.Button(
            ctrl, text="▶  Démarrer",
            font=("Segoe UI", 10, "bold"),
            fg=C["text_on_yellow"], bg=C["primary"],
            activeforeground=C["text_on_yellow"], activebackground=C["primary_80"],
            relief="flat", cursor="hand2", padx=24, pady=10,
            command=self._start)
        self._start_btn.pack(side="left", padx=(0, 8))
        self._stop_btn = tk.Button(
            ctrl, text="■  Arrêter",
            font=("Segoe UI", 10, "bold"),
            fg=C["text"], bg=C["card"],
            activeforeground=C["text"], activebackground=C["card_hover"],
            relief="flat", cursor="hand2", padx=24, pady=10,
            state="disabled",
            highlightbackground=C["border"], highlightthickness=1,
            command=self._stop)
        self._stop_btn.pack(side="left")

    def _build_console(self):
        outer = tk.Frame(self, bg=C["card"],
                         highlightbackground=C["border"], highlightthickness=1)
        outer.pack(fill="both", expand=True, padx=20, pady=(0, 16))
        con_hdr = tk.Frame(outer, bg=C["card"])
        con_hdr.pack(fill="x")
        tk.Label(con_hdr, text="  Console",
                 font=("Segoe UI", 8, "bold"),
                 fg=C["primary"], bg=C["card"]).pack(side="left", pady=5)
        tk.Button(con_hdr, text="✕  Effacer",
                  font=FONT_SMALL, fg=C["muted"], bg=C["card"],
                  activeforeground=C["text"], activebackground=C["card"],
                  relief="flat", cursor="hand2", bd=0,
                  command=self._clear_console).pack(side="right", padx=8)
        self._log_widget = tk.Text(
            outer, font=FONT_MONO, fg=C["tag_info"], bg=C["console_bg"],
            relief="flat", state="disabled", width=80, height=10,
            selectbackground=C["card"])
        self._log_widget.pack(fill="both", expand=True, padx=1, pady=(0, 1))
        sb = ttk.Scrollbar(self._log_widget, orient="vertical",
                           command=self._log_widget.yview)
        self._log_widget.configure(yscrollcommand=sb.set)
        self._log_widget.tag_config("ok",        foreground=C["tag_ok"])
        self._log_widget.tag_config("warn",       foreground=C["tag_warn"])
        self._log_widget.tag_config("error",      foreground=C["tag_err"])
        self._log_widget.tag_config("muted",      foreground=C["tag_muted"])
        self._log_widget.tag_config("info",       foreground=C["tag_info"])
        self._log_widget.tag_config("timestamp",  foreground=C["border_soft"])

    def _make_entry_row(self, parent, key: str, label: str) -> tk.Entry:
        row = tk.Frame(parent, bg=C["card"])
        row.pack(fill="x", pady=3)
        tk.Label(row, text=label, width=22, anchor="w",
                 font=FONT_LABEL, fg=C["primary_15"],
                 bg=C["card"]).pack(side="left")
        e = tk.Entry(row, font=FONT_MONO, fg=C["text"], bg=C["bg"],
                     insertbackground=C["primary"], relief="flat",
                     highlightbackground=C["border_soft"],
                     highlightthickness=1, width=40)
        e.insert(0, self._config.get(key, ""))
        e.pack(side="left", ipady=5)
        self._entries[key] = e
        return e

    def _make_combo_row(self, parent, key: str, label: str) -> ttk.Combobox:
        row = tk.Frame(parent, bg=C["card"])
        row.pack(fill="x", pady=3)
        tk.Label(row, text=label, width=22, anchor="w",
                 font=FONT_LABEL, fg=C["primary_15"],
                 bg=C["card"]).pack(side="left")
        style = ttk.Style()
        style.theme_use("default")
        style.configure("Brand.TCombobox",
                         fieldbackground=C["bg"], background=C["card"],
                         foreground=C["text"], selectbackground=C["card"],
                         selectforeground=C["primary"], arrowcolor=C["primary"])
        style.map("Brand.TCombobox",
                  fieldbackground=[("readonly", C["bg"])],
                  foreground=[("readonly", C["text"])])
        combo = ttk.Combobox(row, font=FONT_MONO, style="Brand.TCombobox",
                              width=38, values=[], state="normal")
        combo.set(self._config.get(key, ""))
        combo.pack(side="left", ipady=4)
        return combo

    def _make_btn(self, parent, text, bg, fg, cmd, side="left", padx=4):
        btn = tk.Button(parent, text=text, font=FONT_BTN, fg=fg, bg=bg,
                         activeforeground=C["primary"],
                         activebackground=C["card_hover"],
                         relief="flat", cursor="hand2", padx=12, pady=4,
                         highlightbackground=C["border"], highlightthickness=1,
                         command=cmd)
        btn.pack(side=side, padx=padx)
        return btn

    def _set_global_status(self, text: str, color: str):
        self._global_dot.config(fg=color)
        self._global_lbl.config(text=text, fg=color)

    def _update_connection_status(self, channel: str, state: str):
        if channel == "system":
            self._badge_system.set_state(state)
            self._status_system = state
        else:
            self._badge_mic.set_state(state)
            self._status_mic = state
        if self._status_system == "ok" and self._status_mic == "ok":
            self._set_global_status("En diffusion", C["success"])
        elif "error" in (self._status_system, self._status_mic):
            self._set_global_status("Erreur de connexion", C["error"])
        elif "connecting" in (self._status_system, self._status_mic):
            self._set_global_status("Connexion…", C["connecting"])

    def _setup_logging(self):
        handler = TkLogHandler(self.log)
        handler.setFormatter(logging.Formatter('%(message)s'))
        logger.addHandler(handler)
        
        # Rediriger aussi socketio/engineio logs vers notre console
        sio_logger = logging.getLogger('socketio')
        sio_logger.setLevel(logging.INFO)
        sio_logger.addHandler(handler)
        
        eio_logger = logging.getLogger('engineio')
        eio_logger.setLevel(logging.INFO)
        eio_logger.addHandler(handler)

    def log(self, msg: str):
        self.after(0, self._append_log, msg)
        low = msg.lower()
        if "[system] connected" in low:
            self.after(0, self._update_connection_status, "system", "ok")
        elif "[system]" in low and any(k in low for k in ("error", "failed", "introuvable")):
            self.after(0, self._update_connection_status, "system", "error")
        elif "[mic] connected" in low:
            self.after(0, self._update_connection_status, "mic", "ok")
        elif "[mic]" in low and any(k in low for k in ("error", "failed", "introuvable")):
            self.after(0, self._update_connection_status, "mic", "error")
        elif "[system] disconnected" in low:
            self.after(0, self._update_connection_status, "system", "idle")
        elif "[mic] disconnected" in low:
            self.after(0, self._update_connection_status, "mic", "idle")

    def _append_log(self, msg: str):
        import datetime
        low = msg.lower()
        if any(k in low for k in ("error", "failed", "introuvable", "not found", "cannot", "invalid")):
            tag = "error"
        elif any(k in low for k in ("warn", "dropped", "queue full", "⚠")):
            tag = "warn"
        elif any(k in low for k in ("connected", "démarré", "started", "reconnect", "✓")):
            tag = "ok"
        elif any(k in low for k in ("disconnected", "arrêté", "stopped")):
            tag = "muted"
        else:
            tag = "info"
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        self._log_widget.config(state="normal")
        self._log_widget.insert("end", "[" + ts + "] ", "timestamp")
        self._log_widget.insert("end", msg + "\n", tag)
        self._log_widget.see("end")
        self._log_widget.config(state="disabled")

    def _clear_console(self):
        self._log_widget.config(state="normal")
        self._log_widget.delete("1.0", "end")
        self._log_widget.config(state="disabled")

    def _refresh_devices(self):
        self.log("[Devices] Détection en cours…")
        self._refresh_btn.config(state="disabled")
        def _detect():
            sys_devs, mic_devs = list_devices()
            self.after(0, self._apply_devices, sys_devs, mic_devs)
        threading.Thread(target=_detect, daemon=True).start()

    def _apply_devices(self, sys_devs: list[str], mic_devs: list[str]):
        self._refresh_btn.config(state="normal")
        if mic_devs:
            self._combo_mic["values"] = mic_devs
            if not self._combo_mic.get() or self._combo_mic.get() not in mic_devs:
                self._combo_mic.set(mic_devs[0])
            logger.info(f"[Devices] {len(mic_devs)} micro(s) trouvé(s) : {', '.join(mic_devs)}")
        else:
            self.log("[Devices] ⚠ Aucun microphone détecté")
        if sys_devs:
            self._combo_system["values"] = sys_devs
            if not self._combo_system.get() or self._combo_system.get() not in sys_devs:
                self._combo_system.set(sys_devs[0])
            if IS_WINDOWS and sys_devs[0] == WASAPI_CAPTURE_SENTINEL:
                self.log("[Devices] ✓ wasapi_capture.exe détecté -> loopback natif")
            else:
                self.log(f"[Devices] Système : {', '.join(sys_devs)}")
                if IS_WINDOWS:
                    has_loopback = any(kw in d.lower() for d in sys_devs
                                       for kw in ("mixage", "stereo mix", "cable", "loopback"))
                    if not has_loopback:
                        self.log("[Devices] ⚠ Aucun loopback — télécharger wasapi_capture.exe")
                        self.log("[Devices]   -> https://github.com/huxinhai/audiotee-wasapi/releases")
        else:
            self.log("[Devices] ⚠ Aucune source système détectée")

    def _collect_config(self) -> dict:
        cfg = dict(self._config)
        cfg["server_url"]    = self._entries["server_url"].get().strip()
        cfg["system_source"] = self._combo_system.get().strip()
        cfg["mic_source"]    = self._combo_mic.get().strip()
        cfg["platform"]      = "windows" if IS_WINDOWS else "linux"
        return cfg

    def _save_config(self):
        self._config = self._collect_config()
        save_config(self._config)
        self.log("[Config] Configuration sauvegardée ✓")

    def _start(self):
        cfg = self._collect_config()
        if not cfg["system_source"] or not cfg["mic_source"]:
            messagebox.showwarning(
                "Sources manquantes",
                "Veuillez sélectionner une source système et un microphone.\n"
                "Cliquez sur '↺ Détecter' si la liste est vide."
            )
            return
        self._config = cfg
        self._backend = StreamerBackend(self._config, self.log)
        self._backend.start()
        self._start_btn.config(state="disabled")
        self._stop_btn.config(state="normal")
        self._refresh_btn.config(state="disabled")
        self._save_btn.config(state="disabled")
        self._entries["server_url"].config(state="disabled")
        self._combo_system.config(state="disabled")
        self._combo_mic.config(state="disabled")
        self._update_connection_status("system", "connecting")
        self._update_connection_status("mic", "connecting")
        self._set_global_status("Connexion…", C["connecting"])

    def _stop(self):
        if self._backend:
            self._backend.stop()
            self._backend = None
        self._start_btn.config(state="normal")
        self._stop_btn.config(state="disabled")
        self._refresh_btn.config(state="normal")
        self._save_btn.config(state="normal")
        self._entries["server_url"].config(state="normal")
        self._combo_system.config(state="normal")
        self._combo_mic.config(state="normal")
        self._update_connection_status("system", "idle")
        self._update_connection_status("mic", "idle")
        self._set_global_status("Inactif", C["muted"])

    def _on_close(self):
        if self._backend:
            self._backend.stop()
        self.destroy()


# ─── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    app = App()
    try:
        app.mainloop()
    except KeyboardInterrupt:
        sys.exit(0)
