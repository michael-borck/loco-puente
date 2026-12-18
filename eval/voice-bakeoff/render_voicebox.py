#!/usr/bin/env python3
"""Render the bake-off script through Voicebox, one contender per engine.

Voicebox speaks one line per request, so each turn is generated separately and
the turns are joined in order with a short gap: the "stitched" approach the
dialogue models (VibeVoice, MOSS-TTSD) are being compared against.

Contenders:
  1-kokoro      stock Kokoro presets (what the podcast/radio work uses today)
  2-qwen-design voices designed from a written description (Voicebox 0.7+)
  3-chatterbox  Chatterbox cloning one reference clip of each designed voice

Step 2 also writes refs/A.wav and refs/B.wav (+ .txt transcripts): one clip
per designed voice, reused as the reference voice for every cloning model, so
all contenders except Kokoro speak with the same two voices.

Usage:
  render_voicebox.py [--only 1-kokoro,3-chatterbox]
Env:
  VOICEBOX  base URL (default http://127.0.0.1:17493)
  BAKEOFF   output dir (default /mnt/data/voice-bakeoff-2026-12-18)
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
VB = os.environ.get("VOICEBOX", "http://127.0.0.1:17493").rstrip("/")
OUT = Path(os.environ.get("BAKEOFF", "/mnt/data/voice-bakeoff-2026-12-18"))

VOICES = {
    "A": {
        "kokoro": "af_heart",
        "design": "A warm, bright woman in her thirties with a light Australian "
        "accent; an upbeat afternoon radio host, quick to laugh, relaxed and "
        "conversational.",
    },
    "B": {
        "kokoro": "am_adam",
        "design": "A friendly man in his late twenties with a casual Australian "
        "accent; a self-deprecating radio co-host, slightly husky voice, "
        "laid-back and playful.",
    },
}
# Spoken by each designed voice to make the shared reference clips.
REF_TEXT = {
    "A": "Hi, I'm Jess. I've been doing afternoons on community radio for about "
    "six years now, and honestly, I still get a little nervous every time the "
    "microphone light comes on.",
    "B": "G'day, I'm Sam. I mostly talk about music, footy and whatever's gone "
    "wrong in my week, which, to be fair, is usually quite a lot.",
}
GAP_MS = 180  # silence between turns when stitching


def load_script() -> list[tuple[str, str]]:
    turns = []
    for line in (HERE / "script.txt").read_text().splitlines():
        m = re.match(r"^([AB]):\s*(.+)$", line.strip())
        if m:
            # Stage directions like "(laughs)" would be read aloud by a
            # per-line TTS, so they are dropped for every contender.
            text = re.sub(r"\(\w+\)\s*", "", m.group(2)).strip()
            turns.append((m.group(1), text))
    return turns


# --- tiny HTTP helpers (stdlib only) ---

def req(method: str, path: str, body=None, timeout=600):
    data, headers = None, {}
    if isinstance(body, dict):
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    elif isinstance(body, tuple):  # (bytes, content_type) multipart
        data, headers["Content-Type"] = body
    r = urllib.request.Request(VB + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(r, timeout=timeout) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as e:
        raise SystemExit(f"{method} {path} -> {e.code}: {e.read()[:500].decode(errors='replace')}")
    return json.loads(raw) if "json" in ctype else raw


def multipart(fields: dict, file_field: str, file_path: Path) -> tuple[bytes, str]:
    b = uuid.uuid4().hex
    parts = []
    for k, v in fields.items():
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(
        f'--{b}\r\nContent-Disposition: form-data; name="{file_field}"; '
        f'filename="{file_path.name}"\r\nContent-Type: audio/wav\r\n\r\n'.encode()
        + file_path.read_bytes() + b"\r\n"
    )
    parts.append(f"--{b}--\r\n".encode())
    return b"".join(parts), f"multipart/form-data; boundary={b}"


def profile(name: str, **fields) -> str:
    """Return the id of the profile called `name`, creating it if missing."""
    for p in req("GET", "/profiles"):
        if p["name"] == name:
            return p["id"]
    return req("POST", "/profiles", {"name": name, "language": "en", **fields})["id"]


def wait(gen_id: str) -> dict:
    """Follow the SSE status stream until the generation finishes."""
    r = urllib.request.Request(f"{VB}/generate/{gen_id}/status")
    with urllib.request.urlopen(r, timeout=900) as resp:
        for raw in resp:
            line = raw.decode().strip()
            if not line.startswith("data:"):
                continue
            ev = json.loads(line[5:])
            if ev.get("status") in ("completed", "failed", "not_found"):
                return ev
    raise RuntimeError(f"status stream for {gen_id} ended without a result")


def speak(profile_id: str, text: str, engine: str, dest: Path) -> float:
    t0 = time.monotonic()
    g = req("POST", "/generate", {"profile_id": profile_id, "text": text,
                                  "language": "en", "engine": engine, "normalize": True})
    if g.get("status") != "completed":
        ev = wait(g["id"])
        if ev.get("status") != "completed":
            raise RuntimeError(f"{engine} failed: {ev.get('error') or ev}")
    dest.write_bytes(req("GET", f"/audio/{g['id']}"))
    return time.monotonic() - t0


def stitch(parts: list[Path], dest: Path) -> float:
    """Join turns with GAP_MS of silence; return the result's duration."""
    inputs, filt = [], []
    for i, p in enumerate(parts):
        inputs += ["-i", str(p)]
        filt.append(f"[{i}:a]aresample=44100,aformat=channel_layouts=mono,apad=pad_dur={GAP_MS/1000}[a{i}]")
    filt.append("".join(f"[a{i}]" for i in range(len(parts))) + f"concat=n={len(parts)}:v=0:a=1[out]")
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y", *inputs, "-filter_complex",
                    ";".join(filt), "-map", "[out]", str(dest)], check=True)
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(dest)], capture_output=True, text=True, check=True)
    return float(out.stdout.strip())


