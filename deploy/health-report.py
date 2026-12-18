#!/usr/bin/env python3
"""Summarise what puente's self-healing jobs did, and what needs a human.

WHY: gpu-watchdog, idle-restart and swarmui-watchdog fix problems by restarting
things, which also hides them. Each is a symptom worth knowing about: since the
cgroupfs fix (2026-12-18) a GPU-loss restart should never happen, so one firing
means that fix has regressed. Nobody reads the logs, so this reads them.

WHAT: looks back --hours (default 24) and sorts findings into three tiers:

    ACT NOW    a heal failed, a service is unhealthy now, a watcher stopped
               running, a lab window failed, a disk is nearly full
    LOOK INTO  a heal fired that should not need to (GPU loss), memory or swap
               ran close to full, failed systemd units, a pending reboot
    ROUTINE    expected heals (idle restarts), packages upgraded: counted only

Exit status is the worst tier: 2 act now, 1 look into, 0 routine only. Used by:
  - login (~/.zprofile): --brief prints a few lines, and nothing if all clear
  - health-mail.sh (cron, daily): mails the full report when exit status > 0
Standard library only; runs in about a second.
"""
import argparse
import csv
import datetime as dt
import glob
import json
import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

HOME = Path.home()
LOGS = HOME / ".puente/logs"
DISKS = {"/": "NVMe (/)", "/mnt/data": "HDD (/mnt/data, Docker's data)"}
DISK_LOOK, DISK_ACT = 85, 95          # percent used
MEM_LOOK = 90                         # percent of RAM / swap / VRAM at peak
# Watchers that must keep firing: cron command fragment -> max minutes between runs
WATCHERS = {"gpu-watchdog.sh": 25, "idle-restart.sh": 130, "usage-log.py": 5}


def run(*cmd: str, timeout: int = 15) -> str:
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ""


class Report:
    def __init__(self) -> None:
        self.act: list[str] = []
        self.look: list[str] = []
        self.routine: list[str] = []

    @property
    def level(self) -> int:
        return 2 if self.act else 1 if self.look else 0


def log_lines(path: Path, since: str) -> list[str]:
    """Lines starting with a 'YYYY-MM-DD HH:MM:SS' stamp at or after since."""
    try:
        lines = path.read_text(errors="replace").splitlines()
    except OSError:
        return []
    return [l for l in lines if l[:19] >= since and re.match(r"\d{4}-\d\d-\d\d \d", l)]


def check_gpu_watchdog(r: Report, since: str) -> None:
    lines = log_lines(LOGS / "gpu-watchdog.log", since)
    lost = Counter(m[1] for l in lines if (m := re.search(r"gpu-watchdog: (\S+): lost its GPU", l)))
    if lost:
        who = ", ".join(f"{c} x{n}" for c, n in lost.items())
        r.look.append(f"GPU watchdog restarted containers that had lost their GPU ({who}). "
                      "Since the cgroupfs fix this should not happen: check `docker info -f "
                      "'{{.CgroupDriver}}'` is cgroupfs (host-setup §6b)")
    for l in lines:
        if re.search(r"FAILED|NOT healthy|still no GPU", l):
            r.act.append(l[20:].strip())


def check_idle_restart(r: Report, since: str) -> None:
    lines = log_lines(LOGS / "idle-restart.log", since)
    done = Counter(m[1] for l in lines if (m := re.search(r"idle-restart: (\S+): \d+MB and idle.*restarting", l)))
    if done:
        r.routine.append("idle restarts: " + ", ".join(f"{c} x{n}" for c, n in done.items()))
    for c, n in done.items():
        if n >= 12:
            r.look.append(f"{c} needed {n} idle restarts: its memory is growing faster than before")
    for l in lines:
        if re.search(r"NOT healthy|cannot read its memory", l):
            r.act.append(l[20:].strip())


def check_swarmui_watchdog(r: Report, hours: int) -> None:
    out = run("journalctl", "-u", "swarmui-watchdog", "--since", f"-{hours}h", "--no-pager", "-o", "cat")
    msgs = [l for l in out.splitlines() if l.startswith("swarmui-watchdog:")]
    dead = sum("CUDA dead" in l for l in msgs)
    errored = sum("backend errored" in l for l in msgs)
    if dead:
        r.look.append(f"swarmui-watchdog found ComfyUI's GPU dead {dead}x and restarted it "
                      "(same cause as GPU watchdog; should not happen under cgroupfs)")
    if errored:
        r.routine.append(f"swarmui-watchdog reset an errored SwarmUI backend {errored}x")
    for l in msgs:
        if "modprobe" in l or "mismatch" in l:
            r.act.append("host NVIDIA driver/module mismatch (reboot or reload modules): " + l[18:80])
            break


