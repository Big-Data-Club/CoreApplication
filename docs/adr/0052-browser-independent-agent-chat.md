# Browser-independent agent chat execution

Date: 2026-12-03

The AI conversation previously ran inside the HTTP response iterator. Aborting
that response during navigation also cancelled generation. Reloading could only
load saved messages, leaving an unfinished answer unrecoverable.

For the existing interactive agent endpoint, separate the generation task from
its SSE reader. Keep the existing orchestrator, permissions, model gateway and
PostgreSQL transcript. No additional broker, service, dependency or schema is
introduced. This is a bounded first step; it does not move generation to Kafka.
Document/indexing/batch work remains on its existing workers.

The authenticated frontend creates/chooses a session, then supplies a UUID
`request_id` on `POST /ai/agents/chat`. Redis atomically reserves that ID against
a request fingerprint. The same request cannot execute again; a different payload
with that ID, or a second active request in the same session, returns 409.
There are at most two active turns per user. Generation is limited to 15 minutes.

An API-process-owned task runs the existing agent and appends ordered events to
owner-scoped Redis lists. Readers use monotonically increasing SSE IDs and an
`after` cursor to replay missed events. Events expire one hour after the last
append, with a maximum 20,000 events / 8 MiB per turn. Metadata and the most
recent turn pointer expire after 24 hours. PostgreSQL history remains canonical;
`request_id` is recorded in existing message JSON metadata. Redis contains private
conversation events: it must remain internal, authenticated and inaccessible to
browsers. Logs must not dump these buffers.

New internal routes, all requiring `X-AI-Secret` and verified session ownership:

- `GET /ai/agents/sessions/{id}/turn?user_id=...`: most recent turn/status.
- `GET /ai/agents/sessions/{id}/turn/events?user_id=...&request_id=...&after=...`:
  reconnect/replay without starting generation.
- `POST /ai/agents/sessions/{id}/turn/cancel`: explicit Stop; body contains the
  owner ID and request UUID. Navigation closes only the reader.

The Next.js BFF derives the owner from NextAuth, rejects spoofed IDs, validates
cursors and checks Origin on cancellation when provided. Local storage remembers
only the selected session UUID, scoped by user and agent role. Remount loads
history and reconnects the active turn. Live network recovery uses GET only;
a lost initial POST is never silently retried. The user may need to send again
if that POST never reached the server. Legacy clients without `request_id` retain
the original streaming contract during rollout.

A heartbeat fences lost producers. After 90 seconds without a heartbeat, a
reader reports interruption and does not restart model/tool actions. Graceful
API shutdown cancels tasks and attempts to save partial text before closing
Redis/database clients. An abrupt pod crash cannot save text not yet persisted;
it does not resume generation on another pod. Redis outage fails closed.
A future worker-based execution system would be needed for durable continuation
through pod replacement, with explicit tool-effect idempotency. Do not claim
exactly-once execution across Redis loss or automatic server-crash recovery.

Deploy AI service before frontend. No production migration/configuration change
is required; the existing Redis configuration is used. Turning off the frontend
feature does not cancel an already accepted turn: it finishes, reaches its time
limit or receives explicit cancellation.

Validation: disposable Redis integration tests exercise producer detachment,
replay, idempotency, ownership, concurrency limits, cancellation, stale execution
and provider failure. Frontend hook/parser/BFF tests exercise navigation, network
recovery, UTF-8, duplicate events, idle timeout, explicit Stop and server-injected
identity. These tests mock model calls; they do not load-test production.

The shared Redis currently uses `allkeys-lru`. Buffer eviction is treated as an
interruption, rather than resetting event numbering and silently dropping text.
Metadata eviction also removes the temporary idempotency reservation; therefore
this is a browser-disconnect guarantee while execution state is retained, not a
durable exactly-once ledger. The frontend never retries POST automatically.
