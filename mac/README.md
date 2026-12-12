# ComputerCTRL for macOS

Run the commands in this README from the `mac/` folder (`cd mac`
from the repository root). Paths below are relative to the macOS line.
For Linux installation, Wayland/wlroots backends, and packaging, see
[`../linux/README.md`](../linux/README.md).

An agent-drivable **OS computer-use harness** — the desktop analog of
BrowserCTRL. It gives an AI agent a clean
`see → act → verify` loop over a real display: screenshot the screen, ground the
UI into numbered targets, act on a target by name, and confirm the effect.

Where BrowserCTRL drives a browser through an extension, `computerctrl` drives the
whole desktop through the OS's own input/screenshot primitives.

## Why grounding, not raw pixels

Coordinate-blind clicking is the core failure mode of computer-use agents. The
current state of the art (UI-TARS, Agent-S2, OmniParser, OS-ATLAS) all converge
on the same answer: **hybrid grounding + set-of-marks** — combine the
accessibility tree (roles/names/coords) with OCR to fill the gaps, render both
as numbered boxes on the screenshot, and let the agent act on mark `#12` instead
of guessing a pixel. `computerctrl` implements exactly this.

## Backends

One CLI, backend selected by `COMPUTERCTRL_BACKEND` (auto-detected otherwise):

| backend   | screenshot                | input                          | consent |
|-----------|---------------------------|--------------------------------|---------|
| `x11`     | ImageMagick `import`      | `xdotool`                      | none    |
| `wayland` | XDG Screenshot portal     | XDG RemoteDesktop portal       | one dialog / session |
| `macos`   | `ComputerCTRL.app` / CoreGraphics | `ComputerCTRL.app` / `CGEventPost` | Screen Recording + Accessibility/Input Monitoring |

The Linux backends are **validated on real hardware**. `wayland` is the sanctioned
path for a modern desktop (GNOME/Fedora) and is fully working:

- **screenshot** — XDG Screenshot portal, silent after the first grant is stored
  (`portal_shot.py`, `interactive:false`).