def render(name: str, engine: str, profiles: dict[str, str], turns) -> None:
    work = OUT / "work" / name
    work.mkdir(parents=True, exist_ok=True)
    parts, gen_s = [], 0.0
    print(f"[{name}] {len(turns)} turns via {engine}", flush=True)
    for i, (who, text) in enumerate(turns):
        p = work / f"{i:02d}-{who}.wav"
        gen_s += speak(profiles[who], text, engine, p)
        parts.append(p)
    dur = stitch(parts, OUT / f"{name}.wav")
    note = f"{name}\tvoicebox/{engine}\t{dur:.1f}\t{gen_s:.1f}\t{gen_s/dur:.2f}\tstitched per line"
    with open(OUT / "results.tsv", "a") as f:
        f.write(note + "\n")
    print(f"[{name}] {dur:.1f}s audio in {gen_s:.1f}s -> {OUT / (name + '.wav')}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="", help="comma-separated contender names")
    only = set(filter(None, ap.parse_args().only.split(",")))
    want = lambda n: not only or n in only  # noqa: E731

    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "refs").mkdir(exist_ok=True)
    if not (OUT / "results.tsv").exists():
        (OUT / "results.tsv").write_text("name\tmodel\taudio_s\tgen_s\trtf\tnotes\n")
    turns = load_script()
    print(f"Voicebox {req('GET', '/openapi.json')['info']['version']} at {VB}", flush=True)

    if want("1-kokoro"):
        kokoro = {w: profile(f"Bakeoff — {w} (kokoro {v['kokoro']})", voice_type="preset",
                             preset_engine="kokoro", preset_voice_id=v["kokoro"])
                  for w, v in VOICES.items()}
        render("1-kokoro", "kokoro", kokoro, turns)

    designed = {w: profile(f"Bakeoff — {w} (designed)", voice_type="designed",
                           design_prompt=v["design"]) for w, v in VOICES.items()}
    if want("2-qwen-design"):
        render("2-qwen-design", "qwen_voice_design", designed, turns)

    # Shared reference clips, made once from the designed voices.
    for w in VOICES:
        ref = OUT / "refs" / f"{w}.wav"
        if not ref.exists():
            speak(designed[w], REF_TEXT[w], "qwen_voice_design", ref)
            (OUT / "refs" / f"{w}.txt").write_text(REF_TEXT[w] + "\n")
            print(f"reference voice {w}: {ref}", flush=True)

    if want("3-chatterbox"):
        cloned = {}
        for w in VOICES:
            pid = profile(f"Bakeoff — {w} (clone of designed)", voice_type="cloned")
            if not req("GET", f"/profiles/{pid}/samples"):
                req("POST", f"/profiles/{pid}/samples",
                    multipart({"reference_text": REF_TEXT[w]}, "file", OUT / "refs" / f"{w}.wav"))
            cloned[w] = pid
        render("3-chatterbox", "chatterbox", cloned, turns)


if __name__ == "__main__":
    sys.exit(main())
