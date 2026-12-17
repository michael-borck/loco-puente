"""Song gateway: the logic that does not need a web framework.

The gateway speaks ACE-Step 1.5's REST API (``/release_task``,
``/query_result``, ``/v1/audio``) so that clients built for ACE-Step, Canturia
first among them, can choose another engine by setting ``model`` and change
nothing else. This module holds the parts worth unit-testing: engine
resolution, request translation and ACE-Step's response envelope. ``server.py``
wires them to HTTP and to the worker processes.

Stdlib only, so Puente's own test suite can import it without FastAPI.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

#: The engine name that means "forward to the ACE-Step service". Requests whose
#: ``model`` is not a local engine also go there, because ACE-Step uses
#: ``model`` to choose its own DiT (``acestep-v15-turbo`` and so on) and a
#: gateway in front of it must not break that.
ACESTEP = "acestep"


@dataclass(frozen=True)
class Engine:
    """What a local engine can do. Served at /v1/models so a client can grey
    out what a given engine would ignore, instead of hard-coding it."""

    name: str
    label: str
    licence: str
    #: Peak VRAM measured on an RTX 4060 Ti 16 GB (2026-12-17), plus a
    #: margin. The gateway waits for this much free memory before it loads.
    vram_gb: float
    honours_duration: bool
    supports_seed: bool = True
    supports_sample_query: bool = False
    supports_instrumental: bool = False
    notes: str = ""


ENGINES: dict[str, Engine] = {
    "yue2": Engine(
        name="yue2",
        label="YuE2 3B",
        licence="CC-BY-NC-4.0 (weights)",
        vram_gb=9.0,
        # YuE2 plans the song as a score and decides its own length. The
        # request's audio_duration cannot be honoured, and saying so beats
        # silently returning 80 s when 30 s was asked for.
        honours_duration=False,
        notes="Plans a score, then sings it. Length follows the lyrics.",
    ),
    "heartmula": Engine(
        name="heartmula",
        label="HeartMuLa 3B",
        licence="Apache-2.0",
        vram_gb=14.0,
        # max_audio_length_ms is a ceiling, not a target: the song ends when
        # the lyrics end, and audio_duration only caps it.
        honours_duration=False,
        notes="Strong lyric adherence; about 5x slower than real time on a 4060 Ti. "
        "audio_duration is a maximum, not a target.",
    ),
}

#: Language codes Canturia and ACE-Step send in vocal_language, as the word
#: YuE2's style text expects at its start ("English, warm piano pop, ...").
LANGUAGE_NAMES = {
    "en": "English",
    "zh": "Mandarin",
    "ja": "Japanese",
    "ko": "Korean",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "it": "Italian",
    "pt": "Portuguese",
    "ru": "Russian",
}


class RequestError(ValueError):
    """A request the chosen engine cannot serve. Becomes an HTTP 400."""


def resolve_engine(body: dict[str, Any], default_engine: str, enabled: set[str]) -> str:
    """Which engine serves this request: a local engine name, or ACESTEP.

    ``model`` names a local engine, or "acestep", or anything else (an
    ACE-Step DiT name), which goes to ACE-Step unchanged. No ``model`` means the
    configured default.
    """
    model = str(body.get("model") or "").strip().lower()
    if not model:
        model = default_engine
    if model in ENGINES:
        if model not in enabled:
            raise RequestError(f"Engine '{model}' is not enabled on this gateway")
        return model
    if ACESTEP not in enabled:
        raise RequestError(
            f"Model '{model}' would be served by ACE-Step, which is not enabled on this gateway"
        )
    return ACESTEP


def acestep_body(body: dict[str, Any]) -> dict[str, Any]:
    """The body to forward to ACE-Step. ``model: acestep`` is our alias for
    "ACE-Step's own default", so it is removed rather than sent as a DiT name."""
    out = dict(body)
    if str(out.get("model") or "").strip().lower() == ACESTEP:
        out.pop("model")
    return out


@dataclass
class Job:
    """One local-engine generation, in the terms the worker understands."""

    engine: str
    style: str
    lyrics: str
    duration: float | None
    seed: int | None
    audio_format: str
    batch_size: int


def _is_instrumental(lyrics: str) -> bool:
    return lyrics.strip().lower() in {"", "[instrumental]", "[inst]"}


def translate(body: dict[str, Any], engine: str) -> Job:
    """ACE-Step release_task body -> a local engine Job.

    Refuses what the engine cannot do instead of quietly doing something else:
    a client that asked for "surprise me" and got a song about nothing in
    particular has no way to know the request was misread.
    """
    spec = ENGINES[engine]
    if body.get("sample_mode") or body.get("sample_query"):
        raise RequestError(
            f"{spec.label} cannot invent a song from a description (sample_query). "
            "Send lyrics, or use model 'acestep'."
        )
    task_type = str(body.get("task_type") or "text2music")
    if task_type != "text2music":
        raise RequestError(f"{spec.label} supports text2music only, not '{task_type}'")
    lyrics = str(body.get("lyrics") or "")
    if _is_instrumental(lyrics) and not spec.supports_instrumental:
        raise RequestError(
            f"{spec.label} needs lyrics; instrumental generation is not supported. "
            "Use model 'acestep' for instrumentals."
        )
    style = str(body.get("prompt") or body.get("caption") or "").strip()
    if not style:
        raise RequestError("A style prompt is required (prompt)")

    lang = str(body.get("vocal_language") or "").strip().lower()
    if engine == "yue2":
        # YuE2's style text leads with the language; without it the model
        # guesses from the lyrics, which is usually right and occasionally not.
        name = LANGUAGE_NAMES.get(lang)
        if name and not style.lower().startswith(name.lower()):
            style = f"{name}, {style}"

    duration = body.get("audio_duration")
    try:
        duration = float(duration) if duration not in (None, "") else None
    except (TypeError, ValueError):
        raise RequestError(f"audio_duration must be a number, got {duration!r}") from None
    if duration is not None and not 10 <= duration <= 600:
        raise RequestError("audio_duration must be between 10 and 600 seconds")

    seed: int | None = None
    if body.get("use_random_seed") is False or (
        body.get("seed") not in (None, "", -1) and body.get("use_random_seed") is not True
    ):
        try:
            seed = int(body["seed"])
        except (KeyError, TypeError, ValueError):
            seed = None

    audio_format = str(body.get("audio_format") or "mp3").lower()
    if audio_format not in AUDIO_FORMATS:
        raise RequestError(f"audio_format must be one of {sorted(AUDIO_FORMATS)}")

    try:
        batch_size = int(body.get("batch_size") or 1)
    except (TypeError, ValueError):
        batch_size = 1
    # ACE-Step's default is 2. Each local song costs minutes on a shared card,
    # so the gateway caps it: a client that wants two can ask twice.
    batch_size = max(1, min(batch_size, 2))

    return Job(engine, style, lyrics, duration, seed, audio_format, batch_size)


#: Output format -> (file extension, ffmpeg codec arguments).
AUDIO_FORMATS: dict[str, tuple[str, list[str]]] = {
    "mp3": ("mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
    "wav": ("wav", ["-c:a", "pcm_s16le"]),
    "wav32": ("wav", ["-c:a", "pcm_f32le"]),
    "flac": ("flac", ["-c:a", "flac"]),
    "opus": ("opus", ["-c:a", "libopus", "-b:a", "128k"]),
    "aac": ("m4a", ["-c:a", "aac", "-b:a", "192k"]),
}


# ---------------------------------------------------------------------------
# ACE-Step's response shapes
# ---------------------------------------------------------------------------


def envelope(data: Any, code: int = 200, error: str | None = None) -> dict[str, Any]:
    """ACE-Step wraps every response as {data, code, error, timestamp, extra}."""
    return {
        "data": data,
        "code": code,
        "error": error,
        "timestamp": int(time.time() * 1000),
        "extra": None,
    }


def audio_url(path: str) -> str:
    """ACE-Step returns files as a ready-to-use relative URL; match it."""
    return "/v1/audio?path=" + quote(path, safe="")


@dataclass
class Task:
    """A local-engine task, kept in memory. Status uses ACE-Step's codes."""

    task_id: str
    job: Job
    status: int = 0  # 0 queued/running, 1 succeeded, 2 failed
    stage: str = "queued"
    progress: float = 0.0
    progress_text: str = "queued"
    files: list[str] = field(default_factory=list)
    metas: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None


