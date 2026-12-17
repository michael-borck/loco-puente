#!/usr/bin/env bash
# Smoke-test the song gateway: one short song per engine through the ACE-Step API.
# Usage: smoke.sh [engine ...]   (default: acestep yue2 heartmula)
set -uo pipefail
H=${H:-http://127.0.0.1:8003}; OUT=${OUT:-./gw-out}; mkdir -p "$OUT"
LYR=$'[Verse]\nCoffee cups and open books\nWindow light on paper hooks\n\n[Chorus]\nWe are learning how to fly\nDrawing maps across the sky'
for M in "${@:-acestep yue2 heartmula}"; do for m in $M; do
  body=$(jq -n --arg m "$m" --arg l "$LYR" '{model:$m, prompt:"upbeat indie pop, warm female vocal", lyrics:$l, audio_duration:30, vocal_language:"en", batch_size:1, use_random_seed:false, seed:42}')
  t0=$(date +%s); r=$(curl -s -X POST $H/release_task -H 'Content-Type: application/json' -d "$body"); id=$(jq -r .data.task_id <<<"$r")
  [ "$id" != null ] || { echo "$m: submit failed: $r"; continue; }
  last=""; while :; do q=$(curl -s -X POST $H/query_result -H 'Content-Type: application/json' -d "{\"task_id_list\":[\"$id\"]}")
    st=$(jq -r '.data[0].status' <<<"$q"); pt=$(jq -r '.data[0].progress_text // ""' <<<"$q" | cut -c1-90)
    [ "$pt" != "$last" ] && { echo "  $m [$(( $(date +%s)-t0 ))s] $pt"; last=$pt; }
    [ "$st" = 0 ] || break; sleep 3; done
  if [ "$st" = 1 ]; then f=$(jq -r '.data[0].result|fromjson|.[0].file' <<<"$q"); curl -s "$H$f" -o $OUT/$m.mp3
    echo "$m: OK in $(( $(date +%s)-t0 ))s -> $OUT/$m.mp3 ($(ffprobe -v error -show_entries format=duration -of csv=p=0 $OUT/$m.mp3 2>/dev/null)s) metas=$(jq -c '.data[0].result|fromjson|.[0].metas' <<<"$q" | cut -c1-160)"
  else echo "$m: FAILED: $(jq -r '.data[0].result|fromjson|.[0].error' <<<"$q")"; fi
done; done