- **input** — XDG RemoteDesktop portal (+ a ScreenCast stream for absolute
  pointer), driven by `wayland_input.py`, which runs as a **persistent daemon**
  holding one consented session over a Unix socket so a whole run costs a single
  consent dialog (GNOME won't grant a standing remote-input token by design).
  Keyboard uses **XKB keysyms** — layout-independent, so it survives keyboard/
  layout changes and types any unicode (evdev keycodes are the auto-fallback).
- **grounding** — OCR (tesseract) + the **AT-SPI accessibility tree** (named,
  role-typed elements); `tap` invokes an interactive element's own a11y action
  when available (immune to overlap/scroll/drift), else clicks its coordinates.

Proven end-to-end on real Fedora: opened Firefox and searched Google, browsed
files, and navigated the tool's own GitHub repo — all via the portals, no X11.
Linux release services are maintained in `../linux/systemd/`.

The macOS backend uses a hybrid architecture modeled after BrowserCTRL. Every
agent gets a thin stdio MCP adapter; adapters connect through a private,
authenticated Unix socket to one menu-bar `ComputerCTRL.app`. The app owns the
stable TCC identity, exclusive control lease, application approvals, screen
capture, `AXUIElement`, `CGEventPost`, and emergency stop. Python keeps the
cross-platform OCR/set-of-marks layer. A direct ctypes transport remains only
as an explicit development fallback (`COMPUTERCTRL_MACOS_TRANSPORT=direct`).
See [`mac-app/README.md`](mac-app/README.md) and
[`docs/macos-host-protocol.md`](docs/macos-host-protocol.md).

## Commands

```
# observe
screenshot <out.png> [--grid]     raw screenshot (+ optional coordinate grid)
scan [out.png] [--diff] [--grid] [--icons]
                                  set-of-marks: numbered boxes + cached marks. --icons adds
                                  vision region proposals for icon-only buttons (green boxes)
grid <out.png> [--major N]        screenshot with a labeled coordinate grid
find <text>                       marks whose text matches
wait_for <text> [--timeout N]     poll scan until text appears (replaces blind sleeps)
windows                           managed windows with geometry
describe <x> <y>                  which window is under a point

# verify / playback
tap <n|text> --expect "<text>"    click, then confirm the expected text appeared; retry a missed click
play <file> [--no-loop]           play a video/image on the desktop (ffplay) to SEE the result

# correlation
COMPUTERCTRL_TRACE=<f.jsonl> ...  stamp every command with epoch-ms + monotonic
timeline <trace.jsonl> [--har f.har] [--actions f.json]
                                  merge actions + screenshots + browser network onto ONE
                                  epoch-sorted timeline (dt_ms per event)

# act (by grounded target — no hardcoded pixels)
tap <n|text> [--double]           click mark #N, or text (with sub-word interpolation)
fill <label> <text>               anchor-relative form fill (click below the label, type)

# act (by coordinate — low level)
move/click/drag/moverel/scroll/type/key/size

# act (batch — high-throughput painting/drawing)
strokes <plan.json> <ox> <oy> [--colors i,j]
    Executes a paint-by-strokes plan (per-palette-color RLE runs in canvas
    coords) as chained xdotool invocations — hundreds of real mouse strokes per
    process (~30/s with synced moves). Used for faithful image recreation
    through a paint app's GUI: quantize a reference to a palette, load the
    palette via the app's own dialog, then execute tens of thousands of strokes.

# window management
activate/movewin/sizewin/closewin <ref>    # ref = id | title substring | WM_CLASS
```

## MCP adapter

`computerctrl-mcp.mjs` is the bounded stdio adapter for agent runtimes. It
keeps ComputerCTRL authoritative for screenshots, grounding, and input while
adding typed tool schemas, per-session artifacts, time/output limits, native
PNG results, and sensitive-input redaction.

Install the CLI, MCP adapter, and optional provider loop for the current user:

```bash
mkdir -p ~/.local/bin
chmod +x computerctrl.py computerctrl-mcp.mjs computerctrl-openai.mjs
ln -sfn "$PWD/computerctrl.py" ~/.local/bin/computerctrl
ln -sfn "$PWD/computerctrl-mcp.mjs" ~/.local/bin/computerctrl-mcp
ln -sfn "$PWD/computerctrl-openai.mjs" ~/.local/bin/computerctrl-openai
```

The adapter exposes grounded operations such as `computer_scan`,
`computer_find`, and `computer_tap`; focused input helpers; passive capability
status; and explicit OS authorization. It intentionally has no arbitrary
shell/command tool.

The default `compact` profile publishes six tools: `computer_status`,
`computer_usage`, `computer_observe`, `computer_act`, `computer_wait`, and
`computer_session`. `computer_act` accepts up to 20 fail-closed actions and the
macOS host executes standard visual batches in one authenticated RPC. Existing
granular tools remain available for compatibility and debugging:

```bash
COMPUTERCTRL_MCP_PROFILE=compact computerctrl-mcp  # default, smallest schema
COMPUTERCTRL_MCP_PROFILE=full computerctrl-mcp     # original granular surface
COMPUTERCTRL_MCP_PROFILE=hybrid computerctrl-mcp   # both surfaces
```

The MCP initialize response includes server instructions for the preferred
observe → act → verify workflow and confirmation boundaries.

On Wayland, `computer_status` only inspects the token-gated Unix socket and
dependencies—it never opens a portal prompt. `computer_authorize_input` is the
explicit boundary that starts a private RemoteDesktop session and asks the user
to approve GNOME's share-screen/remote-control dialog. Input tools refuse to
fall back to a surprise one-shot consent flow when authorization is absent.
`computer_end_session` stops the private daemon and releases the exclusive
desktop lock.

On macOS, `computer_status` passively inspects the menu-bar host and its Screen
Recording, Accessibility, Input Monitoring, and event-posting grants. It never
launches the app or opens a consent prompt. `computer_authorize_input` may
launch an installed app, request those grants, and acquire its five-minute,
renewable desktop-control lease. `computer_end_session` releases the lease;
macOS keeps the user-managed TCC grants until they are revoked in System
Settings.

### Session safety (R3)

- **Linux exclusive lock** — `$XDG_RUNTIME_DIR/computerctrl/session.lock` (override
  with `COMPUTERCTRL_LOCK_PATH`). Holds `sessionId` + `pid`; re-entrant for the
  same `COMPUTERCTRL_SESSION_ID`; blocks other agents; recovers stale PIDs.
  The Wayland daemon acquires on start and releases on exit / hollow / auth-fail.
- **macOS control lease** — owned by the singleton app host. It rejects other
  sessions, binds ownership to both session ID and client PID, renews on input,
  and expires after five idle minutes or when the owning process exits. A
  private atomic host lock prevents two app copies from replacing one another's
  socket. Graceful adapter shutdown releases the lease immediately.
- **Host exclusion** — `scan` skips accessibility frames whose titles match agent
  UI (Claude, Cursor, computerctrl, …) and drops OCR/icon marks inside
  those window rects. Override substrings with
  `COMPUTERCTRL_HOST_EXCLUDE=foo,bar` or disable with `=0`.

### Emergency stop (keyboard-first)

**Primary stop is a global key chord** (works without focusing the banner):

| Platform | Default chord |
|----------|----------------|
| Linux | **`Ctrl+Shift+Alt+C`** |
| macOS | **`⌘⇧⌥C`** |
| Windows (planned) | `Ctrl+Shift+Alt+C` |

On Linux the daemon starts `kill_hotkey` listeners:

1. **X11 GrabKey** (works on X11 and usually GNOME **Xwayland**)
2. **xdg-desktop-portal GlobalShortcuts** when the compositor supports it  
   (may prompt once to allow the shortcut)

Either path latches the kill file and the daemon **refuses all input** mutations.
On macOS, the menu-bar app owns a listen-only Quartz event tap and refuses all
app-mediated input while paused. Only its menu can resume automation after the
chord. In-progress pointer motion, drags, scrolling, waits, keypresses, and long
text input recheck that latch at intervals of at most 50 ms; interrupted mouse
and keyboard buttons are released safely. This makes the stop path independent
from an agent's MCP/Python process. The legacy Python/Tk listener remains
available only for direct-development transport.

A small top-center **banner only reminds you of the chord** and flees when the
pointer enters it. A tiny STOP control remains as a secondary out.

```bash
# While agent is driving:
#   press  Ctrl+Shift+Alt+C

python3 hud_overlay.py listen       # hotkey only (no banner)
python3 hud_overlay.py              # banner + hotkey (if not owned by daemon)
python3 hud_overlay.py kill         # latch without waiting for chord
python3 hud_overlay.py clear        # allow input again
COMPUTERCTRL_HUD=0 ...              # no banner
COMPUTERCTRL_HOTKEY=0 ...           # no global grab (not recommended)
```

Stream frames mask the banner rect; host-exclude drops HUD marks. True
compositor capture-exclusion is not portable on Wayland.

`status` reports `killed`, `killChord`, `killPath`.

### Live stream frames (game / motion path)

On Wayland, after `computer_authorize_input` (or the daemon) is running, ComputerCTRL
consumes the **same PipeWire node** used for absolute pointer and keeps a latest
frame in memory. That means:

- `screenshot` prefers a **stream grab** (~instant) over a portal Screenshot
- `frame [out.png]` forces stream-only capture
- `frame --meta` / `status.frame` report `ageMs`, size, frame count
- `COMPUTERCTRL_MAX_FRAME_AGE_MS=N` makes `scan` / `click` refuse stale frames
  (exit 3) so game loops cannot act on a dead eye

```bash
# after daemon is READY:
computerctrl frame --meta
computerctrl frame /tmp/live.png          # pipewire → PNG
computerctrl screenshot /tmp/s.png        # stream first, portal fallback
COMPUTERCTRL_MAX_FRAME_AGE_MS=200 computerctrl click 100 100
```

Disable stream shots with `COMPUTERCTRL_FORCE_PORTAL_SHOT=1`.  
Needs GStreamer + `pipewiresrc` (`gstreamer1-plugins-good` / pipewire plugin).

### Human-like input (optional mode)

Default input is **robot**: warp pointer, zero key delay (Wayland) / fixed 40ms
(X11). For demos or UIs that expect natural interaction:

```bash
export COMPUTERCTRL_INPUT_STYLE=human   # robot | human
export COMPUTERCTRL_INPUT_SPEED=1.0     # 0.25..4.0; higher = faster
```

Human mode:
- moves the pointer along a short curved path from the last position
- adds inter-key delay (punctuation/spaces a bit longer) and click hold
- **soft aim**: for marks with a hitbox (`x,y,w,h`), clicks a *center-biased
  random point inside* the interactive area (not always the exact center). High
  hit rate on buttons/icons/game objects; looks less robotic. Bare `click x y`
  gets a few pixels of jitter.
- prefers coordinate soft-clicks over a11y `doAction` (better for games / visible
  mouse). Set `COMPUTERCTRL_HUMAN_USE_A11Y=1` to keep a11y-first in human mode.
- does **not** force extra screenshots — scan when you need to see, act otherwise

**Game / tracking helper:** `track_tap <text>` rescans until the target appears,
then soft-aims its mark region (useful for moving UI or simple game targets).

`computerctrl status` reports `inputStyle`. Style is read on each action (no
daemon restart required after upgrading the helper).

Useful adapter overrides:

- `COMPUTERCTRL_SCRIPT`: absolute path to `computerctrl.py`.
- `COMPUTERCTRL_PYTHON`: Python executable (default `python3`).
- `COMPUTERCTRL_SESSION_ID`: stable, sanitized artifact namespace **and** lock identity.
- `COMPUTERCTRL_ARTIFACTS_DIR`: artifact root (default
  `~/.local/state/computerctrl/mcp`).
- `COMPUTERCTRL_TIMEOUT_MS`, `COMPUTERCTRL_MAX_BUFFER_BYTES`, and
  `COMPUTERCTRL_MAX_IMAGE_BYTES`: bounded execution/result controls.
- `COMPUTERCTRL_USAGE`: `1` by default; set `0` to disable session telemetry.
- `COMPUTERCTRL_USAGE_MAX_RECORDS`: in-memory/report history (default `2000`).
- `COMPUTERCTRL_USAGE_LOG_LIMIT_BYTES`: stop appending after this private-log
  size (default 5 MiB; live in-memory metrics continue).
- `COMPUTERCTRL_MCP_PROFILE`: `compact` (default), `full`, or `hybrid`.
- `COMPUTERCTRL_HOST_EXCLUDE`: host-window title substrings for scan filtering.
- `COMPUTERCTRL_LOCK_PATH`: override exclusive session lock path.
- `COMPUTERCTRL_INPUT_STYLE`: `robot` (default) or `human`.
- `COMPUTERCTRL_INPUT_SPEED`: pace multiplier when style is human (`1.0` baseline).
- `COMPUTERCTRL_HUMAN_AIM_INSET`: soft-aim margin inside hitboxes (default `0.18`).
- `COMPUTERCTRL_HUMAN_POINT_JITTER`: bare click jitter in px (default `5`).
- `COMPUTERCTRL_HUMAN_USE_A11Y`: `1` to prefer a11y actions in human mode.

Run the adapter's display-free protocol/security regression suite with:

```bash
node --test tools/mcp-selftest.mjs
```

### Agent wiring (preferred over shell CLI)

MCP agents should use the compact workflow:

1. `computer_status` — passive (never opens a consent dialog); includes `sessionLock`
2. `computer_session {"action":"authorize"}` — explicit OS approval and exclusive lease
3. `computer_observe {"mode":"semantic"}` — compact grounding (host/agent windows filtered)
4. `computer_act {"actions":[…],"observe":"semantic"}` — bounded batch plus optional verification
5. `computer_wait` — wait for visible text without blind sleeps
6. `computer_usage` — compare payload, p50/p95 latency, errors, and verified actions
7. `computer_session {"action":"end"}` — release the control session

Set `COMPUTERCTRL_MCP_PROFILE=full` for the original granular names documented
elsewhere in this README.

### Computer Use-style local harness

For agents that can use a persistent JavaScript runtime, import
`computerctrl-computer-use.mjs`. It provides app-scoped `list_apps`,
`get_app_state`, `click`, `drag`, `type_text`, `set_value`, `select_text`, `press_key`,
`scroll`, and `perform_secondary_action` methods. `get_app_state` returns a
fresh indexed Accessibility tree and an optional window PNG; subsequent
element actions fail closed if that snapshot is stale. Editable content is
returned separately from stable element identity (`includeValues:false` can
omit it), so changing text does not make its own element unresolvable. Unique
role/name/frame/action fingerprints can heal stale paths; ambiguous candidates
still fail closed. All mutations identify, activate, approve, and revalidate
the target app before input. Pointer actions move visibly along a smooth path by
default.

Native snapshots are capped at 64 sessions with a 15-minute TTL and are removed
when the owning session ends. The JavaScript harness keeps 64 state hashes, 32
screenshots per active harness, and at most 256 screenshots in its default
private artifact directory. `close()` releases both the lease and snapshot.

This is the closest interface to a native Computer Use tool. MCP remains the
portable adapter and the OpenAI Responses adapter remains the provider-native
computer-action loop; all three share the same authenticated macOS host.

### OpenAI native computer-tool adapter

`computerctrl-openai.mjs` implements the GA Responses API `computer` loop. It
translates `computer_call.actions[]` into the same local actuator, returns an
`original`-detail PNG as `computer_call_output`, accumulates exact provider
`usage`, and keeps the local MCP latency/payload metrics beside it. It asks for
approval before each actionable model batch unless `--yes` is explicitly set;
previews redact typed values.

```bash
export OPENAI_API_KEY=…
computerctrl-openai --prompt "Open TextEdit and draft a short note"

# Non-interactive execution only after reviewing the task and its risk:
computerctrl-openai --yes --prompt "Open Calculator and compute 19 * 23"
```

Provider usage is stored as private metric-only `openai-usage.jsonl`; typed
text, screenshots, and prompts are not written to that log. See
[`docs/adapter-architecture.md`](docs/adapter-architecture.md).

**MCP client** (`client config.toml`): replace the example checkout path
with the absolute path to this OS line’s adapter.

```toml
[mcp_servers.computerctrl]
command = "node"
args = ["/absolute/path/to/ComputerCTRL/mac/computerctrl-mcp.mjs"]
enabled = true
```

Restart the MCP client session after editing so tools reload. For web research prefer
BrowserCTRL; use ComputerCTRL for native desktop UI.

CLI `computerctrl status` never starts a one-shot portal session (avoids multi-minute hangs).

## State paths & secret redaction

Defaults **never** use world-readable `/tmp`. Override with
`COMPUTERCTRL_STATE_DIR` (whole tree) or the per-file vars below.

| Kind | Default |
|------|---------|
| Marks / scan PNGs / diff cache | Linux: `$XDG_STATE_HOME/computerctrl/` (else `~/.local/state/computerctrl/`); macOS: `~/Library/Application Support/computerctrl/` |
| Wayland control socket | `$XDG_RUNTIME_DIR/computerctrl/wayland.sock` (falls back to state dir) |
| Socket auth token | `$XDG_STATE_HOME/computerctrl/sock_token` (mode `0600`) |
| Restore token (portal) | `$XDG_STATE_HOME/computerctrl/restore_token` |

Files are written `0600`, directories `0700`. Per-file overrides:
`COMPUTERCTRL_MARKS`, `COMPUTERCTRL_DIFF`, `COMPUTERCTRL_WL_SOCK`,
`COMPUTERCTRL_TRACE`.

**Typed values are redacted** in CLI stdout and JSONL traces by default
(`fill` / `type` / `paste` show `[redacted N chars]`). Set
`COMPUTERCTRL_ECHO_VALUES=1` only when debugging — that is dangerous on
shared hosts and in agent logs.

The Wayland daemon is **fail-closed**: if it cannot write a socket token it
refuses to serve (`DAEMON_AUTH_FAIL`). Clients must send
`<token>\n<json>`; bare JSON is rejected.

### The grounding loop

```bash
computerctrl scan               # → 34 marks -> ~/.local/state/computerctrl/scan.png
computerctrl find "Sign in"     # → [{ "id": 12, "cx": 880, "cy": 410, ... }]
computerctrl tap 12             # clicks mark #12
computerctrl scan --diff        # → DIFF {"appeared":["Password"], "vanished":[...], "changed":true}
```

`fill` handles the empty-input problem (a blank field has no OCR text) by
targeting the input relative to its visible **label**:

```bash
computerctrl scan
computerctrl fill "First name" "Grace"
computerctrl fill "Last name"  "Hopper"
```

## How the marks are built (`scan`)

1. **Accessibility tree** (`pyatspi` on Linux, native `AXUIElement` on macOS;
   best-effort) — interactive widgets with
   real roles + hit rects. Empty when the a11y bus isn't wired (common in
   minimal containers); preferred over OCR on overlap when present.