def task_item(task: Task) -> dict[str, Any]:
    """One /query_result entry, in ACE-Step's shape.

    ``result`` is a JSON *string* holding a list, because that is what ACE-Step
    sends and what its clients decode (Canturia's _decode_result).
    """
    entries: list[dict[str, Any]] = []
    base = {
        "wave": "",
        "status": task.status,
        "create_time": int(task.created),
        "env": "song-gateway",
        "prompt": task.job.style,
        "lyrics": task.job.lyrics,
        "progress": task.progress,
        "stage": task.stage,
        "error": task.error,
    }
    if task.files:
        for path, metas in zip(task.files, task.metas):
            entries.append({**base, "file": audio_url(path), "metas": metas})
    else:
        entries.append({**base, "file": "", "metas": {}})
    return {
        "task_id": task.task_id,
        "status": task.status,
        "result": json.dumps(entries),
        "progress_text": task.progress_text,
    }


def unknown_task_item(task_id: str) -> dict[str, Any]:
    """ACE-Step reports an unknown id as a failed task, not an HTTP error."""
    return {
        "task_id": task_id,
        "status": 2,
        "result": json.dumps(
            [{"file": "", "status": 2, "stage": "failed",
              "error": "Unknown task id (the gateway may have restarted)"}]
        ),
        "progress_text": "",
    }


