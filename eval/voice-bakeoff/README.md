# Voice bake-off (2026-12-18)

Can a whole-dialogue model make the radio/podcast hosts sound less read-out than
Voicebox's line-at-a-time TTS? One ~80 s two-host radio link (`script.txt`, with
the fillers and interruptions that make talk sound unscripted), six renders.

| # | Contender | How |
|---|---|---|
| 1 | Kokoro (`af_heart` / `am_adam`) | Voicebox, one line per request, stitched |
| 2 | Qwen voice design | Voicebox 0.7 `designed` profiles from a written description, stitched |
| 3 | Chatterbox | Voicebox, cloning the designed voices' reference clips, stitched |
| 4 | VibeVoice 1.5B / 7B | whole dialogue in one pass, same reference clips |
| 5 | MOSS-TTSD v1.0 (8B) | whole dialogue in one pass, same reference clips |

Contenders 3–5 all speak with the **same two voices**: `render_voicebox.py`
designs them in step 2 and saves one clip each to `refs/`.

## Run it

```
./setup.sh                    # clone VibeVoice (community fork) + MOSS-TTSD, venvs, ~48 GB weights
./render_voicebox.py          # 1-3, and refs/A.wav refs/B.wav
./render_vibevoice.sh         # 4 (3090)
$BAKEOFF/src/MOSS-TTSD/.venv/bin/python render_moss.py   # 5 (model on 3090, codec on 4060 Ti)
./check_words.py              # Whisper transcripts + word error rate vs the script
```

Output: `/mnt/data/voice-bakeoff-2026-12-18/` (`results.tsv`, `words.tsv`, a
WAV + MP3 per contender, and `blind/A-F.mp3` with the key in `blind-key.txt`).

## Measured

| Contender | Audio | Generate | Notes |
|---|---|---|---|
| 1 Kokoro | 74 s | 24 s | 0.3× real time |
| 2 Qwen design | 91 s | 194 s | |
| 3 Chatterbox | 87 s | 184 s | |
| 4 VibeVoice 1.5B | 81 s | 261 s | incl. model load from HDD |
| 4 VibeVoice 7B | 74 s | 278 s | incl. load; 1.19× real time once loaded |
| 5 MOSS-TTSD | 85 s | 63 s | + 226 s load; peak 16.4 GiB on the 3090 |

All six were intelligible and complete: word error rate 4.7–9.1 % against the
script, mostly Whisper dropping "um"/"uh"; none skipped or invented lines.

## Gotchas found

- **MOSS-TTSD on one 24 GB card:** upstream `inference.py` puts the 16.7 GB
  model and the fp32 7.1 GB codec on the same GPU. `render_moss.py` splits them.
- **MOSS requirements pin `torch==2.9.1+cu128`**, only on PyTorch's index.
- **VibeVoice:** Microsoft deleted the official TTS code (misuse); this uses
  `vibevoice-community/VibeVoice` with the `vibevoice/VibeVoice-*` weights.
- **Voicebox 0.7.3 image picked torch 2.16**, which removed `torch.jit.script`
  and broke Kokoro/LuxTTS (voicebox#1483); fork caps torch `<2.16`.
