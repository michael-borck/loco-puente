#!/usr/bin/env bash
# Render the bake-off script with VibeVoice (1.5B and 7B), the whole dialogue
# in one pass, using refs/A.wav and refs/B.wav (made by render_voicebox.py) as
# the two hosts' voices.
#
# Usage: render_vibevoice.sh [1.5B|7B ...]   (default: both)
# GPU:   CUDA_VISIBLE_DEVICES (default 0 = the 3090)
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
OUT=${BAKEOFF:-/mnt/data/voice-bakeoff-2026-12-18}
VV=$OUT/src/VibeVoice
export CUDA_VISIBLE_DEVICES=${CUDA_VISIBLE_DEVICES:-0}
sizes=("$@"); [ ${#sizes[@]} -gt 0 ] || sizes=(1.5B 7B)

for w in A B; do
  [ -f "$OUT/refs/$w.wav" ] || { echo "missing $OUT/refs/$w.wav: run render_voicebox.py first" >&2; exit 1; }
done
# VibeVoice picks voices by name from demo/voices.
cp "$OUT/refs/A.wav" "$VV/demo/voices/bakeoff-hostA.wav"
cp "$OUT/refs/B.wav" "$VV/demo/voices/bakeoff-hostB.wav"

# A:/B: lines -> "Speaker 1:"/"Speaker 2:", stage directions dropped (as for
# every contender).
txt=$OUT/work/vibevoice-script.txt
mkdir -p "$OUT/work"
sed -nE 's/\([a-z]+\) ?//g; s/^A: */Speaker 1: /p; s/^B: */Speaker 2: /p' "$HERE/script.txt" > "$txt"

for size in "${sizes[@]}"; do
  name=4-vibevoice-$size
  work=$OUT/work/$name; mkdir -p "$work"
  echo "[$name] generating on GPU $CUDA_VISIBLE_DEVICES"
  t0=$(date +%s.%N)
  (cd "$VV" && .venv/bin/python demo/inference_from_file.py \
      --model_path "vibevoice/VibeVoice-$size" --txt_path "$txt" \
      --speaker_names bakeoff-hostA bakeoff-hostB --output_dir "$work" --seed 42) \
    > "$work/log.txt" 2>&1 || { tail -20 "$work/log.txt"; exit 1; }
  gen=$(echo "$(date +%s.%N) - $t0" | bc)
  wav=$(ls -t "$work"/*.wav | head -1)
  cp "$wav" "$OUT/$name.wav"
  dur=$(ffprobe -v error -show_entries format=duration -of csv=p=0 "$OUT/$name.wav")
  peak=$(grep -oiE 'max(imum)? (gpu )?memory[^0-9]*[0-9.]+ ?[GM]i?B' "$work/log.txt" | tail -1 || true)
  printf '%s\tvibevoice/%s\t%.1f\t%.1f\t%.2f\tone pass, incl. model load %s\n' \
    "$name" "$size" "$dur" "$gen" "$(echo "$gen / $dur" | bc -l)" "$peak" >> "$OUT/results.tsv"
  echo "[$name] ${dur}s audio in ${gen}s -> $OUT/$name.wav"
done
