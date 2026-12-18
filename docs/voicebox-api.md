# Voicebox Voice-Clone & TTS API

How to clone a voice and generate speech with it via Voicebox's HTTP API. Voicebox
is **the TTS service for this box**. An external tool needing TTS should target it.

> **Verified** 2026-07-07 against a live Voicebox (`puente up voicebox`, port
> 17493): all documented endpoints exist in its OpenAPI spec, and creating a
> cloned-voice profile via `POST /profiles` works. Voicebox exposes interactive
> FastAPI docs at `/docs` (and the raw schema at `/openapi.json`), the
> authoritative reference if the API evolves.

---

## What Voicebox is (and how it relates to Chatterbox)

Voicebox is a self-hosted **voice studio** with a FastAPI backend. It is
**multi-backend**: its `engine` parameter selects the TTS model:
`qwen`, `qwen_custom_voice`, `luxtts`, `chatterbox`, `chatterbox_turbo`,
`tada`, `kokoro`. So Voicebox can even drive Chatterbox internally.

It is **not** a thin UI over the standalone Chatterbox server; it's an
independent stack. As a provider it offers a clean "profile + generate" model.

**Endpoint:** `http://<box>:17493` (default port). Add an nginx-proxy-manager
host (e.g. `voice.locopuente.org`) for public/TLS access, like the other
services. FastAPI exposes interactive docs at `/docs`; use it to confirm
schemas live.

---

## The voice-clone model: profiles + samples

Voicebox clones a voice as a **profile** built from one or more **samples**
(reference audio + its transcript). You then generate speech against the
profile. Three steps:

### 1. Create a voice profile

```
POST /profiles
Content-Type: application/json

{
  "name": "Lecturer A",
  "description": "Course narration voice",
  "language": "en",
  "voice_type": "cloned"
}
```
Returns a `VoiceProfileResponse` with an `id` (the `profile_id`).

Languages: `zh en ja ko de fr ru pt es it he ar da el fi hi ms nl no pl sv sw tr`.

### 2. Add a sample (this is the clone)

Upload reference audio + the exact text spoken in it (multipart form):

```
POST /profiles/{profile_id}/samples
Content-Type: multipart/form-data

file=@reference.wav
reference_text=The exact words spoken in the reference clip.
```
Accepted audio: `.wav .mp3 .m4a .ogg .flac .aac .webm .opus`.
Returns a `ProfileSampleResponse`. Add multiple samples for a better clone.

### 3. Generate speech with the cloned voice

```
POST /generate
Content-Type: application/json

{
  "profile_id": "<id from step 1>",
  "text": "Text to speak in the cloned voice.",
  "language": "en",
  "engine": "chatterbox",
  "seed": null,
  "normalize": true
}
```
Returns a `GenerationResponse` with an `id` and (when finished) `audio_path`,
`duration`, `status`.

`engine` options: `qwen` (default) | `qwen_custom_voice` | `qwen_voice_design` |
`luxtts` | `chatterbox` | `chatterbox_turbo` | `tada` | `kokoro` | `omnivoice`. For long text, tune
`max_chunk_chars` (default 800) and `crossfade_ms` (default 50).

### 4. Fetch the generated audio

```
GET /audio/{generation_id}
```
Streams the audio file. (Also `GET /history/{generation_id}/export-audio`.)

**Async note:** `/generate` may return `status: "generating"`. Poll
`GET /generate/{generation_id}/status` until complete, or use the streaming
variant `POST /generate/stream`.

---

## Minimal provider flow (pseudocode)

```python
B = "http://box:17493"

# one-time per voice: create profile + add sample(s)
pid = post(f"{B}/profiles", json={"name": "Lecturer A", "language": "en",
                                   "voice_type": "cloned"})["id"]
post(f"{B}/profiles/{pid}/samples",
     files={"file": open("reference.wav", "rb")},
     data={"reference_text": "The exact words in the clip."})

# per generation:
gen = post(f"{B}/generate", json={"profile_id": pid, "text": "Hello world",
                                  "engine": "chatterbox"})
# poll if needed:
while get(f"{B}/generate/{gen['id']}/status")["status"] == "generating":
    sleep(1)
audio = get_bytes(f"{B}/audio/{gen['id']}")
```

Reuse the `profile_id` across many generations: cloning (steps 1 and 2) is one-time
per voice; step 3 is per utterance.

---

## Two-voice podcast pattern (verified 2026-11-19)

**One voice per call.** `/generate` takes a single `profile_id`; there is no
script-to-dialogue endpoint. A two-host podcast is per-turn calls alternating
profiles, stitched client-side — `ffmpeg -f concat` on the returned WAVs did
it in one line.

