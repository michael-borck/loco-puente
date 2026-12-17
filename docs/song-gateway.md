# Song gateway: one song API, three engines

**ACE-Step's REST API, with a `model` field that picks the engine.** A client
written for ACE-Step (Canturia) points its `base_url` at the gateway and keeps
working unchanged. Sending `model: "yue2"` or `model: "heartmula"` is the only
addition needed to use the other engines.

```
client ──(ACE-Step API, model: "yue2")──► song-gateway :8003
                                            ├─ acestep    → proxied to ace-step :8002 (3090)
                                            ├─ yue2       → worker process  ┐ 4060 Ti, one at a time:
                                            └─ heartmula  → worker process  ┘ swap on request, unload when idle
```

Voicebox does the same for speech (its `engine` field). This is that pattern
for songs; Voicebox itself has no music engines.

## Why these three (bake-off, 2026-12-17)

Same lyrics and style (indie pop, two verses and two choruses) through each
engine, lyrics checked by Whisper large-v3 via Speaches:

| | **YuE2-3B** | **HeartMuLa-3B** | **ACE-Step 1.5** |
|---|---|---|---|
| Card | 4060 Ti | 4060 Ti | 3090 |
| Song | 80 s | 76 s | 90 s (as asked) |
| Time | **107 s** | 422 s | **23 s** warm |
| Peak VRAM | **8.3 GB** | 13.2 GB (lazy load) | about 3.5 GB above resident |
| Host RAM | 9.1 GB | 6.6 GB | (container) |
| Lyrics recovered | **100 %** | **100 %** | 72 % (dropped verse 1) |
| Licence | CC-BY-NC-4.0 weights | Apache-2.0 | MIT |

All three sounded good in their own way, so all three are offered. YuE2 is the
middle road: near-real-time, under 9 GB, every lyric sung. Note that YuE2's
README asks for 24 GB of VRAM; on this host it peaked at 8.3 GB with a 14 GiB
budget. YuE (v1) really did need 24 GB of BF16, which is why it lost to
ACE-Step in [ace-step-api.md](ace-step-api.md).

## Using it (verified)

The same three calls as ACE-Step, on port 8003:

```bash
HOST=http://192.168.20.120:8003

# 1. Submit. Omit model for the default engine (acestep).
curl -s -X POST $HOST/release_task -H 'Content-Type: application/json' -d '{
  "model": "yue2",
  "prompt": "upbeat indie pop, warm female vocal, jangly guitar",
  "lyrics": "[Verse]\nCoffee cups and open books\n...\n[Chorus]\nWe are learning how to fly",
  "vocal_language": "en",
  "audio_format": "mp3"
}'
# -> {"data":{"task_id":"gw-…","status":"queued"},"code":200,…}

# 2. Poll. status 0 = queued/running, 1 = done, 2 = failed.
#    progress_text says what it is doing: "loading YuE2 3B", "nar 20/32", …
curl -s -X POST $HOST/query_result -H 'Content-Type: application/json' \
  -d '{"task_id_list": ["gw-…"]}'

# 3. Download the "file" URL from data[0].result (a JSON string, as in ACE-Step).
curl -s "$HOST/v1/audio?path=%2Fdata%2Foutputs%2Fgw-…%2Fsong-0.mp3" -o song.mp3
```

`GET /v1/models` lists every engine with what it honours, so a client can grey
out the controls an engine would ignore:

```json
{"id": "yue2", "label": "YuE2 3B", "loaded": false,
 "capabilities": {"duration": false, "seed": true, "sample_query": false,
                  "instrumental": false, "thinking": false}, "vram_gb": 9.0}
```

`GET /health` reports the loaded engine, queue depth, and ACE-Step's own health.

### What each engine does with ACE-Step's fields

