# ACE-Step: song generation that fits beside everything else

**Lyrics to a full song with vocals**, in under 10 seconds on an RTX 3090, using
under 5 GB of VRAM.

## Why not YuE

YuE was the original candidate and it is the wrong model for a stack that shares
its GPU.

| | YuE | **ACE-Step 1.5** |
| --- | --- | --- |
| VRAM | 24 GB, BF16 required | **~4.7 GB** (2B variant) |
| Speed (RTF, RTX 4090) | 0.083×, *slower than realtime* | **15.63×**, 2 to 8 s per track |
| Parameters | 7B | 3.5B |
| Licence | Apache-2.0 | Apache-2.0 |

Two things matter here. First, **188× faster** on the same card. Second, and more
decisively for puente: YuE needs 24 GB of BF16, which is the whole card, leaving
nothing for ComfyUI, Voicebox or the LLM. ACE-Step's 2B model fits in what a
shared card has spare.

A song generator that has to be switched off to use anything else is not a
service.

The XL variant (4B DiT, ~9 GB, needs ≥12 GB free with offload) is available for
hosts with room. On this box it does not.

## Why it is its own service, not a ComfyUI node

The reason is a version conflict:

```
ACE-Step 1.5 pins   torch 2.10.0+cu128   (pyproject.toml, linux x86_64)
ComfyUI image ships torch 2.6.0+cu124
```

They cannot share a venv. Installing ACE-Step into ComfyUI's environment would
break one or the other, and ComfyUI is load-bearing for image and video. A
separate container gets its own torch, its own GPU pin and its own healthcheck.

The official ComfyUI node (`ace-step/ACE-Step-ComfyUI`, MIT) is a **client** of
this server rather than a self-contained node, so it can be pointed here later
without changing anything in this service.

## Config

```yaml
  ace_step:
    enabled: true
    port: 8002
    gpu: GPU-<uuid>          # pin it; a contended card cannot guess
    variant: 2b              # 2b = acestep-v15-turbo (~4.7GB) | xl = acestep-v15-xl-turbo (~9GB)
    resident: false          # load per request, give it back. See below.
    lm_model: acestep-5Hz-lm-1.7B
    lm_backend: pt           # pt is lighter; vllm is faster but claims VRAM
    build_ref: <commit-sha>  # pin it — a branch makes the image non-reproducible
```

`resident: false` disables the 5Hz language model entirely
(`ACESTEP_INIT_LLM=false`). With it off you lose thinking mode, CoT captioning
and sample generation, and gain the VRAM back. On a card shared with ComfyUI
that is the right default; it is why the LM follows `resident` rather than
defaulting on.

### The variant map is explicit

Upstream names the 2B family `acestep-v15-turbo` and the 4B family
`acestep-v15-xl-turbo`. There is no `acestep-v15-2b-turbo`. The service maps
puente's `variant` through a dict rather than interpolating it into a string,
because a config name that does not exist starts cleanly and then fails on the
first generation request, with nothing to indicate the name was the problem.
`tests/test_ace_step.py` pins both against the names in upstream's README.

## VRAM

This is the service that makes the residency policy concrete. Every prior
load/unload collision on this host has come from GPU 1 (the 16 GB card) holding
~13 GB between Voicebox and Ollama's classroom preload. ACE-Step's ~4.7 GB does
not fit there alongside them, so:

- **Pin it deliberately** (`gpu:`), and
- **Leave `resident: false`** unless the card has room.

Adding it without doing both is how the 2026-10-10 boot race happens again.

## Running (2026-11-19)

Built from upstream **`main` pinned at `ca1e85fe`**, running on the 3090
(GPU-15c8ed7d), API mode on `:8002`. Verified end-to-end: 30 s song generated
and downloaded, ~5.7 GB resident after generation, GPU 1 untouched.

**PR [#1302](https://github.com/ace-step/ACE-Step-1.5/pull/1302) (keep
requested `vocal_language` over CoT detection): assessed, run for a day,
reverted.** Its base was exactly our pin and it merged clean, so we briefly
ran GitHub's merge ref (`refs/pull/1302/merge`) — no fork needed. The fix is
sound but governs only the DiT conditioning header: describe mode still
authors lyrics in a language of its own choosing (Russian, first post-fix
run), and the app's prompt+lyrics path works identically with or without it.
With the Ollama-lyrics workaround carrying the load, a private build buys
nothing. **Re-visit if the PR merges or v0.1.9 lands**; the re-test is: two
describe-mode runs with `vocal_language: "en"` — if both come back English,
describe mode graduates from "surprise me" to usable.

Rebuild gotcha: `puente up ace_step` skips the build when the image already
exists, even if `build_ref` changed. Force it:
`docker compose -f ~/.puente/docker-compose.yml build ace-step && … up -d ace-step`.

Two gaps were found and fixed the day it first ran — both invisible until a
container actually starts:

- **The image boots the Gradio UI, not the API.** Upstream's Dockerfile defaults
  `ACESTEP_MODE=gradio` (:7860) while puente's fragment publishes `port` and
  healthchecks `/health`. The fragment now sets `ACESTEP_MODE=api` and
  `ACESTEP_API_PORT` to the same port it publishes. Consequence worth knowing:
  **API mode means no Gradio UI** — upstream's entrypoint runs one or the other,
  never both.
