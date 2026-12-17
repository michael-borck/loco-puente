"""Song gateway HTTP server.

ACE-Step's REST API in front of three engines:

  * ``acestep``   proxied to the ACE-Step service, which has its own GPU and queue;
  * ``yue2``      a local worker process on this container's GPU;
  * ``heartmula`` likewise.

Only one local engine is loaded at a time. Requests for the other wait while
it is swapped (unload, then load), and an engine idle for IDLE_UNLOAD_SECS is
unloaded, which gives back VRAM and 6 to 9 GB of host RAM. Jobs for local
engines run one at a time because they share one GPU. ACE-Step jobs bypass
that queue entirely.

Anything this server does not handle itself (``/v1/init``, ``/format_input``,
``/v1/create_sample``, LoRA routes and so on) is forwarded to ACE-Step, so a
client pointed here instead of at ACE-Step loses nothing.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response

sys.path.insert(0, str(Path(__file__).parent))
import core  # noqa: E402

# ---------------------------------------------------------------------------
# settings (all from the environment, set by Puente's compose fragment)
# ---------------------------------------------------------------------------

ACESTEP_URL = os.environ.get("ACESTEP_URL", "http://ace-step:8002").rstrip("/")
DEFAULT_ENGINE = os.environ.get("DEFAULT_ENGINE", core.ACESTEP)
ENABLED = {e.strip() for e in os.environ.get("ENGINES", "acestep,yue2,heartmula").split(",") if e.strip()}
IDLE_UNLOAD_SECS = float(os.environ.get("IDLE_UNLOAD_SECS", "300"))
VRAM_WAIT_SECS = float(os.environ.get("VRAM_WAIT_SECS", "600"))
LOAD_TIMEOUT_SECS = float(os.environ.get("LOAD_TIMEOUT_SECS", "3600"))
JOB_TIMEOUT_SECS = float(os.environ.get("JOB_TIMEOUT_SECS", "3600"))
RETENTION_HOURS = float(os.environ.get("RETENTION_HOURS", "24"))
OUTPUT_DIR = Path(os.environ.get("OUTPUT_DIR", "/data/outputs")).resolve()
WORKER = Path(__file__).parent / "worker.py"
#: The card the engines load on, and an optional borrowed card for when it is
#: full. UUIDs, because both are visible in this container and an index would
#: be the container's own numbering.
PRIMARY_GPU = os.environ.get("PRIMARY_GPU", "")
FALLBACK_GPU = os.environ.get("FALLBACK_GPU", "")
FALLBACK_ENGINES = {e.strip() for e in os.environ.get("FALLBACK_ENGINES", "yue2").split(",") if e.strip()}
FALLBACK_MARGIN_GB = float(os.environ.get("FALLBACK_MARGIN_GB", "4"))
FALLBACK_AFTER_SECS = float(os.environ.get("FALLBACK_AFTER_SECS", "60"))
HOST_PROC = os.environ.get("HOST_PROC", "/host/proc")
PYTHONS = {
    "yue2": os.environ.get("YUE2_PYTHON", "/opt/yue2/.venv/bin/python"),
    "heartmula": os.environ.get("HEARTMULA_PYTHON", "/opt/heartmula/.venv/bin/python"),
}


def log(msg: str) -> None:
    print(f"[gateway] {time.strftime('%H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# VRAM
# ---------------------------------------------------------------------------


async def _smi(*query: str) -> list[list[str]]:
    proc = await asyncio.create_subprocess_exec(
        "nvidia-smi", *query, "--format=csv,noheader,nounits",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), 10)
    return [[c.strip() for c in line.split(",")] for line in out.decode().splitlines() if line.strip()]


def _cmdline(pid: str) -> str:
    """A host process's command line, through the read-only /proc mount.

    nvidia-smi in a container reports host PIDs, which this container cannot
    otherwise see. Without the mount every holder is just "process <pid>".
    """
    try:
        raw = (Path(HOST_PROC) / pid / "cmdline").read_bytes()
        return raw.replace(b"\0", b" ").decode(errors="replace").strip()
    except OSError:
        return ""


async def gpu_states() -> dict[str, core.GpuState]:
    """Free memory and holders for each card this container can see, by UUID.

    Other services share the cards (Voicebox and Docling on the 4060 Ti,
    ComfyUI, Ollama and ACE-Step on the 3090), so the gateway asks the driver
    rather than assuming a card is its own. Empty if the driver cannot be read.
    """
    try:
        cards = await _smi("--query-gpu=uuid,name,memory.free")
        apps = await _smi("--query-compute-apps=gpu_uuid,pid,used_memory")
    except Exception:
        return {}
    states = {
        uuid: core.GpuState(uuid=uuid, name=name.replace("NVIDIA GeForce ", ""),
                            free_gb=float(free) / 1024)
        for uuid, name, free in (row[:3] for row in cards if len(row) >= 3)
    }
    for row in apps:
        if len(row) < 3 or row[0] not in states:
            continue
        uuid, pid, used = row[:3]
        try:
            gb = float(used) / 1024
        except ValueError:
            continue
        states[uuid].holders.append((core.owner_name(_cmdline(pid), int(pid)), gb))
    return states


# ---------------------------------------------------------------------------
# workers
# ---------------------------------------------------------------------------


class Worker:
    """One engine process and its event stream."""

    def __init__(self, engine: str, proc: asyncio.subprocess.Process, gpu: str = "", gpu_name: str = ""):
        self.engine = engine
        self.proc = proc
        self.gpu = gpu
        self.gpu_name = gpu_name
        self.last_used = time.monotonic()

    @classmethod
    async def start(cls, engine: str, gpu: str = "", gpu_name: str = "") -> "Worker":
        env = dict(os.environ)
        if gpu:
            # The engine sees exactly one card, as cuda:0, whichever was chosen.
            env["CUDA_VISIBLE_DEVICES"] = gpu
        proc = await asyncio.create_subprocess_exec(
            PYTHONS[engine], str(WORKER), engine,
            env=env,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            # Worker diagnostics (load progress, tracebacks) go straight to the
            # container log, where `docker logs puente-song-gateway` shows them.
            stderr=None,
            # A song model's state is not worth a 64 KiB line limit.
            limit=1 << 20,
        )
        worker = cls(engine, proc, gpu, gpu_name)
        event = await worker.next_event(LOAD_TIMEOUT_SECS)
        if event.get("event") != "ready":
            await worker.stop()
            raise RuntimeError(event.get("error") or f"{engine} exited while loading")
        return worker

    async def next_event(self, timeout: float) -> dict[str, Any]:
        assert self.proc.stdout is not None
        line = await asyncio.wait_for(self.proc.stdout.readline(), timeout)
        if not line:
            code = await self.proc.wait()
            return {"event": "exit", "error": f"worker exited with code {code}"}
        return json.loads(line)

    async def send(self, job: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write((json.dumps(job) + "\n").encode())
        await self.proc.stdin.drain()

    @property
    def alive(self) -> bool:
        return self.proc.returncode is None

    async def stop(self) -> None:
        if not self.alive:
            return
        try:
            assert self.proc.stdin is not None
            self.proc.stdin.close()
            await asyncio.wait_for(self.proc.wait(), 15)
        except Exception:
            self.proc.kill()
            await self.proc.wait()


class EngineManager:
    """Owns the GPU: one job at a time, one engine loaded at a time."""

    def __init__(self) -> None:
        self.queue: asyncio.Queue[core.Task] = asyncio.Queue()
        self.tasks: dict[str, core.Task] = {}
        self.worker: Worker | None = None
        self.busy = False

    @property
    def loaded(self) -> str | None:
        return self.worker.engine if self.worker and self.worker.alive else None

    def submit(self, job: core.Job) -> core.Task:
        task = core.Task(task_id=f"gw-{uuid.uuid4()}", job=job)
        self.tasks[task.task_id] = task
        self.queue.put_nowait(task)
        ahead = self.queue.qsize() - 1 + (1 if self.busy else 0)
        task.progress_text = f"queued ({ahead} ahead)" if ahead else "queued"
        return task

    async def run(self) -> None:
        while True:
            task = await self.queue.get()
            self.busy = True
            try:
                await self._run_task(task)
            except Exception as exc:  # never let one task kill the loop
                log(f"task {task.task_id} crashed the runner: {exc!r}")
                self._fail(task, f"Gateway error: {exc}")
            finally:
                self.busy = False
                if self.worker:
                    self.worker.last_used = time.monotonic()

    def _fail(self, task: core.Task, error: str) -> None:
        task.status, task.stage, task.error = 2, "failed", error
        task.progress_text = error
        task.finished = time.time()

    async def _ensure(self, task: core.Task) -> None:
        engine = task.job.engine
        if self.loaded == engine:
            return
        if self.worker:
            log(f"unloading {self.worker.engine} to load {engine}")
            task.progress_text = f"unloading {self.worker.engine}"
            await self.worker.stop()
            self.worker = None
            await asyncio.sleep(2)  # let the driver release the old context

        spec = core.ENGINES[engine]
        started = time.monotonic()
        while True:
            states = await gpu_states()
            primary = states.get(PRIMARY_GPU) or (next(iter(states.values())) if states else None)
            fallback = states.get(FALLBACK_GPU) if FALLBACK_GPU else None
            if fallback is not None and primary is not None and fallback.uuid == primary.uuid:
                fallback = None
            waited = time.monotonic() - started
            choice = core.choose_gpu(
                engine, primary, fallback, fallback_engines=FALLBACK_ENGINES,
                margin_gb=FALLBACK_MARGIN_GB, waited=waited, fallback_after=FALLBACK_AFTER_SECS,
            )
            if choice is not None:
                card = primary if choice == "primary" else fallback
                break
            if waited > VRAM_WAIT_SECS:
                raise RuntimeError(core.vram_shortfall_message(
                    engine, primary, fallback, fallback_engines=FALLBACK_ENGINES,
                    margin_gb=FALLBACK_MARGIN_GB, waited=waited,
                ))
            task.progress_text = (
                f"waiting for {spec.vram_gb:.0f} GB free VRAM on the {primary.name} "
                f"({primary.free_gb:.1f} GB free; held by {core.describe_holders(primary.holders)})"
            )
            await asyncio.sleep(10)

        where = f" on the {card.name}" if card else ""
        if choice == "fallback":
            log(f"{primary.name} full ({primary.free_gb:.1f} GB free); using fallback {card.name}")
        task.stage = "loading"
        task.progress_text = f"loading {spec.label}{where} (about a minute; longer on first use)"
        log(f"loading {engine}{where}")
        t0 = time.monotonic()
        # If the driver could not be read, still pin to the primary: with both
        # cards visible, an unpinned engine would land on whichever is cuda:0.
        self.worker = await Worker.start(engine, card.uuid if card else PRIMARY_GPU,
                                         card.name if card else "")
        log(f"{engine} ready in {time.monotonic() - t0:.0f}s")

    async def _run_task(self, task: core.Task) -> None:
        job = task.job
        try:
            await self._ensure(task)
        except Exception as exc:
            self._fail(task, str(exc))
            return

        assert self.worker is not None
        outdir = OUTPUT_DIR / task.task_id
        outdir.mkdir(parents=True, exist_ok=True)
        task.stage = "running"
        for i in range(job.batch_size):
            seed = job.seed + i if job.seed is not None else None
            payload = {
                "id": f"{task.task_id}/{i}",
                "style": job.style,
                "lyrics": job.lyrics,
                "duration": job.duration,
                "seed": seed,
                "out": str(outdir / f"raw-{i}"),
            }
            await self.worker.send(payload)
            while True:
                try:
                    event = await self.worker.next_event(JOB_TIMEOUT_SECS)
                except asyncio.TimeoutError:
                    await self.worker.stop()
                    self.worker = None
                    self._fail(task, f"{job.engine} took longer than {JOB_TIMEOUT_SECS:.0f} s")
                    return
                kind = event.get("event")
                if kind == "progress":
                    part = f" (song {i + 1}/{job.batch_size})" if job.batch_size > 1 else ""
                    task.progress_text = f"{event.get('text')}{part}"
                    if event.get("fraction") is not None:
                        task.progress = round((i + float(event["fraction"])) / job.batch_size, 3)
                    continue
                if kind == "done":
                    path = await self._convert(Path(event["path"]), job.audio_format, outdir, i)
                    task.files.append(str(path))
                    task.metas.append({
                        "engine": job.engine,
                        "seed": seed,
                        "duration": await self._duration(path),
                        "generation_seconds": event.get("seconds"),
                        "prompt": job.style,
                    })
                    break
                # error, exit, fatal
                if kind in ("exit", "fatal") or not self.worker.alive:
                    self.worker = None
                self._fail(task, event.get("error") or f"{job.engine} failed")
                return

        task.status, task.stage, task.progress = 1, "succeeded", 1.0
        task.progress_text = "done"
        task.finished = time.time()

    async def _convert(self, src: Path, audio_format: str, outdir: Path, i: int) -> Path:
        ext, codec = core.AUDIO_FORMATS[audio_format]
        dest = outdir / f"song-{i}.{ext}"
        if src.suffix.lstrip(".") == ext and audio_format != "wav32":
            src.rename(dest)
            return dest
        proc = await asyncio.create_subprocess_exec(
            "ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(src), *codec, str(dest),
            stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        if proc.returncode != 0:
            raise RuntimeError(f"ffmpeg could not write {audio_format}: {err.decode()[-300:]}")
        src.unlink(missing_ok=True)
        return dest

    async def _duration(self, path: Path) -> float | None:
        proc = await asyncio.create_subprocess_exec(
            "ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        try:
            return round(float(out.decode().strip()), 2)
        except ValueError:
            return None

    async def housekeeping(self) -> None:
        """Unload an idle engine, and forget tasks and files past retention."""
        while True:
            await asyncio.sleep(30)
            w = self.worker
            if (w and not self.busy and self.queue.empty()
                    and time.monotonic() - w.last_used > IDLE_UNLOAD_SECS):
                log(f"unloading {w.engine} after {IDLE_UNLOAD_SECS:.0f}s idle")
                await w.stop()
                self.worker = None
            cutoff = time.time() - RETENTION_HOURS * 3600
            for tid, t in list(self.tasks.items()):
                if t.finished and t.finished < cutoff:
                    self.tasks.pop(tid, None)
                    shutil.rmtree(OUTPUT_DIR / tid, ignore_errors=True)


manager = EngineManager()
http: httpx.AsyncClient


@asynccontextmanager
async def lifespan(app: FastAPI):
    global http
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    # Outputs from a previous run cannot be served: the task table is in memory.
    for stale in OUTPUT_DIR.glob("gw-*"):
        shutil.rmtree(stale, ignore_errors=True)
    http = httpx.AsyncClient(base_url=ACESTEP_URL, timeout=httpx.Timeout(120, connect=5))
    runners = [asyncio.create_task(manager.run()), asyncio.create_task(manager.housekeeping())]
    log(f"engines: {sorted(ENABLED)}, default {DEFAULT_ENGINE}, acestep at {ACESTEP_URL}")
    yield
    for r in runners:
        r.cancel()
    if manager.worker:
        await manager.worker.stop()
    await http.aclose()


app = FastAPI(title="Puente song gateway", lifespan=lifespan)


def ace_error(status: int, message: str) -> JSONResponse:
    return JSONResponse(core.envelope(None, code=status, error=message), status_code=status)


async def forward(request: Request, path: str, body: bytes | None = None) -> Response:
    """Pass a request to ACE-Step and its response back, unchanged."""
    if core.ACESTEP not in ENABLED:
        return ace_error(404, f"/{path} is an ACE-Step route, and ACE-Step is not enabled here")
    try:
        upstream = await http.request(
            request.method, "/" + path,
            params=request.query_params,
            content=body if body is not None else await request.body(),
            headers={k: v for k, v in request.headers.items()
                     if k.lower() in ("content-type", "authorization", "accept")},
            timeout=None if path.startswith("v1/audio") else 120,
        )
    except httpx.HTTPError as exc:
        return ace_error(502, f"ACE-Step at {ACESTEP_URL} is unreachable: {exc}")
    headers = {k: v for k, v in upstream.headers.items()
               if k.lower() in ("content-type", "content-disposition")}
    return Response(upstream.content, status_code=upstream.status_code, headers=headers)


# ---------------------------------------------------------------------------
# routes
# ---------------------------------------------------------------------------


@app.post("/release_task")
async def release_task(request: Request) -> Response:
    raw = await request.body()
    try:
        body = json.loads(raw or b"{}")
        engine = core.resolve_engine(body, DEFAULT_ENGINE, ENABLED)
        if engine == core.ACESTEP:
            return await forward(request, "release_task", json.dumps(core.acestep_body(body)).encode())
        task = manager.submit(core.translate(body, engine))
    except core.RequestError as exc:
        return ace_error(400, str(exc))
    except json.JSONDecodeError:
        return ace_error(400, "Request body must be JSON")
    log(f"queued {task.task_id} on {engine}")
    return JSONResponse(core.envelope({"task_id": task.task_id, "status": "queued",
                                       "queue_position": manager.queue.qsize()}))


@app.post("/query_result")
async def query_result(request: Request) -> Response:
    body = json.loads(await request.body() or b"{}")
    ids = body.get("task_id_list") or []
    if isinstance(ids, str):
        ids = json.loads(ids) if ids.startswith("[") else [ids]
    local = [i for i in ids if str(i).startswith("gw-")]
    remote = [i for i in ids if not str(i).startswith("gw-")]

    items: dict[str, dict] = {}
    for tid in local:
        task = manager.tasks.get(tid)
        items[tid] = core.task_item(task) if task else core.unknown_task_item(tid)
    if remote:
        resp = await forward(request, "query_result", json.dumps({**body, "task_id_list": remote}).encode())
        if resp.status_code != 200:
            return resp
        for item in json.loads(resp.body).get("data") or []:
            items[item.get("task_id")] = item
    # Keep the caller's order.
    return JSONResponse(core.envelope([items[i] for i in ids if i in items]))


@app.get("/v1/audio")
async def audio(request: Request, path: str = "") -> Response:
    target = Path(path).resolve() if path else None
    if target and OUTPUT_DIR in target.parents:
        if not target.is_file():
            return ace_error(404, "File not found (outputs are kept for "
                                  f"{RETENTION_HOURS:.0f} h)")
        return FileResponse(target)
    return await forward(request, "v1/audio")


@app.get("/health")
async def health() -> Response:
    data: dict[str, Any] = {
        "status": "ok",
        "service": "Puente song gateway",
        "engines": sorted(ENABLED),
        "default_engine": DEFAULT_ENGINE,
        "loaded_engine": manager.loaded,
        "loaded_gpu": manager.worker.gpu_name if manager.loaded else None,
        "busy": manager.busy,
        "queue": manager.queue.qsize(),
    }
    if core.ACESTEP in ENABLED:
        try:
            r = await http.get("/health", timeout=5)
            data["acestep"] = (r.json() or {}).get("data", r.json())
        except Exception as exc:
            data["acestep"] = {"status": "unreachable", "error": str(exc)}
    return JSONResponse(core.envelope(data))


@app.get("/v1/models")
async def models() -> Response:
    listing = core.engine_listing(ENABLED, manager.loaded)
    if core.ACESTEP in ENABLED:
        listing.insert(0, dict(core.ACESTEP_LISTING))
        try:
            r = await http.get("/v1/models", timeout=5)
            payload = r.json()
            upstream = payload.get("data") if isinstance(payload, dict) else payload
            if isinstance(upstream, dict):
                upstream = upstream.get("models") or upstream.get("data") or []
            for m in upstream or []:
                if isinstance(m, dict) and (m.get("id") or m.get("name")):
                    listing.append({**m, "engine": core.ACESTEP})
        except Exception:
            pass
    return JSONResponse({"object": "list", "data": listing, "default": DEFAULT_ENGINE})


@app.api_route("/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def passthrough(request: Request, path: str) -> Response:
    return await forward(request, path)