def check_watchers_alive(r: Report) -> None:
    out = run("journalctl", "-u", "cron", "--since", "-3h", "--no-pager", "-o", "short-iso")
    now = dt.datetime.now().astimezone()
    for frag, limit in WATCHERS.items():
        stamps = [l.split()[0] for l in out.splitlines() if "CMD (" in l and frag in l]
        if not stamps:
            r.act.append(f"{frag} has not run from cron in 3h: is it still in `crontab -l`? (host-setup §6)")
            continue
        age = (now - dt.datetime.strptime(stamps[-1], "%Y-%m-%dT%H:%M:%S%z")).total_seconds() / 60
        if age > limit:
            r.act.append(f"{frag} last ran {age:.0f} min ago (expected every {limit} min or less)")


def check_chat_window(r: Report, since: str) -> None:
    for l in log_lines(HOME / ".puente/chat-window.log", since):
        if re.search(r"\b(FAIL|ERROR|error|failed)\b", l):
            r.act.append("lab window: " + l[:160])


def check_containers(r: Report) -> None:
    out = run("docker", "ps", "-a", "--format", "{{json .}}")
    if not out:
        r.act.append("`docker ps` returned nothing: is Docker running?")
        return
    for line in out.splitlines():
        c = json.loads(line)
        name, status, state = c["Names"], c["Status"], c["State"]
        if "(unhealthy)" in status or state == "restarting":
            r.act.append(f"{name} is {status}")
        elif state == "exited" and not status.startswith("Exited (0)"):
            policy = run("docker", "inspect", "-f", "{{.HostConfig.RestartPolicy.Name}}", name).strip()
            if policy not in ("", "no"):
                r.look.append(f"{name} is down: {status} (restart policy {policy})")


def check_systemd(r: Report) -> None:
    for line in run("systemctl", "--failed", "--no-legend", "--plain").splitlines():
        unit = line.split()[0] if line.split() else ""
        if not unit:
            continue
        since = run("systemctl", "show", unit, "-p", "StateChangeTimestamp", "--value").strip()
        r.look.append(f"systemd unit {unit} has failed (since {since or '?'}): "
                      f"`systemctl status {unit}`; clear with `sudo systemctl reset-failed {unit}`")


def check_disks(r: Report) -> None:
    for mount, label in DISKS.items():
        try:
            u = shutil.disk_usage(mount)
        except OSError:
            continue
        pct = 100 * u.used / u.total
        msg = f"{label} is {pct:.0f}% full ({u.free / 2**30:.0f} GB free)"
        if pct >= DISK_ACT:
            r.act.append(msg)
        elif pct >= DISK_LOOK:
            r.look.append(msg)


