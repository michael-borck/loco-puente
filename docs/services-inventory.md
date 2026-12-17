# Every service Puente can run

26 registered, 3 on by default. This is the full list and, more usefully, how it
divides, because "30 services" is a misleading number, and since
[ADR0012](adr/0012-localai-as-engine-and-the-catalog.md) most of them are
*declarations* rather than code.

## The three tiers

Puente no longer builds an AI engine, and it no longer hand-writes a service class
for every image it can run. What it owns is split by who writes the code:

| Tier | What it is | Where it lives |
| --- | --- | --- |
| **1: Ours** | Hardware assessment, residency policy, decision routing, GPU pinning, Caddy auth, lab-window scheduling | `puente/*.py` |
| **2: Capability pipelines** | ComfyUI + node ecosystems, SwarmUI, things no engine ships | `puente/services/` |
| **3: Catalog** | Pinned third-party images, declared | `puente/catalog/*.yml` |

Tier 3 is the part that changed most. Jupyter, Presenton and Open Notebook
were hand-written service classes; they are now YAML entries.
`puente catalog` lists them, `puente enable @research` installs the
search-and-RAG set, and adding a service Puente has never heard of no longer
needs a fork. The old office set (Stirling PDF, Excalidraw, Nodepad) was
pruned 2026-11-17: pure tools with no AI story (stocktake 2026-11).

## The opinionated set

The five capabilities a fresh install should provide. Note how many *services*
that takes, and how few are currently default-on.

| Capability | Service | Default | GPU | Notes |
| --- | --- | --- | --- | --- |
| **chat** | LocalAI | off | yes | The successor engine: OpenAI/Anthropic/ElevenLabs-compatible, 60+ backends ([ADR0012](adr/0012-localai-as-engine-and-the-catalog.md)) |
| | Ollama | **on** | yes | Still the default backend while LocalAI proves itself |
| | Open WebUI | **on** | no | The chat UI, a *client* of the engine, not the owner |
| | llama.cpp | off | yes | Alternative backend for small cards ([ADR0010](adr/0010-llamacpp-for-small-card-hardware.md)) |
| | LibreChat | off | no | Alternative chat UI, with login and rooms |
| **image** | ComfyUI | off | yes | Tier 2: SDXL, FLUX, and the node host for the video/avatar work |
| | SwarmUI | off | yes | The opinionated image door; drives the *same* ComfyUI |
| | Fooocus | off | yes | **Legacy** catalog entry (first GPU entry); the pre-SwarmUI UI |
| **voice** | Voicebox | off | yes | The active TTS, voice cloning included (~5.6 GB) |
| | Speaches | off | yes | Whisper STT + Kokoro TTS, OpenAI-compatible |
| **song** | ACE-Step | off | yes | Lyrics to song, ~4.7 GB ([docs](ace-step-api.md)) |
| | Song gateway (Batuta) | off | yes | ACE-Step's API in front of ACE-Step, YuE2 and HeartMuLa; pick with `model` ([docs](song-gateway.md), [Batuta](https://github.com/michael-borck/batuta)) |
| | MusicGen | off | yes | **Legacy** catalog entry; instrumental audio, GPL-3.0 image |
| **search** | SearXNG | **on** | no | Private meta-search. The one catalog entry that is default-on |

**The gap:** three of the five capabilities are not on by default. A fresh
install gives chat and search; image, voice and song require opting in. That is
not yet the opinionated set `docs/vision.md` promises, and it is the most
substantive open decision in the project.

Note that ACE-Step is no longer a Puente service in the sense it was: LocalAI
has served it since February 2026, and it is kept here because its own container
pins a different torch build from ComfyUI's ([AceStepConfig](ace-step-api.md)).

## Infrastructure: not a capability, but what makes the others reachable

| Service | What it is | Default |
| --- | --- | --- |
| **Caddy** | Reverse proxy, automatic TLS, per-service auth | off |
| **portal** | The launcher page, a *client* of the service APIs | off |
| **Uptime Kuma** | Service monitoring and alerting | off |
| **Glances** | CPU, RAM, disk, GPU, container metrics | off |
| **tutor-admin** | Tutor-facing LibreChat account admin (ADR0006) | off |

