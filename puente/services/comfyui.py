"""ComfyUI — local image generation (Docker with GPU)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from rich.console import Console

from puente.models import ComfyUIConfig, ServiceConfig

from .base import ServiceBase

console = Console()

# Written to {data_dir}/comfyui-run/user_script.bash — runs before the mmartial
# upgrade loop (early startup hook: clone Manager, write config).
_STARTUP_SCRIPT = """#!/bin/bash
# Puente ComfyUI early setup — clones Manager before ComfyUI starts.

MANAGER_REPO="https://github.com/ltdrdata/ComfyUI-Manager.git"
MANAGER_DIR="/basedir/custom_nodes/ComfyUI-Manager"

# Clone or update ComfyUI-Manager.
mkdir -p /basedir/custom_nodes
if [ ! -d "$MANAGER_DIR" ]; then
    git clone --depth 1 "$MANAGER_REPO" "$MANAGER_DIR" 2>&1 || true
else
    git -C "$MANAGER_DIR" pull --quiet 2>&1 || true
fi

# Write Manager config (always overwrite to keep settings correct).
if [ -d "$MANAGER_DIR" ]; then
    cat > "$MANAGER_DIR/config.ini" << 'CONFIGEOF'
[default]
channel_url = local
preview_method = auto
badge_mode = none
git_exe =
update_interval = 600
enable_after_install = False
network_mode = public
security_level = weak
CONFIGEOF
fi
"""

# Written to {data_dir}/comfyui-run/postvenv_script.bash — runs AFTER the mmartial
# upgrade loop (so our setuptools pin isn't overwritten) but before torch/ComfyUI.
_POSTVENV_SCRIPT = """#!/bin/bash
# Puente ComfyUI post-upgrade setup — runs after mmartial's package upgrade loop.

VENV_PIP="/comfy/mnt/venv/bin/pip"

# Pin setuptools<70: mmartial upgrades to 82.x which omits pkg_resources from
# uv venvs. Many custom nodes import pkg_resources at load time.
# NOTE: do NOT install custom node requirements here — this hook runs before torch,
# so compiled extensions (scikit-image, opencv, etc.) would be built against the
# wrong numpy ABI. Use ComfyUI-Manager's "Try Fix" button for nodes with compiled deps.
if [ -f "$VENV_PIP" ]; then
    "$VENV_PIP" install "setuptools<70" --quiet 2>&1 || true

    # numpy-2 ABI fix: the base image ships numpy 2.x but pins old
    # scikit-learn (1.1.x) and scikit-image (0.19.x) built against numpy 1.x.
    # Their compiled extensions (sklearn murmurhash, skimage geometry) raise
    # "numpy.dtype size changed (96 vs 88)" when transitively imported — which
    # breaks SwarmUI's ComfyUI backend nodes (SwarmComfyCommon) at load time.
    # Upgrading to numpy-2-compatible builds resolves it. These are upgrades of
    # existing packages, not new compiled builds, so ABI-safe to run pre-torch.
    "$VENV_PIP" install --upgrade "scikit-learn>=1.4" "scikit-image>=0.24" --quiet 2>&1 || true
fi
"""


# --- Optional SadTalker (talking-head) support ------------------------------
# The Comfyui-SadTalker node is 2020-era code that breaks on this image's
# modern numpy/torchvision. Three source-level fixes + a weights download make
# it run. Gated behind ComfyUIConfig.install_sadtalker (off by default: ~2.4GB
# of weights). Applied in post_start, idempotently. See docs/sadtalker-api.md.
_SADTALKER_DIR = "/basedir/custom_nodes/Comfyui-SadTalker"

# Bash run INSIDE the comfyui container (as root) to patch node source, create
# a torchvision shim, and download weights only when missing. Idempotent.
_SADTALKER_SETUP = r"""#!/bin/bash
set -u
ST="/basedir/custom_nodes/Comfyui-SadTalker"
PY="/comfy/mnt/venv/bin/python"
[ -d "$ST" ] || { echo "SadTalker node not present, skipping"; exit 0; }