2. **OCR** (`tesseract`, always works) — the screenshot is **upscaled 2×** before
   recognition (thin gray form labels fall below Tesseract's floor at native
   size), coords divided back. Words on a line are split on wide horizontal gaps
   so a menu bar becomes per-item targets.
3. **Dedup + number + annotate** — red boxes = a11y, yellow = OCR.

`--diff` compares this scan's text-set to the previous one and reports what
appeared/vanished: the automated **verify** half of the loop, no human needed.

## Performance (speed · precision · cost)

### Measure before optimizing

Every MCP tool call is measured by default. Call `computer_usage` to see:

- per-tool calls, errors, error rate, average/p50/p95/max latency;
- exact text-result bytes and a directional `ceil(UTF-8 bytes / 4)` token estimate;
- exact PNG count, compressed bytes, dimensions/pixels, and total megapixels;
- MCP wire bytes and approximate tool-argument/schema text tokens;
- scan mark counts and `computer_tap.expect` verification pass rate;
- recent metric rows and suggestions based on the observed workload.

The adapter cannot see the model provider's total prompt, cache, reasoning, or
completion tokens because MCP tool calls do not carry that accounting. It
therefore reports `imageTokens: null` instead of applying a model-specific
vision formula. The provider's API/dashboard remains authoritative for total
tokens and cost; ComputerCTRL measures the part we can directly optimize.

