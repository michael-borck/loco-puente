# Two-node Apple deployment: setup, balancing and load test

> **Skeleton, written 2026-12-11 before the hardware arrived.** Nothing here
> has been run. Sections marked **TODO** are filled in during commissioning;
> commands marked *unverified* must be checked on the real machines before
> anyone relies on them. The decision behind this shape is
> [ADR0015](adr/0015-two-node-apple-deployment.md).

Site-specific values (addresses, tokens, room, access holders) do **not** go in
this file. This repository is public. Keep them in the private operations notes
and refer to them here by the placeholder names in the table below.

| Placeholder | Meaning |
| --- | --- |
| `NODE_A`, `NODE_B` | Private addresses of the two Mac nodes |
| `ENGINE_PORT` | Port the inference engine listens on, same on both |
| `LLM_ENDPOINT` | The single base URL client applications are given |
| `ENGINE_TOKEN` | Bearer token the balancer presents to the nodes |
| `TEACHING_MODEL` | Model and quantisation pinned for the semester |

## 1. Topology

```
students ── browser ──> application (API + Caddy)
                               │  LLM_ENDPOINT
                               ▼
                      Caddy reverse_proxy
                       least_conn + health
                        │              │
                     NODE_A         NODE_B
                  engine + model  engine + model
```

- Clients know one URL. They never address a node.
- The nodes are reachable only from the balancer host, over a private link.
- Student records stay with the application. The nodes hold no durable data:
  either can be wiped and rebuilt from this runbook.

**TODO:** how the balancer host reaches the nodes (same network, VPN, tunnel),
and who approved it.

## 2. Operating modes

| Mode | Pool | When | Research node |
| --- | --- | --- | --- |
| **Pooled** | A + B | Teaching weeks, always near deadlines | none |
| **Split** | A only | Outside teaching peaks | B, out of the pool |
| **Degraded** | the survivor | A node is down or being upgraded | none |

Rules:

- In split mode the teaching node carries `TEACHING_MODEL` alone. Published
  capacity is the single-node figure from section 7.
- Research jobs on a pooled node compete with students for compute regardless
  of free memory. Heavy jobs wait for split mode.
- Return to pooled mode **before** a deadline, not during it.

**TODO:** the calendar of mode changes for the semester, and who makes them.

## 3. Per-node setup

Do this identically on both nodes. Differences between nodes are bugs.

### 3.1 macOS as a server

**TODO:** confirm each item on the real OS version and record the exact
setting or command.

- [ ] Never sleep; display sleep allowed.
- [ ] Start up automatically after a power failure.
- [ ] Engine starts at boot without anyone logging in (a LaunchDaemon, not a
      login item). Decide how this interacts with disk encryption on an
      unattended restart.
- [ ] Automatic OS updates **off**; updates are applied by hand, one node at a
      time (section 8).
- [ ] Remote administration for two named people; no shared account.
- [ ] Firewall: engine port open to the balancer host only.
- [ ] Clock synced; hostname set to the node's role-neutral name.
- [ ] Power draw metered for a week (the procurement paper assumed 200 W
      average).

### 3.2 Engine

The engine is not yet chosen (ADR0013). Candidates: Ollama, llama.cpp server
direct, an `mlx-lm` server. Whichever wins, both nodes run the same version.

**TODO after the benchmark:**

- [ ] Engine and exact version.
- [ ] Install method and the service definition that starts it.
- [ ] Number of parallel slots, and context length per slot.
- [ ] What happens to request N+1 when all slots are busy (queue, reject,
      timeout). This is the fair-share behaviour students will feel.
- [ ] Model kept resident; no load-and-release on this class of machine.
- [ ] Health endpoint path and what "healthy" means (process up is not enough:
      the model must be loaded).

### 3.3 Model

- [ ] `TEACHING_MODEL` pinned by exact file hash, identical on both nodes.
- [ ] Memory at rest and at full slots, recorded per node.
- [ ] Licence recorded in the catalog.

## 4. The balancer

Caddy, on the host that already fronts the application. Sketch only,
*unverified*:

```caddyfile
LLM_ENDPOINT {
	reverse_proxy NODE_A:ENGINE_PORT NODE_B:ENGINE_PORT {
		lb_policy least_conn

		# take a dead node out, and retry the request on the other
		health_uri /health
		health_interval 10s
		health_timeout 5s
		fail_duration 30s
		lb_try_duration 5s

		# token streaming: do not buffer
		flush_interval -1

		header_up Authorization "Bearer ENGINE_TOKEN"
	}
}
```