| Field | acestep | yue2 | heartmula |
|---|---|---|---|
| `prompt` | caption | style text (language prepended from `vocal_language`) | tags |
| `lyrics` | ✓ | ✓ required | ✓ required |
| `audio_duration` | exact | **ignored**: length follows the lyrics | a maximum, not a target |
| `seed` / `use_random_seed` | ✓ | ✓ | ✓ |
| `sample_query` (describe mode) | ✓ | refused (400) | refused (400) |
| `[Instrumental]` | ✓ | refused (400) | refused (400) |
| `thinking`, `bpm`, `key_scale`, `task_type` ≠ text2music | ✓ | ignored / refused | ignored / refused |
| `batch_size` | ✓ (default 2) | capped at 2, run in turn | capped at 2, run in turn |
| `audio_format` | ✓ | mp3, wav, wav32, flac, opus, aac (ffmpeg) | same |

Refusing is deliberate: a client that asked for "surprise me" and silently got
something else cannot tell its request was misread.

Every route the gateway does not implement (`/v1/init`, `/format_input`,
`/v1/create_sample`, LoRA routes, …) is forwarded to ACE-Step, and any `model`
that is not `yue2` or `heartmula` (for example `acestep-v15-xl-turbo`) goes to
ACE-Step unchanged.

## How it behaves on a shared card

- **One local engine loaded at a time.** A request for the other waits while the
  current one is unloaded and the new one loads: about a minute, or longer on a
  first-ever request while weights download.
- **Local jobs run one at a time** (one GPU). ACE-Step jobs skip that queue; they
  run on ACE-Step's own card.
- **Unload is a process exit.** Each engine is a worker process in its own venv
  (`/opt/yue2/.venv`, `/opt/heartmula/.venv`, because they pin different numpy and
  transformers). Ending the process is the one way to be sure all VRAM and pinned
  host memory comes back.
- **Idle unload** after `idle_unload` seconds (default 300) gives back the VRAM
  and 6 to 9 GB of host RAM.
- **Free-VRAM check before loading, naming who holds it.** Voicebox (~5.6 GB)
  and Docling share the 4060 Ti. Before loading, the gateway waits up to
  `vram_wait` seconds (default 600, checking every 10 s) for the engine's need
  (YuE2 9 GB, HeartMuLa 14 GB). `progress_text` says what it is waiting on:
  `waiting for 9 GB free VRAM on the RTX 4060 Ti (3.3 GB free; held by Voicebox 5.6 GB, Docling 1.2 GB)`.
  If it times out, the error names the holders on both cards. Holders are named
  by reading host process command lines through a read-only `/proc` mount
  (nvidia-smi reports host PIDs the container cannot otherwise see). That mount
  exposes every host process's command line, not its environment, to this
  container.
- **It never waits on itself.** Local jobs run one at a time, and a request for
  the other engine unloads the current one first. The wait is only ever for other
  services. ACE-Step songs never wait here; they run on ACE-Step's card.
- **Borrowing the 3090 (`fallback_gpu`).** The container sees both cards and pins
  each engine to one by UUID. After `fallback_after` seconds (60) of waiting for
  the primary, an engine in `fallback_engines` (YuE2 only by default) may load on
  the fallback, if it leaves `fallback_margin_gb` (4) free there. The margin is
  for ComfyUI, which sizes its work by what is free when its next job starts.
  HeartMuLa's 14 GB is not allowed by default. An engine loaded on the fallback
  stays there until it idles out (`idle_unload`) or the other engine is wanted.
  Verified 2026-12-17: with 12 GB occupied on the 4060 Ti, a YuE2 request waited
  60 s, then loaded on the 3090 and finished (`/health` reports `loaded_gpu`).
- **Outputs are kept `retention_hours`** (24) and forgotten on restart: the task
  table is in memory.

## Config

```yaml
  song_gateway:
    enabled: true
    port: 8003
    gpu: GPU-<uuid>               # the card with 9-14 GB free, not ComfyUI's
    engines: [acestep, yue2, heartmula]
    default_engine: acestep       # keeps ACE-Step clients' behaviour unchanged
    models_dir: /mnt/data/song-gateway   # ~28 GB of weights; default {data_dir}/song-gateway/models
    # acestep_url: http://ace-step:8002
    # idle_unload: 300
    # vram_wait: 600
    # retention_hours: 24
    # yue2_budget_gib: 14
    # heartmula_lazy_load: true   # false keeps both modules resident: faster, more VRAM
    fallback_gpu: GPU-<uuid>      # optional second card; both must be UUIDs
    # fallback_engines: [yue2]
    # fallback_margin_gb: 4
    # fallback_after: 60
```