Metrics are appended to the session's private `usage.jsonl` beside MCP
artifacts. Records contain numbers and tool names only—never typed values, OCR
labels, screenshots, URLs, or error messages. Use a stable
`COMPUTERCTRL_SESSION_ID` if you want reports to accumulate across adapter
restarts. For a live view, tail the `logPath` returned by `computer_usage`.
Native `computer_status.macosHost.rpc` adds privacy-safe connection counts,
failures/timeouts, active/peak clients, and request/handler latency EWMA; it
never stores request content.

A practical optimization loop is:

1. Run the same representative workflow several times.
2. Save `computer_usage` totals and per-tool p95/error rates.
3. Change one capture, grounding, cache, or verification behavior.
4. Repeat; keep the change only if payload/latency improves without reducing
   verified-action pass rate.

`scan` is the hot path (screenshot → upscale → OCR → annotate). Two knobs:

- **`--window <ref>`** — capture and OCR only one window's pixels. ~1.6× faster
  than full-screen and the annotated image is ~30% smaller (fewer vision tokens
  when an agent reads it). Marks are offset back to absolute screen coords, so
  `tap`/`click` still work anywhere. Cleaner crops also improve OCR precision
  (less background clutter → fewer spurious marks).
- **unchanged-screen cache** (default; `--no-cache` to force) — the captured
  pixels are hashed (ImageMagick signature); if identical to the last scan the
  marks are reused and OCR is skipped (~3–6× faster). Rescans-to-verify are
  common, and this makes them nearly free. The hash is exact, so a real change
  (even a clock tick) always invalidates — no stale marks.

