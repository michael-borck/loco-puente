# Host setup: everything outside puente

> **Audited 2026-07-27 against the live box.** `puente.yml` describes the
> containers; this file describes everything the host must provide *before*
> `puente up` does anything useful. Without it, a clean install or a move to new
> hardware silently loses scheduled jobs, GPU pinning and every secret.

## 0. Check the host first: `puente doctor`

Run this before working through anything below. It inspects the host and reports
what is missing, printing the command that fixes each item. It is strictly
**read-only**: it never installs anything, never writes config, and never
restarts a service, so it is safe to run against a live box mid-incident.

```sh
puente doctor              # human-readable
puente doctor --json       # for CI or monitoring
puente doctor --services   # also probe each running service
```

Exit code is non-zero if any required check fails, so it works as a deployment
gate. It covers: Docker Engine and the Compose **v2** plugin, the NVIDIA
container runtime, `gpu:` pin validity, the pinned bridge subnet, ports 80/443,
unset proxy secrets, and the optional host tools.

For the question "can this host run this?", use:

```sh
puente capabilities            # verdicts per capability, with reasons
puente capabilities --json     # for scripting or a provisioning report
```

This is the read-only answer: which of chat, large-model chat, coding, image,
video, voice, song and research fit, which need expert offload, and which are
simply not available, plus the `puente.yml` that enables each. It also reports
the memory generation, because DDR3 is a real ~1.7x cliff for anything that
streams experts from RAM and DDR5 is not (ADR0010).

It deliberately **does not** install the NVIDIA driver or the container toolkit.
Both are reported with the command to run, but the operator runs them, because a
driver upgrade restarts Docker and risks every running service (see §1).

## 0b. Overriding the pinned network

The stack's Docker bridge is pinned to `172.28.0.0/24` on interface `puente0`.
The fixed name is what makes `sudo ufw allow in on puente0` stable across
reboots, and the fixed subnet is what lets `host.docker.internal` resolve to a
reachable gateway on Linux, where Docker's `host-gateway` alias points at the
unreachable `docker0`.

If that range is already taken (common on a VPN or k8s host), set your own in
`puente.yml` and re-run `puente up`:

```yaml
network:
  subnet: 10.44.0.0/24      # gateway is derived as .1
  name: puente0             # optional; keep it so the UFW rule still matches
```

`puente doctor` checks whichever range is configured, not the default.

## 1. Host prerequisites

Versions below are what this box runs, not minimums.

| | Version here | Notes |
| --- | --- | --- |
| Docker Engine | 28.1.1 | |
| Docker Compose | 2.35.1 | v2 plugin syntax (`docker compose`) |
| NVIDIA driver | 595.84 | see the caveat below |
| nvidia-container-toolkit | 1.17.7 | required for any GPU container |
| Python | 3.10.12 | for the puente CLI |
| `jq` | 1.6 | **required by `tutor-admin-runner.sh`** |

**Do not chase the newest driver.** 595 was installed for a CUDA 13 requirement
that turned out not to exist. Torch bundles its own CUDA runtime and only needs
a driver *new enough*, not a matching one. A driver upgrade is a real risk to
every GPU service; treat it as a last resort, not routine maintenance.

GPUs on this box, with the UUIDs `puente.yml` pins by:

```
0  NVIDIA GeForce RTX 3090     24 GB   GPU-15c8ed7d-e0dd-a4d8-530d-a46c78f3720f
1  NVIDIA GeForce RTX 4060 Ti  16 GB   GPU-ce79654c-917a-e928-ad48-aca7c8014f47
```

**Pin services by UUID, not by index.** `nvidia-smi` ordering is not stable
across cards or reboots, so an integer pin silently starts pointing at a
different card after a hardware change, which is how this box ended up loading
a model onto the wrong GPU once already (see
`deploy/ollama-classroom/10-classroom.conf` for that post-mortem). `puente gpu`
prints the UUIDs, `puente init` writes them, and `puente doctor` warns about any
remaining integer pins.

An integer pin still works if it matches current hardware, so existing configs
keep running unchanged; they just gain a warning until converted. The nvidia
container runtime accepts either form in `device_ids`.

