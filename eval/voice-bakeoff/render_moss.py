#!/usr/bin/env python3
"""Render the bake-off script with MOSS-TTSD v1.0, the whole dialogue in one
pass, cloning refs/A.wav and refs/B.wav (made by render_voicebox.py).

Run with the MOSS-TTSD venv:
  $BAKEOFF/src/MOSS-TTSD/.venv/bin/python render_moss.py

Placement: the 8B model (16.7 GB bf16) goes on the 3090 and the audio
tokenizer (7.1 GB fp32) on the 4060 Ti. Upstream's inference.py puts both on
one card, ~24 GB, which doesn't fit a 24 GB 3090 with room to generate.
Override with MOSS_MODEL_DEVICE / MOSS_CODEC_DEVICE.
"""

import os
import re
import time
from pathlib import Path

import soundfile as sf
import torch
import torchaudio
from transformers import AutoModel, AutoProcessor

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("BAKEOFF", "/mnt/data/voice-bakeoff-2026-12-18"))
MODEL_DEV = os.environ.get("MOSS_MODEL_DEVICE", "cuda:0")
CODEC_DEV = os.environ.get("MOSS_CODEC_DEVICE", "cuda:1")
NAME = "5-moss-ttsd"


def load_script() -> str:
    """A:/B: lines -> [S1]/[S2], stage directions dropped like every contender."""
    out = []
    for line in (HERE / "script.txt").read_text().splitlines():
        m = re.match(r"^([AB]):\s*(.+)$", line.strip())
        if m:
            text = re.sub(r"\(\w+\)\s*", "", m.group(2)).strip()
            out.append(f"[S{1 if m.group(1) == 'A' else 2}] {text}")
    return "\n".join(out)


def load_wav(path: Path, target_sr: int) -> torch.Tensor:
    audio, sr = sf.read(path, dtype="float32", always_2d=True)
    wav = torch.from_numpy(audio).transpose(0, 1).contiguous()
    if wav.shape[0] > 1:
        wav = wav.mean(dim=0, keepdim=True)
    if sr != target_sr:
        wav = torchaudio.functional.resample(wav, sr, target_sr)
    return wav


def main() -> None:
    t_start = time.monotonic()
    processor = AutoProcessor.from_pretrained(
        "OpenMOSS-Team/MOSS-TTSD-v1.0", trust_remote_code=True,
        codec_path="OpenMOSS-Team/MOSS-Audio-Tokenizer",
    )
    processor.audio_tokenizer = processor.audio_tokenizer.to(CODEC_DEV).eval()
    model = AutoModel.from_pretrained(
        "OpenMOSS-Team/MOSS-TTSD-v1.0", trust_remote_code=True,
        attn_implementation="sdpa", torch_dtype=torch.bfloat16,
    ).to(MODEL_DEV).eval()
    load_s = time.monotonic() - t_start
    print(f"loaded in {load_s:.0f}s; model on {MODEL_DEV}, codec on {CODEC_DEV}", flush=True)

    sr = int(processor.model_config.sampling_rate)
    wavs = [load_wav(OUT / "refs" / f"{w}.wav", sr) for w in "AB"]
    ref_text = [(OUT / "refs" / f"{w}.txt").read_text().strip() for w in "AB"]

    codes = processor.encode_audios_from_wav(wavs, sampling_rate=sr)
    prompt_audio = processor.encode_audios_from_wav([torch.cat(wavs, dim=-1)], sampling_rate=sr)[0]
    text = f"[S1] {ref_text[0]} [S2] {ref_text[1]} {load_script()}"
    conv = [[processor.build_user_message(text=text, reference=codes),
             processor.build_assistant_message(audio_codes_list=[prompt_audio])]]

    torch.cuda.reset_peak_memory_stats(MODEL_DEV)
    t0 = time.monotonic()
    with torch.no_grad():
        batch = processor(conv, mode="continuation")
        outputs = model.generate(
            input_ids=batch["input_ids"].to(MODEL_DEV),
            attention_mask=batch["attention_mask"].to(MODEL_DEV),
            max_new_tokens=3000,  # ~12.5 tokens/s of audio: room for 4 min
        )
        segments = [a.detach().cpu().to(torch.float32) for m in processor.decode(outputs)
                    for a in m.audio_codes_list]
    gen_s = time.monotonic() - t0
    peak = torch.cuda.max_memory_allocated(MODEL_DEV) / 2**30

    audio = torch.cat([s.reshape(-1) for s in segments]).numpy()
    sf.write(OUT / f"{NAME}.wav", audio, sr)
    dur = len(audio) / sr
    with open(OUT / "results.tsv", "a") as f:
        f.write(f"{NAME}\tmoss-ttsd/v1.0\t{dur:.1f}\t{gen_s:.1f}\t{gen_s/dur:.2f}\t"
                f"one pass; load {load_s:.0f}s; peak {peak:.1f} GiB on {MODEL_DEV}\n")
    print(f"[{NAME}] {dur:.1f}s audio in {gen_s:.1f}s (peak {peak:.1f} GiB) -> {OUT / (NAME + '.wav')}")


if __name__ == "__main__":
    main()
