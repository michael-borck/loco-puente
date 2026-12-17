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


# --------------------------------------------------------------------------
# GPUs: naming holders, choosing a card
# --------------------------------------------------------------------------

G4060 = "GPU-ce79654c-917a-e928-ad48-aca7c8014f47"
G3090 = "GPU-15c8ed7d-e0dd-a4d8-530d-a46c78f3720f"


def test_holders_are_named_from_real_command_lines():
    """Command lines as they appear on the Puente host (2026-12-17)."""
    seen = {
        "python3 ./main.py --listen 0.0.0.0 --port 8188 --disable-auto-launch": "ComfyUI",
        "/app/.venv/bin/python -m acestep.api_server --host 0.0.0.0 --port 8002": "ACE-Step",
        "/usr/local/bin/python3.11 /usr/local/bin/uvicorn backend.main:app --port 17493": "Voicebox",
        "/opt/app-root/bin/python /opt/app-root/bin/docling-serve run": "Docling",
        "/home/ubuntu/speaches/.venv/bin/uvicorn --factory speaches.main:create_app": "Speaches",
        "/usr/local/bin/ollama runner --model /root/.ollama/models/blobs/sha": "Ollama",
        "/opt/yue2/.venv/bin/python /app/worker.py yue2": "song gateway (YuE2)",
    }
    for cmdline, name in seen.items():
        assert core.owner_name(cmdline) == name, cmdline


def test_unknown_holder_falls_back_to_executable_then_pid():
    assert core.owner_name("/usr/bin/blender -b scene.blend") == "blender"
    assert core.owner_name("", 4242) == "process 4242"


def test_holders_are_summed_per_service_largest_first():
    text = core.describe_holders([("Docling", 1.2), ("Voicebox", 5.0), ("Voicebox", 0.6)])
    assert text == "Voicebox 5.6 GB, Docling 1.2 GB"


def _card(uuid, free, *holders, name="card"):
    return core.GpuState(uuid=uuid, name=name, free_gb=free, holders=list(holders))


def _choose(engine, primary, fallback, waited=0.0, **kw):
    opts = dict(fallback_engines={"yue2"}, margin_gb=4.0, fallback_after=60.0)
    opts.update(kw)
    return core.choose_gpu(engine, primary, fallback, waited=waited, **opts)


def test_primary_used_whenever_the_engine_fits():
    assert _choose("yue2", _card(G4060, 15.0), _card(G3090, 20.0)) == "primary"


def test_unreadable_driver_means_primary_not_a_hang():
    assert _choose("yue2", None, None) == "primary"


def test_fallback_only_after_waiting():
    full, roomy = _card(G4060, 3.0), _card(G3090, 20.0)
    assert _choose("yue2", full, roomy, waited=10) is None
    assert _choose("yue2", full, roomy, waited=61) == "fallback"


def test_fallback_needs_the_margin_left_for_its_owner():
    """9 GB engine + 4 GB margin: 12 GB free on the 3090 is not enough."""
    full = _card(G4060, 3.0)
    assert _choose("yue2", full, _card(G3090, 12.0), waited=120) is None
    assert _choose("yue2", full, _card(G3090, 13.0), waited=120) == "fallback"


def test_heartmula_never_borrows_the_fallback_by_default():
    assert _choose("heartmula", _card(G4060, 3.0), _card(G3090, 23.0), waited=600) is None


def test_no_fallback_configured_means_wait():
    assert _choose("yue2", _card(G4060, 3.0), None, waited=600) is None


def test_shortfall_message_names_holders_on_both_cards():
    msg = core.vram_shortfall_message(
        "yue2",
        _card(G4060, 3.1, ("Voicebox", 5.6), ("Docling", 1.2), name="RTX 4060 Ti"),
        _card(G3090, 8.0, ("ComfyUI", 12.0), name="RTX 3090"),
        fallback_engines={"yue2"}, margin_gb=4.0, waited=600,
    )
    assert "RTX 4060 Ti has had only 3.1 GB free" in msg
    assert "Voicebox 5.6 GB, Docling 1.2 GB" in msg
    assert "RTX 3090 fallback had 8.0 GB free and needs 13 GB" in msg
    assert "ComfyUI 12.0 GB" in msg


def test_shortfall_message_says_when_an_engine_may_not_borrow():
    msg = core.vram_shortfall_message(
        "heartmula", _card(G4060, 3.0, name="RTX 4060 Ti"), _card(G3090, 20.0, name="RTX 3090"),
        fallback_engines={"yue2"}, margin_gb=4.0, waited=600,
    )
    assert "not allowed on the RTX 3090 fallback" in msg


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