Weights download on first use into `models_dir` (`hf/` for YuE2's Hugging Face
cache, `heartmula/` for HeartMuLa's three checkpoints). They are not in the
image, so a rebuild never re-downloads them.

Rebuild after changing the gateway code (`puente up` skips the build when the
image exists):
`docker compose -f ~/.puente/docker-compose.yml build song-gateway && … up -d song-gateway`.

## Verified through the gateway (2026-12-17)

Same short song (one verse, one chorus, `audio_duration: 30`, seed 42), each
engine requested by `model` through port 8003:

| Engine | Result | Wall time | Notes |
|---|---|---|---|
| acestep | 30.0 s song | 118 s | Cold: ACE-Step had just restarted and loaded DiT and LM. Warm is about 20 s. |
| yue2 | 39.4 s song | 74 s (57 s generating) | Loaded in 11 s from a warm page cache. Length follows the lyrics. |
| heartmula | 30.1 s song | 507 s (472 s generating) | First run includes torch.compile building kernels; YuE2 was unloaded first (swap took 7 s). |
| heartmula | 30.1 s song | 355 s (344 s generating) | Weights on the HDD (`/mnt/data`, about 63 MB/s): `lazy_load` re-reads 21 GB per song. |
| heartmula | 30.1 s song | **290 s (245 s generating)** | Weights moved to NVMe, the default `{data_dir}/song-gateway/models`. |

A refused request (`model: yue2` with `sample_query`) returns HTTP 400 with
ACE-Step's envelope and a reason.

### Deployment gotchas found on first start

- **Container as the operator's uid needs `USER`/`LOGNAME`.** torch's compile cache
  calls `getpass.getuser()`; with no passwd entry for uid 1000 that raised a
  `KeyError` mid-song. The image sets both.
- **HeartMuLa needs a C compiler.** Part of its pipeline goes through
  `torch.compile`, and Inductor builds Triton kernels with `cc`. The image adds
  gcc. Without it the song fails minutes in.
- **HeartMuLa's weights want an SSD.** With `heartmula_lazy_load: true` every song
  re-reads about 21 GB. On this host `models_dir` is on the HDD (`/mnt/data`), which
  explains much of 344 s for a 30 s song against 422 s for a 76 s song in the
  bake-off, when the files were still in the page cache. YuE2 is barely affected:
  it loads once and stays resident until the idle unload. Moved to NVMe, the same
  song took 245 s; this host now keeps the weights on NVMe.
- **Bind sources must exist before the first start.** Started with plain
  `docker compose`, Docker created `song-gateway/data` as root and the gateway
  crash-looped on `mkdir /data/home`. `puente up song_gateway` runs `pre_start`,
  which creates them as the operator.

## Implementation notes

- `app/core.py`: engine resolution, request translation, ACE-Step's response
  shapes. Stdlib only, unit-tested in `tests/test_song_gateway.py`.
- `app/server.py`: FastAPI routes, the engine manager (queue, swap, VRAM wait,
  idle unload), the proxy to ACE-Step.
- `app/worker.py`: one engine, loaded once, JSON lines over stdin and a private
  copy of stdout. fd 1 is pointed at stderr before the libraries load, because
  both print to stdout and a stray print would corrupt the protocol.
- HeartMuLa's `torchaudio.save` needs torchcodec on torchaudio 2.10; the worker
  routes that one call to soundfile instead.
- `yue2-requirements.txt` and `heartmula-requirements.txt` lock both engines for
  cp312, because neither upstream commits a lockfile. YuE2's is exported from the
  environment that produced the bake-off songs
  (`uv export --no-dev --extra cuda --no-emit-project --no-hashes`).
  HeartMuLa's is resolved from heartlib's `pyproject.toml`. An earlier unlocked py3.10 install resolved
  `datasets 2.14` against `pyarrow 25`, which no longer has `PyExtensionType`.
  Regenerate with
  `uv pip compile --python-version 3.12 --python-platform x86_64-manylinux_2_28 pyproject.toml`.
