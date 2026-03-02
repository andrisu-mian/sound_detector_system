"""
test_devices.py — Script de debug pour tester la détection audio sur Windows
Lance avec : python test_devices.py
Affiche la sortie brute de ffmpeg pour comprendre pourquoi les devices
ne sont pas détectés.
"""

import subprocess
import sys
import os
import re

# ── Trouver ffmpeg ─────────────────────────────────────────────────────────────
def find_ffmpeg() -> str:
    # 1. Variable d'env FFMPEG_PATH
    env = os.environ.get("FFMPEG_PATH", "")
    if env and os.path.isfile(env):
        return env
    # 2. PATH système
    import shutil
    found = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if found:
        return found
    # 3. Chemin hardcodé connu
    hardcoded = r"C:\Users\micka\AppData\Local\ffmpeg\bin\ffmpeg.exe"
    if os.path.isfile(hardcoded):
        return hardcoded
    return "ffmpeg"

FFMPEG = find_ffmpeg()
print(f"FFmpeg utilisé : {FFMPEG}")
print(f"Existe : {os.path.isfile(FFMPEG)}")
print()

def run(args):
    try:
        r = subprocess.run(
            args, capture_output=True, timeout=10,
            creationflags=0x08000000,
        )
        # Essaie plusieurs encodages
        raw = r.stderr
        for enc in ("utf-8", "cp1252", "cp850", "latin-1"):
            try:
                return raw.decode(enc)
            except UnicodeDecodeError:
                continue
        return raw.decode("utf-8", errors="replace")
    except FileNotFoundError:
        return "ERREUR: ffmpeg introuvable"
    except Exception as e:
        return f"ERREUR: {e}"

# ── Test 1 : dshow ────────────────────────────────────────────────────────────
print("=" * 60)
print("TEST 1 — DirectShow (-f dshow) — sortie brute ffmpeg :")
print("=" * 60)
out1 = run([FFMPEG, "-list_devices", "true", "-f", "dshow", "-i", "dummy"])
print(out1)

# Parsing
print(">> Noms entre guillemets trouvés dans dshow :")
for line in out1.splitlines():
    m = re.search(r'"([^"]+)"', line)
    if m:
        print(f"   ligne: {line.strip()!r}")
        print(f"   → '{m.group(1)}'")

print()

# ── Test 2 : wasapi ───────────────────────────────────────────────────────────
print("=" * 60)
print("TEST 2 — WASAPI (-f wasapi) — sortie brute ffmpeg :")
print("=" * 60)
out2 = run([FFMPEG, "-list_devices", "true", "-f", "wasapi", "-i", "dummy"])
print(out2)

print(">> Noms entre guillemets trouvés dans wasapi :")
for line in out2.splitlines():
    m = re.search(r'"([^"]+)"', line)
    if m:
        print(f"   ligne: {line.strip()!r}")
        print(f"   → '{m.group(1)}'")

print()

# ── Test 3 : wasapi sans -i dummy ─────────────────────────────────────────────
print("=" * 60)
print("TEST 3 — WASAPI sans '-i dummy' :")
print("=" * 60)
out3 = run([FFMPEG, "-f", "wasapi", "-list_devices", "true", "-i", ""])
print(out3)

input("\nAppuie sur Entrée pour fermer...")