**Cost tip:** you rarely need to *look* at the annotated PNG — `scan` prints
compact JSON marks, and `find`/`tap "text"`/`fill` all act on that text. Reserve
loading the image (vision tokens) for when you genuinely need to see layout.

Run the deterministic adapter benchmark with:

```bash
node tools/benchmark-adapters.mjs 20
```

It compares granular MCP, compact MCP, and provider-native action translation
using identical local actions. It reports schema bytes/token estimates,
subprocess calls, average/p50/p95 latency, and success rate. Model accuracy and
network latency still require a live task suite.

## Working on

`computerctrl` drives the desktop through the OS's own screenshot and input
primitives, so support is per-platform — there is no portable layer underneath.

| Platform | State |
| --- | --- |
| **Linux / Wayland** (GNOME, Fedora) | ✅ Verified on real hardware. The sanctioned path: XDG Screenshot + RemoteDesktop portals, persistent consented daemon, XKB keysym input, AT-SPI grounding. |
| **Linux / X11** | ✅ Verified on real hardware. `xdotool` + ImageMagick `import`, no consent prompt. |
| **Linux, containerized** (LXDE/XFCE sandbox) | ✅ Works for grounding and input, but AT-SPI returns an empty tree without a session D-Bus exposing `org.a11y.Bus` — OCR and the grid overlay carry it. See [`sandbox/`](sandbox/). |
| **macOS** | ✅ Swift menu-bar host built and live-probed on Apple Silicon: authenticated Unix RPC, singleton host lock, app-owned TCC permissions, exclusive session lease, per-app human approval, CoreGraphics capture/input, AX grounding/window control, and Quartz emergency stop. |
| **Windows** | ❌ Not implemented. Planned: GDI + `SendInput` + UI Automation. |

