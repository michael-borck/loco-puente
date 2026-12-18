#!/usr/bin/env python3
"""Append one sample of RAM, swap and VRAM use to a daily CSV.

WHY: nothing on the host kept a history (Glances on :61208 is live only), so
questions like "does the 4060 Ti fill up?", "is the 3090 idle?" and "how fast
does ComfyUI's RAM grow?" could not be answered after the fact.

WHAT: run once a minute from cron. One row per thing measured, MiB throughout:

    time,kind,name,gpu,used_mb,total_mb,swap_mb,util_pct
    host   the machine. used = total - available, so page cache is excluded
    gpu    one card
    vram   one container's or service's VRAM on one card
    ram    one container's, service's or user slice's anonymous memory, swap
    error  a probe failed; name says why

Reads cgroups rather than `docker stats`, which takes seconds and counts page
cache. ram rows under MIN_MB (RAM + swap) are skipped. Files older than
KEEP_DAYS are deleted. Standard library only.
"""
import csv
import os
import re
import subprocess
import time
from pathlib import Path

LOG_DIR = Path(os.environ.get("USAGE_LOG_DIR", Path.home() / ".puente/logs/usage"))
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))
MIN_MB = 100
CGROUPS = Path("/sys/fs/cgroup")
HEADER = ["time", "kind", "name", "gpu", "used_mb", "total_mb", "swap_mb", "util_pct"]


def run(*cmd: str) -> list[str]:
    # Timeout well under a minute, so a hung driver cannot pile up samples.
    out = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    if out.returncode:
        raise RuntimeError((out.stderr or out.stdout).strip()[:200])
    return out.stdout.splitlines()


def query(what: str) -> list[list[str]]:
    lines = run("nvidia-smi", what, "--format=csv,noheader,nounits")
    return [[f.strip() for f in line.split(",")] for line in lines if line.strip()]


def number(text: str) -> int | str:
    return int(text) if text.isdigit() else ""  # nvidia-smi can say [N/A]


def cgroup_name(path: str, containers: dict[str, str]) -> str:
    # systemd driver: .../docker-<id>.scope; cgroupfs driver: /docker/<id>
    match = re.search(r"docker[-/]([0-9a-f]{64})", path)
    if match:
        return containers.get(match[1], match[1][:12])
    return path.rstrip("/").rsplit("/", 1)[-1] or "unknown"


def host_row() -> list:
    info = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":")
        info[key] = int(value.split()[0]) // 1024
    return ["host", "host", "", info["MemTotal"] - info["MemAvailable"],
            info["MemTotal"], info["SwapTotal"] - info["SwapFree"], ""]


def ram_rows(containers: dict[str, str]) -> list[list]:
    rows = []
    # Containers sit in system.slice under Docker's systemd cgroup driver and
    # in docker/ under cgroupfs (see docs/host-setup.md), so read both.
    groups = [*(CGROUPS / "system.slice").iterdir(), *CGROUPS.glob("docker/*"),
              *(CGROUPS / "user.slice").glob("user-*.slice")]
    for group in groups:
        try:
            stat = dict(l.split() for l in (group / "memory.stat").read_text().splitlines())
            swap = int((group / "memory.swap.current").read_text()) >> 20
        except (OSError, ValueError):
            continue  # not a cgroup, or it exited while we were reading
        used = int(stat["anon"]) >> 20
        if used + swap >= MIN_MB:
            rows.append(["ram", cgroup_name(str(group), containers), "", used, "", swap, ""])
    return rows


def gpu_rows(containers: dict[str, str]) -> list[list]:
    rows, cards = [], {}
    for uuid, name, used, total, util in query(
        "--query-gpu=uuid,name,memory.used,memory.total,utilization.gpu"
    ):
        cards[uuid] = name.removeprefix("NVIDIA GeForce ")
        rows.append(["gpu", cards[uuid], cards[uuid], number(used), number(total), "", number(util)])
    held: dict[tuple[str, str], int] = {}
    for uuid, pid, used in query("--query-compute-apps=gpu_uuid,pid,used_memory"):
        try:
            path = Path(f"/proc/{pid}/cgroup").read_text().strip()
        except OSError:
            path = ""
        key = (cgroup_name(path, containers), cards.get(uuid, uuid))
        held[key] = held.get(key, 0) + (number(used) or 0)
    rows += [["vram", name, card, used, "", "", ""] for (name, card), used in held.items()]
    return rows


def main() -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    rows, containers = [host_row()], {}
    try:
        containers = dict(l.split() for l in run("docker", "ps", "--no-trunc", "--format", "{{.ID}} {{.Names}}"))
    except Exception as err:
        rows.append(["error", f"docker: {err}", "", "", "", "", ""])
    rows += ram_rows(containers)
    try:
        rows += gpu_rows(containers)
    except Exception as err:
        rows.append(["error", f"nvidia-smi: {err}", "", "", "", "", ""])

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    path = LOG_DIR / f"usage-{now[:10]}.csv"
    with path.open("a", newline="") as out:
        writer = csv.writer(out)
        if out.tell() == 0:
            writer.writerow(HEADER)
        writer.writerows([now, *row] for row in rows)

    for old in LOG_DIR.glob("usage-*.csv"):
        if old.stat().st_mtime < time.time() - KEEP_DAYS * 86400:
            old.unlink()


if __name__ == "__main__":
    main()
