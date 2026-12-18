#!/usr/bin/env bash
# Restart GPU services that are idle but still holding a lot of memory.
#
# WHY: ACE-Step never unloads. Hours after its last job it still held 5.4GB of
# the 3090 and 7.2GB of swap (2026-12-17), and its API has no unload call.
# ComfyUI does free its VRAM (comfyui-idle-unload.sh), but its process keeps
# the RAM: 7GB was still in swap with nothing loaded. Only a restart returns it.
#
# WHAT: hourly from cron. A service is restarted only if its queue is empty,
# its log shows no job in the last IDLE_MINS, and RAM + swap is over its limit.
# A probe that fails counts as busy, so a doubt never kills a job.
#
# NOT HERE, because they already unload themselves: Ollama (KEEP_ALIVE=3h),
# Docling, Voicebox and the song gateway.
#
# DRY_RUN=1 reports the decision for each service and restarts nothing.
set -euo pipefail

IDLE_MINS="${IDLE_MINS:-60}"
ACE_LIMIT_MB="${ACE_LIMIT_MB:-2000}"      # ~500MB fresh; models load on demand
COMFY_LIMIT_MB="${COMFY_LIMIT_MB:-5000}"  # ~3GB is normal after an unload
DRY_RUN="${DRY_RUN:-0}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

exec 9>/var/tmp/puente-idle-restart.lock
flock -n 9 || exit 0

say() { echo "$(date '+%F %T') idle-restart: $*"; }

# Anonymous memory + swap, in MB. Page cache is excluded: it is reclaimable.
held_mb() { # <container>
    local pid cg anon swap
    # Ask the kernel where the container lives, so this works under Docker's
    # systemd or cgroupfs cgroup driver (system.slice/docker-<id>.scope vs docker/<id>).
    pid=$(docker inspect -f '{{.State.Pid}}' "$1") && [ "$pid" -gt 0 ] || return 1
    cg=/sys/fs/cgroup$(sed -n 's/^0:://p' "/proc/$pid/cgroup")
    anon=$(awk '$1 == "anon" {print $2}' "$cg/memory.stat")
    swap=$(<"$cg/memory.swap.current")
    echo $(( (anon + swap) / 1048576 ))
}

# True only if the log was readable and has no matching line in the window.
quiet_log() { # <container> <regex>
    local log
    log=$(docker logs --since "${IDLE_MINS}m" "$1" 2>&1) || return 1
    ! grep -qE "$2" <<<"$log"
}

ace_idle() {
    local stats training
    stats=$(curl -sf --max-time 10 http://localhost:8002/v1/stats) || return 1
    grep -q '"queued":0,"running":0' <<<"$stats" || return 1
    training=$(curl -sf --max-time 10 http://localhost:8002/v1/training/status) || return 1
    grep -q '"is_training":false' <<<"$training" || return 1
    quiet_log puente-ace-step '"POST /'
}

comfy_idle() {
    local queue
    queue=$(curl -sf --max-time 10 http://localhost:8188/queue | tr -d '\n') || return 1
    grep -q '"queue_running": \[\], "queue_pending": \[\]' <<<"$queue" || return 1
    quiet_log puente-comfyui 'got prompt|Prompt executed'
}

wait_healthy() { # <container>
    for _ in $(seq 1 120); do
        [ "$(docker inspect -f '{{.State.Health.Status}}' "$1" 2>/dev/null)" = healthy ] && return 0
        sleep 5
    done
    say "$1 is NOT healthy 10 min after its restart"
    return 1
}

# Over the limit and idle? Quiet otherwise, unless DRY_RUN.
should_restart() { # <container> <limit> <idle check>
    local held
    held=$(held_mb "$1" 2>/dev/null) || { say "$1: cannot read its memory (not running?)"; return 1; }
    if (( held < $2 )); then
        [ "$DRY_RUN" = 0 ] || say "$1: ${held}MB, under the ${2}MB limit"
        return 1
    fi
    if ! "$3"; then
        say "$1: ${held}MB, but in use in the last ${IDLE_MINS} min (or not answering), left alone"
        return 1
    fi
    if [ "$DRY_RUN" != 0 ]; then
        say "$1: ${held}MB and idle, WOULD restart"
        return 1
    fi
    say "$1: ${held}MB and idle for ${IDLE_MINS}+ min, restarting"
}

status=0

if should_restart puente-ace-step "$ACE_LIMIT_MB" ace_idle; then
    docker restart -t 30 puente-ace-step >/dev/null
    if wait_healthy puente-ace-step; then
        say "puente-ace-step: healthy, now $(held_mb puente-ace-step)MB"
    else status=1; fi
fi

if should_restart puente-comfyui "$COMFY_LIMIT_MB" comfy_idle; then
    docker restart -t 30 puente-comfyui >/dev/null
    if wait_healthy puente-comfyui; then
        say "puente-comfyui: healthy, now $(held_mb puente-comfyui)MB"
        # SwarmUI's connection is stale after a ComfyUI restart and its next
        # request would fail. Reconnect it, then let the watchdog check it.
        docker restart puente-swarmui >/dev/null
        "$HERE/swarmui-watchdog.sh" || status=1
    else status=1; fi
fi

exit "$status"