Backend is auto-detected; override with `COMPUTERCTRL_BACKEND`. A real login
session is required either way — both backends need a live display, and the
Wayland portals need a session to consent against.

Only the screenshot, accessibility, and input primitives are platform-specific.
The grounding records, CLI/MCP verbs, session safety, and most tests are shared,
so each native backend remains additive rather than a rewrite.

## Requirements

- **x11 backend:** `xdotool`, ImageMagick (`import`/`convert`), `tesseract`,
  `python3`, and optionally `python3-pyatspi` for a11y enrichment.
- **wayland backend:** `python3-gobject` (Gio/GLib) for the portal screenshot.
- **macOS backend:** macOS 13+, Swift/Xcode Command Line Tools for local builds,
  and Python 3.9+. Native screenshots, input, clipboard, windows, and
  accessibility need no Python packages. The signed host uses Apple Vision for
  native OCR. ImageMagick is optional for numbered PNG overlays; Tesseract is
  only the direct-development fallback. Install either with Homebrew when
  needed: `brew install imagemagick tesseract`. The MCP adapter additionally
  needs Node.js 18+.

### macOS setup

```bash
# Node 18+ is required for adapters. Optional overlay/direct-fallback tools:
# brew install imagemagick tesseract
COMPUTERCTRL_SIGN_IDENTITY="Apple Development: you@example.com (TEAMID)" \
  ./mac-app/package-app.sh /Applications/ComputerCTRL.app
open /Applications/ComputerCTRL.app

# After optionally moving the bundle to /Applications, configure MCP with:
# /Applications/ComputerCTRL.app/Contents/Resources/computerctrl/computerctrl-mcp.mjs
```