The Ollama **drop-in** (§4) is the exception: it sets `CUDA_VISIBLE_DEVICES`,
which Ollama's Vulkan backend ignores, so it uses the UUID for a different
reason. See the comment in that file.

## 2. The puente CLI

Not pip-installed system-wide here; it runs from the repo. On a fresh host:

```sh
git clone <repo> ~/loco-puente
cd ~/loco-puente
python3 -m build && pip install --user dist/locopuente-*.whl
```

The system `setuptools` (59) is too old for PEP 621, hence `python -m build`
rather than `pip install .`. The PyPI package is **`locopuente`** (`puente` was
taken); the CLI it installs is still `puente`.

## 3. Secrets: none of these are in git

Recreate by hand on a new host. All are read at `puente up` and baked into
container environments.

| Path | Holds | Mode |
| --- | --- | --- |
| `~/.puente/anthropic.key` | Anthropic API key for LibreChat | 600 |
| `~/.puente/resend.key` | Resend SMTP key (LibreChat mail) | 600 |
| `~/.puente/caddy/.env` | every bearer token + bcrypt hash | 600 |
| `~/.puente/tutor-admin/credentials.txt` | tutor logins (reference copy) | 600 |

**Secrets must not live in `~/.zshrc`.** `${VAR}` in a compose file resolves from
the environment *of the process running compose*, which is nearly empty under
cron or systemd. That mismatch cost an evening on LibreChat SMTP. Puente resolves
values at `puente up` and writes them to `env_file`s instead.

In `caddy/.env`, every `$` in a bcrypt hash must be **doubled to `$$`** or
Compose interpolates it away.

Tokens currently expected by `caddy/.env`: `COMFYUI_TOKEN`, `SPEACHES_TOKEN`,
`SWARMUI_TOKEN`, `OLLAMA_TOKEN{,_2,_3}`, `VOICE_TOKEN`, `WORKREADY_TOKEN`,
`CHATTERBOX_TOKEN`, `SWARM_BCRYPT`, `TUTOR_{MICHAEL,SISI,FREDERIK}_BCRYPT`.

A new env var needs `--force-recreate`; a reload will not see it.

## 4. Native Ollama

Ollama runs on the **host**, not in a container (`install_method: native` on this
box; `external` also exists, for pointing puente at an Ollama it does not manage
at all). Install from ollama.com, then apply the drop-in:

```sh
sudo mkdir -p /etc/systemd/system/ollama.service.d
sudo cp deploy/ollama-classroom/10-classroom.conf /etc/systemd/system/ollama.service.d/
sudo cp deploy/ollama-classroom/ollama-preload.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now ollama ollama-preload
```

The drop-in is what confines Ollama to the right GPU, binds `0.0.0.0` so Caddy
can reach it, and sets `KEEP_ALIVE`. Of the classroom tuning knobs tried, **only
`KEEP_ALIVE` earned its place**: `NUM_PARALLEL` crashed model loads and then
caused thrashing. Change one setting at a time.

## 5. systemd units

Verify a cold boot brought everything back. A reboot is the only time
startup ordering is exercised, and it fails silently otherwise:

```sh
./deploy/boot-snapshot.sh pre
sudo reboot
./deploy/boot-snapshot.sh post
diff -u ~/.puente/boot-snapshot-pre.txt ~/.puente/boot-snapshot-post.txt
```

Snapshots go to `~/.puente/`, not `/tmp`; they must survive the reboot they
bracket. The sections worth reading are *enabled but NOT running* (diffed against
`puente.yml`), *systemd: failed units*, and *journal errors since boot*. See
[service-topology](service-topology.md) for the known boot races.

Install the units with the renderer, which fills in this host's paths and account:

```sh
./deploy/install-units.sh              # dry run — renders and prints, installs nothing
./deploy/install-units.sh --list       # which unit depends on which service
sudo DRY_RUN=0 ./deploy/install-units.sh
systemctl daemon-reload
systemctl enable --now puente-boot ollama-preload tutor-admin-runner
```

The units in `deploy/` are **templates**: `@PUENTE_HOME@`, `@PUENTE_USER@`,
`@PUENTE_BIN@`. The renderer substitutes them, and injects `PUENTE_CONFIG` into
every unit so none of them depends on `WorkingDirectory` to find `puente.yml`.
Override with environment variables when auto-detection is wrong:

