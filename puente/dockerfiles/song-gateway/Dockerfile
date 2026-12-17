# Puente song gateway: ACE-Step's REST API in front of ACE-Step, YuE2 and
# HeartMuLa. See docs/song-gateway.md.
#
# Three Python environments in one image, because the two local engines pin
# different numpy and transformers versions, and the gateway itself needs
# neither:
#
#   /opt/yue2/.venv       YuE2, from yue2-requirements.txt
#   /opt/heartmula/.venv  HeartMuLa, from heartmula-requirements.txt
#   /opt/gateway          FastAPI, uvicorn, httpx
#
# Neither upstream commits a lockfile, so both are locked here (see
# docs/song-gateway.md for how to regenerate them).
#
# Both engine venvs resolve torch 2.10.0 for cp312. They are installed in one
# RUN with a shared uv cache, so uv hardlinks the identical wheels and the
# multi-gigabyte torch and CUDA libraries are stored once, not twice.
#
# Weights are NOT baked in. They download on first use into the /models bind
# mount, so a rebuild never re-downloads 20 GB.

FROM python:3.12-slim-bookworm

COPY --from=ghcr.io/astral-sh/uv:0.11.3 /uv /usr/local/bin/uv

RUN apt-get update \
 && apt-get install -y --no-install-recommends git ffmpeg libsndfile1 curl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# Pinned by commit: a branch would make the image non-reproducible (ADR0009).
ARG YUE2_REF=1116bea76032bee5668e5f097294d082fa0b84f0
ARG HEARTMULA_REF=4406d1edaddbc0e0adcc94c1206e49c355be6f75

ENV UV_CACHE_DIR=/opt/uv-cache \
    UV_LINK_MODE=hardlink \
    UV_PYTHON_DOWNLOADS=never \
    UV_PYTHON=/usr/local/bin/python3.12

COPY yue2-requirements.txt heartmula-requirements.txt gateway-requirements.txt /opt/requirements/

RUN set -eux; \
    fetch() { mkdir -p "$1"; git -C "$1" init -q; git -C "$1" remote add origin "$2"; \
              git -C "$1" fetch -q --depth 1 origin "$3"; git -C "$1" checkout -q FETCH_HEAD; \
              rm -rf "$1/.git"; }; \
    fetch /opt/yue2 https://github.com/multimodal-art-projection/YuE.git "$YUE2_REF"; \
    fetch /opt/heartmula https://github.com/HeartMuLa/heartlib.git "$HEARTMULA_REF"; \
    uv venv /opt/yue2/.venv; \
    uv pip sync --python /opt/yue2/.venv /opt/requirements/yue2-requirements.txt; \
    uv pip install --python /opt/yue2/.venv --no-deps /opt/yue2; \
    uv venv /opt/heartmula/.venv; \
    uv pip sync --python /opt/heartmula/.venv /opt/requirements/heartmula-requirements.txt; \
    uv pip install --python /opt/heartmula/.venv --no-deps /opt/heartmula; \
    uv venv /opt/gateway; \
    uv pip sync --python /opt/gateway /opt/requirements/gateway-requirements.txt; \
    rm -rf /opt/uv-cache; \
    /opt/yue2/.venv/bin/python -c "import yue2.pipeline"; \
    /opt/heartmula/.venv/bin/python -c "import heartlib"

# A C compiler, because HeartMuLa runs part of its pipeline through
# torch.compile, and Inductor builds its Triton kernels with the system cc.
# Without it the song fails minutes in with "Failed to find C compiler".
# Its own layer, after the venvs, so adding it did not invalidate them.
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev \
 && rm -rf /var/lib/apt/lists/*

COPY app/ /app/

# nvidia-smi inside the container: the gateway reads free VRAM before it loads
# an engine, because other services share the card.
# The container runs as the operator's uid (Puente's compose sets `user:`),
# which has no /etc/passwd entry here. torch's compile cache asks
# getpass.getuser(), which reads USER/LOGNAME before falling back to the
# password database, so naming the user here avoids a KeyError mid-song.
ENV NVIDIA_DRIVER_CAPABILITIES=compute,utility \
    USER=puente \
    LOGNAME=puente \
    PYTHONUNBUFFERED=1 \
    HOME=/data/home \
    HF_HOME=/models/hf \
    SONG_MODELS_DIR=/models \
    OUTPUT_DIR=/data/outputs

EXPOSE 8003
CMD ["sh", "-c", "mkdir -p \"$HOME\" && exec /opt/gateway/bin/uvicorn server:app --app-dir /app --host 0.0.0.0 --port ${PORT:-8003}"]
