"""Tests for the song gateway: its compose fragment, and its ACE-Step contract.

The contract matters more than the plumbing. Canturia and any other ACE-Step
client parse these responses as ACE-Step's, so a gateway that answers in a
slightly different shape breaks them in ways that look like a hung generation
(a status that never reaches 1, a result that never decodes).
"""

from __future__ import annotations

import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

from puente.compose import generate_compose
from puente.models import PuenteConfig
from puente.services.song_gateway import SongGatewayService

APP = Path(__file__).resolve().parent.parent / "puente" / "dockerfiles" / "song-gateway" / "app"


def _load_core():
    spec = importlib.util.spec_from_file_location("song_gateway_core", APP / "core.py")
    module = importlib.util.module_from_spec(spec)
    # dataclasses resolve annotations through sys.modules while the class is built.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


core = _load_core()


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


def test_every_env_var_is_read_by_the_app():
    """A variable set here and read nowhere is a knob that looks live and does
    nothing. Check each against the gateway's own source."""
    source = (APP / "server.py").read_text() + (APP / "worker.py").read_text()
    read = set(re.findall(r'os\.environ\.get\("([A-Z0-9_]+)"', source))
    # The start command reads PORT in the shell.
    read |= set(re.findall(r"\$\{([A-Z0-9_]+)", (APP.parent / "Dockerfile").read_text()))
    for name in _svc()["environment"]:
        assert name in read, f"{name} is set by Puente but read by nothing in the gateway"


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


def test_ace_step_dependency_dropped_when_ace_step_is_off():
    compose = generate_compose(_only(song_gateway={"enabled": True}, ace_step={"enabled": False}))
    assert "depends_on" not in compose["services"]["song-gateway"]


def test_ace_step_dependency_kept_when_ace_step_is_on():
    compose = generate_compose(_only(song_gateway={"enabled": True}, ace_step={"enabled": True}))
    assert compose["services"]["song-gateway"]["depends_on"] == ["ace-step"]


# --------------------------------------------------------------------------
# engine resolution
# --------------------------------------------------------------------------

ALL = {"acestep", "yue2", "heartmula"}


def test_no_model_means_the_default_engine():
    assert core.resolve_engine({}, "acestep", ALL) == "acestep"
    assert core.resolve_engine({}, "yue2", ALL) == "yue2"


def test_local_engines_by_name_case_insensitive():
    assert core.resolve_engine({"model": "YuE2"}, "acestep", ALL) == "yue2"
    assert core.resolve_engine({"model": "heartmula"}, "acestep", ALL) == "heartmula"


def test_ace_step_dit_names_still_go_to_ace_step():
    """ACE-Step uses `model` to pick its own DiT. A gateway that treated an
    unknown name as an error would break every client that sets it."""
    assert core.resolve_engine({"model": "acestep-v15-xl-turbo"}, "yue2", ALL) == "acestep"


def test_disabled_engine_is_refused_not_rerouted():
    with pytest.raises(core.RequestError, match="not enabled"):
        core.resolve_engine({"model": "heartmula"}, "acestep", {"acestep", "yue2"})


def test_acestep_alias_is_stripped_before_forwarding():
    assert "model" not in core.acestep_body({"model": "acestep", "prompt": "x"})
    assert core.acestep_body({"model": "acestep-v15-turbo"})["model"] == "acestep-v15-turbo"


# --------------------------------------------------------------------------
# translation: refuse what an engine cannot do
# --------------------------------------------------------------------------

BODY = {"prompt": "indie pop, female vocal", "lyrics": "[Verse]\nla la", "audio_duration": 60}


def test_describe_mode_is_refused_for_local_engines():
    with pytest.raises(core.RequestError, match="sample_query"):
        core.translate({**BODY, "sample_mode": True, "sample_query": "a song"}, "yue2")


def test_instrumental_is_refused_for_local_engines():
    with pytest.raises(core.RequestError, match="lyrics"):
        core.translate({**BODY, "lyrics": "[Instrumental]"}, "heartmula")


def test_non_text2music_tasks_are_refused():
    with pytest.raises(core.RequestError, match="text2music"):
        core.translate({**BODY, "task_type": "cover"}, "yue2")


def test_yue2_style_leads_with_the_vocal_language():
    job = core.translate({**BODY, "vocal_language": "en"}, "yue2")
    assert job.style == "English, indie pop, female vocal"
    already = core.translate({**BODY, "prompt": "English, pop", "vocal_language": "en"}, "yue2")
    assert already.style == "English, pop"


def test_heartmula_style_is_left_alone():
    assert core.translate({**BODY, "vocal_language": "en"}, "heartmula").style == BODY["prompt"]


def test_seed_follows_ace_steps_rules():
    """Canturia sends use_random_seed=false with a seed, or true without one."""
    assert core.translate({**BODY, "use_random_seed": False, "seed": 7}, "yue2").seed == 7
    assert core.translate({**BODY, "use_random_seed": True, "seed": 7}, "yue2").seed is None
    assert core.translate({**BODY, "use_random_seed": True}, "yue2").seed is None


def test_batch_is_capped():
    """ACE-Step defaults batch_size to 2 and each local song costs minutes."""
    assert core.translate({**BODY, "batch_size": 8}, "yue2").batch_size == 2
    assert core.translate(BODY, "yue2").batch_size == 1


def test_duration_bounds_match_ace_step():
    with pytest.raises(core.RequestError):
        core.translate({**BODY, "audio_duration": 5}, "heartmula")


def test_unknown_audio_format_is_refused():
    with pytest.raises(core.RequestError, match="audio_format"):
        core.translate({**BODY, "audio_format": "midi"}, "yue2")


# --------------------------------------------------------------------------
# ACE-Step's response shapes
# --------------------------------------------------------------------------


def test_envelope_shape():
    env = core.envelope({"task_id": "x"})
    assert set(env) == {"data", "code", "error", "timestamp", "extra"}
    assert env["code"] == 200


def test_result_is_a_json_string_holding_a_list():
    """Canturia's _decode_result json.loads data[0].result. A dict here, or a
    list not wrapped in a string, decodes to nothing and the song is lost."""
    job = core.translate(BODY, "yue2")
    task = core.Task(task_id="gw-1", job=job, status=1, stage="succeeded",
                     files=["/data/outputs/gw-1/song-0.mp3"], metas=[{"engine": "yue2"}])
    item = core.task_item(task)
    assert item["status"] == 1
    decoded = json.loads(item["result"])
    assert isinstance(decoded, list) and decoded[0]["file"].startswith("/v1/audio?path=")
    assert "%2Fdata%2Foutputs%2Fgw-1" in decoded[0]["file"]


def test_failed_task_carries_its_error_in_the_result():
    """Canturia reads the reason from the decoded result, not progress_text."""
    task = core.Task(task_id="gw-2", job=core.translate(BODY, "yue2"), status=2,
                     stage="failed", error="needs 9 GB of free VRAM")
    decoded = json.loads(core.task_item(task)["result"])
    assert decoded[0]["error"] == "needs 9 GB of free VRAM"


def test_unknown_task_is_a_failed_task_not_an_http_error():
    assert core.unknown_task_item("gw-gone")["status"] == 2


def test_engine_listing_reports_what_each_engine_ignores():
    listing = {m["id"]: m for m in core.engine_listing(ALL, loaded="yue2")}
    assert listing["yue2"]["loaded"] is True
    assert listing["yue2"]["capabilities"]["duration"] is False
    assert listing["heartmula"]["capabilities"]["sample_query"] is False