def engine_listing(enabled: set[str], loaded: str | None) -> list[dict[str, Any]]:
    """Local engines for /v1/models, with what each honours."""
    out = []
    for name, spec in ENGINES.items():
        if name not in enabled:
            continue
        out.append({
            "id": name,
            "object": "model",
            "owned_by": "song-gateway",
            "label": spec.label,
            "licence": spec.licence,
            "loaded": loaded == name,
            "capabilities": {
                "duration": spec.honours_duration,
                "seed": spec.supports_seed,
                "sample_query": spec.supports_sample_query,
                "instrumental": spec.supports_instrumental,
                "thinking": False,
            },
            "vram_gb": spec.vram_gb,
            "notes": spec.notes,
        })
    return out


# ---------------------------------------------------------------------------
# GPUs: who holds the memory, and which card to load on
# ---------------------------------------------------------------------------

#: Command-line fragments of GPU processes on this host -> the service they are.
#: First match wins, so specific patterns come before general ones. Taken from
#: the processes actually running on the Puente host (2026-12-17).
GPU_OWNERS: list[tuple[str, str]] = [
    ("worker.py yue2", "song gateway (YuE2)"),
    ("worker.py heartmula", "song gateway (HeartMuLa)"),
    ("acestep.api_server", "ACE-Step"),
    ("--port 8188", "ComfyUI"),
    ("comfyui", "ComfyUI"),
    ("backend.main:app", "Voicebox"),
    ("voicebox", "Voicebox"),
    ("docling-serve", "Docling"),
    ("speaches", "Speaches"),
    ("ollama", "Ollama"),
    ("llama-server", "llama.cpp"),
    ("local-ai", "LocalAI"),
]


def owner_name(cmdline: str, pid: int | None = None) -> str:
    """The service a GPU process belongs to, from its command line."""
    low = cmdline.lower()
    for pattern, name in GPU_OWNERS:
        if pattern.lower() in low:
            return name
    exe = cmdline.split(" ", 1)[0].rsplit("/", 1)[-1] if cmdline.strip() else ""
    if exe:
        return exe
    return f"process {pid}" if pid is not None else "an unknown process"


@dataclass
class GpuState:
    uuid: str
    name: str
    free_gb: float
    #: (service, GB) for each GPU process, from nvidia-smi and host /proc.
    holders: list[tuple[str, float]] = field(default_factory=list)


def describe_holders(holders: list[tuple[str, float]]) -> str:
    """'Voicebox 5.6 GB, Docling 1.2 GB', largest first, one entry per service."""
    totals: dict[str, float] = {}
    for name, gb in holders:
        totals[name] = totals.get(name, 0.0) + gb
    if not totals:
        return "no process the driver will name"
    return ", ".join(f"{n} {gb:.1f} GB" for n, gb in sorted(totals.items(), key=lambda x: -x[1]))


def choose_gpu(
    engine: str,
    primary: GpuState | None,
    fallback: GpuState | None,
    *,
    fallback_engines: set[str],
    margin_gb: float,
    waited: float,
    fallback_after: float,
) -> str | None:
    """'primary', 'fallback', or None to keep waiting.

    The primary card is used whenever the engine fits. The fallback is a
    borrowed card (on this host the 3090, which ComfyUI works), so it is used
    only for engines allowed there, only after waiting `fallback_after`
    seconds for the primary, and only with `margin_gb` left over, because the
    card's owner sizes its own work by what is free when its next job starts.
    """
    need = ENGINES[engine].vram_gb
    if primary is None or primary.free_gb >= need:
        return "primary"
    if (
        fallback is not None
        and engine in fallback_engines
        and waited >= fallback_after
        and fallback.free_gb >= need + margin_gb
    ):
        return "fallback"
    return None


def vram_shortfall_message(
    engine: str,
    primary: GpuState,
    fallback: GpuState | None,
    *,
    fallback_engines: set[str],
    margin_gb: float,
    waited: float,
) -> str:
    """Why an engine could not load, naming what holds the memory."""
    spec = ENGINES[engine]
    msg = (
        f"{spec.label} needs about {spec.vram_gb:.0f} GB of free VRAM. "
        f"The {primary.name} has had only {primary.free_gb:.1f} GB free for {waited:.0f} s; "
        f"held by {describe_holders(primary.holders)}."
    )
    if fallback is not None:
        if engine in fallback_engines:
            msg += (
                f" The {fallback.name} fallback had {fallback.free_gb:.1f} GB free and needs "
                f"{spec.vram_gb + margin_gb:.0f} GB (with {margin_gb:.0f} GB left for its own work); "
                f"held by {describe_holders(fallback.holders)}."
            )
        else:
            msg += f" {spec.label} is not allowed on the {fallback.name} fallback."
    return msg


ACESTEP_LISTING = {
    "id": ACESTEP,
    "object": "model",
    "owned_by": "song-gateway",
    "label": "ACE-Step 1.5",
    "licence": "MIT",
    "capabilities": {
        "duration": True,
        "seed": True,
        "sample_query": True,
        "instrumental": True,
        "thinking": True,
    },
    "notes": "Fastest. Proxied to the ACE-Step service; other model names are passed to it unchanged.",
}
