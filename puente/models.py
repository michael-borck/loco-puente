"""Pydantic models for puente.yml configuration."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator


class OllamaInstance(BaseModel):
    name: str = "primary"
    # Same convention as ServiceConfig.gpu: UUID preferred, index accepted.
    gpu: str | int | None = None
    port: int = 11434
    models: list[str] = Field(default_factory=lambda: ["llama3.1:8b-q4_k_m"])


class LlamaCppInstance(BaseModel):
    """One `llama-server` process — one model, one port.

    llama-server serves a single GGUF, so "several models" means several
    instances. That mirrors Ollama's shape deliberately: the two backends are
    meant to be swappable, and keeping the config shape identical is what makes
    that cheap.
    """

    name: str = "primary"
    # Filename under the models directory, or a bare model name to resolve
    # against `hf_repo`. Never a path — the container only sees the mount.
    model: str = ""
    #: "owner/repo" on the Hugging Face Hub. When set, the file is downloaded
    #: from `hf_file` on first use. Lets a fresh install run without the
    #: operator hand-placing a GGUF.
    hf_repo: str | None = None
    hf_file: str | None = None
    gpu: str | int | None = None
    port: int = 8081

    # -- memory placement, the reason this backend exists ------------------
    # Layers to keep in VRAM. "all" offloads everything; a lower number leaves
    # room for the other services sharing the card.
    n_gpu_layers: int | Literal["all"] = "all"
    # MoE expert offload: keep the routed experts of the first N layers in
    # SYSTEM RAM, leaving attention, KV and shared experts on the GPU. This is
    # the capability llama.cpp has and vLLM/SGLang/Ollama do not, and it is why
    # a large MoE model can use less VRAM than a small dense one. See the ADR.
    cpu_moe: int | Literal["all"] | None = None

    ctx: int = 8192
    parallel: int = 1
    #: Name the model answers to, so Open WebUI / LibreChat pickers can show
    #: something meaningful instead of a GGUF filename.
    alias: str | None = None
    #: Thinking/reasoning off for this instance. Sends reasoning_effort: none on
    #: the OpenAI endpoint; for classroom Q&A the thinking pass costs ~5x
    #: latency for no gain.
    disable_thinking: bool = False
    #: Extra llama-server flags, appended verbatim. Escape hatch for the long
    #: tail (flash attention, KV quantisation, sampling).
    extra_args: list[str] = Field(default_factory=list)


class ProxyConfig(BaseModel):
    """Reverse-proxy exposure for a service. Attach to a service's `proxy:`
    block to have the Caddy service publish it at a public hostname.

    Auth policy mirrors the stack convention:
      * "none"   — app has its own accounts, or is public by design
      * "basic"  — UI tool with no built-in login (HTTP Basic)
      * "bearer" — API-only endpoint gated by a token
    """

    host: str  # public hostname, e.g. swarmui.locopuente.org
    auth: Literal["none", "basic", "bearer"] = "none"
    # For auth="bearer": name of the env var holding the token (read from the
    # Caddy container's environment). Keeps secrets out of the committed config.
    # A list names several env vars, any one of which is accepted — that's what
    # makes rotation possible: add the new token, migrate clients, drop the old.
    token_env: str | list[str] | None = None
    # For auth="basic": name of the basic-auth user group in CaddyConfig.users
    # to require. Defaults to the sole group when there's exactly one.
    basic_group: str | None = None
    # For auth="basic": forward the authenticated username to the app in this
    # header (e.g. "X-Tutor-User"), for attribution in the app's own audit log.
    # Ignored for other auth modes, where Caddy has verified no identity to
    # forward. The app must never use it for authorisation: it is only
    # trustworthy because the app is unreachable except through Caddy.
    forward_user_header: str | None = None
    # Optional upstream port override. Defaults to the service's own port. Set it
    # when a hostname fronts a different port than the service default, or when
    # two hostnames share one backend (e.g. a UI + an API on the same service).
    port: int | None = None
    # Optional upstream host override. Defaults to CaddyConfig.upstream_host.
    # Set it for a standalone host on a different machine (e.g. 192.168.20.3).
    upstream: str | None = None
    # Filename of an HTML page served (as 503) when the upstream is unreachable,
    # instead of a bare 502. Relative to the caddy data dir's `offline/`. Use it
    # for services that are DOWN ON PURPOSE some of the time — e.g. LibreChat's
    # lab windows — so visitors see "closed until your lab" rather than a
    # browser error. Also covers unplanned outages, which is a bonus, not the
    # main goal.
    offline_page: str | None = None
    # CORS origins to allow for browser requests. When set, Caddy will:
    #   1. Respond to OPTIONS preflight requests without auth, with CORS headers
    #   2. Add Access-Control-Allow-Origin header to actual API responses
    # This is required for browser-based apps (e.g., GitHub Pages) to call the API.
    cors_origins: str | list[str] | None = None

    def token_envs(self) -> list[str]:
        """`token_env` as a list, whether it was written as one name or several.

        Both the Caddyfile generator and the secret-collection pass go through
        here so a scalar and a single-item list can never render differently.
        """
        if self.token_env is None:
            return []
        if isinstance(self.token_env, str):
            return [self.token_env]
        return list(self.token_env)


class ServiceConfig(BaseModel):
    enabled: bool = True
    install_method: Literal["docker", "native", "external"] = "docker"
    port: int | None = None
    # Which GPU this service is pinned to. Accepts a UUID string (preferred —
    # stable across reordering and reboots) or an integer index (legacy; valid
    # but silently wrong if the cards are ever re-enumerated).
    #
    # Left None, no GPU reservation is emitted at all — which does NOT mean "no
    # GPU": with the nvidia runtime as the Docker default, the container sees
    # every card. Set this explicitly whenever a service must not share.
    gpu: str | int | None = None
    managed: bool = True  # False = coexist with existing install
    environment: dict[str, str] = Field(default_factory=dict)
    review: bool = False  # True = surface in portal "Under Evaluation" section
    # Reverse-proxy exposure (Caddy service). A single block, or a list when the
    # service is published at several hostnames (e.g. a UI + an API route).
    proxy: ProxyConfig | list[ProxyConfig] | None = None

    @field_validator("gpu", mode="before")
    @classmethod
    def _normalise_gpu(cls, v):
        """Accept a bare YAML index as a string so both forms stay distinguishable.

        pydantic's int-first union would coerce "0" to 0 and then treat a UUID
        string as an int lookup. Keeping everything textual here lets
        `gpu.resolve_gpu` do one unambiguous match.
        """
        if isinstance(v, int):
            return str(v)
        return v


class AnythingLLMConfig(ServiceConfig):
    # Point at an EXISTING AnythingLLM storage dir to bring a hand-run install
    # under Puente without losing workspaces / embedded chatbots / vector data.
    # Defaults to Puente's own {data_dir}/anythingllm when None. Absolute path.
    storage_path: str | None = None
    # Set to the existing install's JWT_SECRET so embedded-chatbot embeds and
    # sessions keep working after migration. If None, AnythingLLM generates one.
    jwt_secret: str | None = None


class VoiceboxConfig(ServiceConfig):
    # Voicebox publishes no prebuilt image, so it builds from a git context —
    # upstream has no idle-model-unload, and an idle instance then pins its
    # weights (~5.6GB for qwen-tts-1.7B) until the process restarts, which is
    # most of a small card. We build from a fork carrying that patch
    # (jamiepine/voicebox#889); once it merges, drop build_ref to track upstream.
    #
    # Format: "owner/repo@ref". Bare "owner/repo" builds the default branch.
    # Set to None to build upstream jamiepine/voicebox.
    #
    # Pin @ref to a COMMIT SHA, not a branch name. A branch makes the build
    # non-reproducible: the same config produces a different image whenever the
    # branch moves, and the CI-published image would drift from what a local
    # build produces. The SHA of the branch head is what build-images.yml builds
    # from, so the two agree.
    build_ref: str | None = None

    # Prebuilt image published by .github/workflows/build-images.yml, preferred
    # over building from source. linux/amd64 only. Set to null to force a
    # source build (e.g. on arm64, or to pick up a newer voicebox commit).
    image: str | None = None


class LibreChatConfig(ServiceConfig):
    # LibreChat needs MongoDB. When install_method is "external", point at an
    # existing LibreChat instead of running app+mongo locally.
    mongo_uri: str | None = None  # override the bundled mongo (e.g. external Atlas)
    # LibreChat refuses to boot without a JWT secret, and encrypts stored
    # provider credentials with CREDS_KEY/CREDS_IV. Persisted here so sessions
    # and saved credentials survive a container recreate.
    jwt_secret: str | None = None
    jwt_refresh_secret: str | None = None
    creds_key: str | None = None
    creds_iv: str | None = None
    # OpenAI-compatible base URL for the Ollama custom endpoint. Override to
    # point at a remote or other Ollama; default reaches the host's own instance.
    ollama_base_url: str | None = None
    # Models offered in the picker. When set, ONLY these are exposed and the
    # live fetch from Ollama is disabled — pulling a new model does not add it
    # here. Empty/unset = fetch whatever Ollama currently has.
    models: list[str] = Field(default_factory=list)
    # Model used to generate conversation titles. Defaults to the last entry in
    # `models` (pin the smallest one there). LibreChat's own default is
    # 'current_model', which makes titling contend with the live chat for the
    # GPU and abort — avoid unless the card has room for two loaded models.
    title_model: str | None = None
    # Context window forced on every Ollama request from LibreChat. Set it when
    # a model's default context is too large to load on the host GPU — the
    # failure is a hard runner abort at load time, not a graceful degradation,
    # so the model appears in the picker and then 500s on first use.
    num_ctx: int | None = None
    # Turn reasoning OFF on thinking-capable Ollama models (gemma4, qwen3.5).
    # Sent as OpenAI's `reasoning_effort: none` on the /v1 endpoint (Ollama's
    # shim maps it to think:false); the native think:false and a Modelfile
    # param are both unavailable on this path. For classroom Q&A the thinking
    # pass roughly 5x'd latency for no gain — see the models comment in
    # puente.yml. Applies to every Ollama model in the picker.
    disable_thinking: bool = False
    # Add a companion "Ollama (thinking)" endpoint that serves the SAME models
    # with thinking left ON, so the picker offers each model both ways (Ollama →
    # model = off, Ollama (thinking) → model = on). For classroom side-by-side
    # comparison of the reasoning tradeoff. Same loaded weights, so no extra
    # VRAM. Only takes effect when disable_thinking is also true (otherwise the
    # primary endpoint already has thinking on and the companion is redundant).
    thinking_comparison: bool = False
    # Anthropic (Claude) endpoint. The key is read from the host environment —
    # named here, never stored here, so it stays out of git. `user_provided`
    # makes LibreChat prompt each user for their own key instead.
    anthropic_key_env: str | None = None
    anthropic_models: list[str] = Field(default_factory=list)
    # Email domains permitted to self-register. Enforced server-side in
    # AuthService (403 on mismatch), so it holds even with open registration.
    # Empty = any address may register.
    allowed_registration_domains: list[str] = Field(default_factory=list)
    # Resend (or any SMTP relay) for verification + password reset. Without
    # these, LibreChat auto-verifies new accounts and disables self-service
    # password reset. The API key belongs in the environment, not puente.yml.
    email_host: str | None = None
    email_port: int | None = None
    email_username: str | None = None
    email_password_env: str | None = None
    email_from: str | None = None
    email_from_name: str | None = None


class OllamaConfig(ServiceConfig):
    install_method: Literal["docker", "native", "external"] = "native"
    instances: list[OllamaInstance] = Field(
        default_factory=lambda: [OllamaInstance()]
    )


class LocalAIConfig(ServiceConfig):
    """LocalAI — the default engine from ADR0012 onward.

    Off by default *only* until the migration lands: enabling it alongside
    Ollama puts two inference servers on the same card, and the honest state of
    play is that one engine should be running. Set `ollama.enabled: false` when
    enabling this.
    """

    install_method: Literal["docker", "native", "external"] = "docker"
    enabled: bool = False
    #: Host directory holding models. When set, it is bind-mounted at /models and
    #: reused — so an operator's existing GGUF library is not re-downloaded.
    #: Leave as the literal string "default" (or None) to use the named volume.
    models_dir: str | None = None
    #: Backends to preload at boot. Installed on demand otherwise, which makes a
    #: cold first request depend on having internet.
    backends: list[str] = Field(
        default_factory=lambda: ["llama-cpp", "diffusers", "whisper"]
    )
    #: Default context size. Small on purpose: a 128k default on an 8 GB card is
    #: how a KV cache eats the model.
    context_size: int = 8192
    #: Concurrent requests. Raise only where VRAM genuinely allows it.
    parallel: int = 1
    #: Layers to offload to GPU. Lower it to leave room for ComfyUI / Voicebox.
    gpu_layers: int | None = None
    threads: int | None = None
    #: Expose CUDA to the container. Off means CPU-only inference.
    cuda: bool = True
    debug: bool = False
    #: Extra `local-ai run` flags, appended verbatim.
    extra_args: list[str] = Field(default_factory=list)


class LlamaCppConfig(ServiceConfig):
    """llama.cpp — GGUF inference with real control over where weights live.

    The alternative to Ollama, and the only one of the common servers that can
    keep MoE experts in system RAM while attention and KV stay in VRAM. That
    matters on a card shared with image, voice and song services: a large MoE
    model can end up using LESS VRAM than a small dense one.

    Off by default while it is being proven; see the ADR.
    """

    install_method: Literal["docker", "native", "external"] = "docker"
    # Off by default. Ollama is the proven path; this is the successor, and
    # enabling both at once would have two servers contending for the same card.
    enabled: bool = False
    default_port: int = 8081
    instances: list[LlamaCppInstance] = Field(default_factory=list)
    #: Host directory holding the GGUF files. Bind-mounted read-only into each
    #: container. Defaults to {data_dir}/llama.cpp/models.
    models_dir: str | None = None


class AceStepConfig(ServiceConfig):
    """ACE-Step 1.5 — lyrics-to-song generation.

    A separate service rather than a ComfyUI custom node, and not for tidiness:
    ACE-Step pins torch 2.10.0+cu128 while the ComfyUI image carries 2.6.0+cu124.
    Installing it into ComfyUI's venv would break one or the other. Its own
    container gets its own torch, its own GPU pin and its own healthcheck.
    """

    install_method: Literal["docker", "native", "external"] = "docker"
    #: "2b" is ~4.7GB of weights and fits beside other services; "xl" is the 4B
    #: DiT at ~9GB, which needs >=12GB free with offload. Default 2b because a
    #: card shared with ComfyUI and Voicebox has no room for the other.
    variant: Literal["2b", "xl"] = "2b"
    #: Keep weights resident instead of loading per request. Off by default: this
    #: is a VRAM policy decision, and on a contended card the honest default is
    #: "load when asked, give it back after".
    resident: bool = False
    #: Seconds an idle model stays in VRAM when resident is false. Zero evicts
    #: as soon as the last request finishes.
    keep_alive: int = 300
    #: Generation is CPU-offload aware: offload experts/tensors to system RAM so
    #: a model that does not fit still runs. Slower, but it is what makes a
    #: shared card viable.
    cpu_offload: bool = True
    #: "0.6B" / "1.7B" / "4B" — the 5Hz language model that adds thinking mode,
    #: CoT captioning and sample generation. Only loaded when resident is true.
    lm_model: str = "acestep-5Hz-lm-1.7B"
    #: vllm is faster but claims VRAM of its own; pt is lighter and the right
    #: default beside other services on the same card.
    lm_backend: Literal["vllm", "pt"] = "pt"
    #: Commit SHA of ace-step/ACE-Step-1.5 to build. Pin it — a branch makes the
    #: image non-reproducible (see ADR0009). None tracks main.
    build_ref: str | None = None


SongEngine = Literal["acestep", "yue2", "heartmula", "stable-audio", "stable-audio-fast"]
LocalSongEngine = Literal["yue2", "heartmula", "stable-audio", "stable-audio-fast"]


class SongGatewayConfig(ServiceConfig):
    """One music API (Batuta), five engines: ACE-Step, YuE2 and HeartMuLa for
    songs; Stable Audio 3 Medium and Small for instrumentals.

    Speaks ACE-Step's REST API, so a client written for ACE-Step (Canturia)
    chooses an engine by sending ``model: yue2`` and changes nothing else.
    ACE-Step requests are proxied to the ace_step service. The others run in
    this container, one loaded at a time, on this service's ``gpu``.

    Measured on an RTX 4060 Ti 16 GB (2026-12-17): YuE2 107 s for an 80 s
    song, 8.3 GB peak VRAM; HeartMuLa 422 s, 13.2 GB; Stable Audio 3 Medium
    1 s for 30 s of music, 5.1 GB; Small 0.5 s, 1.7 GB. Pin it to a card with
    that much free, and not to the one ComfyUI works.
    """

    install_method: Literal["docker", "native", "external"] = "docker"
    #: Which engines the gateway offers. "acestep" needs the ace_step service.
    engines: list[SongEngine] = Field(
        default_factory=lambda: ["acestep", "yue2", "heartmula", "stable-audio", "stable-audio-fast"]
    )
    #: Engine for requests that name none. "acestep" keeps an ACE-Step
    #: client's behaviour unchanged when it is pointed at the gateway.
    default_engine: SongEngine = "acestep"
    #: Where ACE-Step answers, from inside the compose network.
    acestep_url: str = "http://ace-step:8002"
    #: Seconds a local engine stays loaded after its last song. Unloading gives
    #: back VRAM and 6 to 9 GB of host RAM; reloading costs about a minute.
    idle_unload: int = 300
    #: Seconds to wait for enough free VRAM before failing a request, when
    #: another service on the card is holding it.
    vram_wait: int = 600
    #: Hours generated songs stay downloadable.
    retention_hours: int = 24
    #: Weights cache (about 42 GB for all four local engines). None =
    #: {data_dir}/song-gateway/models. Absolute path; keep it on an SSD.
    #: Stable Audio's repos are gated: put its Hugging Face cache here by hand
    #: (docs/song-gateway.md), so the service needs no token.
    models_dir: str | None = None
    #: YuE2's memory budget in GiB. Its allocator stays under this; at 12 or
    #: below it also decodes in smaller windows.
    yue2_budget_gib: int = 14
    #: HeartMuLa loads each module only while it is needed. Off keeps both
    #: resident: faster repeat songs, but more VRAM than a shared 16 GB card has.
    heartmula_lazy_load: bool = True
    #: A second card to borrow when `gpu` lacks room, as a UUID (both cards are
    #: then visible in the container, so indexes would be ambiguous). None =
    #: only ever use `gpu`. On this host it is the 3090, which ComfyUI works,
    #: hence the restrictions below.
    fallback_gpu: str | None = None
    #: Engines allowed on the fallback. YuE2 (9 GB) only by default: HeartMuLa's
    #: 14 GB would leave a shared 24 GB card's owner too little.
    fallback_engines: list[LocalSongEngine] = Field(default_factory=lambda: ["yue2"])
    #: GB that must stay free on the fallback after loading. ComfyUI decides how
    #: much model to keep in VRAM by what is free when its next job starts.
    fallback_margin_gb: int = 4
    #: Seconds to wait for `gpu` before trying the fallback. The full wait
    #: (vram_wait) still applies before a request fails.
    fallback_after: int = 60


class SpeachesConfig(ServiceConfig):
    models: list[str] = Field(
        default_factory=lambda: [
            "Systran/faster-whisper-small",
            "speaches-ai/Kokoro-82M-v1.0-ONNX",
        ]
    )


class ExtraCard(BaseModel):
    """A portal card for a service Puente does not manage.

    Experiments, hand-run containers, services on other boxes — anything that
    should appear in the portal without becoming a puente service. The portal
    is a router (Decision J); routers link to things they don't operate.
    """

    name: str
    url: str  # full URL — these are not templated, they are literal
    description: str = ""
    icon: str = "🧩"
    #: Which portal view hosts the card.
    view: Literal["chat", "power"] = "power"
    api_url: str | None = None
    api_kind: str = ""


class PortalConfig(ServiceConfig):
    host: str = "localhost"  # hostname/IP used in generated service URLs
    #: Which portal view is shown on load: "chat" (the harness — the 80%) or
    #: "power" (the full app grid). Decision J. Falls back to the first view
    #: that renders if the configured one has no enabled services.
    default_view: Literal["chat", "power"] = "chat"
    #: Cards for services Puente does not manage (experiments, external boxes).
    #: A card FORCES its view to render even when no managed service in that
    #: view is enabled — an operator who added the card asked for it.
    extra_cards: list[ExtraCard] = Field(default_factory=list)


class TutorAdminConfig(ServiceConfig):
    """Tutor-facing account admin for LibreChat.

    Deliberately cannot delete accounts, ban users, or change roles: those are
    irreversible or privilege-escalating, and stay with the operator's CLI
    (deploy/librechat-users.sh). Everything it does offer is additive or
    reversible.

    It performs no authentication of its own — put it behind Caddy with
    `proxy: {auth: basic}` and bind it to localhost, which the service does by
    default.
    """

    # Domains an account may be created for. create/invite bypass the signup
    # page's own allowlist by design, so this is re-checked here AND in the
    # host-side runner. Empty means fall back to the app's built-in default.
    allowed_domains: list[str] = Field(default_factory=list)


class CaddyConfig(ServiceConfig):
    """The reverse proxy. When enabled, Caddy fronts every service that has a
    `proxy:` block, terminating TLS (automatic Let's Encrypt) and enforcing the
    per-service auth policy. Disable to bring your own proxy (NPM, Traefik, …).
    """

    install_method: Literal["docker", "native", "external"] = "docker"
    email: str = ""  # ACME contact for Let's Encrypt (recommended)
    # Basic-auth user groups: {group_name: {username: env_var_holding_bcrypt}}.
    # The generator emits `basic_auth { <user> {$<ENV>} }`, so the bcrypt hash
    # is read from the container environment, never committed.
    users: dict[str, dict[str, str]] = Field(default_factory=dict)
    # LAN address of the Docker host, used as the reverse_proxy upstream for
    # services running outside the puente network (native installs, other boxes).
    upstream_host: str = "host.docker.internal"
    # Standalone proxy hosts NOT tied to a puente service — anything you want
    # Caddy to front (personal sites, other machines, external APIs). Each needs
    # its own `port` (and usually `upstream`). Puente does not manage these
    # backends; a dead one simply 502s. This is config-as-code, not a manager:
    # you declare the boundary, Caddy serves it.
    proxy_hosts: list[ProxyConfig] = Field(default_factory=list)


class ComfyUIConfig(ServiceConfig):
    install_manager: bool = True  # clone ComfyUI-Manager into basedir/custom_nodes on pre_start
    install_sadtalker: bool = False  # patch Comfyui-SadTalker + download ~2.4GB weights on post_start
    install_wav2lip: bool = False  # install Wav2Lip + VideoHelperSuite nodes + ~416MB weight on post_start
    install_liveportrait: bool = False  # install LivePortraitKJ node + ~716MB models + insightface (non-commercial)
    liveportrait_animal: bool = False  # also fetch the ~520MB animal-trained LivePortrait models (needs install_liveportrait)
    install_ipadapter: bool = False  # install IPAdapter_plus node + ~8.5GB SDXL IP-Adapter/CLIP-vision weights (SwarmUI image prompting)
    install_qwen_image_edit: bool = False  # Qwen-Image-Edit-2511 Q4_K_M GGUF + Lightning LoRA + encoders (~23GB); reference-image editing
    install_flux2_klein: bool = False  # FLUX.2 Klein 4B + encoder/VAE (~12GB); fast multi-reference editing, Apache-2.0
    install_wan_s2v: bool = False  # fetch ~22GB Wan2.2-S2V weights (nodes are in ComfyUI core); audio-driven video, works on NON-HUMAN characters


class StackConfig(BaseModel):
    ollama: OllamaConfig = Field(default_factory=OllamaConfig)
    # The default engine from ADR0012 onward. Disabled while Ollama is still the
    # proven path — running both puts two inference servers on one card.
    #
    # 8080 is LocalAI's own default, kept so the port matches everything written
    # about it upstream. It collides with the portal's default, but both are
    # disabled out of the box; see ADR0012.
    localai: LocalAIConfig = Field(default_factory=lambda: LocalAIConfig(port=8080))
    llama_cpp: LlamaCppConfig = Field(default_factory=LlamaCppConfig)
    open_webui: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3000)
    )
    speaches: SpeachesConfig = Field(
        default_factory=lambda: SpeachesConfig(port=8000, enabled=False)
    )
    ace_step: AceStepConfig = Field(
        default_factory=lambda: AceStepConfig(port=8002, enabled=False)
    )
    song_gateway: SongGatewayConfig = Field(
        default_factory=lambda: SongGatewayConfig(port=8003, enabled=False)
    )
    comfyui: ComfyUIConfig = Field(
        default_factory=lambda: ComfyUIConfig(
            port=8188, install_method="docker", enabled=False
        )
    )
    searxng: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=8888)
    )
    vane: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3005, enabled=False)
    )
    anythingllm: AnythingLLMConfig = Field(
        default_factory=lambda: AnythingLLMConfig(port=3001, enabled=False)
    )
    librechat: LibreChatConfig = Field(
        default_factory=lambda: LibreChatConfig(port=3080, enabled=False)
    )
    open_notebook: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=8502, enabled=False)
    )
    open_terminal: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=8100, enabled=False)
    )
    citesight: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3010, enabled=False)
    )
    jupyter: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=8899, enabled=False)
    )
    deeptutor: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3782, enabled=False)
    )
    musicgen: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3000, enabled=False)
    )
    swarmui: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=7801, enabled=False)
    )
    tutor_admin: TutorAdminConfig = Field(
        default_factory=lambda: TutorAdminConfig(port=8091, enabled=False)
    )
    fooocus: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=7865, enabled=False)
    )
    # Catalog entry (ai-tools.yml). The field must exist even though the service
    # class is generated: compose, portal, doctor and the CLI all resolve
    # services with getattr(config.services, name, None), and a missing field
    # makes the entry invisible to all of them. test_catalog pins this.
    presenton: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=5001, enabled=False)
    )
    # Catalog entry (research.yml), same rule as presenton. 5010, not
    # upstream's 5001, which presenton already holds.
    docling: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=5010, enabled=False)
    )
    # Graduated from evaluation — the active TTS. Still opt-in by default: it
    # wants a GPU and its first start compiles from source (see VoiceboxService).
    voicebox: VoiceboxConfig = Field(
        default_factory=lambda: VoiceboxConfig(port=17493, enabled=False, review=False)
    )
    glances: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=61208, enabled=False, review=True)
    )
    uptime_kuma: ServiceConfig = Field(
        default_factory=lambda: ServiceConfig(port=3002, enabled=False, review=True)
    )
    portal: PortalConfig = Field(
        default_factory=lambda: PortalConfig(port=8080, enabled=False)
    )
    caddy: CaddyConfig = Field(
        default_factory=lambda: CaddyConfig(enabled=False, managed=True)
    )


class NetworkConfig(BaseModel):
    """Docker network for the stack.

    Defaults to the values puente has always pinned, which live in compose.py so
    the UFW rule (`sudo ufw allow in on puente0`) and `host.docker.internal`
    resolution keep working unchanged. Override only when the default range is
    already taken — 172.28.0.0/16 is a common VPN or k8s pool.
    """

    name: str | None = None  # bridge interface name
    subnet: str | None = None
    gateway: str | None = None


class PuenteConfig(BaseModel):
    data_dir: Path = Path("~/.puente")
    network: NetworkConfig = Field(default_factory=NetworkConfig)
    services: StackConfig = Field(default_factory=StackConfig)

    def resolved_data_dir(self) -> Path:
        return self.data_dir.expanduser()


CONFIG_FILE = "puente.yml"

#: Env var that pins the config to an absolute path, bypassing discovery.
#: The escape hatch for cron/systemd, where CWD is not the stack.
CONFIG_ENV_VAR = "PUENTE_CONFIG"


class ConfigNotFound(Exception):
    """No puente.yml could be located.

    Raised by :func:`load_config` when `require=True` so a command that would
    otherwise act on defaults fails loudly instead.
    """


def find_config_path(start: Path | None = None) -> Path | None:
    """Locate puente.yml: explicit env var, then upward from `start`/cwd.

    Searches ancestors rather than only the current directory so `puente up`
    behaves the same from the stack root or from a subdirectory. Returns None
    if nothing is found.
    """
    pinned = os.environ.get(CONFIG_ENV_VAR)
    if pinned:
        p = Path(pinned).expanduser()
        return p if p.exists() else None

    here = (start or Path.cwd()).resolve()
    for directory in (here, *here.parents):
        candidate = directory / CONFIG_FILE
        if candidate.is_file():
            return candidate
    return None


def load_config(path: Path | None = None, require: bool = False) -> PuenteConfig:
    """Load config from puente.yml.

    Falls back to schema defaults only when `require=False` and no file is
    found. `require=True` raises :class:`ConfigNotFound` instead.

    The fallback is a footgun for anything that *writes*: `puente up`
    regenerates docker-compose.yml from whatever config it loaded, so silently
    defaulting rewrites a real stack's compose file with the 3-service default.
    `find_config_path` walking upward makes that far less likely, but a stack
    whose config genuinely isn't where we looked still deserves a hard stop.
    """
    config_path = path or find_config_path()
    if config_path is not None and config_path.exists():
        raw = yaml.safe_load(config_path.read_text())
        return PuenteConfig.model_validate(raw or {})
    if require:
        where = f" (via {CONFIG_ENV_VAR})" if os.environ.get(CONFIG_ENV_VAR) else ""
        raise ConfigNotFound(
            f"No {CONFIG_FILE} found{where}. Searched upward from {Path.cwd()}. "
            f"Run `puente init` to create one, or set {CONFIG_ENV_VAR}=/path/to/{CONFIG_FILE}."
        )
    return PuenteConfig()


def save_config(config: PuenteConfig, path: Path | None = None) -> Path:
    """Write config to puente.yml.

    Writes to the file that was loaded when one can be found, so `puente enable`
    from a subdirectory edits the stack's config rather than dropping a second
    one in the subdirectory.
    """
    config_path = path or find_config_path() or Path(CONFIG_FILE)

    # Convert to dict, using aliases for yaml-friendly keys
    data = config.model_dump(mode="json")

    config_path.write_text(yaml.dump(data, default_flow_style=False, sort_keys=False))
    return config_path