Built-in (no reference audio needed) voices exist on the **kokoro** engine only —
54 of them (`GET /profiles/presets/kokoro`: `af_heart`, `am_michael`, `bm_george`,
…; the prefix encodes language+gender). Binding one is a profile with two extra
fields the API does not advertise anywhere except its 422:

```
POST /profiles {"name": "Podcast — Host", "voice_type": "preset",
                "language": "en", "preset_engine": "kokoro",
                "preset_voice_id": "af_heart"}
```

Gotchas found on the way:

- **`/generate/{id}/status` is an SSE stream** (`data: {...}` events, and
  `Content-Type: text/event-stream`), not the plain JSON the pseudocode below
  implies. Parse the `data:` prefix or use `POST /generate/stream`.
- **Stale CUDA context after a driver upgrade.** Five weeks of container uptime
  across an NVIDIA driver bump produced `CUDA error: CUDA-capable device(s)
  is/are busy or unavailable` on *every* generation while `nvidia-smi` showed
  the card idle. A `docker restart puente-voicebox` fixed it; both test
  generations then completed. If TTS fails with that error and the GPU is
  visibly free, restart before debugging anything else.

Voicebox sits on GPU 1 (4060 Ti), so a podcast pipeline can run TTS while
ACE-Step/ComfyUI work the 3090 — intro music and dialogue do not contend.
From off-box: `http://192.168.20.120:17493` on the LAN, or the Caddy doors
(`voicebox.locopuente.org`, bearer `VOICE_TOKEN`; `voice.locopuente.org`,
basic auth).

---

## Upgrade to 0.7.3 (2026-12-18)

Built from `michael-borck/voicebox` branch `puente-0.7.3`: upstream v0.7.3 plus
the idle-unload commits (open upstream as jamiepine/voicebox#889) plus a torch
cap. `VOICEBOX_IDLE_UNLOAD_SECONDS=600` comes from the service class.

- **New engines:** `qwen_voice_design` and `omnivoice`. A **designed** profile
  is a voice made from a written description, no reference audio:
  `POST /profiles {"name": ..., "voice_type": "designed", "design_prompt": "A warm woman in her thirties, light Australian accent, upbeat radio host"}`,
  then `/generate` with `"engine": "qwen_voice_design"`.
- **OpenAI-compatible** `POST /v1/audio/speech` and `/v1/audio/transcriptions`.
- **Host/Origin guard:** no `VOICEBOX_ALLOWED_HOSTS` needed here. Docker
  connections never arrive on loopback, and Caddy passes the Host through so
  the browser Origin matches.
- **Idle unload now frees every engine.** The original patch only freed Qwen,
  so Kokoro and Chatterbox stayed on the 4060 Ti. Verified live: "unloaded
  KokoroTTSBackend, QwenVoiceDesignBackend, ChatterboxTTSBackend", 8.5 GB to
  188 MB.
- **torch must stay below 2.16.** 2.16 removed `torch.jit.script`, which
  curated-transformers (Kokoro) and linacodec (LuxTTS) call at import:
  `module 'torch.jit' has no attribute 'script'` (jamiepine/voicebox#1483). A
  cap in requirements.txt is not enough, because each Dockerfile `pip install
  --prefix=/install` step re-resolves torch, and the Qwen3-TTS git install
  pulled 2.16 back in. The fork's Dockerfile sets `PIP_CONSTRAINT` with
  `torch<2.16`. Check after any rebuild:
  `docker exec puente-voicebox python -c "import torch; print(torch.__version__)"`.
- Pre-upgrade backup of the db, profiles and generations:
  `~/.puente/backups/voicebox-0.5.0-2026-12-18`.

For whole-dialogue alternatives (VibeVoice, MOSS-TTSD) see
`eval/voice-bakeoff/`.

---

## What happened to Chatterbox?

**Retired** (2026-07-09). Voicebox bundles a `chatterbox-tts` engine, so running a
separate Chatterbox container was pure redundancy, and it was holding a GPU.

- **Voicebox (:17493)**: the active TTS. Named profiles, multiple engines
  (including `chatterbox`), effects, personality rewriting. Runs on GPU 1.
- **Chatterbox (was :8004)**: `enabled: false`. **Nothing listens on that port.**

So there is no provider choice to make any more: target Voicebox. If you specifically
want Chatterbox's model, select it as an *engine* within Voicebox rather than running
a second service. See `service-topology.md`, and `chatterbox-api.md` for the history.
