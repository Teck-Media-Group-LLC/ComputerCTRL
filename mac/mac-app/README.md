# ComputerCTRL macOS host

Run the commands below from the repository’s `mac/` folder (`cd mac` from
the repository root).

`ComputerCTRL.app` is the signed-app-ready, menu-bar host for the macOS
backend. It—not Python, Terminal or another agent—owns Screen Recording,
Accessibility, input-posting, and emergency-hotkey permissions.

The host publishes an authenticated Unix socket and private handshake at:

```text
~/Library/Application Support/ComputerCTRL/host.sock
~/Library/Application Support/ComputerCTRL/broker.json
```

Each MCP process remains a thin stdio adapter. On macOS it connects through
this host, acquires one exclusive desktop-control lease, and releases the lease
with `computer_end_session`. The host rejects mutation calls from other
sessions and expires a lease after five idle minutes or when its MCP process
dies. Ownership is matched on both session ID and client PID; graceful client
shutdown releases it immediately. The PID is checked against macOS
`LOCAL_PEERPID` (or its verified direct parent for an MCP Python worker), so a
client cannot select another live process merely by changing its JSON.

The compact MCP and provider-native adapters can send up to 20 standard
computer actions through one `computerActions` RPC. Batches stop on their first
failure, and every mutation still passes the lease, pause, per-application
approval, bounds, and duration gates inside this app.

The host also exposes Apple Vision OCR for screenshots created by the owning
user. macOS semantic/OCR grounding therefore needs no Tesseract installation;
ImageMagick remains optional for drawing numbered overlay PNGs.

## Computer Use-style API

`computerctrl-computer-use.mjs` is the preferred local code-harness interface.
It mirrors the high-level shape used by desktop Computer Use runtimes:

```js
import { ComputerCtrlComputerUse } from "./computerctrl-computer-use.mjs";

const computer = new ComputerCtrlComputerUse();
const apps = await computer.list_apps();
let state = await computer.get_app_state({ app: "Calculator" });
await computer.click({ app: "Calculator", element_index: 6 });
state = await computer.get_app_state({ app: "Calculator" });
await computer.close();
```

Supported methods are `list_apps`, `get_app_state`, `click`, `drag`,
`type_text`, `set_value`, `select_text`, `press_key`, `scroll`, and
`perform_secondary_action`. `get_learning_state` returns privacy-safe adaptive
strategy totals. `get_app_state` includes editable values by default without
using those mutable values as element identity; pass `{ includeValues: false }`
to omit them. Every mutation names its target app, revalidates a
fresh element snapshot when `element_index` is used, activates and rechecks the
target before input, and still passes the exclusive lease plus per-app native
approval. Smooth visible pointer travel is the default; construct with
`{ movement: "instant" }` only for calibration or latency benchmarks.

## Adaptive recovery

ComputerCTRL 0.9 adds bounded self-healing for inconsistent Accessibility
implementations:

- A stale accessibility path is rebound only when role, semantic name, frame,
  and exposed actions identify one unambiguous live element. Otherwise the
  action still fails closed and asks the agent to re-observe.
- `set_value` verifies exact readback. When a direct AX write fails or is
  silently ignored, editable elements use a focused, element-scoped selection
  plus paced typing and verify the final value.
- Strategy outcomes are remembered per bundle identifier, role, action, and
  built-in strategy. A deterministic first-use failure demotes that strategy;
  it is probed again after 24 hours so application updates can recover it.
- Learned profiles contain counts, latency, recovery totals, and bounded error
  codes only. UI labels, field values, screenshots, and typed text are never
  persisted. Use **Clear learned app behavior** in the menu bar to reset them.

The default six-tool MCP surface remains compact. This API is the richer
code-execution harness; MCP and the Responses adapter continue to reuse the
same privileged host rather than duplicating macOS permissions.

## First-run setup

When any required grant is missing, the app opens a setup window with live
status for Screen & System Audio Recording, Accessibility, and Input
Monitoring. Each row links to the corresponding System Settings pane. The
window can request the native prompts, rechecks status once per second, and can
restart the same bundle after switches change. It remains available as
**Permission setup…** in the menu-bar menu after onboarding.

## Development

```bash
./mac-app/run-app.sh
```

This runs the executable through Swift Package Manager. It is useful for RPC
development, but macOS permissions granted to a development binary may be
invalidated when that binary is rebuilt.

## Build the app bundle

```bash
./mac-app/package-app.sh
open ./mac-app/ComputerCTRL.app
```

For a stable local code identity, sign with an available Apple Development or
Developer ID identity:

```bash
COMPUTERCTRL_SIGN_IDENTITY="Apple Development: you@example.com (TEAMID)" \
  ./mac-app/package-app.sh /Applications/ComputerCTRL.app
```

The bundle embeds the MCP/Python compatibility layer under
`Contents/Resources/computerctrl`. Configure an MCP client to launch:

```text
/Applications/ComputerCTRL.app/Contents/Resources/computerctrl/computerctrl-mcp.mjs
```

Local builds are ad-hoc signed unless `COMPUTERCTRL_SIGN_IDENTITY` is set. Stable
public distribution still requires a Developer ID Application signature and
Apple notarization; do those without changing the bundle
identifier (`com.teckmediagroup.computerctrl`) so TCC grants remain attached to
one code identity.

Packaging uses a verified staging bundle and an atomic same-filesystem move.
When the destination already exists, the prior bundle is preserved at the
printed `.previous.<timestamp>.<pid>` path. A failed build never deletes the
last working app.

## Safety behavior

- Screen Recording, Accessibility, event posting, and Input Monitoring are
  requested only by the app.
- The first mutation targeting an application opens a native human approval
  dialog: Allow Once, Always Allow, or Deny.
- The menu-bar setting **Allow control of any app** skips those prompts when
  the user explicitly enables it. It is off by default; macOS Screen Recording
  and Accessibility grants still apply.
- Always-allowed apps can be cleared from the menu.
- Only one agent session may control the desktop at a time.
- Press **Command-Shift-Option-C** to pause all app-mediated input.
- In-progress waits, pointer paths, drags, scrolls, keys, and text stop promptly
  and release any held input state.
- Only the menu-bar app can resume after a pause.
- The socket and handshake are user-only (`0600`) beneath a `0700` directory.
- Standard action batches are capped at 20 and cannot invoke shell commands or
  arbitrary code.

No root helper or system daemon is used. ComputerCTRL must run inside the
logged-in user’s GUI session.