Set `COMPUTERCTRL_SIGN_IDENTITY` when packaging to preserve one signed identity
across local builds. Install the finalized bundle at
`/Applications/ComputerCTRL.app` before granting macOS permissions. Packaging
builds and verifies a staging bundle, atomically replaces the destination, and
preserves the prior bundle at the printed backup path rather than deleting it.

The first-run setup window walks through **Screen & System Audio Recording**,
**Accessibility**, and **Input Monitoring**, opens each matching System
Settings pane, displays live grant status, and restarts the app after switches
change. Reopen it later with **Permission setup…** from the ComputerCTRL menu.
The app asks separately before an agent may control each target application.
Users who prefer agent-driven global control can explicitly enable **Allow
control of any app** in the menu bar; the safer per-app approval mode remains
the default.

The macOS host learns verified capability behavior without retaining content.
It can rebind uniquely identifiable stale elements, fall back from broken AX
value writes to scoped paced typing, and prefer strategies that have worked for
the same app and element role. The menu-bar command **Clear learned app
behavior** resets this local profile.

## Sandbox

Develop against an isolated desktop-in-a-container so you can watch the agent
drive it live over noVNC. See [`sandbox/`](sandbox/) — `run-sandbox.sh` launches
the working LXDE image and installs the tools.

## Status & roadmap

