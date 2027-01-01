# UNITARES for Hermes

**Created:** April 24, 2026
**Last Updated:** December 28, 2026
**Status:** v0.4.0 release

---

Host integrations for [UNITARES](https://github.com/cirwel/unitares), self-hosted accountability infrastructure for long-running AI agents.

UNITARES connects process identities, claims, evidence, reviews, and outcomes in an operator-owned record that survives restarts, context loss, and handoffs. This package connects **Hermes Agent** and **OpenAI-compatible clients** to that server through lifecycle hooks or a [request proxy](#openai-compatible-clients--ollama-open-webui-cursor-governance-proxy).

The default Hermes plugin creates an identity for each active session and reports completed turns. Selected findings, evidence, reviews, and outcomes require explicit agent calls or additional integration. The server provides those capabilities; installing the adapter does not automatically capture them or reconstruct earlier work.

Start with the [Hermes setup](#hermes-agent) below. For the broader product and evidence behind its claims, see the [UNITARES README](https://github.com/cirwel/unitares#readme) and [evidence and limits](https://github.com/cirwel/unitares/blob/master/docs/EVIDENCE_AND_LIMITS.md).

## Hermes Agent

Coming from the [Hermes plugin catalog](https://hermes-agent.nousresearch.com/docs/plugins/unitares)? Start here. The catalog installs a reviewed commit; a direct repository install can contain newer, unreleased behavior.

| Installation source | Version and behavior |
|---|---|
| [Catalog entry](https://github.com/NousResearch/hermes-agent/blob/main/plugin-catalog/unitares.yaml) | Pinned to a reviewed commit (upgrading from **0.3.3** to **0.4.0**). |
| This repository's `master` | **0.4.0**: adds score-optional check-in receipts (`assessor: "none"` and accepted replays), wall-clock hook timeouts, lineage links, numeric turn observations, and best-effort presence release. See [what 0.4.0 sends](#what-040-adds-over-033). |

The catalog page renders the README from its pinned commit. Editing this repository's README does not update that page or change what existing catalog installs run.

### Install and enable

You need **Hermes Agent 0.21.0 or later** and a reachable UNITARES Streamable HTTP MCP server. The plugin does not start a server for you. If you need one, follow the [UNITARES install](https://github.com/cirwel/unitares#install) (`uvx unitares` on your own machine, or Docker); its default local endpoint is `http://127.0.0.1:8767/mcp/`.

**Catalog version 0.3.3 requires check-in scoring enabled on the server.** On any server where check-in scores are turned off (`check_in_scores = false` in `uvx unitares`'s `settings.toml`, or `UNITARES_CHECKIN_ASSESSOR=none` such as `docker-compose.core.yml`), version 0.3.3 mistakes the unassessed reply for a failure and stops reporting after three turns. Keep `check_in_scores = true` (the current `uvx unitares` default) when running 0.3.3, or install from `master` where unassessed receipts are treated as successful check-ins.

Install the reviewed version from the catalog UI or CLI:

```bash
hermes plugins install unitares
```

When prompted, set `UNITARES_MCP_URL` to **your server's** endpoint, including `/mcp/` and its trailing slash. Accept the package dependency installation when Hermes asks; it builds this library and installs `mcp` and `httpx` into the Hermes environment. A separate `pip install` is unnecessary for the directory plugin.

If you skipped configuration, set these values in your active Hermes profile's `.env` file (normally `~/.hermes/.env`):

```dotenv
UNITARES_MCP_URL=http://127.0.0.1:8767/mcp/
# Only needed when your server requires a token:
# UNITARES_BEARER=your-server-token
```

There is no default server. Hermes checks the required URL before loading the plugin; the library also refuses to send anything while it is unset. The default loopback Docker server needs no bearer token. For a protected server, use a token accepted by its `UNITARES_MCP_BEARER_TOKENS` setting.

Enable the plugin if you did not enable it during installation, then check its status:

```bash
hermes plugins enable unitares
hermes plugins list
```

The plugin name is **`unitares`**, even though the repository and Python package are named `unitares-host-adapter`. Restart your Hermes CLI process after enabling it. If you use the gateway, run `hermes gateway restart`.

For direct installation from the repository, `hermes plugins install cirwel/unitares-host-adapter` installs `master`. Check the installed version with `hermes plugins list` before comparing behavior.

For a server on another machine or in another container, `127.0.0.1` refers to the machine/container running Hermes. Use an address Hermes can reach and configure the server's allowed hosts and authentication as described in the [MCP client guide](https://github.com/cirwel/unitares/blob/master/docs/integration/MCP_CLIENTS.md).

### Verify it is working

Start a Hermes conversation and complete one assistant turn. On your UNITARES dashboard, look for an identity labelled `Hermes Agent` and check-in activity after the completed turn. In version **0.3.3**, onboarding can happen on session start or lazily at the first turn. In **0.4.0**, it waits for the first turn so Hermes can supply lineage; merely opening a session creates no server identity. Both versions reuse the binding for later turns while that session remains active in the same process.

Installing this plugin does not add agent-callable tools or a chat command. It reports automatically; a successful install alone does not prove the server is reachable.

### What the catalog plugin sends (0.3.3)

| Event | Sent to your configured UNITARES server |
|---|---|
| New active session | A fresh identity request with label `Hermes Agent`, model type `hermes-agent`, and a client hint containing the Hermes platform and model name. |
| Completed assistant turn | The fixed marker `Hermes assistant turn completed`, fixed complexity `0.2`, and metadata identifying the report as a host observation (`substrate_interpretation`). The server-issued session binding accompanies the check-in. |
| Session finalize or reset | Local adapter state is cleared; this version sends no server-side close or presence-release call. |

Default hooks send **no user, assistant, or tool text, tool names, arguments, or results**. Version 0.3.3 sends no tool counts or duration measurements. Per-tool outcomes remain opt-in. These automatic markers describe host activity; they are not agent-authored reflections or independent evidence that a task succeeded.

Version 0.3.3 has no persisted session-to-identity mapping or lineage declaration. A new process onboards a fresh identity even if it resumes an earlier Hermes conversation.

### What 0.4.0 adds over 0.3.3

Release **0.4.0** adds the following behavior:

- **Deferred onboarding:** `on_session_start` does not mint an identity. The first turn binds the session after Hermes has supplied its parent information.
- **Actual model attribution:** before onboarding, a nonempty model name supplied by the Hermes hook becomes UNITARES `model_type`. `Hermes Agent` remains the harness label, not the model. Missing model data uses the explicit `unknown-model` fallback; the adapter does not guess a model or provider.
- **Lineage:** when a parent UUID is known, new identities declare `subagent`, `compaction`, or `explicit` lineage. A mapped session resumed in a new process becomes an explicit successor. In-place compaction keeps the current binding; unknown parents do not produce invented lineage.
- **Local continuity hints:** up to 200 Hermes session IDs, their UNITARES UUIDs, and timestamps are retained in `<HERMES_HOME>/plugin-data/unitares/sessions.json`. No `client_session_id` or proof tokens are persisted. This records ancestry; it does not let a new process act as the predecessor.
- **Numeric observations:** received tool callbacks are counted locally. Turn reports include tool-call and error counts, accumulated tool duration, and elapsed time since the turn-start hook, in milliseconds when available. Counting makes no network call and sends no tool text.
- **Presence release:** finalize/reset attempts to release server presence when supported, then drops the in-memory binding. The lineage map remains for a later successor.
- **Servers that do not score check-ins:** a check-in recorded without a policy action (`assessor: "none"` or an accepted idempotent replay) counts as a success, so reporting continues. No action is invented for it.
- **Wall-clock hook timeout bound:** synchronous hooks run inside a helper thread bounded by both cooperative cancellation and a wall-clock 30-second timeout so a stalled server cannot hold a turn.

If the lineage map is missing, unreadable, or its parent entry has been dropped from the bounded history, work continues with a fresh identity. Automated coverage lives in [continuity tests](tests/test_hermes_continuity.py) and [score-optional conformance tests](tests/test_score_optional_conformance.py).

### Failures and policy actions

In both versions, policy actions are recorded on the server, but the default plugin does not show them to the agent or enforce them. Hook failures are fail-open: Hermes continues after a governance error. The hooks are synchronous, so a slow or unreachable server can still delay a turn. Transport defaults are 10 seconds for connection and 30 seconds for each tool operation; discovery and onboarding may require multiple operations, so these are not a single deadline for the whole hook. After three consecutive failed guarded operations, the adapter stops retrying for that session until finalize/reset clears its failure state.

### Troubleshooting

Check `hermes plugins list` and warnings in your active profile's `logs/` directory (normally `~/.hermes/logs/errors.log`).

| Symptom | What to check |
|---|---|
| Plugin installed but inactive | Enable `unitares`, accept dependency installation, and restart the CLI or gateway. |
| Missing `UNITARES_MCP_URL` | Set it in the active profile's `.env`; restart Hermes so the process sees the change. There is no fallback endpoint. |
| No identity or check-ins | Complete a turn, check the URL and server availability, and inspect hook warnings. Confirm the dashboard is connected to the same server. |
| HTTP 421 / refused Host | Add the hostname and port used in the client URL to the **server's** `UNITARES_MCP_ALLOWED_HOSTS`, then restart the server. Version 0.3.2 names this setting in its warning; older catalog pins may only log an exception type. |
| Authentication failure | Set `UNITARES_BEARER` to a token accepted by your server and restart Hermes. |
| Reports stop after three turns when check-in scores are off | Version 0.3.3 needs `check_in_scores = true` (`UNITARES_CHECKIN_ASSESSOR=eisv`). Update to `master` or enable scores; see [Install and enable](#install-and-enable). |
| Hook warnings followed by silence | Three consecutive failures open the session's circuit breaker. Fix the cause, then reset the session or restart Hermes. |
| Public tool contract incompatibility | The server must advertise `sync_state` and either `onboard` or `start_session`. Check the server version and advertised tool configuration. |
| No lineage or numeric turn observations | Check the installed version. Version 0.3.3 does not include the 0.4.0 continuity features. |

### Let the agent call UNITARES tools

Automatic lifecycle reporting and direct MCP access are independent. If you want the agent to inspect state, write findings, or request reviews itself, also add your server to Hermes's MCP configuration:

```yaml
# ~/.hermes/config.yaml (use your active profile's config)
mcp_servers:
  unitares:
    url: http://127.0.0.1:8767/mcp/
    tools:
      resources: false
      prompts: false
```

This example is for the default local server without authentication. For bearer headers and remote servers, use the [MCP client guide](https://github.com/cirwel/unitares/blob/master/docs/integration/MCP_CLIENTS.md). Restart Hermes after changing the configuration. Direct MCP access makes tools available; the agent decides when to call them.

### Check installed runtime drift

Connectivity, a version label, and current server guidance do not establish which adapter Hermes loads. To audit an installed plugin without minting an identity or changing the installation, run:

```bash
HERMES_PYTHON="$HOME/.hermes/hermes-agent/venv/bin/python"
PLUGIN_DIR="$HOME/.hermes/plugins/unitares"
"$HERMES_PYTHON" "$PLUGIN_DIR/src/unitares_host_adapter/hermes_audit.py" \
  --plugin-dir "$PLUGIN_DIR" --python "$HERMES_PYTHON"
```

Adjust both paths for your actual installation and active profile. The script is absent from older pins; that absence is not a healthy audit. It emits JSON and exits **0** for verified alignment, **1** for drift, or **2** when evidence is unavailable. It checks a clean installed Git checkout against the canonical upstream `refs/heads/master` and probes package/source resolution under the selected interpreter. For deliberate pinning, select an exact reviewed ref with `--upstream-ref refs/tags/<tag>`; use `--upstream-url` only for an explicitly trusted repository. The installed origin is not authoritative: it can point to a stale local clone.

The import probe preserves the plugin entrypoint's import-first, bundled-`src` fallback order, so a different site-packages installation is reported rather than hidden. This is a **fresh-load source audit**, not inspection of already-running Python memory, server reachability, or lifecycle success. Restart the CLI/gateway after an upgrade and exercise a real turn separately. The audit never updates, acknowledges drift, or writes UNITARES state. Network/Git/runtime failures remain unknown, not green.

For monitoring, schedule this command in your existing watchdog rather than adding another background agent. Keep runtime drift independent of server-guide drift; an unavailable server must not suppress runtime warnings. Forward sanitized status/issue codes instead of arbitrary subprocess output, deduplicate unchanged alerts, and require operator review before changing pins or acknowledging guide changes. The package does not install a scheduler automatically.

### Model and UUID contribution credit

Automatic host observations are not an agent signature. Model, provider, harness, and contributing UNITARES UUID are separate fields. Direct MCP access may have a different binding from the lifecycle hook. The UUID in `plugin-data/unitares/sessions.json` is an ancestry hint, not authority to sign or write as that identity.

For intentional contribution credit, first verify the current episode through its proof-bearing MCP binding and read back that exact episode. Then use the repository's contribution policy; an optional explicit trailer convention is `Agent-Model`, `Agent-UUID`, `Agent-Harness`, and `Agent-Provider`. Never infer a provider, claim a missing model, copy a background-agent or cached UUID, or persist proof tokens. These trailers document provenance; they do not create GitHub account co-authorship or a DCO `Signed-off-by`. This adapter does not automatically sign commits or PRs.

### Advanced: manual binding and per-tool modes

The example below targets this checkout. Published **0.4.0** lacks the foreground turn filter described below. For a custom Hermes plugin, install this checkout into the Python environment Hermes uses:

```bash
python3 -m pip install .
```

Create a plugin that delegates to the binding. Use this as an alternative to the repository plugin so you do not register duplicate lifecycle hooks:

```yaml
# ~/.hermes/plugins/unitares/plugin.yaml
manifest_version: 1
name: unitares
kind: standalone
version: 0.4.0
description: UNITARES governance lifecycle adapter for Hermes
provides_hooks:
  - pre_llm_call
  - post_llm_call
  - post_tool_call
  - on_session_start
  - on_session_end
  - on_session_finalize
  - on_session_reset
```

```python
# ~/.hermes/plugins/unitares/__init__.py
from unitares_host_adapter.bindings.hermes import register as register_unitares

def register(ctx):
    register_unitares(ctx)
```

Set `UNITARES_MCP_URL` and optional `UNITARES_BEARER` as above, enable `unitares`, and restart Hermes.

Per-tool modes require explicit registration **and matching hook declarations** in the custom plugin manifest:

| Registration option | Add to `provides_hooks` | Behavior |
|---|---|---|
| `enable_gate=True` | `pre_tool_call` | Ask governance before a tool call; block on a blocking policy action (`pause` or `reject`). Errors remain fail-open. On a server that does not score check-ins, nothing is blocked, and one warning in the log says so. |
| `enable_ambient=True` | `transform_tool_result` | Append governance annotations to tool results the agent sees. |
| `enable_outcomes=True` | `post_tool_call` | Send tool success/failure observations. |

For example, after ensuring all three hooks are declared in the manifest (`post_tool_call` is already present above):

```python
register_unitares(ctx, enable_gate=True, enable_ambient=True, enable_outcomes=True)
```

The default privacy disclosure above applies to light mode. Per-tool modes send additional context: gate and ambient check-ins include tool names and argument previews; outcomes include tool names and status/error metadata. Review these modes before enabling them for your workload.

## Other hosts

### Claude Code and Codex

Use [UNITARES for Claude Code and Codex](https://github.com/cirwel/unitares-governance-plugin#install)
for those hosts' installation steps, hooks, and skills. This adapter does not
install their IDE hooks; its `uhaa` CLI exposes `--version`, `spec`,
`t3-collector`, and `mcp-shim`.

### T3 Code (passive external-signal collector)

For multi-provider sessions under T3 Code (Codex, Antigravity, Cursor, Claude)
without inline IDE hooks, run the read-only out-of-band outcome collector
(`uhaa-t3-collector`, stdlib-only, no extra dependencies):

```bash
UNITARES_MCP_URL=http://127.0.0.1:8767/mcp/ \
UNITARES_OPERATOR_TOKEN=your-operator-token \
uhaa-t3-collector --daemon
```

The collector opens T3 Code's SQLite store (`~/.t3/userdata/statev2.sqlite`)
strictly read-only (`mode=ro`, `PRAGMA query_only=ON`), onboards its own
`t3_code_harness` identity, and posts terminal run and `app_owned` delegation
metadata to `POST /v1/harness/outcome` with
`verification_source="external_signal"`. It sends only status, provider/model,
IDs, and duration metadata — never prompts, message text, file paths, tool
arguments, or fabricated confidence values. Cursor and identity state default
to `~/.local/state/unitares/t3-collector/`. Use `--dry-run --once --backfill 50`
to inspect normalized events locally without contacting a server.

### Hookless MCP clients (session-binding shim)

Use the shim for **one client process acting as one agent** against a stateless
UNITARES `/mcp/` endpoint. Start a fresh shim for each owner. Never share a
shim, a fixed session ID, or a `--session-file` across independent agents.
For example, if Cursor routes multiple agents through one MCP endpoint, use
direct MCP with explicit caller proof instead.

```bash
python3 -m pip install "unitares-host-adapter[proxy] @ git+https://github.com/cirwel/unitares-host-adapter"
env -u UNITARES_SESSION_ID UNITARES_MCP_URL=http://127.0.0.1:8767/mcp/ uhaa-mcp-shim
```

Point that client at `http://127.0.0.1:8768/mcp/`. The shim adds its own
`X-Session-ID` only when missing, preserves `Mcp-Session-Id`, and can fill a
missing `Authorization` header from `UNITARES_BEARER`. It forwards Streamable
HTTP and SSE responses without inspecting or changing tool arguments.

**If both session headers are present**, strict Core gives `Mcp-Session-Id`
precedence over `X-Session-ID`. A shared connection cannot establish who is
calling, so `record_result` can return `identity_required` even after successful
onboarding. Keep the transport headers intact. Each caller must pass the
`client_session_id` returned by its own `start_session(force_new=true)` as a
tool argument on subsequent gated calls. A host that cannot pass this argument
cannot rely on the shim alone for those calls.

### Any MCP-capable host (explicit-only fallback)

Add your UNITARES server's MCP endpoint (for example `http://127.0.0.1:8767/mcp/`) to your host's MCP config. No adapter needed for explicit mode; install this package only if you want ambient or gated delivery.

Direct MCP access lets the agent publish selected findings and evidence, inspect its working state, request reviews, and record outcomes. The agent decides when to call these tools. Automatic lifecycle reporting requires a host binding or the proxy below.

### OpenAI-compatible clients — Ollama, Open WebUI, Cursor (governance proxy)

For clients that speak the OpenAI-compatible chat-completions protocol but expose no lifecycle hooks, run the governance proxy in front of the model server and point the client's base URL at it. This example pins the same **0.3.3** source revision as the reviewed Hermes catalog entry:

```bash
python3 -m pip install "unitares-host-adapter[proxy] @ git+https://github.com/cirwel/unitares-host-adapter@bf534cf031593f785b6022f0edf0fc594c2aa912"
UNITARES_MCP_URL=http://127.0.0.1:8767/mcp/ \
UNITARES_PROXY_UPSTREAM=http://localhost:11434 \
uhaa-proxy            # listens on http://127.0.0.1:11435  -> point your client at /v1
```

The proxy uses one UNITARES identity for the proxy process. It reports requests to **`/v1/chat/completions`**; other routes pass through without check-ins. Reports contain the requested model name and message count, rather than conversation text. Multiple clients sharing a proxy also share that identity, so this does not identify each client or agent process separately.

The default `UNITARES_PROXY_MODE=observe` submits a check-in after the response without blocking the model request. In `enforce` mode, the proxy checks policy before forwarding and returns a refusal when the server reports a blocking action. Both modes are **fail-open** on governance errors. The proxy can gate model requests; it cannot intercept tools that the client later executes. Use a host's pre-tool hook for tool-call gating.

Set `UNITARES_BEARER` if the governance server requires authentication. The model request, including conversation text, is forwarded to `UNITARES_PROXY_UPSTREAM`; the smaller model-name/message-count summary is what goes to UNITARES. If the proxy cannot onboard at startup, it forwards requests without governance for that process lifetime; restart it after restoring server access.

These reports make runtime activity visible to the operator. They do not establish task correctness, preserve selected evidence, or record reviews and outcomes automatically.

## Library delivery modes

### Choosing who can use a binding

**Migration for direct Python clients.** A plain `UnitaresAdapter(transport)`
now refuses governance calls. If your host gives each live caller a private
channel that no other agent can reach, create a fresh adapter on that channel
and retire it when the caller exits.

```python
adapter = UnitaresAdapter.for_exclusive_owner(transport)
await adapter.on_session_start(host_session_id)
try:
    await adapter.checkin("turn completed")
finally:
    await adapter.on_session_end(host_session_id)
```

If a host shares a worker, keep each adapter in the trusted host and supply
`UnitaresAdapter(transport, owns_execution=check_owner)` for each live caller.
The host's synchronous `check_owner()` must verify the caller of **this call**
against the owner of that adapter. Only a literal `True` authorizes use.
See [the ownership contract](SPEC.md#caller-ownership) for the checks required.

When a parent and its children look identical to the host, keep all protected
operations off that shared route, including the parent's calls. A separate
parent-only route can report the parent's assessment of a child's work.
The HTTP shim provides transport continuity only.

Hermes uses one adapter per foreground session. A background review can
reuse the parent's `session_id` while running a different turn and skipping
`pre_llm_call`. This checkout counts tools and runs optional gates, outcomes
and annotations only for the exact `session_id` and nonblank `turn_id` opened
by a successful foreground `pre_llm_call`. A tool callback cannot onboard.
Unmatched tools run unchanged, without a governance gate. Hosts without turn
IDs retain turn reporting but lose tool counts and per-tool governance.
Tool totals cover the callbacks Hermes delivers. The adapter omits them when
it observes a gap, such as a skipped start or a tool arriving during onboarding.
It cannot detect tools the host never reports.

Use this binding only when Hermes distinguishes foreground callers and gives
each turn a fresh ID. A `task_id` alone cannot select a session. If a fork
can duplicate both IDs, keep protected operations off that route. Conflicting
foreground parent and child roles disable the session for the registration.

The OpenAI proxy continues to report observations under its own process identity.

### Delivery options

| Mode | Who initiates | When it fires | Default depth |
|---|---|---|---|
| **Explicit** | Agent (via MCP tool call) | When the agent asks | `auto` |
| **Ambient** | Host (tool-result hook) | Every tool call | `lite` |
| **Gated** | Host (pre-tool-call hook) | Before any tool call | N/A (block or pass) |

These are library capabilities. The default Hermes plugin uses automatic turn reporting, with ambient, gated, and outcome hooks disabled. See [`SPEC.md`](./SPEC.md) for the delivery-surface contract.

## Repository map

| Path | Purpose |
|---|---|
| [`plugin.yaml`](./plugin.yaml), [`__init__.py`](./__init__.py) | Installable Hermes directory plugin and runtime entrypoint. |
| [`src/unitares_host_adapter/bindings/hermes.py`](./src/unitares_host_adapter/bindings/hermes.py) | Hermes lifecycle hooks and opt-in tool modes. |
| [`src/unitares_host_adapter/hermes_audit.py`](./src/unitares_host_adapter/hermes_audit.py) | Identity-neutral installed Git/source and fresh-import drift audit. |
| [`src/unitares_host_adapter/bindings/openai_proxy.py`](./src/unitares_host_adapter/bindings/openai_proxy.py) | OpenAI-compatible governance proxy. |
| [`src/unitares_host_adapter/bindings/mcp_session_shim.py`](./src/unitares_host_adapter/bindings/mcp_session_shim.py) | Local Streamable HTTP MCP `X-Session-ID` binding shim (`uhaa-mcp-shim`). |
| [`src/unitares_host_adapter/bindings/t3_collector.py`](./src/unitares_host_adapter/bindings/t3_collector.py) | Passive read-only T3 Code external-signal collector (`uhaa-t3-collector`). |
| [`SPEC.md`](./SPEC.md) | Host-agnostic delivery-surface specification. |
| [`tests/`](./tests/) | Core, transport, binding, and plugin contract tests. |

The [UNITARES server](https://github.com/cirwel/unitares) owns the durable record of identities, claims, evidence, governed reviews, and outcomes, and returns runtime policy actions at checkpoints. The separate [governance plugin](https://github.com/cirwel/unitares-governance-plugin) packages Claude/Codex hooks, skills, and guidance. This repository supplies host bindings and requires a server for governance operations.

## Status

**v0.4.0 — pre-1.0 release.** Signatures may change before 1.0.

Version 0.4.0 reads UNITARES `sync_state` decision envelopes (`action_summary` and `state_summary`), compact check-in receipts (`sync_state.receipt.v1`), score-optional receipts (`assessor: "none"` and accepted `idempotent_replay`), and older responses carrying a top-level `verdict` field. Opt-in gates respect the final policy action and typed `AGENT_PAUSED` refusals on later calls; an advisory cold-start pause deferred by policy does not block a tool. Guided decisions remain visible in ambient annotations. Contract fixtures were generated by UNITARES's actual envelope builder at commits [`f5cb44268`](https://github.com/cirwel/unitares/commit/f5cb44268e63247e31ec99ea7dca816e931a8e91) and [`0c12769c2`](https://github.com/cirwel/unitares/commit/0c12769c25918e483e8e81bc48639353b336bcf9), covering minimal, compact, standard, mirror, full, receipt, and score-optional responses.

Supported integrations:

| Integration | Available behavior |
|---|---|
| Hermes directory plugin | Session identity and automatic turn reporting. |
| Custom Hermes binding | Opt-in tool gating, annotations, and outcome observations. |
| OpenAI-compatible proxy | Chat-completion request reporting and optional request gating under one proxy identity. |
| T3 Code collector (`uhaa-t3-collector`) | Passive read-only external-signal outcome collection across T3 Code providers without inline hooks. |
| MCP session shim (`uhaa-mcp-shim`) | `X-Session-ID` injection for one caller on a stateless Streamable HTTP endpoint. |
| Direct MCP configuration | Agent-initiated access to server tools, independent of the adapter. |

Claude Code and Codex lifecycle hooks are provided by the separate [governance plugin](https://github.com/cirwel/unitares-governance-plugin). The Python package is installed from GitHub; it is not published on PyPI.

## License

Apache License 2.0. See [`LICENSE`](./LICENSE) and [`NOTICE`](./NOTICE).
