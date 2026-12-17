"""Song gateway: one ACE-Step-shaped API in front of three song engines.

Why a gateway and not three services: every song client on the box (Canturia
first) already speaks ACE-Step's REST API. YuE2 and HeartMuLa ship only as a
CLI and a Python library, with no server of their own. Wrapping them behind the
same three calls (``/release_task``, ``/query_result``, ``/v1/audio``) means a
client chooses an engine by sending ``model: yue2`` and changes nothing else.
The same pattern Voicebox uses for speech engines (its ``engine`` field), for
songs.

Why not ComfyUI, which has nodes for both: the music models would land on the
3090 inside the process that already causes the host's RAM pressure, and
HeartMuLa's pins (torchtune, torchao, transformers 4.57.0) collide with
ComfyUI's environment. Same reasoning as ACE-Step's own container.

The two local engines run as worker processes in their own venvs inside this
container, one loaded at a time. Swapping or idle-unloading ends the process,
the one way to be certain all VRAM and pinned host memory comes back.

Measured on an RTX 4060 Ti 16 GB, one 80 s song (2026-12-17):

    YuE2        107 s   8.3 GB peak VRAM   9.1 GB host RAM   CC-BY-NC-4.0 weights
    HeartMuLa   422 s  13.2 GB peak VRAM   6.6 GB host RAM   Apache-2.0
    ACE-Step     23 s  (warm, on the 3090, proxied)          MIT
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from puente.models import ServiceConfig, SongGatewayConfig

from .base import ServiceBase


class SongGatewayService(ServiceBase):
    name = "song_gateway"
    description = "Song generation API: ACE-Step, YuE2 and HeartMuLa behind one endpoint"
    default_port = 8003
    install_method = "docker"
    # Built locally from puente/dockerfiles/song-gateway. Not yet published to
    # GHCR: the image carries two torch installs (about 10 GB), and it is only
    # useful on a host with a CUDA card that has 9 to 14 GB free.
    docker_image = "puente-song-gateway:local"
    requires_gpu = True

    def _models_dir(self, cfg: SongGatewayConfig, data_dir: str) -> str:
        return cfg.models_dir or f"{data_dir}/song-gateway/models"

    def compose_fragment(self, config: ServiceConfig, data_dir: str) -> dict[str, Any] | None:
        cfg = config if isinstance(config, SongGatewayConfig) else SongGatewayConfig()
        port = cfg.port or self.default_port

        if cfg.default_engine not in cfg.engines:
            raise ValueError(
                f"song_gateway.default_engine '{cfg.default_engine}' is not in "
                f"song_gateway.engines {cfg.engines}"
            )

        if cfg.fallback_gpu:
            # Both cards are visible in the container, so the gateway pins each
            # engine by UUID. An index would be the container's own numbering.
            for label, value in (("gpu", cfg.gpu), ("fallback_gpu", cfg.fallback_gpu)):
                if not str(value or "").startswith("GPU-"):
                    raise ValueError(
                        f"song_gateway.{label} must be a GPU UUID (GPU-...) when fallback_gpu "
                        f"is set, got {value!r}. `nvidia-smi -L` lists them."
                    )

        env: dict[str, str] = {
            # Every name below is read by app/server.py or app/worker.py; a
            # variable set here and read nowhere is a knob that does nothing.
            "PORT": str(port),
            "ENGINES": ",".join(cfg.engines),
            "DEFAULT_ENGINE": cfg.default_engine,
            "ACESTEP_URL": cfg.acestep_url,
            "IDLE_UNLOAD_SECS": str(cfg.idle_unload),
            "VRAM_WAIT_SECS": str(cfg.vram_wait),
            "RETENTION_HOURS": str(cfg.retention_hours),
            "YUE2_BUDGET_GIB": str(cfg.yue2_budget_gib),
            "HEARTMULA_LAZY_LOAD": "true" if cfg.heartmula_lazy_load else "false",
            "PRIMARY_GPU": str(cfg.gpu) if str(cfg.gpu or "").startswith("GPU-") else "",
            "FALLBACK_GPU": cfg.fallback_gpu or "",
            "FALLBACK_ENGINES": ",".join(cfg.fallback_engines),
            "FALLBACK_MARGIN_GB": str(cfg.fallback_margin_gb),
            "FALLBACK_AFTER_SECS": str(cfg.fallback_after),
            "HOST_PROC": "/host/proc",
        }
        env.update(cfg.environment)

        service: dict[str, Any] = {
            "image": self.docker_image,
            "build": {"context": "./dockerfiles/song-gateway"},
            "container_name": "puente-song-gateway",
            # Run as the operator so weights and outputs in the bind mounts
            # stay theirs. A root container would leave root-owned files in a
            # models directory that may live on a shared data disk.
            "user": f"{os.getuid()}:{os.getgid()}",
            "ports": [f"{port}:{port}"],
            "volumes": [
                f"{self._models_dir(cfg, data_dir)}:/models",
                f"{data_dir}/song-gateway/data:/data",
                # Read-only, so a "waiting for VRAM" message can name what holds
                # it: nvidia-smi reports host PIDs, and this is how the gateway
                # reads their command lines. It exposes every host process's
                # command line (not its environment) to this container.
                "/proc:/host/proc:ro",
            ],
            "environment": env,
            "restart": "unless-stopped",
            "healthcheck": {
                "test": ["CMD-SHELL", f"curl -sf http://localhost:{port}/health || exit 1"],
                "interval": "30s",
                "timeout": "10s",
                # No model loads at start-up (engines load on first request),
                # so the gateway is healthy in seconds.
                "start_period": "60s",
                "retries": 3,
            },
        }
        if "acestep" in cfg.engines:
            # Ordering only. The gateway reports ACE-Step as unreachable instead
            # of failing when it is down, and the local engines keep working.
            service["depends_on"] = ["ace-step"]

        deploy = self.gpu_reservation(cfg.gpu)
        if deploy and cfg.fallback_gpu:
            device = deploy["resources"]["reservations"]["devices"][0]
            device["device_ids"] = [str(cfg.gpu), cfg.fallback_gpu]
        if deploy:
            service["deploy"] = deploy

        return {"song-gateway": service}

    def pre_start(self, config: ServiceConfig, data_dir: str) -> None:
        """Create the bind sources as the operator before Docker creates them as root."""
        cfg = config if isinstance(config, SongGatewayConfig) else SongGatewayConfig()
        for path in (self._models_dir(cfg, data_dir), f"{data_dir}/song-gateway/data"):
            Path(path).mkdir(parents=True, exist_ok=True)