- **`cpu_offload` was a dead knob.** Documented on `AceStepConfig`, never wired
  to upstream's `ACESTEP_OFFLOAD_TO_CPU`. Now wired, pinned by test.

Note `keep_alive` is still declarative-only: upstream exposes no keep-alive env
var, so the field records intent for the residency actuator (see
[demand.md](demand.md)) rather than controlling this container. Idle offload is
`cpu_offload`'s job.

## Using it: the REST API (verified)

Async task API. Three calls, same host — `http://192.168.20.120:8002` on this
box (no auth; it is LAN-only until a proxy door is added):

```bash
HOST=http://192.168.20.120:8002

# 1. Submit — returns {"data":{"task_id":"...","status":"queued"}}
curl -s -X POST $HOST/release_task -H 'Content-Type: application/json' -d '{
  "prompt": "gentle acoustic folk, warm female vocals, fingerpicked guitar",
  "lyrics": "[Verse]\nMorning light on garden rows\n...\n[Chorus]\nGrow a little every day",
  "audio_duration": 30,
  "batch_size": 1
}'

# 2. Poll — status: 0 = running, 1 = done, 2 = failed
curl -s -X POST $HOST/query_result -H 'Content-Type: application/json' \
  -d '{"task_id_list": ["<task_id>"]}'

# 3. Download — the "file" URL from the result (path must stay URL-encoded)
curl -s "$HOST/v1/audio?path=%2Fapp%2F.cache%2Facestep%2Ftmp%2Fapi_audio%2F....mp3" -o song.mp3
```

Helpers: `GET /health`, `GET /v1/stats` (queue depth, avg job seconds),
`GET /v1/models`, `POST /v1/init` (hot-swap DiT/LM without restarting).

### What you must supply vs what it invents

| You provide | It fills in | Needs LM? |
| --- | --- | --- |
| `prompt` (style/genre) + `lyrics` (`[Verse]`/`[Chorus]` tags) | nothing — direct DiT generation | **no** |
| `audio_duration` (10–600 s) | — (honoured exactly: 30 → 30.02 s) | **no** |
| only `sample_query` ("a soft Bengali love song") | caption, lyrics, metas, duration | **yes** |
| `prompt`+`lyrics` with `use_format: true` | rewritten/enhanced both | **yes** |
| nothing (metas empty) | `bpm`, `key_scale`, `time_signature`, duration | **yes** |

`thinking: true` (LM writes audio codes for the DiT) also needs the LM. This
box now runs `resident: true` (flipped 2026-11-19 for describe mode; ~2 GB
extra, `cpu_offload` drops it to RAM between requests). With the LM off the
server auto-disables CoT flags and completes plain text2music; LM-only modes
fail rather than hang.

### Describe mode: creative, not obedient (verified)

Four runs of the same one-liner: 144 s **Vietnamese**, 184 s **Danish**,
188 s **Swedish**, then English — each ignoring `audio_duration` (30–45 s
asked, 144–188 s delivered). Verified knobs, in order of usefulness:

- **Language**: `vocal_language: "en"` is ignored in describe mode, as is
  `use_cot_language: false` (the LM detects language itself and overrides).
  The lever that worked: **say it in the query text** — `"...with lyrics in
  English"` produced English lyrics. Not a guarantee, just the only lever
  that moved it.
- **Length**: nothing worked — not `audio_duration`, not metas. Describe mode
  duration is the LM's decision, 10–600 s.
- Style drifts too (a "birthday for grandma" prompt yielded lyrics about a
  rusted swing and a concrete jungle).

Fun as a "surprise me" button, wrong tool for controlled output.

`/format_input` (LM turns a one-liner into structured caption+lyrics+metas)
*does* honour `duration` and `language` — but leans `[Instrumental]` even when
asked for sung vocals with an empty lyric scaffold. Its 1.7B LM is a music
planner, not a lyricist.

### The pattern that works for a simple front-end

Don't ask ACE-Step to write lyrics. Have the app call **Ollama** (llama3.1 /
gemma4, already on this host) to write them, then submit prompt + lyrics +
`audio_duration` + `vocal_language: "en"` — all four honoured exactly, fully
local, nothing leaves the box. Keep `sample_query` as the random-take button.
`resident: true` stays worthwhile regardless: `thinking: true` (better DiT
quality), metadata backfill and describe mode all key off it.

### Parameters worth setting

| Param | Default | Note |
| --- | --- | --- |
| `audio_duration` | null | **Set it when the LM is off** — nothing else will. 10–600 s |
| `batch_size` | 2 | Generates **two files per task** unless set to 1 |
| `audio_format` | mp3 | flac, wav, wav32, opus, aac |
| `vocal_language` | en | Lyrics language, 50+ supported |
| `bpm` / `key_scale` / `time_signature` | null | "C Major", "Am", "4" = 4/4 |
| `inference_steps` | 8 | Turbo's sweet spot; base models want 32–64 |
| `seed` / `use_random_seed` | random | Pin to reproduce a take |
| `task_type` | text2music | Also `cover`, `repaint`, `extract` (audio-in, via multipart upload) |

First request on a cold host downloads the DiT (and, oddly, the LM + embedding
weights) — minutes at ~40 MB/s, queued not failed; later requests are seconds.