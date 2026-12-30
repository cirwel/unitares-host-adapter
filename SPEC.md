# UNITARES Delivery Surface Spec

**Created:** April 24, 2026
**Last Updated:** December 28, 2026
**Status:** v0.4.0 release

---

**Version:** 0.1 (draft)
**Status:** Pre-release. Signatures may change before 1.0.

This spec defines how host bindings connect agent lifecycle checkpoints to UNITARES, self-hosted accountability infrastructure for long-running AI agents. The server connects process identities, claims, evidence, governed reviews, and outcomes in an operator-owned record. A binding maps supported host hooks to selected server operations.

## Server and adapter responsibilities

The server owns the durable record and returns runtime policy actions, reasons, and next steps. Its [EISV proprioception model](https://github.com/cirwel/unitares/blob/master/docs/ontology/eisv-proprioception-contract.md) makes changes in an agent process visible for diagnosis and action with evidence. A state estimate or policy action does not establish that a task succeeded; outcomes need their own supporting observations.

The adapter supplies lifecycle reporting and optional ways to deliver policy responses to the host or agent. It does not automatically publish claims and evidence, conduct reviews, or reconstruct earlier work. See the [UNITARES README](https://github.com/cirwel/unitares#readme) for the broader product and [evidence and limits](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md) for the status of its claims.

## Library delivery modes

The library supports three ways to request or deliver a server policy response. Default automatic turn reporting is described separately under [Session lifecycle](#session-lifecycle); it does not inject a response into the conversation.

### 1. Explicit

The agent initiates. It calls `sync_state`, `search_shared_memory`, `request_review`, or another server tool via MCP and receives a response.

- **Trigger:** agent-initiated MCP tool call.
- **Depth control:** the `response_mode` parameter on the UNITARES MCP server: `minimal` / `compact` / `standard` / `full` / `auto`.
- **Host requirements:** An MCP client configured for the operator's server.
- **Semantics:** agent sees only what it asks for. No surprise annotations.

### 2. Ambient

The host injects governance state into tool results the agent did not explicitly request.

- **Trigger:** host-side hook on tool-result delivery, fired on every tool call (or a filtered subset).
- **Depth control:** same `response_mode` parameter, default `lite` / `minimal`. Ambient mode SHOULD default to shallow depth to avoid flooding the agent with state it did not ask for.
- **Host requirements:** a `transform_tool_result` (or equivalent) lifecycle hook on the host side that can mutate tool output before the agent reads it.
- **Semantics:** the agent sees a policy annotation alongside the tool result. Annotation content and frequency depend on the binding and response depth.

### 3. Gated

The host refuses a tool call when UNITARES returns a blocking verdict.

- **Trigger:** host-side hook on tool-call preparation (`pre_tool_call` or equivalent), fired before the tool executes.
- **Depth control:** not applicable. The return shape is fixed:
  ```json
  {"action": "block", "message": "<human-readable reason>"}
  ```
  Returning null / nothing means proceed.
- **Host requirements:** a `pre_tool_call` lifecycle hook that can veto a tool call.
- **Semantics:** verdicts `pause` and `reject` translate to block directives; `proceed` and `guide` do not block (guide may route to ambient annotation instead).

## Mode-to-verdict mapping

| UNITARES verdict | Explicit response | Ambient annotation | Gated block |
|---|---|---|---|
| `proceed` | Returns policy response at requested depth | Annotation when margin is present | No block |
| `guide` | Returns verdict + guidance | Guidance appended to result | No block (guide is advisory) |
| `pause` | Returns verdict + reason | Pause annotation appended | **Blocks** with `pause` message |
| `reject` | Returns verdict + reason | Reject annotation appended if result delivery runs | **Blocks** with `reject` message |

Bindings MAY implement a subset, declared according to the host hooks they support. Gated and ambient calls each submit a check-in; they are not read-only state inspections. The current Hermes binding is fail-open on server or transport errors, while typed `AGENT_PAUSED` refusals remain blocking.

## Score-optional check-in contract

A UNITARES server may run without a check-in assessor (`UNITARES_CHECKIN_ASSESSOR=none` or `check_in_scores = false`), or acknowledge a previously accepted checkpoint on an idempotent replay (`checkpoint.idempotent_replay: true`). In either case the checkpoint is recorded, and no new policy decision or score is produced.

Adapters and host bindings MUST preserve that distinction:

| Server reply / fault | Core adapter result | Host binding / proxy posture |
|---|---|---|
| Assessed reply (`proceed`, `guide`, `pause`, `reject`, or typed `AGENT_PAUSED`) | `Verdict` | Normal mode-to-verdict mapping above |
| Accepted unassessed receipt (`success: true`, no `error`, no policy action or `AGENT_PAUSED`, `checkpoint.status == "accepted"`, and either `assessor == "none"` or `checkpoint.idempotent_replay == true`) | `CheckpointRecorded` (no `action`, no `blocks`, no synthesized neutral score) | Counts as a successful turn check-in (never opens Hermes's session circuit); opt-in `gate`, `annotate`, and proxy `enforce` allow/forward and disclose once per cause |
| Missing/null assessment without `assessor: "none"` or `idempotent_replay: true`, or unconfirmed checkpoint | Raises `ValueError` (never fabricates `proceed`) | Fail-open: Hermes continues the turn, logs a warning, resets on next success, and opens a per-session circuit after 3 consecutive failures; the proxy forwards the request |
| Server/transport error (including `CHECKPOINT_FOLLOWUP_FAILED`) or timeout | Raises error / `TimeoutError` | Fail-open: Hermes bounds synchronous hooks with a wall-clock timeout and per-session circuit (cleared on finalize/reset); the proxy bounds check-in waits (`checkin_timeout`) and forwards on error or timeout |

## Binding responsibilities

A host binding is the glue between UNITARES delivery modes and a specific host's hook taxonomy. Each binding must:

1. Map the three delivery modes onto the host's available lifecycle hooks.
2. Declare which modes are implemented (full / partial / explicit-only).
3. Provide sane defaults for `response_mode` per delivery mode (ambient default: `lite`; explicit default: `auto`).
4. Expose a one-line install path: the user should not need to read UNITARES internals to wire the binding.

## Naming boundary

This spec uses **binding** or **host adapter** for code in this package. Some hosts load that binding through a host-specific plugin mechanism. For example, Hermes Agent loads `unitares_host_adapter.bindings.hermes` through a thin user plugin at `~/.hermes/plugins/unitares`; the Hermes plugin is the entrypoint, while this package remains the adapter implementation.

Direct MCP configuration is a separate surface: it makes UNITARES tools visible to the host, but it does not create automatic session lifecycle hooks unless the host adapter/plugin layer also runs.

## Caller ownership

The host MUST keep each adapter and its proof private to one live owner.
Choose the ownership policy when constructing the adapter in trusted code.
Never accept the policy or the proof from a model, request body or tool argument.

- `UnitaresAdapter.for_exclusive_owner(transport)` requires an exclusive
  dispatch channel for the adapter's whole lifetime. A worker can serve many
  agents. A worker PID or MCP connection alone cannot establish exclusivity.
- On shared hosts, construct one adapter per owner with `owns_execution`.
  The synchronous callback must verify the current dispatch against a fixed
  host-issued execution handle and confirm that the owner is still live.
  Never infer ownership from an inherited context, conversation ID, session
  header, caller-supplied label, or the fact that a parent is running.
  If the host cannot distinguish callers, leave the route disabled.
- An absent, failed or non-true check raises `OwnershipRequired` before
  dispatch. The proof property returns `None` and best-effort presence release
  returns `False`. A foreign call cannot retire the real owner's adapter.
  The host must stop new dispatches and end the session while it still owns
  the adapter. A closed adapter or a copy inherited by a fork cannot be reused.
- A verified caller may still use a fresh adapter without automatic binding.
  Once onboarding starts, incomplete or ambiguous onboarding prevents fallback
  to proofless writes. Discovery may be retried for the same owner. Loss of
  ownership during a dispatched mint prevents accepting its reply.
  Closing cannot retract an operation already handed to the transport.
- A governed child needs its own adapter and fresh onboarding. The parent's
  UUID may identify lineage only. No proof travels with that declaration.

Hermes trusts its lifecycle hook source to distinguish active sessions within
one registration. Missing or invalid session IDs skip governance while Hermes
continues processing. A `task_id` cannot select a session. If the host
identifies a session as its own parent or switches an active label between
parent and subagent, the registration disables that route for all callers.
Use a factory that returns a fresh adapter for each owner. Each registration
reserves the adapter before onboarding. It verifies the owner and closes the
local binding before attempting a best-effort presence release. Hooks during
retirement are ignored.
After reset or finalization, only a new `pre_llm_call` can reopen that label.
The host must keep foreground sessions distinct and finish old callbacks before
reusing a session ID.

Within each session, Hermes must supply a fresh host-controlled `turn_id` for
each turn, including background reviews. Only a successfully bound
`pre_llm_call` opens tool reporting for the exact session and turn. The IDs
correlate events locally and never establish caller proof. A fork that skips
turn hooks and has its own turn ID cannot contribute to the parent's counts,
gate, annotate or record an outcome. Do not register this binding if callers
can duplicate both IDs or open foreground turns under another caller's session.

There is one active foreground turn per session. A new turn supersedes the
previous one. A matching `post_llm_call` consumes its counters. A matching
`on_session_end` clears interrupted turns without releasing the session.
An untagged terminal cannot close an identified turn. An unmatched tool
callback has no governance effect and Hermes continues normally. This also
applies when turn IDs are absent, onboarding fails, or compaction changes
the session ID mid-turn. A completion can still report the turn under the
new session. Tools require a fresh turn start there. When Hermes confirms
compression, retire the old binding even when Core omitted its agent UUID.
In that case omit the lineage declaration.

Omit the three tool measurements when there is no identified start, onboarding
fails, or a matching tool arrives before the start hook finishes. Preserve
the turn check-in and any measured wall time. An observed turn with no tools
reports zero calls and errors. Hermes can temporarily skip start hooks after
a timeout. When no turn is active, an unseen foreground completion still
reports a check-in. The binding remembers the last 32 closed or replaced turn
IDs per session to discard delayed repeats. The host must order older events
and must never reuse a turn ID.

Hermes runs async adapter methods on a helper thread.
Any custom check must remain valid there.

The OpenAI proxy has a single observer for its own requests and never assigns
its proof to downstream agents. Stopping the worker retires its adapter.
Construct a fresh proxy with a new adapter and HTTP client for a new lifetime.

## Session lifecycle

Bindings SHOULD also wire these lifecycle events when the host exposes them:

| UNITARES call | Host hook | Purpose |
|---|---|---|
| `onboard` or `start_session` | session-start / first turn | Mint governance identity for the new agent session |
| `record_result` | opt-in post-tool-call | Report host-observed success/failure; associate a prediction ID when grading a prediction |
| `agent` / `use_tool` (when supported) | session finalize / reset (0.4.0+) | Release presence, then clear local session binding and failure state |

Hermes 0.3.x defaults to automatic turn reporting: one fresh identity for each active host session and one `sync_state` marker per completed turn. This is host observation, not ambient delivery: the returned verdict is not injected into the conversation. Tool gating, result annotations, and outcome reporting are disabled unless explicitly registered by a custom plugin. Default session close is local only in 0.3.x. Release 0.4.0 adds score-optional check-in handling (`assessor: "none"` and accepted replays), wall-clock hook timeouts, persisted lineage, optional server presence release, and locally counted numeric turn afferents. It onboards at the first turn after Hermes has supplied parent metadata; in-place compaction retains the identity. See the [Hermes setup guide](./README.md#hermes-agent) for the shipped behavior, disclosure, and hook declarations.

### Attribution and runtime currency

Before minting a Hermes session identity, a nonempty actual model supplied by the hook becomes `model_type`; the harness remains separately labelled `Hermes Agent`. Without a model observation the binding uses the explicit `unknown-model` fallback, not an invented model/provider. Startup hook metadata must survive until first-turn onboarding so lineage is not lost.

Persisted UUID mappings are ancestry hints only. They do not authorize current writes or contribution sign-off; explicit credit requires a verified proof-bearing binding for the contributing episode. Automatic host observations do not establish agent-authored evidence or a signature.

The optional `unitares_host_adapter.hermes_audit` command compares installed Git state with an explicitly trusted upstream and probes fresh-load source resolution under the Hermes interpreter. It is read-only and identity-neutral: drift and unavailable evidence return nonzero, and no update or acknowledgement occurs. It does not inspect already-running interpreter memory or replace a live lifecycle test. Runtime currency and server-guide currency are independent checks. See the [audit and attribution guide](./README.md#check-installed-runtime-drift).

## Non-goals

This spec does NOT:

- Define how UNITARES internally computes EISV, verdicts, coherence, or calibration. That is the governance MCP's contract, documented elsewhere.
- Prescribe a wire protocol beyond MCP. Hosts MUST use MCP to reach the UNITARES governance server.
- Require any host to implement all three modes. Explicit-only is a valid implementation.
- Cover multi-agent coordination, dialectic sessions, or knowledge-graph contribution. Those are orthogonal MCP tools on the governance server.

## Versioning

This spec follows semver at the protocol level:

- **MAJOR:** breaking changes to delivery mode names, block-directive shape, or verdict semantics.
- **MINOR:** new optional delivery modes or lifecycle hooks.
- **PATCH:** documentation and clarification.

Bindings SHOULD pin to a MAJOR version of the spec.

## Reference implementations

- `unitares_host_adapter.bindings.hermes` — Hermes Agent lifecycle binding, loaded by a thin Hermes user plugin.
- `unitares_host_adapter.bindings.openai_proxy` — transport-level binding for OpenAI-compatible clients (`uhaa-proxy`).

Claude Code and Codex lifecycle hooks are provided by the separate [`unitares-governance`](https://github.com/cirwel/unitares-governance-plugin) plugin; any MCP-capable host can use explicit mode with no binding.