def check_usage_log(r: Report, hours: int) -> None:
    cutoff = (dt.datetime.now() - dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%S")
    files = sorted(glob.glob(str(LOGS / "usage/usage-*.csv")))[-2:]
    meminfo = dict(l.split(":") for l in Path("/proc/meminfo").read_text().splitlines())
    swap_total = int(meminfo["SwapTotal"].split()[0]) // 1024
    peak_ram = peak_swap = 0
    ram_total = 0
    gpu_peak: dict[str, tuple[int, int]] = {}
    newest, errors = "", Counter()
    for f in files:
        with open(f, newline="") as fh:
            for row in csv.DictReader(fh):
                t = row["time"][:19]
                if t < cutoff:
                    continue
                newest = max(newest, t)
                if row["kind"] == "host":
                    peak_ram = max(peak_ram, int(row["used_mb"]))
                    ram_total = int(row["total_mb"])
                    peak_swap = max(peak_swap, int(row["swap_mb"] or 0))
                elif row["kind"] == "gpu" and row["used_mb"] and row["total_mb"]:
                    used, total = int(row["used_mb"]), int(row["total_mb"])
                    if used > gpu_peak.get(row["name"], (0, total))[0]:
                        gpu_peak[row["name"]] = (used, total)
                elif row["kind"] == "error":
                    errors[row["name"][:60]] += 1
    if not newest:
        r.act.append("usage log has no samples in the window: is usage-log.py running?")
        return
    age = (dt.datetime.now() - dt.datetime.fromisoformat(newest)).total_seconds() / 60
    if age > 5:
        r.act.append(f"usage log's newest sample is {age:.0f} min old")
    peaks = []
    if ram_total:
        peaks.append(("RAM", peak_ram, ram_total))
    if swap_total:
        peaks.append(("swap", peak_swap, swap_total))
    peaks += [(f"VRAM {name}", used, total) for name, (used, total) in gpu_peak.items()]
    for what, used, total in peaks:
        pct = 100 * used / total
        if pct >= MEM_LOOK:
            r.look.append(f"{what} peaked at {pct:.0f}% ({used / 1024:.1f} of {total / 1024:.1f} GB); "
                          f"see ~/.puente/logs/usage for when")
    r.routine.append("peaks: " + ", ".join(f"{w} {100 * u / t:.0f}%" for w, u, t in peaks))
    for name, n in errors.items():
        r.look.append(f"usage log probe error x{n}: {name}")


def check_apt_and_reboot(r: Report, since: str) -> None:
    pkgs = []
    try:
        hist = Path("/var/log/apt/history.log").read_text(errors="replace")
    except OSError:
        hist = ""
    for block in hist.split("\n\n"):
        m = re.search(r"Start-Date: (\S+)\s+(\S+)", block)
        if m and f"{m[1]} {m[2]}" >= since:
            for line in block.splitlines():
                if line.startswith(("Upgrade:", "Install:")):
                    pkgs += re.findall(r"([\w.+-]+):\w+ \(", line)
    if pkgs:
        r.routine.append(f"apt upgraded {len(pkgs)} packages: {', '.join(sorted(set(pkgs))[:8])}"
                         + (" ..." if len(set(pkgs)) > 8 else ""))
        if any(re.match(r"(nvidia|libnvidia|cuda|docker|containerd|runc)", p) for p in pkgs):
            r.look.append("apt upgraded GPU/container packages: " +
                          ", ".join(p for p in sorted(set(pkgs)) if re.match(r"(nvidia|libnvidia|cuda|docker|containerd|runc)", p)))
    flag = Path("/var/run/reboot-required")
    if flag.exists():
        since_day = dt.date.fromtimestamp(flag.stat().st_mtime).isoformat()
        try:
            why = ", ".join(Path("/var/run/reboot-required.pkgs").read_text().split())
        except OSError:
            why = "?"
        r.look.append(f"reboot pending since {since_day} (for {why}); plan one outside lab times")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--hours", type=int, default=24)
    ap.add_argument("--brief", action="store_true", help="login view: a few lines, silent when all clear")
    args = ap.parse_args()
    since = (dt.datetime.now() - dt.timedelta(hours=args.hours)).strftime("%Y-%m-%d %H:%M:%S")

    r = Report()
    for check in (lambda: check_gpu_watchdog(r, since), lambda: check_idle_restart(r, since),
                  lambda: check_swarmui_watchdog(r, args.hours), lambda: check_watchers_alive(r),
                  lambda: check_chat_window(r, since), lambda: check_containers(r),
                  lambda: check_systemd(r), lambda: check_disks(r),
                  lambda: check_usage_log(r, args.hours), lambda: check_apt_and_reboot(r, since)):
        try:
            check()
        except Exception as err:  # one broken check must not hide the others
            r.look.append(f"health-report check failed: {err!r}")

    if args.brief:
        if r.level:
            print(f"\033[1mPuente: {len(r.act)} to act on, {len(r.look)} to look into (last {args.hours}h)\033[0m")
            for item in r.act[:5]:
                print(f"  \033[31m!\033[0m {item[:150]}")
            for item in r.look[:5]:
                print(f"  \033[33m?\033[0m {item[:150]}")
            print("  full report: ~/loco-puente/deploy/health-report.py")
        raise SystemExit(r.level)

    host = os.uname().nodename
    print(f"{host} health, last {args.hours}h, at {dt.datetime.now():%Y-%m-%d %H:%M}")
    for title, items in (("ACT NOW", r.act), ("LOOK INTO", r.look), ("ROUTINE", r.routine)):
        print(f"\n{title}")
        print("\n".join(f"  - {i}" for i in items) if items else "  (none)")
    print("\nWhat each job does and why: ~/loco-puente/docs/host-setup.md §6, §6b")
    raise SystemExit(r.level)


if __name__ == "__main__":
    main()