```sh
PUENTE_HOME=/srv/loco-puente PUENTE_USER=operator sudo -E DRY_RUN=0 ./deploy/install-units.sh
```

Units whose backing service isn't enabled in `puente.yml` are **skipped**. A
watchdog for a container that never starts is a recurring red mark in the
journal that hides real failures.

To install a subset, name the units: `sudo DRY_RUN=0 ./deploy/install-units.sh
puente-boot.service tutor-admin-runner.service`.

| Unit | Purpose | Required? |
| --- | --- | --- |
| `puente-boot.service` | reconciles SwarmUI backends after a cold boot | yes, if SwarmUI is enabled |
| `ollama-warm.service` | preloads classroom models | optional |
| `ollama-preload.service` | keeps the pinned model resident | optional |
| `comfyui-idle-unload.{service,timer}` | frees VRAM when ComfyUI idles | optional |
| `swarmui-watchdog.{service,timer}` | self-heals image gen every 10 min (backend `errored`, stale CUDA) | recommended, if SwarmUI is enabled |
| `imagegen-weekly-restart.{service,timer}` | weekly overnight restart of comfyui+swarmui | optional |
| `tutor-admin-runner.service` | privileged half of the tutor admin UI | yes, for create/invite |

`puente-boot` matters more than it looks: without it, SwarmUI's external-ComfyUI
backend can latch `errored` after a cold boot and report "No backends available"
until reconciled. `swarmui-watchdog` is the safety net for everything that
survives a reconcile giving up; see [service-topology](service-topology.md).

Verify after install:

```sh
systemctl is-enabled puente-boot ollama-preload tutor-admin-runner
```

Note that `ollama-preload.service` lives in `deploy/ollama-classroom/`, not
`deploy/`, so the renderer does not install it. Copy it by hand along with the
drop-in (§4), since it is part of that tuning rather than general puente setup.

## 6. crontab

`crontab -l` is **not** in git, so this section is the record of it. There are five
jobs:

| Schedule | Script | What it does | Log |
| --- | --- | --- | --- |
| lab times | `chat-window.sh open/close` | opens and closes the LibreChat lab windows | `chat-window.log` |
| every minute | `usage-log.py` | RAM/swap/VRAM history, one CSV a day, 30 days kept (since 2026-12-17) | `~/.puente/logs/usage/` |
| hourly at :37 | `idle-restart.sh` | restarts ACE-Step / ComfyUI when idle 60+ min but still holding RAM (since 2026-12-17) | `~/.puente/logs/idle-restart.log` |
| every 10 min | `gpu-watchdog.sh` | restarts any GPU container that has lost its GPU (since 2026-12-18; see §6b) | `~/.puente/logs/gpu-watchdog.log` |
| daily 07:30 | `health-mail.sh` | emails the health report when anything needs a look; Mondays always (since 2026-12-18; see §6c) | `~/.puente/logs/health-mail.log` |

Each script's header comment says why it exists and how it decides; read that
before changing a schedule. `idle-restart.sh` and `gpu-watchdog.sh` take
`DRY_RUN=1` to report without restarting anything; `usage-log.py` is harmless
to run by hand (it appends one sample). Full crontab:

```cron
SHELL=/bin/bash
PATH=/usr/local/bin:/usr/bin:/bin

# Labs: Mon 08:00-10:00, Wed & Thu 16:00-18:00  (Australia/Perth)
# `open` fires at :58 — it recreates the container, waits for a 200 and warms
# the model (~25-30s), so opening on the hour would leave the first arrivals
# with no Claude models in the picker. `close` fires on the hour.
58 7  * * 1  /path/to/loco-puente/deploy/chat-window.sh open
0  10 * * 1  /path/to/loco-puente/deploy/chat-window.sh close
58 15 * * 3  /path/to/loco-puente/deploy/chat-window.sh open
0  18 * * 3  /path/to/loco-puente/deploy/chat-window.sh close
58 15 * * 4  /path/to/loco-puente/deploy/chat-window.sh open
0  18 * * 4  /path/to/loco-puente/deploy/chat-window.sh close

# Safety net: force-close nightly
0 23 * * *   /path/to/loco-puente/deploy/chat-window.sh close

# RAM/swap/VRAM history, one sample a minute, kept 30 days.
* * * * *    /path/to/loco-puente/deploy/usage-log.py

# Hourly: restart ACE-Step / ComfyUI if idle for 60+ min and still holding memory.
37 * * * *   /path/to/loco-puente/deploy/idle-restart.sh >> $HOME/.puente/logs/idle-restart.log 2>&1

# Every 10 min: restart any GPU container that has lost its GPU (§6b).
*/10 * * * * /path/to/loco-puente/deploy/gpu-watchdog.sh >> $HOME/.puente/logs/gpu-watchdog.log 2>&1

# Daily, after unattended upgrades: email the health report if needed (§6c).
30 7 * * *   /path/to/loco-puente/deploy/health-mail.sh >> $HOME/.puente/logs/health-mail.log 2>&1
```

