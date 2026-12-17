# Song gateway (Batuta): one music API, songs and instrumentals

The song gateway is [Batuta](https://github.com/michael-borck/batuta)
([batuta.borck.dev](https://batuta.borck.dev)). It started in this repo and is now
its own project. Batuta's README and docs cover the API, every setting, the
engines and the bake-off. This page covers how Puente runs it on this host.

**ACE-Step's REST API, with a `model` field that picks the engine.** A client
written for ACE-Step (Canturia) points its `base_url` at port 8003 and keeps
working. `model: "yue2"` or `model: "heartmula"` selects the other song
engines; `model: "stable-audio"` or `"stable-audio-fast"` makes an instrumental
(lyrics `[Instrumental]` or none).

```
client ──(ACE-Step API, model: "yue2")──► song-gateway :8003 (Batuta)
                                            ├─ acestep            → proxied to ace-step :8002 (3090)
                                            ├─ yue2               → worker ┐
                                            ├─ heartmula          → worker │ 4060 Ti, one at a time;
                                            ├─ stable-audio       → worker │ YuE2 may borrow the 3090
                                            └─ stable-audio-fast  → worker ┘
```

| `model` | Makes | On this host |
|---|---|---|
| `acestep` | songs and instrumentals | 3090, ~20 s per song |
| `yue2` | songs | 4060 Ti, about real time |
| `heartmula` | songs | 4060 Ti, ~5x slower than real time |
| `stable-audio` | instrumentals up to 380 s | 4060 Ti, ~1 s per 30 s, 5.1 GB |
| `stable-audio-fast` | instrumentals up to 120 s | 4060 Ti, ~0.5 s per 30 s, 1.7 GB |

The instrumental bake-off (2026-12-17) also tried MusicGen Large: 73 s per 30 s,
7.6 GB, mono and non-commercial, so it was left out.

## On this host

- **4060 Ti is primary**, shared with Voicebox (~5.6 GB) and Docling. HeartMuLa
  (14 GB) usually fits only while Voicebox is unloaded.
- **YuE2 may borrow the 3090** after waiting 60 s for the 4060 Ti, with 4 GB left
  over for ComfyUI. HeartMuLa may not. Verified 2026-12-17: with 12 GB occupied
  on the 4060 Ti, a YuE2 song waited 60 s, loaded on the 3090 and finished.
- **Weights on NVMe** in `~/.puente/song-gateway/models` (about 42 GB). On the HDD,
  HeartMuLa took 344 s to generate a 30 s song instead of 245 s, because lazy
  loading re-reads 21 GB per song.
- **Holders are named** through a read-only `/proc` mount, so a wait says
  `held by Voicebox 5.6 GB, Docling 1.2 GB`. That mount exposes every host
  process's command line (not its environment) to the container.
- **Stable Audio's weights were put in the cache by hand.** Its Hugging Face
  repos are gated (licence accepted on the operator's account, 2026-12-17), so
  they were downloaded with that account's token and copied, as real files, into
  `~/.puente/song-gateway/models/hf/hub/`. With them cached and no `HF_TOKEN`
  set, Batuta runs them offline, and the compose file carries no token. To
  update them, download again with a token and copy them over the same way
  (`cp -rL`: the host cache in `~/.cache/huggingface/hub` is a symlink farm on
  `/mnt/data`).
- **Stable Audio's licence asks for attribution.** The Stability AI Community
  License is free under US$1M revenue, but a service that offers the model to
  others must show "Powered by Stability AI". `/v1/models` returns it as each
  engine's `attribution`; Canturia should display it.
- **Public at `https://music.locopuente.org`**, bearer-gated by Caddy
  (`SONG_TOKEN` in `caddy/.env`; a copy in `~/.puente/song.token`). The
  original name, `song.locopuente.org`, was retired the same day, as was
  `musicgen.locopuente.org`, which pointed at the disabled `musicgen` service.
  DNS-only
  record, so Caddy holds the certificate and long downloads avoid Cloudflare's
  100 s limit. On the LAN, `:8003` stays open with no token, like ACE-Step on
  `:8002`, which is not published at all.

## Config

```yaml
  song_gateway:
    enabled: true
    port: 8003
    gpu: GPU-<uuid>               # the card with 3-14 GB free, not ComfyUI's
    engines: [acestep, yue2, heartmula, stable-audio, stable-audio-fast]
    default_engine: acestep       # keeps ACE-Step clients' behaviour unchanged
    fallback_gpu: GPU-<uuid>      # optional second card; both must be UUIDs
    # models_dir: {data_dir}/song-gateway/models   (keep it on an SSD)
    # acestep_url: http://ace-step:8002
    # idle_unload: 300
    # vram_wait: 600
    # retention_hours: 24
    # yue2_budget_gib: 14
    # heartmula_lazy_load: true
    # fallback_engines: [yue2]
    # fallback_margin_gb: 4
    # fallback_after: 60
    # environment: {GPU_OWNERS: "..."}   # any other Batuta setting
```

Each key maps to one of Batuta's environment settings
([configuration](https://github.com/michael-borck/batuta/blob/main/docs/configuration.md)).

## Updating Batuta

Puente builds Batuta from a pinned commit (`batuta_ref` in
`puente/services/song_gateway.py`), per ADR 0009, and names the image after it
(`batuta:<first 12 of the SHA>`). To update: change the SHA, then

```bash
docker compose -f ~/.puente/docker-compose.yml build song-gateway
docker compose -f ~/.puente/docker-compose.yml up -d --no-deps song-gateway
```

The build is about 10 GB (three engine venvs sharing one CUDA torch stack). Weights are not in
the image, so a rebuild never re-downloads them. Batuta is not yet published to
GHCR.

## Deployment gotcha

**Bind sources must exist before the first start.** Started with plain
`docker compose`, Docker created `song-gateway/data` as root and the gateway
crash-looped on `mkdir /data/home`. `puente up song_gateway` runs `pre_start`,
which creates them as the operator.
