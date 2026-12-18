#!/usr/bin/env bash
# Voice bake-off setup: clone the two dialogue models, make their venvs and
# download their weights. Idempotent; re-run to resume a broken download.
#
# Code and venvs live under $BAKEOFF (HDD); weights go to the shared HF cache
# (~/.cache/huggingface -> /mnt/data/cache/huggingface).
set -euo pipefail
BAKEOFF=${BAKEOFF:-/mnt/data/voice-bakeoff-2026-12-18}
mkdir -p "$BAKEOFF/src"
cd "$BAKEOFF/src"

log() { printf '%s %s\n' "$(date +%T)" "$*"; }

# --- VibeVoice (community fork; Microsoft deleted the official TTS code) ---
[ -d VibeVoice ] || git clone -q https://github.com/vibevoice-community/VibeVoice.git
if [ ! -x VibeVoice/.venv/bin/python ]; then
  log "VibeVoice venv"
  (cd VibeVoice && uv venv -q -p 3.12 && VIRTUAL_ENV=.venv uv pip install -q -e .)
fi

# --- MOSS-TTSD v1.0 (Apache-2.0) ---
[ -d MOSS-TTSD ] || git clone -q https://github.com/OpenMOSS/MOSS-TTSD.git
if [ ! -x MOSS-TTSD/.venv/bin/python ]; then
  log "MOSS-TTSD venv"
  # flash-attn is optional and a long compile; sdpa is fine for a bake-off.
  # Its requirements pin torch==2.9.1+cu128, which only PyTorch's index has.
  (cd MOSS-TTSD && uv venv -q -p 3.12 && VIRTUAL_ENV=.venv uv pip install -q \
      --extra-index-url https://download.pytorch.org/whl/cu128 \
      --index-strategy unsafe-best-match -r requirements.txt)
fi

# --- weights ---
for m in vibevoice/VibeVoice-1.5B vibevoice/VibeVoice-7B \
         OpenMOSS-Team/MOSS-TTSD-v1.0 OpenMOSS-Team/MOSS-Audio-Tokenizer; do
  log "download $m"
  huggingface-cli download --quiet "$m" >/dev/null
done
log "setup done"
