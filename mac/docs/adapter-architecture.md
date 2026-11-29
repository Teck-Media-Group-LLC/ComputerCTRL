# Adapter architecture

ComputerCTRL keeps macOS privileges and policy independent from any one agent
protocol:

```text
MCP agent ───────────────> compact/full MCP adapter ─┐
OpenAI computer_call ────> native action adapter ────┼─> Python grounding/CLI
local tests/app code ────> provider-neutral adapter ─┘          │
                                                               │ authenticated UDS
                                                               v
                                                       ComputerCTRL.app
```

`ComputerCTRL.app` is the only production macOS actuator. It owns the stable
TCC identity, app approval UI, exclusive lease, emergency pause, capture,
Accessibility, and Quartz input. Adapters cannot bypass those checks.

## Surfaces

- **Compact MCP (default):** six tools optimized for observe → batch → verify.
- **Full MCP:** original granular surface for compatibility and debugging.
- **Hybrid MCP:** both surfaces for clients with dynamic tool selection.
- **Provider-native actions:** translates the OpenAI Responses API `computer`
  action array into the same actuator and returns an original-detail PNG.
- **BrowserCTRL:** remains preferred for browser DOM/extension work; pixels are
  the fallback rather than the first choice.

MCP is deliberately not used for privileged internal IPC or frame streaming.
The authenticated Unix socket is the local command boundary; a future XPC
transport can replace it without changing the adapters. High-rate frames should
use a native shared-memory/IOSurface path if measurements justify one.

## Efficiency and accuracy

The app executes a standard action batch in one RPC and stops at the first
error. Semantic actions (`tap`, `fill`, and window targeting) retain the richer
grounding path. Agents should batch only deterministic steps and re-observe at
UI transitions or uncertainty boundaries.

Every local call reports elapsed time, payload/image size, schema estimates,
errors, and verification outcomes. The OpenAI loop separately records exact
API response usage. Compare adapters with `tools/benchmark-adapters.mjs`, then
use live representative tasks to measure model success, recovery, turns, and
policy behavior.

The socket accepts independent clients concurrently but executes native
handlers serially. Five-second socket deadlines, a 32-client ceiling, bounded
8 MiB responses, structured saturation errors, and stale-handshake relaunch
prevent one broken adapter from wedging the desktop host. Ownership is bound to
session ID plus client PID, and graceful adapter shutdown releases it.

The native host also keeps a privacy-safe adaptive capability profile. It is
keyed only by application bundle identifier, accessibility role, action family,
and built-in strategy. Verified successes, failures, recoveries, bounded error
codes, and latency EWMA influence future strategy order. No UI content is part
of the key or stored metric. Recovery remains fail-closed: stale elements must
match one unique semantic fingerprint, and text replacement must pass exact
post-action readback. Editable values are kept separate from stable element
identity, which avoids invalidating a snapshot merely because typing succeeded.
Native snapshots (64 sessions/15 minutes), learned profiles (256/90 days),
JavaScript state hashes (64), and screenshot artifacts (32 per harness/256
default-directory total) are all bounded.

The OpenAI action names and screenshot loop follow the official
[Computer use guide](https://developers.openai.com/api/docs/guides/tools-computer-use).

## Confirmation and secrets

Typed values are carried only in private process memory, a temporary `0600`
action plan, and the authenticated request. The temporary plan is deleted in a
`finally` block. Results, previews, traces, and metric logs report character
counts rather than values.

The provider CLI requires interactive approval for actionable batches by
default. `--yes` is an explicit operator override, not a general safety bypass;
the app's per-application approval, lease, and emergency stop remain active.