# 1. preprocess.py: np.VisibleDeprecationWarning was removed in numpy 2.
PP="$ST/SadTalker/src/face3d/util/preprocess.py"
if [ -f "$PP" ] && grep -q 'category=np.VisibleDeprecationWarning' "$PP"; then
    sed -i 's/category=np.VisibleDeprecationWarning/category=getattr(np, "VisibleDeprecationWarning", DeprecationWarning)/' "$PP"
    echo "patched preprocess.py"
fi

# 2. ShowVideo.py: crashes in API mode when extra_pnginfo[0] is None.
SV="$ST/nodes/ShowVideo.py"
if [ -f "$SV" ] && grep -q 'and "workflow" in extra_pnginfo\[0\]:' "$SV" \
   && ! grep -q 'extra_pnginfo\[0\] and "workflow"' "$SV"; then
    sed -i 's/and "workflow" in extra_pnginfo\[0\]:/and extra_pnginfo[0] and "workflow" in extra_pnginfo[0]:/' "$SV"
    echo "patched ShowVideo.py"
fi

# 3. torchvision.transforms.functional_tensor shim (removed in tv 0.17+, old
#    basicsr still imports rgb_to_grayscale from it).
"$PY" - <<'PYEOF'
import os, torchvision
shim = os.path.join(os.path.dirname(torchvision.__file__), "transforms", "functional_tensor.py")
if not os.path.exists(shim):
    open(shim, "w").write(
        "# Shim: functional_tensor removed in torchvision 0.17+; old basicsr imports it.\n"
        "from torchvision.transforms.functional import rgb_to_grayscale\n")
    print("created torchvision functional_tensor shim")
PYEOF

# 4. Weights (~2.4GB) — download only what's missing.
CKPT="$ST/SadTalker/checkpoints"; GFP="/basedir/gfpgan/weights"
mkdir -p "$CKPT" "$GFP"
dl() { [ -s "$2" ] || { echo "downloading $(basename "$2")"; wget -nc -q "$1" -O "$2" || true; }; }
BASE="https://github.com/OpenTalker/SadTalker/releases/download/v0.0.2-rc"
dl "$BASE/mapping_00109-model.pth.tar"        "$CKPT/mapping_00109-model.pth.tar"
dl "$BASE/mapping_00229-model.pth.tar"        "$CKPT/mapping_00229-model.pth.tar"
dl "$BASE/SadTalker_V0.0.2_256.safetensors"   "$CKPT/SadTalker_V0.0.2_256.safetensors"
dl "$BASE/SadTalker_V0.0.2_512.safetensors"   "$CKPT/SadTalker_V0.0.2_512.safetensors"
dl "https://github.com/xinntao/facexlib/releases/download/v0.1.0/alignment_WFLW_4HG.pth"      "$GFP/alignment_WFLW_4HG.pth"
dl "https://github.com/xinntao/facexlib/releases/download/v0.1.0/detection_Resnet50_Final.pth" "$GFP/detection_Resnet50_Final.pth"
dl "https://github.com/TencentARC/GFPGAN/releases/download/v1.3.0/GFPGANv1.4.pth"              "$GFP/GFPGANv1.4.pth"
dl "https://github.com/xinntao/facexlib/releases/download/v0.2.2/parsing_parsenet.pth"        "$GFP/parsing_parsenet.pth"
echo "SADTALKER_SETUP_DONE"
"""


# --- Optional Wav2Lip (video-driven lip-sync) support -----------------------
# Wav2Lip is the light, 8GB-friendly video->video lip-sync path (vs LatentSync
# which needs ~20GB). Installs two nodes: ComfyUI_wav2lip (the sync engine) and
# ComfyUI-VideoHelperSuite (VHS_LoadVideo / VHS_VideoCombine for real video I/O).
# Gated behind ComfyUIConfig.install_wav2lip. See docs/wav2lip-api.md.
_WAV2LIP_SETUP = r"""#!/bin/bash
set -u
CN="/basedir/custom_nodes"
PY="/comfy/mnt/venv/bin/python"
PIP="/comfy/mnt/venv/bin/pip"