Cron does not expand `$HOME` in the command on every system; the live crontab
spells out `/home/michael/...`. Use absolute paths on a new host.

**Why `idle-restart.sh` exists.** ACE-Step never unloads its models and has no
unload API; hours after a job it still held 5.4 GB of the 3090 and 7.2 GB of
swap. ComfyUI frees VRAM (`comfyui-idle-unload`) but its process keeps ~7 GB of
RAM. Only a restart gives it back. Ollama, Docling, Voicebox and the song
gateway unload themselves, so they are not in it. This is a stopgap: the real
fix is upstream (an unload call) or more RAM. Expect sawtooth drops in the
usage log at :37.

**Why `usage-log.py` exists.** Glances (:61208) is live only, so nothing kept a
history. Its questions: does the 4060 Ti fill up and make song jobs wait; is
the 3090 idle enough for more work; how fast does ComfyUI's RAM grow; is
another 32 GB of RAM worth buying. Review the data around 2026-12-31. It reads
cgroups directly (faster than `docker stats`, and excludes page cache).

The windows are the lab times themselves. They used to carry a ±30min buffer
(Mon 07:30-10:30, Wed & Thu 15:30-18:30); that was dropped on 2026-07-30 to cut
exposure of the paid Anthropic key from 9h/week to ~6h/week. Labs finish ~10min
before the hour in practice, so the close needs no tail padding.

`PATH` is set explicitly because cron's default is minimal and `docker` would
otherwise not be found. This is the same near-empty-environment trap as the secrets
above.

Cron's **working directory** was a second, separate trap. `puente` resolves
`puente.yml` from the *current* directory, and cron runs jobs from `$HOME`, so an
absolute path to the venv binary was not sufficient: it was found, but exited 1
with `No puente.yml found`. This silently broke every lab window from the
2026-07-25 reboot to 2026-07-30: the error goes to *stdout*, which the script's
`up` calls were discarding, and `set -e` then aborted before the first log line, so
`chat-window.log` simply stopped while the cron journal showed each job firing
normally. When debugging this class of failure, note that running the script by
hand cannot reproduce it, because the interactive cwd is the repo; schedule a
real cron entry wrapping it in `bash -x … >>trace.log 2>&1` and read the last
traced line.

Two things now prevent a recurrence: `puente` searches **upward** from the cwd
for `puente.yml`, and `chat-window.sh` exports `PUENTE_CONFIG` explicitly rather
than relying on the cwd. The `cd` it still does is belt-and-braces.

## 6b. GPU containers losing the GPU

**Symptom.** A GPU service starts failing while its healthcheck stays green and
`nvidia-smi` on the host shows the cards idle. Inside the container,
`docker exec <c> nvidia-smi -L` prints `Failed to initialize NVML: Unknown
Error`. Applications report it their own way: torch says `cuda is unavailable
in this PyTorch installation` or sees 0 GPUs; ACE-Step says `CUDA-capable
device(s) is/are busy or unavailable`. Check this before debugging the model.

