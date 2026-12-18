#!/usr/bin/env python3
"""Transcribe each bake-off render with Voicebox's Whisper and score it against
script.txt: word error rate, plus how many script words never appear (skipped
lines) and how many transcript words aren't in the script (invented ones).

Usage: check_words.py   (writes $BAKEOFF/words.tsv and the transcripts)
"""

import difflib
import json
import os
import re
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
OUT = Path(os.environ.get("BAKEOFF", "/mnt/data/voice-bakeoff-2026-12-18"))
VB = os.environ.get("VOICEBOX", "http://127.0.0.1:17493")


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower().replace("’", "'"))


def script_words() -> list[str]:
    lines = [re.sub(r"\(\w+\)", "", l.split(":", 1)[1]) for l in
             (HERE / "script.txt").read_text().splitlines() if re.match(r"^[AB]:", l)]
    return words(" ".join(lines))


def transcribe(wav: Path) -> str:
    out = subprocess.run(["curl", "-s", "-m", "600", "-F", f"file=@{wav}",
                          "--form-string", "language=en", f"{VB}/transcribe"],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)["text"]


def main() -> None:
    ref = script_words()
    rows = ["name\twer\tmissed_words\textra_words\ttranscript_words"]
    (OUT / "transcripts").mkdir(exist_ok=True)
    for wav in sorted(OUT.glob("[0-9]-*.wav")):
        text = transcribe(wav)
        (OUT / "transcripts" / f"{wav.stem}.txt").write_text(text + "\n")
        hyp = words(text)
        sm = difflib.SequenceMatcher(a=ref, b=hyp, autojunk=False)
        subs = dels = ins = 0
        for op, a0, a1, b0, b1 in sm.get_opcodes():
            if op == "replace":
                subs += max(a1 - a0, b1 - b0)
            elif op == "delete":
                dels += a1 - a0
            elif op == "insert":
                ins += b1 - b0
        wer = (subs + dels + ins) / len(ref)
        rows.append(f"{wav.stem}\t{wer:.1%}\t{dels}\t{ins}\t{len(hyp)}/{len(ref)}")
        print(rows[-1], flush=True)
    (OUT / "words.tsv").write_text("\n".join(rows) + "\n")


if __name__ == "__main__":
    main()