Notes:

- `least_conn` suits long streaming replies better than round-robin: it sends
  the next student to the node with fewer replies in flight.
- A request that was already streaming when its node died is lost; the student
  retries. The application should show that plainly rather than hang.
- No session affinity. Add it only if section 7 shows prompt-cache reuse is
  worth it.
- The token comes from the secret store at `puente up` (ADR0002), never from a
  literal in the Caddyfile.

**TODO:** the real health path for the chosen engine; whether the balancer or
the application sets the request timeout; how this block is generated by
puente rather than hand-edited.

## 5. Switching modes

**TODO:** the exact procedure, written as commands, for each transition:

- [ ] Pooled → split: drain node B (stop new requests, let streams finish),
      remove it from the pool, confirm teaching traffic is unaffected.
- [ ] Split → pooled: stop research jobs, confirm `TEACHING_MODEL` is resident
      on B and healthy, return it to the pool.
- [ ] How to tell, from one command, which mode the system is in.

## 6. Connecting an application

The application needs only `LLM_ENDPOINT`, a token and the model name. For the
WorkReady simulation that is its existing provider setting pointed at the
balancer; nothing in the simulation repositories describes the nodes.

**TODO:** confirm that every AI feature of the application uses this endpoint,
including any separately configured chat widgets, and that no external
provider remains enabled.

## 7. Load test

Purpose: replace assumptions with a published single-node capacity figure, and
settle the engine choice.

### 7.1 Before the hardware arrives

The application can be the bottleneck before the nodes are. Test it now
against a stub or a hosted model:

- [ ] Simulated students logging in, reading, and chatting at the target mix.
- [ ] Find where the application degrades with the model taken out of the
      picture (one API worker and a single-file database are the known
      suspects).

### 7.2 Workload definition

**TODO:** agree before testing, so the measure is not chosen after the result.

- [ ] Activity mix per simulated student (reading, chat turns, submissions).
- [ ] Think time between turns; prompt and reply lengths taken from real
      transcripts.
- [ ] The bad case: a whole class starting an interview in the same minute.

Planning figures to test, not to trust: one AI interaction per active student
every five minutes; replies of about 300 tokens.

### 7.3 Steps

Run each engine candidate through the same ladder, on **one node**:

| Step | Active students | Pass condition |
| --- | --- | --- |
| 1 | 25 | targets met |
| 2 | 75 | targets met |
| 3 | 150 | targets met: this is the pilot design target |
| 4 | 300 | record only |
| 5 | 500 | record only |

Then repeat steps 3 to 5 in pooled mode to measure what the second node adds.

### 7.4 Targets

- Short AI replies complete within 20 seconds for 95% of requests, queueing
  included.
- Time to first token: **TODO** set a figure; it is what students notice.
- Feedback on submitted work within two minutes for 95% of submissions.
- Busy periods show a waiting message and lose no student progress.

### 7.5 Results

**TODO:** one table per engine: step, replies in flight, tokens per second
aggregate and per stream, time to first token, p95 completion, errors, memory.
End with the single-node capacity figure and the engine decision, and update
ADR0013 and ADR0015.

## 8. Failure and maintenance drills

Each is run once before students arrive, and the result recorded here.

- [ ] Kill the engine on one node mid-test: traffic moves, how long, what a
      student sees.
- [ ] Power-cycle one node: it returns to the pool unattended.
- [ ] Upgrade one node (OS, engine or model) while the other serves; then the
      other.
- [ ] Balancer host restarts: what the application shows meanwhile.
- [ ] Both nodes unavailable: the application's fallback activity for students.
- [ ] Rebuild one node from scratch using only this runbook; time it.

## 9. Monitoring

**TODO:**

- [ ] Per node: up, model resident, slots in use, queue depth, tokens per
      second, memory, temperature.
- [ ] At the balancer: requests per node, failures, health transitions.
- [ ] Who is alerted, and by what, when a node leaves the pool.

## 10. Open questions

- Engine for the Apple class under parallel load (ADR0013).
- Is the engine's own queue enough for fair share, or is a gateway needed for
  per-user limits or cloud overflow (ADR0015, Rejected)?
- Unattended restart versus disk encryption.
- Does prompt-cache affinity measurably help at the real conversation lengths?
- What the research node runs in split mode, and how its jobs are stopped on
  time.