# 1. Clone the two nodes if missing.
[ -d "$CN/ComfyUI_wav2lip" ] || git clone --depth 1 https://github.com/ShmuelRonen/ComfyUI_wav2lip.git "$CN/ComfyUI_wav2lip" 2>&1 | tail -1
[ -d "$CN/ComfyUI-VideoHelperSuite" ] || git clone --depth 1 https://github.com/Kosinkadink/ComfyUI-VideoHelperSuite.git "$CN/ComfyUI-VideoHelperSuite" 2>&1 | tail -1

# 2. VideoHelperSuite requirements (opencv already present; imageio-ffmpeg needed).
if [ -f "$CN/ComfyUI-VideoHelperSuite/requirements.txt" ]; then
    "$PIP" install -r "$CN/ComfyUI-VideoHelperSuite/requirements.txt" --quiet 2>&1 | tail -2 || true
fi

# 3. Wav2Lip GAN weight (~416MB). The S3FD face detector weight auto-downloads
#    on first inference, so only the GAN model needs fetching here.
CKPT="$CN/ComfyUI_wav2lip/Wav2Lip/checkpoints"
mkdir -p "$CKPT"
if [ ! -s "$CKPT/wav2lip_gan.pth" ]; then
    echo "downloading wav2lip_gan.pth"
    wget -nc -q "https://huggingface.co/Nekochu/Wav2Lip/resolve/main/wav2lip_gan.pth?download=true" -O "$CKPT/wav2lip_gan.pth" || true
fi
echo "WAV2LIP_SETUP_DONE"
"""


# --- Optional LivePortrait (expressive video-driven reenactment) support -----
# LivePortrait animates a portrait from a driving VIDEO — higher quality and
# more expressive than SadTalker (full-face reenactment, no mouth-box seam), and
# unlike LatentSync it fits 8GB. Installs kijai's ComfyUI-LivePortraitKJ node +
# the LivePortrait model repo + the Insightface buffalo_l detector.
# NOTE: Insightface's models are NON-COMMERCIAL licensed — fine for a PoC /
# evaluation; resolve licensing (or switch to the MediaPipe cropper) before any
# commercial deployment. Gated behind ComfyUIConfig.install_liveportrait, with
# liveportrait_animal adding the animal-trained generator models.
# See docs/liveportrait-api.md.
_LIVEPORTRAIT_SETUP = r"""#!/bin/bash
set -u
CN="/basedir/custom_nodes"
PY="/comfy/mnt/venv/bin/python"
PIP="/comfy/mnt/venv/bin/pip"

# 1. Clone the node if missing.
[ -d "$CN/ComfyUI-LivePortraitKJ" ] || git clone --depth 1 https://github.com/kijai/ComfyUI-LivePortraitKJ.git "$CN/ComfyUI-LivePortraitKJ" 2>&1 | tail -1

# 2. Deps EXCEPT the numpy<=1.26 pin — the node works with the numpy 2.x this
#    image ships, and downgrading would break the other avatar nodes.
"$PIP" install pyyaml opencv-python onnxruntime-gpu pykalman onnx2torch insightface --quiet 2>&1 | tail -2 || true

# 3. LivePortrait models (~716MB, includes landmark.onnx + safetensors modules).
if [ ! -f "/basedir/models/liveportrait/landmark.onnx" ]; then
    echo "downloading LivePortrait models"
    "$PY" -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Kijai/LivePortrait_safetensors', local_dir='/basedir/models/liveportrait', ignore_patterns=['*animal*'])" 2>&1 | tail -1 || true
