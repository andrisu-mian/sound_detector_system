#!/usr/bin/env bash
# ─────────────────────────────────────────────────────────────────────────────
# build_linux.sh — Compile AudioStreamer en binaire Linux autonome
#
# Usage :
#   chmod +x build_linux.sh
#   ./build_linux.sh
#
# Options :
#   EMBED_FFMPEG=1 ./build_linux.sh   → embarque ffmpeg dans le binaire
# ─────────────────────────────────────────────────────────────────────────────

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

echo "═══════════════════════════════════════════"
echo "  Audio Streamer — Build Linux"
echo "═══════════════════════════════════════════"

# ── 1. Dépendances système ────────────────────────────────────────────────────
echo ""
echo "▶ Vérification des dépendances système…"

if ! command -v python3 &>/dev/null; then
    echo "  [ERREUR] python3 introuvable"
    echo "  → sudo apt install python3 python3-venv python3-pip"
    exit 1
fi

if ! command -v ffmpeg &>/dev/null; then
    echo "  [WARN] ffmpeg introuvable dans le PATH"
    if [ "${EMBED_FFMPEG:-0}" = "1" ]; then
        echo "  [ERREUR] EMBED_FFMPEG=1 mais ffmpeg absent — impossible d'embarquer"
        exit 1
    fi
    echo "  → L'exe cherchera ffmpeg dans le PATH de la machine cible"
else
    echo "  ✓ ffmpeg : $(ffmpeg -version 2>&1 | head -1)"
fi

# Dépendances système pour tkinter
if python3 -c "import tkinter" 2>/dev/null; then
    echo "  ✓ tkinter disponible"
else
    echo "  [WARN] tkinter absent — installation…"
    sudo apt-get install -y python3-tk 2>/dev/null || {
        echo "  [ERREUR] Impossible d'installer python3-tk"
        echo "  → sudo apt install python3-tk"
        exit 1
    }
fi

# ── 2. Environnement virtuel ──────────────────────────────────────────────────
echo ""
echo "▶ Création de l'environnement virtuel…"

if [ ! -d ".venv" ]; then
    python3 -m venv .venv
    echo "  ✓ .venv créé"
else
    echo "  ✓ .venv existant réutilisé"
fi

# Active le venv
# shellcheck disable=SC1091
source .venv/bin/activate

# ── 3. Dépendances Python ─────────────────────────────────────────────────────
echo ""
echo "▶ Installation des dépendances Python…"
pip install --quiet --upgrade pip
pip install --quiet -r requirements.txt
pip install --quiet pyinstaller
echo "  ✓ Dépendances installées"

# ── 4. Build PyInstaller ──────────────────────────────────────────────────────
echo ""
echo "▶ Compilation avec PyInstaller…"

# Nettoyer les anciens builds
rm -rf build/ dist/

if [ "${EMBED_FFMPEG:-0}" = "1" ]; then
    FFMPEG_BIN="$(command -v ffmpeg)"
    echo "  → Embarquement de ffmpeg : $FFMPEG_BIN"
    FFMPEG_PATH="$FFMPEG_BIN" pyinstaller audio_streamer.spec
else
    pyinstaller audio_streamer.spec
fi

# ── 5. Résultat ───────────────────────────────────────────────────────────────
echo ""
if [ -f "dist/AudioStreamer" ]; then
    SIZE=$(du -sh dist/AudioStreamer | cut -f1)
    echo "═══════════════════════════════════════════"
    echo "  ✅ Binaire généré : dist/AudioStreamer"
    echo "  Taille : $SIZE"
    echo "═══════════════════════════════════════════"
    echo ""
    echo "  Lancer : ./dist/AudioStreamer"
    echo ""
    if [ "${EMBED_FFMPEG:-0}" != "1" ]; then
        echo "  ⚠  ffmpeg doit être installé sur la machine cible"
        echo "     sudo apt install ffmpeg"
    fi
else
    echo "  [ERREUR] Le binaire n'a pas été généré — voir les logs ci-dessus"
    exit 1
fi

deactivate