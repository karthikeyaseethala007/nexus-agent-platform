# EDGE-GAP-1 Decision Brief — Edge-Topology Worker Wiring

**Status:** IMPLEMENTED (offline) 2026-12-11 per recommendations D1=A (control-plane endpoint
`POST /api/v1/edge/internal-token`), D2=A (`EdgeInternalTransport` handler adapter +
runner `handler_override`), D3 (single client sequencer), D4 (in-process seq floor per
session across handle recreation; durable cross-restart persistence deferred).
Live edge deployment remains NOT_RUN. Prepared 2026-12-11 during D.6.3 continuation.
**Context:** `docs/evidence/phase-d6-3/D6_3_DISCLOSURE_DELIVERY_REPORT.md` §6/§14, `REMAINING_WORK.md` EDGE-GAP-1.

## Problem

The distributed carrier topology is half-built:

- **Edge side (done):** `CarrierMediaEdge` carrier sockets, internal worker channel
  (`/edge/v1/internal/stream`), one-time token mint+nonce (`record_and_mint_edge_authorization`),
  7-state `DistributedTakeoverOrchestrator`.
- **Producer (done, D.6.3):** `EdgeInternalWorkerClient` + runner `sync_edge_consent_gate`
  with tenant/carrier/call/edge_session/generation binding and monotonic seq.
- **Missing:** nothing in production code invokes the orchestrator, transports
  `worker_edge_token` to a worker, constructs the client+runner, or routes carrier
  audio through the internal channel. The current runner's handler/`websocket_sender`
  talks to the carrier directly (direct topology, used by `server.py` legacy/dev routes).

## Decisions required

### D1. Who invokes takeover preparation, and how does the worker token travel?

Options:
- **A. Control-plane endpoint** (e.g. authenticated POST returning
  `{worker_edge_token, edge_session_id, internal_url, generation}` to the claiming
  worker over TLS). Mirrors existing `mint_worker_livekit_jwt` distribution in `server.py`.
- **B. Shared durable store only**: worker polls/parks on its reservation row and mints
  its own token via `record_and_mint_edge_authorization` using a worker-held secret.
  Simpler distribution, but spreads the edge HMAC secret to every worker.
- **C. Operator CLI** hands token to worker process env/stdin. Simplest, manual.

Recommendation: **A** — keeps the edge secret control-plane-only (least privilege);
token TTL is 30s so the worker must connect promptly after claiming the reservation.

### D2. How does carrier audio flow in edge topology?

Options:
- **A. Handler adapter** (recommended): implement the existing Twilio/Exotel handler
  surface (`handle_message`, `send_media`, `send_mark`, `handle_barge_in`, `cleanup`,
  `stream_sid`) backed by `EdgeInternalWorkerClient`: inbound edge `audio` frames →
  runner `_on_inbound_pcm16`; outbound pump media → edge `audio` frames (seq-owned by
  the runner's existing `_edge_control_seq` or a unified sequencer — see D3);
  `mark`/`clear`/`stop` map to internal msg types. Runner code paths unchanged.
- **B. Runner refactor**: replace handler/websocket_sender with a transport abstraction
  with two implementations (direct-carrier, edge-internal). Cleaner long-term, larger diff,
  regression risk to the verified direct topology.

Recommendation: **A** for the first edge deployment; revisit B only if a second transport appears.

### D3. Sequence ownership across audio + control

Today the runner owns consent seq (`_edge_control_seq`); the edge's `outbound_last_seq`
is shared across **all** internal msg types from the worker. Audio frames arriving at
the edge from the worker also carry `seq` (checked monotonically). One sequencer must
mint seqs for both audio and control from the worker side, or the edge will reject
interleaved streams. Decide: single sequencer in the client (recommended — client assigns
seq on every send, runner stops minting) vs runner-owned unified counter passed to both paths.

### D4. Sequence continuity across handle recreation

`outbound_last_seq` lives only on the in-memory handle. A takeover creates a new handle
(new edge session+generation), which resets seq acceptance — safe only because generation
also changes. If the *same* generation's handle is recreated (edge restart), a replayed
old frame could be accepted by the fresh handle. Options: persist `outbound_last_seq`
with the edge session row (durable), or accept the limitation explicitly for same-generation
recreation only. Recommendation: persist it on the session record at disconnect (cheap,
closes the hole); document until then.

## What NOT to do

- Do not connect a consent-only client while discarding inbound edge audio frames
  (would silently drop caller audio once the gate opens).
- Do not mint worker tokens in the worker from a broadly-shared secret (option B)
  without a secret-distribution design.
- Do not reset seq on reconnect (replay hole; D.6.3 rule).

## Unblocks

Decisions D1–D4 enable: control endpoint + worker entrypoint wiring, handler adapter,
seq unification, and finally live edge-topology acceptance (still needs LIVE gates).