- **Done & tested in-sandbox:** set-of-marks scan, `find`/`tap`, anchor-relative
  `fill`, `--diff` self-verification, `grid` coordinate overlay, WM_CLASS-aware
  window management. Proven by driving a real web signup form entirely by label
  anchors.
- **Icon-only buttons** (no OCR text): the `grid` overlay is the universal
  fallback — read the exact pixel off the labeled grid and click it. A named
  a11y mark is nicer, but the AT-SPI bus only registers apps inside a full
  desktop session (a container without a session D-Bus exposing `org.a11y.Bus`
  returns an empty tree — verified; native on real Fedora GNOME). Vision-based
  region proposals (OmniParser-style) are the other route.
- **Real-desktop actuator:** the Wayland `RemoteDesktop` input backend
  (`wayland_input.py`) is **validated on real GNOME/Fedora** — CreateSession →
  SelectDevices → ScreenCast SelectSources → Start → NotifyPointer*/Keysym,
  behind a persistent, keep-alive daemon. `tools/livetest.py` exercises the live
  input path (types + OCRs back, asserts Escape works, checks cursor tracking).
- **Next frontier — cross-platform:** harden multi-display macOS capture and add
  Windows (GDI + `SendInput` + UI Automation). Only the screenshot/input
  primitives differ; grounding, verbs, session safety, and tests carry over.

## Tests

`python3 tools/selftest.py` (needs tesseract + ImageMagick) runs offline
regression coverage for the pure grounding logic (OCR marks, menu-gap
splitting, `locate` sub-word interpolation, `dedup` precedence, icon region
proposals, grid overlay) plus the hardening suite (`tools/selftest_hardening.py`),
with no live display required.

On macOS, `python3 tools/macos-selftest.py` performs read-only native permission,
display, screenshot, region-capture, window-list, and AX-grounding smoke tests.
`python3 tools/macos-app-client-selftest.py` tests authentication, correlated
responses, structured errors, and private-handshake enforcement without a
display or TCC prompts. `python3 tools/action-batch-selftest.py` validates the
private action-plan boundary. The adapter suites are:

```bash
node --test tools/mcp-selftest.mjs
node --test tools/computer-use-selftest.mjs
node --test tools/openai-adapter-selftest.mjs
swift test --package-path mac-app
```

Renamed from the prototype `oscu.py` ("OS computer use").