**Cause.** This is a documented nvidia-container-toolkit limitation (NVIDIA
troubleshooting guide, "Containers losing access to GPUs"). With `--gpus` /
compose `deploy.resources...devices`, the NVIDIA runtime hook grants the
container access to the GPU device nodes behind runc's back. This host runs
Docker's **systemd** cgroup driver (cgroup v2), so any `systemctl
daemon-reload` makes systemd re-apply each container's device rules from what
runc knows, and the GPU disappears. Containers started *after* the reload are
fine. A `docker restart` restores access.

**What triggers it here.** Ubuntu's `apt-daily-upgrade.timer` (unattended
upgrades, around 06:45 AWST). Any package with a systemd unit causes reloads,
even trivial ones (avahi, vim, rsync). Manual `apt upgrade`, installing a
systemd unit (`install-units.sh`), or editing a drop-in and reloading does the
same.

**History.**
- **2026-12-17**: docling, speaches, voicebox, portal-gpu-stats and ace-step
  had been running with no GPU for an unknown time; found while debugging
  ACE-Step. Restarted by hand.
- **2026-12-18**: unattended-upgrades at 06:45; from 07:00 YuE2 in the song
  gateway failed every request for ~10 h (reported from the Canturia dev box,
  "cuda is unavailable"). Six containers had lost the GPU. ComfyUI and SwarmUI
  were fine only because `swarmui-watchdog` noticed at 06:55 and restarted
  them. Our own cron jobs were checked and were not involved. That day
  `gpu-watchdog.sh` was added to cron (§6) to cover the other containers.

**The safety net.** `gpu-watchdog.sh` runs every 10 min, execs `nvidia-smi -L`
in every running container that requests a GPU, and restarts only those that
print the NVML error. ComfyUI/SwarmUI are left to `swarmui-watchdog`. Worst
case is ~10 min of failures after an upgrade. Keep it even after the root fix
below: a driver or toolkit change could bring the problem back, and it costs a
few seconds every 10 min.

**The root fix: applied on puente 2026-12-18 (option 1, cgroupfs).**
`deploy/docker-cgroupfs.sh` switched the driver, and its daemon-reload test
passed; log in `~/.puente/logs/docker-cgroupfs-2026-12-18-0956.log`. The CDI spec
(`/etc/cdi/nvidia.yaml`) was generated too, ready if puente ever moves to option 2.
Lesson from the first attempt: `exec-opts` must be a **top-level** key in
`daemon.json`. Placed inside `runtimes.nvidia` it is silently ignored, and Docker
starts happily on the systemd driver. Check with `docker info -f
'{{.CgroupDriver}}'`. (A leftover copy is still inside `runtimes.nvidia` on puente;
it does nothing and can be deleted at the next edit.) NVIDIA lists three
workarounds:

1. **cgroupfs driver (simplest).** `sudo deploy/docker-cgroupfs.sh` does all
   of the following, checks it worked, and ends by running the daemon-reload test
   below (PASS/FAIL). To do it by hand, add to `/etc/docker/daemon.json`, merging
   with whatever is already there (the `nvidia` runtime entry must stay):

   ```json
   "exec-opts": ["native.cgroupdriver=cgroupfs"]
   ```

   then `sudo systemctl restart docker`. Docker then manages container cgroups
   itself, under `/sys/fs/cgroup/docker/<id>`, and systemd reloads no longer
   touch them. Side effects:
   - Every container restarts once (do it outside lab times). On puente this
     takes ~5-10 min, not seconds: `/var/lib/docker` is on the HDD
     (`/mnt/data/docker`), and ~22 containers starting at once saturate it
     (IO pressure ~93% on 2026-12-18). `dockerd` sits in "Initializing
     buildkit" and `docker` commands block until it is done; that is slowness,
     not a hang. Moving Docker's data root to the NVMe would fix it, if there
     is room. Containers with
     `restart: unless-stopped` come back on their own; check with
     `puente doctor --services`.
   - Anything that reads the systemd paths (`system.slice/docker-<id>.scope`)
     breaks. `idle-restart.sh` and `usage-log.py` were made driver-agnostic on
     2026-12-18 in preparation; Glances or other tools may label containers
     differently.
   - NVIDIA notes it does not cover *explicit* container updates
     (`docker update --memory ...`), which still drop the GPU.
   - Docker and Kubernetes recommend the systemd driver on systemd hosts, so
     that one cgroup manager sees everything. On a single Docker host with no
     Kubernetes that matters little in practice, but container memory no
     longer shows in `systemd-cgtop` under `system.slice`.
   - Rollback: remove the line and restart Docker again.

2. **CDI (cleanest).** Generate a spec (`sudo nvidia-ctk cdi generate
   --output=/etc/cdi/nvidia.yaml`), enable CDI in Docker if it is not already
   on (`"features": {"cdi": true}` in `daemon.json`; `docker info` lists
   "CDI spec directories" when it is on, and on this host's 28.1.1 it is off), and have
   puente's generated compose request `nvidia.com/gpu=<UUID>` through the CDI
   driver instead of `--gpus`. The device nodes are then part of the container
   config, so they survive both reloads and updates. Needs a change in puente's
   compose generation, and the spec must be regenerated after driver upgrades.

3. **Explicit `--device /dev/nvidia*` entries** on each container: works, but
   is fiddly per GPU and duplicates what the runtime does.

Chosen: cgroupfs (needed no puente change). CDI remains the upgrade path if
puente's compose generation is touched anyway. Keep `gpu-watchdog.sh` either way.

To verify after the fix: run `sudo systemctl daemon-reload`, wait a few
seconds, then `DRY_RUN=1 deploy/gpu-watchdog.sh` should print nothing.

## 6c. Hearing about what the self-healing hid

The watchdogs and idle restarts fix problems by restarting things, which also
hides them. On 2026-12-18 the song gateway ran for ~10 h without a GPU and nobody
knew until a client complained. `deploy/health-report.py` reads every
self-healing log and the host state, and sorts what it finds into three tiers:

- **act now**: a heal failed, a container is unhealthy or restarting, a
  watcher stopped running from cron, a lab window failed, a disk is ≥95% full
- **look into**: a heal fired that should be impossible now (GPU loss, see
  §6b), RAM/swap/VRAM peaked ≥90%, a disk is ≥85% full, failed systemd units,
  GPU/container packages upgraded, a pending reboot, many idle restarts in a day
- **routine**: idle restarts, SwarmUI backend resets, packages upgraded, and
  the day's memory peaks, counted only

Its exit status is the worst tier (2/1/0). Run it by hand any time; `--hours N`
changes the window. It is delivered two ways:

- **On login.** `~/.zprofile` runs it with `--brief` (a 5 s timeout), which
  prints a few lines and is silent when all clear. On a new host, add:

  ```zsh
  if [[ -o interactive && -x ~/loco-puente/deploy/health-report.py ]]; then
      timeout 5 ~/loco-puente/deploy/health-report.py --brief
  fi
  ```

- **By email, daily at 07:30** (`health-mail.sh`, through Resend). It sends only
  when there is something to act on or look into. On Mondays it always sends,
  so that silence keeps meaning "fine" and never "the mailer broke". Config
  lives in `~/.puente/` and is not in git: `resend.key` (the API key alone,
  `chmod 600`) and `health-mail.env` with `HEALTH_MAIL_FROM` (an address on a
  domain verified in Resend) and `HEALTH_MAIL_TO`. Test with `FORCE=1
  deploy/health-mail.sh`.

When adding a new self-healing job, add a check for it to `health-report.py`
too; otherwise it becomes one more thing that hides problems.

## 7. DNS and TLS

`locopuente.org` has **no wildcard record**. Every subdomain needs its own A
record pointing at the host's public IP, and it must be **DNS-only (grey cloud)**
in Cloudflare, because a proxied record breaks Caddy's ACME challenge. The apex points
at GitHub Pages for the Astro site and is unrelated to the box.

Ports 80 and 443 must reach the host. Caddy owns both.

## 8. Data that is not code

Not in git and not recreatable. Back these up separately:

- `~/.puente/librechat/` + the `librechat-mongo` volume: **all student accounts
  and chat history**.
- `~/.puente/anythingllm/`: workspaces (~70 preserved through the migration).
- `~/.puente/comfyui-basedir/`, `~/.puente/swarmui/`: models and outputs.
- `~/.puente/tutor-admin/audit.log`: who did what to which account.

`~/.puente/docker-compose.yml`, `~/.puente/caddy/Caddyfile` and
`~/.puente/tutor-admin/app.py` are **generated**. Do not hand-edit them; they
are overwritten at every `puente up`. Edit `puente.yml` and the repo sources.

## 8b. Custom images: what pulls and what compiles

Five services use a puente-built image rather than an upstream one, all published
to GHCR by `.github/workflows/build-images.yml`:

| Service | Image | Built from |
| --- | --- | --- |
| swarmui, fooocus, comfyui, nodepad | `ghcr.io/michael-borck/puente-<svc>` | `puente/dockerfiles/<svc>/` |
| voicebox | `ghcr.io/michael-borck/puente-voicebox` | the voicebox git repo, at the SHA pinned in `puente.yml` |
| tutor-admin | `ghcr.io/michael-borck/puente-tutor-admin` | `puente/dockerfiles/tutor-admin/` |

Each service emits **both** `image:` and `build:` in its compose fragment, so
Docker pulls the published image and only falls back to compiling from source if
that pull fails. A source build of voicebox takes 10 to 20 minutes with long
silent stretches, and `puente up` warns when it is about to happen.

**All are `linux/amd64` except tutor-admin**, which is also published for
`linux/arm64` because it is plain Python and needs no CUDA. An arm64 host can run
tutor-admin but not the GPU services; `puente doctor`'s `image-arch` check reports
the mismatch and points at the `build:` fallback. Do not "fix" that by adding
`platforms:` to the workflow for the others: those are CUDA services and CUDA
does not exist on Apple silicon, so a naive multi-arch build would publish an
arm64 image that cannot do GPU work at all.

`tutor-admin`'s image carries no application code, just the interpreter and a
pinned `pymongo`. The app is one stdlib file that `pre_start` copies into the bind
mount on every `up`, so code changes still ship without a rebuild.

Voicebox's `build_ref` is pinned to a **commit SHA**, not a branch, and the
workflow reads that same SHA out of `puente.yml` (rejecting a branch name). That
is what keeps a pull and a local source build producing the same image. After
voicebox PR #889 merges upstream, drop `build_ref` from `puente.yml` to track
upstream again, and re-run the workflow.

To force a source build rather than a pull, to test an unreleased voicebox
commit, or on a host the amd64 image cannot run:

```yaml
  voicebox:
    image: null
