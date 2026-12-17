"""Tests for the song gateway's compose fragment.

The server itself is Batuta (github.com/michael-borck/batuta), with its own
tests for the ACE-Step contract and the GPU logic. These check what Puente
adds: settings, mounts, GPU reservations and the pinned build.
"""

from __future__ import annotations

import re

import pytest

from puente.compose import generate_compose
from puente.models import PuenteConfig
from puente.services.song_gateway import SongGatewayService

def _only(**services) -> PuenteConfig:
    base = {"ollama": {"enabled": False}, "open_webui": {"enabled": False},
            "searxng": {"enabled": False}}
    base.update(services)
    return PuenteConfig.model_validate({"services": base})


def _svc(**kw):
    cfg = _only(song_gateway={"enabled": True, **kw}).services.song_gateway
    return SongGatewayService().compose_fragment(cfg, "/data")["song-gateway"]


# --------------------------------------------------------------------------
# compose fragment
# --------------------------------------------------------------------------


def test_off_by_default():
    assert PuenteConfig().services.song_gateway.enabled is False


#: Batuta's settings at the pinned commit (its docs/configuration.md).
BATUTA_SETTINGS = {
    "ACESTEP_URL", "ENGINES", "DEFAULT_ENGINE", "API_KEY", "PORT",
    "IDLE_UNLOAD_SECS", "VRAM_WAIT_SECS", "LOAD_TIMEOUT_SECS", "JOB_TIMEOUT_SECS",
    "RETENTION_HOURS", "OUTPUT_DIR", "SONG_MODELS_DIR",
    "YUE2_BUDGET_GIB", "YUE2_LOW_VRAM", "HEARTMULA_LAZY_LOAD",
    "GPU_OWNERS", "HOST_PROC", "PRIMARY_GPU", "FALLBACK_GPU", "FALLBACK_ENGINES",
    "FALLBACK_AFTER_SECS", "FALLBACK_MARGIN_GB",
}


def test_every_env_var_is_a_batuta_setting():
    """A variable set here and read nowhere is a knob that looks live and does
    nothing."""
    for name in _svc()["environment"]:
        assert name in BATUTA_SETTINGS, f"{name} is set by Puente but is not a Batuta setting"


def test_built_from_a_pinned_batuta_commit():
    """ADR 0009: a branch would let the image drift from day to day."""
    svc = _svc()
    ref = svc["build"]["context"].rsplit("#", 1)[1]
    assert svc["build"]["context"].startswith("https://github.com/michael-borck/batuta.git#")
    assert re.fullmatch(r"[0-9a-f]{40}", ref)
    assert svc["image"] == f"batuta:{ref[:12]}"


def test_pins_to_the_configured_gpu():
    devices = _svc(gpu="GPU-abc")["deploy"]["resources"]["reservations"]["devices"]
    assert devices[0]["device_ids"] == ["GPU-abc"]


def test_models_dir_is_bind_mounted_where_configured():
    assert "/mnt/data/sg:/models" in _svc(models_dir="/mnt/data/sg")["volumes"]
    assert "/data/song-gateway/models:/models" in _svc()["volumes"]


def test_runs_as_the_operator_not_root():
    assert _svc()["user"] != "0:0"


def test_default_engine_must_be_offered():
    with pytest.raises(ValueError, match="default_engine"):
        _svc(engines=["yue2"], default_engine="acestep")


def test_instrumental_engines_are_offered_by_default():
    env = _svc()["environment"]
    assert env["ENGINES"].split(",") == ["acestep", "yue2", "heartmula", "stable-audio", "stable-audio-fast"]


def test_unknown_engine_is_refused():
    with pytest.raises(ValueError):
        _svc(engines=["musicgen"])


def test_ace_step_dependency_dropped_when_ace_step_is_off():
    compose = generate_compose(_only(song_gateway={"enabled": True}, ace_step={"enabled": False}))
    assert "depends_on" not in compose["services"]["song-gateway"]


def test_ace_step_dependency_kept_when_ace_step_is_on():
    compose = generate_compose(_only(song_gateway={"enabled": True}, ace_step={"enabled": True}))
    assert compose["services"]["song-gateway"]["depends_on"] == ["ace-step"]


# --------------------------------------------------------------------------
# GPUs
# --------------------------------------------------------------------------

G4060 = "GPU-ce79654c-917a-e928-ad48-aca7c8014f47"
G3090 = "GPU-15c8ed7d-e0dd-a4d8-530d-a46c78f3720f"


def test_fallback_reserves_both_cards_by_uuid():
    devices = _svc(gpu=G4060, fallback_gpu=G3090)["deploy"]["resources"]["reservations"]["devices"]
    assert devices[0]["device_ids"] == [G4060, G3090]
    env = _svc(gpu=G4060, fallback_gpu=G3090)["environment"]
    assert env["PRIMARY_GPU"] == G4060 and env["FALLBACK_GPU"] == G3090


def test_fallback_refuses_index_gpus():
    """Both cards visible in the container: an index would be its own numbering."""
    with pytest.raises(ValueError, match="UUID"):
        _svc(gpu="1", fallback_gpu=G3090)


def test_without_fallback_only_the_primary_is_reserved():
    devices = _svc(gpu=G4060)["deploy"]["resources"]["reservations"]["devices"]
    assert devices[0]["device_ids"] == [G4060]
    assert _svc(gpu=G4060)["environment"]["FALLBACK_GPU"] == ""


def test_host_proc_is_mounted_read_only():
    assert "/proc:/host/proc:ro" in _svc()["volumes"]
