# Lyric check: transcribe songs with Speaches (Whisper large-v3) and score words recovered.
# Usage: python3 lyric_check.py LYRICS.txt SONG [SONG ...]   (SPEACHES_URL, default http://127.0.0.1:8000)
import json, os, re, sys, subprocess, difflib, pathlib
lyr = pathlib.Path(sys.argv[1]).read_text()
norm = lambda s: re.sub(r"[^a-z' ]", " ", re.sub(r"\[.*?\]", " ", s.lower())).split()
ref = norm(lyr)
for f in sys.argv[2:]:
    out = subprocess.run(["curl", "-s", "-m", "600", os.environ.get("SPEACHES_URL", "http://127.0.0.1:8000") + "/v1/audio/transcriptions",
        "-F", f"file=@{f}", "-F", "model=" + "Systran/faster-whisper-large-v3", "-F", "language=en"],
        capture_output=True, text=True).stdout
    try: hyp_text = json.loads(out)["text"]
    except Exception: print(f, "ERROR", out[:300]); continue
    hyp = norm(hyp_text)
    sm = difflib.SequenceMatcher(a=ref, b=hyp, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks())
    print(f"{matched/len(ref):6.1%} of lyric words recovered ({matched}/{len(ref)}), {len(hyp)} words heard  {f}")
    print("   heard:", hyp_text.strip()[:400].replace("\n", " "))
