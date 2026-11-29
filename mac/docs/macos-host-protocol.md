# macOS host protocol

ComputerCTRL uses three local layers on macOS:

```text
agent ──MCP/stdio──> computerctrl-mcp.mjs
                         │
                         ├── Python OCR/set-of-marks
                         │
                         └── authenticated Unix RPC ──> ComputerCTRL.app
```

`ComputerCTRL.app` is both the singleton broker and the protected native
actuator. The app must perform every TCC-gated operation itself; launching a
Python child to do those operations would put permissions back on an unstable
host identity.

## Discovery and authentication

The app creates a user-only directory and files:

```text
~/Library/Application Support/ComputerCTRL/
├── broker.json   0600
├── host.lock     0600
└── host.sock     0600
```

The parent directory is `0700`. `host.lock` is created atomically and holds the
app PID, preventing a second copy from unlinking and replacing the live socket.
Dead-PID locks are recovered on the next launch.

`broker.json` contains protocol version `1`, app PID/version, socket path, and a
random 256-bit token. Clients reject symlinked, non-regular, wrong-owner, or
group/world-readable handshakes. Every socket request must present the token.
The security boundary is the logged-in Unix user, matching BrowserCTRL's local
broker boundary.

## Framing

Each Unix-socket connection carries one UTF-8 JSON request terminated by `LF`
and one JSON response terminated by `LF`. Requests are capped at 1 MiB and
responses at 8 MiB. The acceptor handles up to 32 clients concurrently, gives
each socket a five-second read/write deadline, and returns `HOST_BUSY` when
saturated. Native actions themselves remain serialized so concurrent adapters
cannot interleave input. A client that stalls before sending a newline cannot
block healthy clients, an EOF-terminated partial frame is rejected, and
disconnected peers cannot terminate the host with `SIGPIPE`.

```json
{
  "version": 1,
  "token": "<64 lowercase hex characters>",
  "sessionId": "agent-session-id",
  "clientPid": 1234,
  "requestId": "random correlation id",
  "method": "status",
  "params": {}
}
```

The host obtains the connection PID with `LOCAL_PEERPID`. A supplied
`clientPid` must be that peer or its kernel-verified direct parent; the latter
supports the MCP adapter's short-lived Python workers while keeping the lease
bound to the long-lived Node process. When omitted for a read-only request, the
peer PID is injected by the host. Arbitrary claimed PIDs are rejected before
dispatch.

Successful and failed responses have stable envelopes:

```json
{"version":1,"requestId":"…","ok":true,"result":{}}
{"version":1,"requestId":"…","ok":false,"error":{"code":"…","message":"…"}}
```

## Methods

Read-only methods do not require a control lease:

- `ping`, `status`, `displaySize`, `cursor`, `windows`, `describe`
- `capture`
- `accessibilityMarks`
- `visionOCR` — Apple Vision OCR for an owned bounded image
- `computerUseListApps`, `computerUseGetAppState`

`computerUseGetAppState` requires a session identity so its indexed element
snapshot can be isolated and cleaned up. `includeValues` defaults to true; text
field values are reported separately from stable title, description,
placeholder, or identifier identity. Snapshots are private in-memory state,
capped at 64 sessions, expire after 15 minutes, and are removed on session end.

`authorize` is the only method that may show TCC prompts. Once permissions and
the emergency event tap are ready, it grants an exclusive control lease to the
calling `sessionId` and `clientPid`. `endSession` releases it.

Mutation methods require that lease and are serialized by the host:

- `move`, `click`, `drag`, `scroll`, `key`, `type`
- `actionByPath`
- `activateWindow`, `moveWindow`, `sizeWindow`, `closeWindow`
- `computerActions` — 1–20 fail-closed Responses-style actions in one RPC

`computerActions` supports `click`, `double_click`, `move`, `drag`, `scroll`,
`keypress`, `type`, `paste`, `wait`, and `screenshot`. Mouse modifier keys are
posted on the same Quartz events. The host repeats lease, pause, coordinate,
per-app approval, text-length, action-count, and wait-duration checks rather
than trusting the adapter's JSON Schema. A failure stops the batch and reports
only its action index/type; typed values are never returned.

The lease has a five-minute idle TTL, renews on use, and is removed early when
the recorded client PID exits. Both `sessionId` and `clientPid` must match for
renewal, mutation, snapshot access, or release, preventing another process from
reusing a known session string. The process identity is verified against the
Unix-socket peer relationship described above. Before the first mutation in a
target app, the host shows a native Allow Once / Always Allow / Deny dialog. An
agent cannot approve it through the blocked request that caused the dialog.

## Emergency stop

The app installs a global listen-only Quartz event tap for **Command-Shift-
Option-C**. The chord pauses mutations inside the actuator. Paused state cannot
be cleared through RPC; the user must select Resume from the ComputerCTRL menu.
Authorization does not succeed until both TCC grants and this safety listener
are available. Long waits, smooth moves, clicks, drags, scrolls, keypresses, and
text entry recheck the pause/lease state at most every 50 ms and release any
pressed mouse or keyboard button before returning an interruption error.

## Observability and bounded state

`status` reports privacy-safe RPC totals, active/peak clients, failures,
timeouts, and request/handler latency EWMA. It also reports bounded snapshot and
adaptive-learning cache counts/capacities. These records contain no request,
typed, screenshot, accessibility, or UI content. Adaptive profiles are capped
at 256 and retained for at most 90 days.

## Transport selection

The MCP adapter forces `COMPUTERCTRL_MACOS_TRANSPORT=app`. Direct CLI use
defaults to `auto`: it uses the app when running, otherwise the original ctypes
implementation. Set `COMPUTERCTRL_MACOS_TRANSPORT=direct` only for backend
development. Production agent configurations should never use direct mode.
