# 0015: The Apple deployment is two equal nodes behind one endpoint

**Status:** Proposed (2026-12-11). Hardware is ordered; the routing and mode
decisions below become Accepted once the load test in
[`m5-two-node.md`](../m5-two-node.md) has run.

## Context

The Campus tier (ADR0014) was written with one large Apple machine in mind: the
roadmap's Phase 2 names a single M5 Ultra with 256 to 512 GB, and the
procurement paper recommended one 512 GB unit with two 256 GB units as the
alternative. The order placed was the alternative: **two M5 Ultra, 256 GB
each**.

The first workload is a text-chat simulation for a cohort of about 1,500, with
an expected peak of a few hundred students online and far fewer replies
generating at any instant. Three facts decided the shape:

- **Memory does not buy throughput.** Concurrent serving is limited by compute
  and memory bandwidth. A 512 GB machine serves one model no faster than a
  256 GB machine; a second machine roughly doubles what can be served.
- **The models that need more than 256 GB are the wrong ones for this job.**
  They are slower per token, and a character chat does not need them. 256 GB
  already holds a large model plus the per-conversation cache for many slots.
- **One machine is one point of interruption.** An OS update or a fault in
  semester stops every AI activity. Two machines degrade to half capacity.

What was given up: running the very largest open-weight models on one box.
That was the original attraction of 512 GB and it is a research wish, not a
teaching requirement.

Two machines are not one bigger machine, and nothing makes them cooperate by
default. This record fixes how they are presented and operated.

## Decision

1. **Two equal nodes, one endpoint.** Both nodes run the same engine, the same
   model and the same quantisation, pinned per semester. Clients are configured
   with a single OpenAI-compatible base URL and never learn a node's address.
2. **The balancer is Caddy, beside the client application.** A `reverse_proxy`
   with both nodes as upstreams, `least_conn` selection, and active health
   checks. It runs on the host that already runs Caddy for the application, not
   on either node and not on a third box.
3. **No session affinity is required.** Every chat request carries its full
   history, so any node can answer any turn. Affinity is an optimisation for
   prompt-cache reuse and is added only if the load test shows it pays.
4. **Two operating modes, switched at the balancer.**
   - *Pooled*: both nodes serve teaching. The default in teaching weeks and
     always around deadlines.
   - *Split*: one node serves teaching, the other is taken out of the pool for
     research and model evaluation. The default outside teaching peaks.

   Switching is a balancer change, not a redeploy. The teaching node in split
   mode must carry the pinned teaching model on its own.
5. **Capacity is planned on one node.** Published capacity for a cohort is what
   a single node sustains at the response-time target. The second node is
   headroom in pooled mode and the survivor in a fault. A figure that needs
   both nodes is not a figure to promise.
6. **The engine is still ADR0013's question.** Ollama is the Apple-class
   default; llama.cpp server direct and an `mlx-lm` server are the candidates.
   The two-node load test is where that benchmark is settled, because the
   deciding property here is behaviour under parallel requests, which the
   single-user benchmark does not measure.

## Consequences

- The roadmap's Phase 2 ("a single M5 Ultra") and the procurement paper's
  recommendation are out of date and need a line each pointing here.
- Tier 3's fair-share queueing now has two places it could live: in the engine
  (bounded parallel slots, requests wait) or in front of it. Start with the
  engine's own queue; a gateway is added only on evidence (see Rejected).
- Research use is scheduled against a mode, not against spare memory. In pooled
  mode a research job competes with students for compute however much memory is
  free, so heavy jobs wait for split mode.
- Both nodes must be upgraded as a pair, one at a time, with the other serving.
  The upgrade path Tier 3 requires gets easier, not harder.
- A shared power or network failure still takes out both. Two nodes cover a
  node fault, not a room fault.
- Site-specific values (addresses, tokens, location, who holds access) are not
  recorded in this repository.

## Rejected

- **One 512 GB machine.** More memory, same throughput, no fault cover. Right
  only if a named workload needs a model that cannot fit in 256 GB, and none
  was named.
- **Splitting one model across both machines.** Distributed inference over a
  network link exists, but it trades the throughput and fault cover this
  decision is for, in exchange for fitting a model the workload does not need.
- **A dedicated load-balancer box.** Caddy already fronts the application. A
  third machine is another thing to patch and another single point of failure.
- **An LLM gateway (LiteLLM or similar) from day one.** It earns its place when
  there is a need Caddy cannot meet: per-user quotas, cloud overflow when both
  nodes are saturated, or routing by model name. None is established yet.
- **Permanent teaching/research split.** Wastes half the capacity exactly when
  a deadline needs it, and leaves teaching with no fault cover.
- **DNS round-robin.** No health checks, so a dead node keeps receiving half
  the students until caches expire.
