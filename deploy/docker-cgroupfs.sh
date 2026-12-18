#!/usr/bin/env bash
# Switch Docker to the cgroupfs cgroup driver so GPU containers stop losing
# their GPU on every `systemctl daemon-reload` (see docs/host-setup.md §6b).
# First run on puente 2026-12-18. Run it again on any new host, after
# reinstalling Docker, or if daemon.json is ever reset. Safe to re-run.
#
#  1. generate the NVIDIA CDI spec (/etc/cdi/nvidia.yaml): unused until puente
#     requests GPUs through CDI, but costs nothing. Its WARN lines about
#     controlD*, vulkan-producer, fabricmanager, imex and mps are optional
#     components this host does not have, and are harmless.
#  2. add native.cgroupdriver=cgroupfs to /etc/docker/daemon.json (merged, backed up,
#     validated with dockerd --validate, restored if rejected)
#  3. restart Docker; start anything that was running and did not come back
#  4. wait for healthchecks
#  5. the real test: systemctl daemon-reload, then check every GPU container
#
# Usage: sudo deploy/docker-cgroupfs.sh   (FORCE=1 to go ahead with GPU jobs running)
# Restarts every container (~10 min here, as /var/lib/docker is on the HDD): do it
# outside lab times. Do not run it while Docker is already restarting.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run with sudo"; exit 1; }
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OWNER="${SUDO_USER:-$(stat -c %U "$HERE")}"
OWNER_HOME=$(getent passwd "$OWNER" | cut -d: -f6)
mkdir -p "$OWNER_HOME/.puente/logs"
LOG=$OWNER_HOME/.puente/logs/docker-cgroupfs-$(date +%F-%H%M).log
exec > >(tee -a "$LOG") 2>&1
say() { echo "$(date '+%T') $*"; }
DJ=/etc/docker/daemon.json

say "== preflight"
# Only container processes count; host Ollama is not touched by a Docker restart.
# Idle services (ComfyUI, Docling...) always hold a few hundred MB, so show who
# and how busy the cards are, and leave the call to a human.
busy=0
while IFS=', ' read -r pid mem; do
    cid=$(grep -oE '[0-9a-f]{64}' "/proc/$pid/cgroup" 2>/dev/null | head -1) || true
    [ -n "$cid" ] || continue
    busy=$((busy + 1))
    say "  $(docker inspect -f '{{.Name}}' "$cid" 2>/dev/null | tr -d /) holds ${mem} MiB (pid $pid)"
done < <(nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits)
say "GPU utilisation: $(nvidia-smi --query-gpu=index,utilization.gpu --format=csv,noheader | tr '\n' ' ')"
if [ "$busy" -gt 0 ] && [ "${FORCE:-0}" != 1 ]; then
    say "$busy container(s) hold GPU memory. At 0% utilisation that is just a loaded"
    say "model, not a job: re-run with FORCE=1 to go ahead."; exit 1
fi
say "asking Docker for its containers (blocks while Docker is still starting)"
docker ps --format '{{.Names}}' | sort > /root/running-before-cgroupfs.txt
say "$(wc -l < /root/running-before-cgroupfs.txt) containers running; list in /root/running-before-cgroupfs.txt"
say "current driver: $(docker info -f '{{.CgroupDriver}}')"

say "== 1. CDI spec"
mkdir -p /etc/cdi
nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml 2>&1 | tail -3
nvidia-ctk cdi list 2>/dev/null | head -5

say "== 2. daemon.json"
[ -f "$DJ" ] || echo '{}' > "$DJ"
cp -a "$DJ" "$DJ.bak-$(date +%F-%H%M)"
say "before:"; cat "$DJ"
python3 - "$DJ" <<'EOF'
import json, sys
p = sys.argv[1]
d = json.load(open(p))
opts = [o for o in d.get("exec-opts", []) if not o.startswith("native.cgroupdriver=")]
d["exec-opts"] = opts + ["native.cgroupdriver=cgroupfs"]
if d.get("live-restore"):
    print("NOTE: live-restore is on; containers will be restarted explicitly below")
json.dump(d, open(p, "w"), indent=2); open(p, "a").write("\n")
EOF
say "after:"; cat "$DJ"
if dockerd --validate --config-file "$DJ" >/dev/null 2>&1; then say "config valid"
else say "dockerd rejected the config, restoring backup"; dockerd --validate --config-file "$DJ" || true
     cp -a "$(ls -t $DJ.bak-* | head -1)" "$DJ"; exit 1; fi

say "== 3. restart Docker"
say "restarting Docker. With /var/lib/docker on a hard disk this takes several"
say "minutes: every container starts at once and they all read from that disk."
systemctl restart docker
for _ in $(seq 30); do docker info >/dev/null 2>&1 && break; sleep 2; done
drv=$(docker info -f '{{.CgroupDriver}}'); say "driver now: $drv"
[ "$drv" = cgroupfs ] || { say "driver did not change; check $DJ"; exit 1; }
sleep 20
docker ps --format '{{.Names}}' | sort > /tmp/running-after.txt
missing=$(comm -23 /root/running-before-cgroupfs.txt /tmp/running-after.txt)
for c in $missing; do say "starting $c (no restart policy)"; docker start "$c" >/dev/null || say "  FAILED to start $c"; done
# live-restore would leave containers in their old systemd cgroups
for c in $(docker ps --format '{{.Names}}'); do
    pid=$(docker inspect -f '{{.State.Pid}}' "$c")
    grep -q '^0::/docker/' "/proc/$pid/cgroup" || { say "$c still in old cgroup, restarting"; docker restart "$c" >/dev/null; }
done

say "== 4. wait for health (up to 20 min)"
for _ in $(seq 120); do
    n=$(docker ps --filter health=starting -q | wc -l); [ "$n" = 0 ] && break
    say "  $n containers still starting"; sleep 10
done
docker ps --format '{{.Names}}\t{{.Status}}' | sort
unhealthy=$(docker ps --filter health=unhealthy --format '{{.Names}}'); [ -z "$unhealthy" ] || say "UNHEALTHY: $unhealthy"
still_missing=$(comm -23 /root/running-before-cgroupfs.txt <(docker ps --format '{{.Names}}' | sort))
[ -z "$still_missing" ] && say "all previously running containers are up" || say "NOT RUNNING: $still_missing"

say "== 5. the real test: systemctl daemon-reload"
systemctl daemon-reload; sleep 10
lost=$(sudo -u "$OWNER" DRY_RUN=1 SKIP=none "$HERE/gpu-watchdog.sh")
if [ -z "$lost" ]; then say "PASS: every GPU container kept its GPU through a daemon-reload"
else say "FAIL:"; echo "$lost"; fi
chown "$OWNER": "$LOG"
say "done; log: $LOG"