```

## 9. Known cruft on this box

Not needed on a new host. They are listed so a future audit does not mistake them for
dependencies:

- `ollama-secondary.service`: disabled, inactive. Leftover from the two-GPU
  Ollama split. **Not in the repo.**
- Containers `anythingllm` and `nginx-proxy-manager`: both `Exited` for weeks,
  publishing nothing. Pre-migration remnants (AnythingLLM moved into puente;
  NPM was replaced by `puente-caddy`).

## 10. Order of operations for a clean install

1. Docker + Compose + NVIDIA driver + container toolkit + `jq`, then
   `sudo deploy/docker-cgroupfs.sh` so GPU containers survive systemd reloads (§6b)
2. Clone the repo; build and install the CLI
3. `puente doctor`: confirm steps 1 landed. It names anything still missing
   and prints the fix; it will not apply it.
4. Recreate the secrets in `~/.puente/` (§3)
5. Install native Ollama + drop-in (§4)
6. DNS records, DNS-only (§7)
7. Restore data volumes if migrating (§8)
8. `puente up`
9. systemd units + `crontab` (§5, §6); the GPU-loss safety net is part of the crontab (§6b); the login hook and mail config for the health report (§6c)
10. Verify: `puente doctor --services`, `systemctl is-enabled …`, then load each
    public hostname and check for a valid certificate

Note on `puente.yml` discovery: since 0.1.3 the CLI looks for `puente.yml` in the
current directory and then **upward**, so `puente up` works from a subdirectory of
the stack. Where that is not enough (cron and systemd have an unrelated working
directory), set `PUENTE_CONFIG=/path/to/puente.yml`. A missing config is now a
hard error rather than a silent fall back to defaults, because `puente up`
regenerates the compose file from whatever it loaded.

## See also

- `docs/tutor-admin.md`: the tutor UI and its host-side runner
- `docs/caddy-migration.md`: proxy model and auth policy
- `docs/service-topology.md`: what runs in vs outside puente
- `docs/adr/`: why these choices were made