## Research and knowledge

| Service | What it is | GPU | Source |
| --- | --- | --- | --- |
| AnythingLLM | RAG workspaces over documents | no | catalog (builtin) |
| Open Notebook | NotebookLM-style: podcasts, quizzes, notes | no | catalog |
| Vane | AI metasearch over SearXNG | no | service |
| CiteSight | Citation extraction | no | service |
| DeepTutor | Research assistant and tutoring | no | service |

## Tools: all catalog, all CPU-only, all opt-in

`puente enable @research` installs SearXNG, AnythingLLM and Open Notebook.
Jupyter (the large-data backend for the harness's code interpreter) and
Presenton (AI slide decks, MCP) are enabled by name. Open Terminal (code
sandbox) is a standalone entry.

## Video and avatar: ComfyUI add-ons, not services

These are *nodes inside ComfyUI*, gated by their own flags, not separate
containers. This is the clearest example of why Tier 2 exists:

`install_sadtalker` · `install_wav2lip` · `install_liveportrait` (+ animal) ·
`install_wan_s2v`

`wan_s2v` is the one worth knowing about: audio-driven video with no face
detector anywhere in its path, so it works on **non-human** characters: teddy
bears, robots. At ~22 GB it needs a 24 GB card to itself.

## Honest notes

- **ComfyUI is the host for six capabilities** (image, video, four avatar
  systems) behind one container and one GPU reservation. It is the most
  depended-on service in the stack and the most contended.
- **SwarmUI is not a separate ComfyUI.** It drives `puente-comfyui` by URL. That
  is why `puente-boot.service` waits on ComfyUI's healthcheck, and why ADR0008
  exists.
- **Pruned 2026-11-17** (stocktake, Decision C): Chatterbox deleted (Voicebox
  subsumes it, voice cloning included); Fooocus and MusicGen moved to
  [catalog entries](../puente/catalog/legacy.yml) marked legacy — the first
  GPU catalog entries, the generator now emits their GPU reservation. SwarmUI
  is *not* superseded: it is the opinionated image door (stocktake 2026-11).
- **Most services are unreachable by the router today.** `puente/decide.py`
  maps eight capabilities onto six services; the rest are reachable only by
  naming them. That is deliberate for infrastructure (you would not route a user
  request to Caddy) but incomplete for the research and tools groups.
- **Routing follows the enabled engine, but only for text.** `ENGINE_CAPABILITIES`
  is `chat` and `coding` alone. LocalAI can also generate images and audio, and
  routing those to it would look like a simplification while switching off
  Tier 2 work: the S2V and avatar nodes, Voicebox's idle-unload fork, ACE-Step's
  separate torch build.
- **Two catalog entries stay hand-written.** SearXNG's settings file must be
  seeded before the container's first read, and AnythingLLM's `storage_path`
  adopts an existing install in place. They are declared in the catalog for their
  metadata and marked `implementation: builtin`.

## Where this is going

The inventory is larger than the product. A fresh install wanting "an AI stack
that works" needs about **eight services**: LocalAI or Ollama, Open WebUI,
SearXNG, ComfyUI, Voicebox, ACE-Step, Caddy, portal. The rest should be
discoverable through `puente catalog` rather than listed here.

## Parking lot (2026-11-19)

- **One-page API cheat sheet per service.** Started with
  [ace-step-api.md](ace-step-api.md) ("Using it" section: the three-call flow,
  what you supply vs what the model invents, the knobs that matter). The
  pattern fits every service with an HTTP surface: voicebox, speaches,
  ComfyUI's node API, LocalAI. Same shape each time — curl flow, param table,
  gotchas verified on the running service, not transcribed from upstream docs.
- **Portal should surface the how**, not just the where. The launcher card
  answers "is it up"; it does not answer "how do I call it". A per-service
  help panel (endpoint, minimal example, auth door) in
  `puente/templates/portal/` — rendered from the same metadata the cards
  already carry — would close that without becoming a docs site. Revisit when
  the portal UI gets its next look; the two items above are one decision.