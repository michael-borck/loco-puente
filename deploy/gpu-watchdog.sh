#!/usr/bin/env bash
# Restart any GPU container that has lost its GPU.
#
# WHY: a host `systemctl daemon-reload` (apt's unattended-upgrades does several
# every morning around 06:45) silently drops GPU device access from running
# containers. `nvidia-smi` inside them then prints "Failed to initialize NVML:
# Unknown Error", torch reports "cuda is unavailable" or sees 0 GPUs, and the
# containers' healthchecks stay green. On 2026-12-17 five containers had lost
# their GPU; on 2026-12-18 six did, and YuE2 failed every request for ~10h.
# A `docker restart` restores access. The root-cause fix is host config (see
# docs/host-setup.md "GPU containers losing the GPU"); this stays as a net.
#
# WHAT: every 10 min from cron. Every running container that requests a GPU
# runs `nvidia-smi -L`; only the NVML error triggers a restart. Any other
# failure (no nvidia-smi in the image, exec error, container restarting) is
# left alone, so a doubt never restarts a service. A container that has lost
# its GPU cannot be doing GPU work, so the restart costs nothing extra.
#
# NOT HERE: puente-comfyui and puente-swarmui. swarmui-watchdog.sh already
# checks them with torch and restarts them as a pair, in the right order.
#
# DRY_RUN=1 reports what it would restart and restarts nothing.
set -uo pipefail

DRY_RUN="${DRY_RUN:-0}"
SKIP="${SKIP:-puente-comfyui puente-swarmui}"

exec 9>/var/tmp/puente-gpu-watchdog.lock
flock -n 9 || exit 0

say() { echo "$(date '+%F %T') gpu-watchdog: $*"; }

gpu_containers() {
    docker ps --format '{{.Names}}' | while read -r c; do
        docker inspect -f '{{json .HostConfig.DeviceRequests}}' "$c" 2>/dev/null \
            | grep -q '"gpu"' && echo "$c"
    done
}

wait_healthy() { # <container>; containers without a healthcheck count as healthy
    local s
    for _ in $(seq 1 60); do
        s=$(docker inspect -f '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$1" 2>/dev/null)
        [ "$s" = healthy ] || [ "$s" = none ] && return 0
        sleep 5
    done
    return 1
}

status=0
for c in $(gpu_containers); do
    [[ " $SKIP " == *" $c "* ]] && continue
    out=$(timeout 30 docker exec "$c" nvidia-smi -L 2>&1) && continue
    grep -q 'Failed to initialize NVML' <<<"$out" || continue

    if [ "$DRY_RUN" != 0 ]; then say "$c: lost its GPU (NVML), WOULD restart"; continue; fi
    say "$c: lost its GPU (NVML), restarting"
    docker restart -t 30 "$c" >/dev/null || { say "$c: restart FAILED"; status=1; continue; }
    if ! wait_healthy "$c"; then say "$c: NOT healthy 5 min after its restart"; status=1; continue; fi
    if timeout 30 docker exec "$c" nvidia-smi -L >/dev/null 2>&1; then
        say "$c: GPU back"
    else
        say "$c: still no GPU after restart (host driver problem? check nvidia-smi on the host)"
        status=1
    fi
done

exit "$status"