fi

# 4. Insightface buffalo_l detector -> models/insightface/models/buffalo_l
#    (that nested path is where insightface's FaceAnalysis looks).
BUF="/basedir/models/insightface/models/buffalo_l"
if [ ! -f "$BUF/det_10g.onnx" ]; then
    echo "downloading insightface buffalo_l"
    mkdir -p "$BUF"
    wget -nc -q "https://github.com/deepinsight/insightface/releases/download/v0.7/buffalo_l.zip" -O /tmp/buffalo_l.zip && \
    "$PY" -c "import zipfile; zipfile.ZipFile('/tmp/buffalo_l.zip').extractall('$BUF')" && rm -f /tmp/buffalo_l.zip || true
fi

# 5. Optional animal-trained models (~520MB) -> models/liveportrait/animal/.
#    Selected by `mode: animal` on the (Down)Load LivePortraitModels node. These
#    swap only the generator/motion models; the CROPPER is unchanged. Kijai's
#    wrapper ships no animal face detector (upstream LivePortrait uses a YOLO
#    animal-face model; there is no reference to it in this node), so all three
#    croppers still look for a HUMAN face. For a non-human subject (teddy bear,
#    cartoon) expect detection to fail — feed LivePortraitProcess a manually
#    cropped head instead of relying on LivePortraitCropper.
if [ "${PUENTE_LP_ANIMAL:-0}" = "1" ] && [ ! -f "/basedir/models/liveportrait/animal/motion_extractor.safetensors" ]; then
    echo "downloading LivePortrait animal models"
    "$PY" -c "from huggingface_hub import snapshot_download; snapshot_download(repo_id='Kijai/LivePortrait_safetensors', local_dir='/basedir/models/liveportrait', allow_patterns=['animal/*'])" 2>&1 | tail -1 || true
fi
# Ownership: the mmartial base refuses to start if /basedir dirs are not owned
# by 1000:1000 (its runtime uid), so chown to that explicitly — NOT to
# comfy:comfy, which can resolve to root and cause a boot crash-loop.
chown -R 1000:1000 /basedir/models/liveportrait /basedir/models/insightface 2>/dev/null || true
echo "LIVEPORTRAIT_SETUP_DONE"
"""


# --- Optional Wan2.2-S2V (audio-driven video, works on NON-HUMAN characters) ---
# The other four avatar tools (SadTalker, Wav2Lip, LivePortrait, LatentSync) all
# begin by DETECTING A HUMAN FACE and cropping to it, so they cannot animate a
# teddy bear / cartoon animal / robot at all. Wan2.2-S2V is an audio-driven video
# DiT: wav2vec2 audio embeddings + vae.encode(ref_image) -> latents. There is no
# detector, no landmarker and no crop anywhere in its path (see ComfyUI's
# comfy_extras/nodes_wan.py :: wan_sound_to_video), so a non-human subject simply
# works. Verified 2026-07-13 on a plush teddy bear: real phoneme-like muzzle
# articulation.
#
# NOTE: this installs NO CODE — the nodes (WanSoundImageToVideo, AudioEncoder*)
# ship in ComfyUI core. It only fetches weights, so unlike LatentSync it cannot
# disturb the shared numpy-2 / torch-2.6 venv. That is the main reason to prefer it.
# Gated behind ComfyUIConfig.install_wan_s2v (~22GB). See docs/wan-s2v-api.md.
_WAN_S2V_SETUP = r"""#!/bin/bash
set -u
BASE="https://huggingface.co/Comfy-Org/Wan_2.2_ComfyUI_Repackaged/resolve/main/split_files"
dl() {  # $1 = path under split_files/, $2 = target dir under /basedir/models/
  d="/basedir/models/$2"; mkdir -p "$d"
  f="$d/$(basename "$1")"
  [ -s "$f" ] && return 0
  echo "downloading $(basename "$1") -> $2"
  wget -q "$BASE/$1" -O "$f.part" && mv "$f.part" "$f" || { echo "FAILED $1"; rm -f "$f.part"; }
}
# fp8 (16.4GB), NOT the bf16 32.6GB build — the latter will not fit a 24GB card.
dl "diffusion_models/wan2.2_s2v_14B_fp8_scaled.safetensors" "diffusion_models"
dl "text_encoders/umt5_xxl_fp8_e4m3fn_scaled.safetensors"   "text_encoders"
dl "audio_encoders/wav2vec2_large_english_fp16.safetensors" "audio_encoders"
dl "vae/wan_2.1_vae.safetensors"                            "vae"
# The mmartial base refuses to boot if /basedir dirs aren't owned by its runtime
# uid — chown to 1000:1000 explicitly, never to comfy:comfy (can resolve to root).
chown -R 1000:1000 /basedir/models/diffusion_models /basedir/models/text_encoders \
                   /basedir/models/audio_encoders /basedir/models/vae 2>/dev/null || true
echo "WAN_S2V_SETUP_DONE"
"""


# --- Optional IP-Adapter (image prompting / reference images) ---------------
# cubiq's ComfyUI_IPAdapter_plus lets an image steer style/subject, not just
# composition (which img2img already covers). SwarmUI drives it from the
# "Image Prompting" panel ("Use IP-Adapter"): it sees the node's
# IPAdapterUnifiedLoader and builds the workflow itself. Its "install" button
# only works for a self-started ComfyUI, so with our external ComfyUI we clone
# the node here. Pure-python, no requirements.txt -> safe for the shared venv.
# Weights: Swarm auto-downloads on first use into ITS model root (mounted onto
# ours in swarmui.py), but the unified loader needs BOTH CLIP vision encoders
# (~6GB) up front, so pre-fetch them plus the common SDXL presets to avoid a
# multi-minute stall on a student's first request. Filenames match exactly what
# SwarmUI's WorkflowGeneratorSteps.cs requires, so it skips re-downloading.
# SD1.5 / FaceID presets are left to Swarm's on-demand download.
# Gated behind ComfyUIConfig.install_ipadapter (~8.5GB).
_IPADAPTER_SETUP = r"""#!/bin/bash
set -u
CN="/basedir/custom_nodes"
[ -d "$CN/ComfyUI_IPAdapter_plus" ] || git clone --depth 1 https://github.com/cubiq/ComfyUI_IPAdapter_plus.git "$CN/ComfyUI_IPAdapter_plus" 2>&1 | tail -1
H="https://huggingface.co/h94/IP-Adapter/resolve/main"
dl() {  # $1 = url, $2 = target dir under /basedir/models/, $3 = filename
  d="/basedir/models/$2"; mkdir -p "$d"
  f="$d/$3"
  [ -s "$f" ] && return 0
  echo "downloading $3 -> $2"
  wget -q "$1" -O "$f.part" && mv "$f.part" "$f" || { echo "FAILED $3"; rm -f "$f.part"; }
}
dl "$H/models/image_encoder/model.safetensors"      clip_vision CLIP-ViT-H-14-laion2B-s32B-b79K.safetensors
dl "$H/sdxl_models/image_encoder/model.safetensors" clip_vision CLIP-ViT-bigG-14-laion2B-39B-b160k.safetensors
dl "$H/sdxl_models/ip-adapter_sdxl_vit-h.safetensors"           ipadapter ip-adapter_sdxl_vit-h.safetensors
dl "$H/sdxl_models/ip-adapter-plus_sdxl_vit-h.safetensors"      ipadapter ip-adapter-plus_sdxl_vit-h.safetensors
dl "$H/sdxl_models/ip-adapter-plus-face_sdxl_vit-h.safetensors" ipadapter ip-adapter-plus-face_sdxl_vit-h.safetensors
chown -R 1000:1000 "$CN/ComfyUI_IPAdapter_plus" /basedir/models/clip_vision /basedir/models/ipadapter 2>/dev/null || true
echo "IPADAPTER_SETUP_DONE"
"""


# --- Optional instruction-based image editing (character-consistent panels) ---
# "Same character, new scene" editing models: give a reference image + an
# instruction, get a new image that keeps the subject's identity. Far better at
# character consistency than IP-Adapter on SDXL (which tends to copy the
# reference's pose/framing). Both are Apache-2.0 and supported natively by
# ComfyUI >= 0.18 and by SwarmUI (model classes qwen-image-edit-plus,
# flux-2-klein-4b), so no workflow plumbing is needed — pick the model in Swarm.
#
# VRAM: the 3090 is shared with host Ollama, which keeps a ~14GB chat model
# resident for hours (OLLAMA_KEEP_ALIVE=3h), and the host has only 31GB RAM.
#   * FLUX.2 Klein 4B: bf16 7.8GB DiT — fits beside Ollama outright.
#   * Qwen-Image-Edit-2511: the 20.5GB fp8 build would need ~10GB streamed from
#     RAM, so use unsloth's Q4_K_M GGUF (12.8GB) via city96's ComfyUI-GGUF, plus
#     the lightx2v 4-step Lightning LoRA (use: 4 steps, CFG 1).
# Text encoders / VAEs are pre-fetched under the exact names and subfolders
# SwarmUI's WorkflowGeneratorModelSupport.cs / CommonModels.cs require, so
# Swarm finds them instead of stalling on a multi-GB download mid-request.
_IMAGE_EDIT_DL = r"""
dl() {  # $1 = url, $2 = target dir under /basedir/models/, $3 = filename
  d="/basedir/models/$2"; mkdir -p "$d"
  f="$d/$3"
  [ -s "$f" ] && return 0
  echo "downloading $3 -> $2"
  wget -q "$1" -O "$f.part" && mv "$f.part" "$f" || { echo "FAILED $3"; rm -f "$f.part"; }
}
"""

_QWEN_EDIT_SETUP = r"""#!/bin/bash
set -u
CN="/basedir/custom_nodes"
PIP="/comfy/mnt/venv/bin/pip"
""" + _IMAGE_EDIT_DL + r"""
# GGUF loader (pure python: `gguf` + numpy, already ABI-safe for this venv).
[ -d "$CN/ComfyUI-GGUF" ] || git clone --depth 1 https://github.com/city96/ComfyUI-GGUF.git "$CN/ComfyUI-GGUF" 2>&1 | tail -1
"$PIP" install --quiet "gguf>=0.13" 2>&1 | tail -1 || true
HF="https://huggingface.co"
dl "$HF/unsloth/Qwen-Image-Edit-2511-GGUF/resolve/main/qwen-image-edit-2511-Q4_K_M.gguf" diffusion_models qwen-image-edit-2511-Q4_K_M.gguf
dl "$HF/lightx2v/Qwen-Image-Edit-2511-Lightning/resolve/main/Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors" loras/qwen Qwen-Image-Edit-2511-Lightning-4steps-V1.0-bf16.safetensors
dl "$HF/Comfy-Org/Qwen-Image_ComfyUI/resolve/main/split_files/text_encoders/qwen_2.5_vl_7b_fp8_scaled.safetensors" text_encoders qwen_2.5_vl_7b_fp8_scaled.safetensors
dl "$HF/Comfy-Org/Qwen-Image_ComfyUI/resolve/main/split_files/vae/qwen_image_vae.safetensors" vae/QwenImage qwen_image_vae.safetensors
chown -R 1000:1000 "$CN/ComfyUI-GGUF" /basedir/models/diffusion_models /basedir/models/loras /basedir/models/text_encoders /basedir/models/vae 2>/dev/null || true
echo "QWEN_EDIT_SETUP_DONE"
"""

_FLUX2_KLEIN_SETUP = r"""#!/bin/bash
set -u
""" + _IMAGE_EDIT_DL + r"""
HF="https://huggingface.co"
dl "$HF/Comfy-Org/Flux-2-Klein-4B/resolve/main/split_files/diffusion_models/flux-2-klein-4b.safetensors" diffusion_models flux-2-klein-4b.safetensors
# Swarm requires this exact name for the Qwen3-4B encoder (fp8_mixed build).
dl "$HF/Comfy-Org/z_image_turbo/resolve/main/split_files/text_encoders/qwen_3_4b_fp8_mixed.safetensors" text_encoders qwen_3_4b.safetensors
dl "$HF/Comfy-Org/flux2-dev/resolve/main/split_files/vae/flux2-vae.safetensors" vae/Flux flux2-vae.safetensors
chown -R 1000:1000 /basedir/models/diffusion_models /basedir/models/text_encoders /basedir/models/vae 2>/dev/null || true
echo "FLUX2_KLEIN_SETUP_DONE"
"""


class ComfyUIService(ServiceBase):
    name = "comfyui"
    description = "Image generation (SD 1.5, SDXL, FLUX)"
    default_port = 8188
    install_method = "docker"
    docker_image = "ghcr.io/michael-borck/puente-comfyui:latest"
    puente_published = True
    requires_gpu = True

    def pre_start(self, config: ServiceConfig, data_dir: str) -> None:
        if not isinstance(config, ComfyUIConfig) or not config.install_manager:
            return
        run_dir = Path(data_dir) / "comfyui-run"
        run_dir.mkdir(parents=True, exist_ok=True)
        for filename, content in [
            ("user_script.bash", _STARTUP_SCRIPT),
            ("postvenv_script.bash", _POSTVENV_SCRIPT),
        ]:
            script = run_dir / filename
            script.write_text(content)
            script.chmod(0o755)

    def post_start(self, config: ServiceConfig, data_dir: str) -> None:
        """Optionally install the SadTalker and/or Wav2Lip avatar add-ons.

        Both are gated on their own ComfyUIConfig flags (default False) and
        install/patch nodes + download weights via idempotent container-side
        scripts, so re-running is cheap (skips applied patches and present
        weights). If either runs, comfyui is restarted once at the end so the
        new/patched nodes re-import. See docs/sadtalker-api.md, docs/wav2lip-api.md.
        """
        if not isinstance(config, ComfyUIConfig):
            return

        changed = False

        if config.install_sadtalker:
            node_dir = Path(data_dir) / "comfyui-basedir" / "custom_nodes" / "Comfyui-SadTalker"
            if not node_dir.exists():
                console.print(
                    "[yellow]install_sadtalker is set but the Comfyui-SadTalker node "
                    "is not present in custom_nodes; install it via ComfyUI-Manager "
                    "first, then re-run.[/yellow]"
                )
            elif self._run_setup("SadTalker (fixes + ~2.4GB weights)", _SADTALKER_SETUP, "SADTALKER_SETUP_DONE"):
                changed = True

        if config.install_wav2lip:
            if self._run_setup("Wav2Lip + VideoHelperSuite (nodes + ~416MB weight)", _WAV2LIP_SETUP, "WAV2LIP_SETUP_DONE"):
                changed = True

        if config.install_liveportrait:
            label = "LivePortrait (node + ~716MB models + insightface)"
            env = {}
            if config.liveportrait_animal:
                label = "LivePortrait (node + ~716MB models + insightface + ~520MB animal)"
                env["PUENTE_LP_ANIMAL"] = "1"
            if self._run_setup(label, _LIVEPORTRAIT_SETUP, "LIVEPORTRAIT_SETUP_DONE", env=env):
                changed = True

        if config.install_ipadapter:
            if self._run_setup("IP-Adapter (node + ~8.5GB SDXL/CLIP-vision weights)", _IPADAPTER_SETUP, "IPADAPTER_SETUP_DONE"):
                changed = True

        if config.install_qwen_image_edit:
            if self._run_setup("Qwen-Image-Edit-2511 (GGUF node + ~23GB weights)", _QWEN_EDIT_SETUP, "QWEN_EDIT_SETUP_DONE"):
                changed = True

        if config.install_flux2_klein:
            # Weights only (nodes are in ComfyUI core) — no restart needed.
            self._run_setup("FLUX.2 Klein 4B (~12GB weights, no code)", _FLUX2_KLEIN_SETUP, "FLUX2_KLEIN_SETUP_DONE")

        if config.install_wan_s2v:
            # Weights only — the nodes are in ComfyUI core — so no restart needed
            # for imports; ComfyUI picks up new model files on its own.
            self._run_setup("Wan2.2-S2V (~22GB weights, no code)", _WAN_S2V_SETUP, "WAN_S2V_SETUP_DONE")

        if changed:
            console.print("  [cyan]Restarting comfyui to load the new/patched nodes.[/cyan]")
            subprocess.run(["docker", "restart", "puente-comfyui"], capture_output=True, text=True)

    def _run_setup(
        self, label: str, script: str, done_marker: str, env: dict[str, str] | None = None
    ) -> bool:
        """Run a container-side setup script; return True on success."""
        console.print(f"  [cyan]Setting up {label}...[/cyan]")
        env_args = [a for k, v in (env or {}).items() for a in ("-e", f"{k}={v}")]
        result = subprocess.run(
            ["docker", "exec", "-u", "0", *env_args, "puente-comfyui", "bash", "-c", script],
            capture_output=True,
            text=True,
        )
        if done_marker not in result.stdout:
            console.print(
                f"[yellow]{label} did not complete cleanly:[/yellow]\n"
                f"{result.stdout[-500:]}\n{result.stderr[-500:]}"
            )
            return False
        return True

    def compose_fragment(self, config: ServiceConfig, data_dir: str) -> dict[str, Any] | None:
        port = config.port or self.default_port
        env = {
            "USE_UV": "true",
            "WANTED_UID": "1000",
            "WANTED_GID": "1000",
            "BASE_DIRECTORY": "/basedir",
            "SECURITY_LEVEL": "weak",
        }
        env.update(config.environment)

        fragment: dict[str, Any] = {
            "comfyui": {
                "image": self.docker_image,
                "build": {"context": "./dockerfiles/comfyui"},
                "container_name": "puente-comfyui",
                "ports": [f"{port}:8188"],
                "volumes": [
                    f"{data_dir}/comfyui-run:/comfy/mnt",
                    f"{data_dir}/comfyui-basedir:/basedir",
                    f"{data_dir}/comfyui-basedir/custom_nodes:/comfy/ComfyUI/custom_nodes",
                ],
                "environment": env,
                "init": True,
                "restart": "unless-stopped",
                # SwarmUI's external-ComfyUI backend latches into an `errored`
                # state (→ "No backends available!") if it probes ComfyUI before
                # the Swarm core nodes finish importing. This healthcheck lets
                # swarmui gate startup on ComfyUI being genuinely ready via
                # `depends_on: condition: service_healthy`. ComfyUI serves its
                # web UI on 8188 only once node import completes, so a plain HTTP
                # 200 on / is a sufficient readiness signal. Generous start_period
                # because first boot installs Manager + optional avatar nodes.
                "healthcheck": {
                    "test": [
                        "CMD-SHELL",
                        "curl -fsS http://localhost:8188/ >/dev/null || exit 1",
                    ],
                    "interval": "15s",
                    "timeout": "5s",
                    "retries": 5,
                    "start_period": "180s",
                },
            }
        }

        deploy = self.gpu_reservation(config.gpu)
        if deploy:
            fragment["comfyui"]["deploy"] = deploy

        return fragment
