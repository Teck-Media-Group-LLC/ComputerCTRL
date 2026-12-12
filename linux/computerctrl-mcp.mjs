#!/usr/bin/env node
/**
 * ComputerCTRL MCP adapter.
 *
 * This process is intentionally a narrow bridge: ComputerCTRL remains the
 * authority for grounding and OS input, while the adapter owns typed MCP
 * schemas, bounded process execution, isolated artifacts, and passive health.
 */
import { execFile, spawn } from "node:child_process";
import {
  accessSync,
  constants,
  existsSync,
  mkdirSync,
  readFileSync,
  realpathSync,
  statSync,
  writeFileSync,
  unlinkSync,
} from "node:fs";
import { createHash } from "node:crypto";
import { homedir } from "node:os";
import { basename, delimiter, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import net from "node:net";

const MODULE_DIR = dirname(fileURLToPath(import.meta.url));
function readVersion() {
  for (const candidate of [join(MODULE_DIR, "VERSION"), join(MODULE_DIR, "..", "VERSION")]) {
    try {
      const value = readFileSync(candidate, "utf8").trim();
      if (value) return value;
    } catch { /* fall through */ }
  }
  return "0.6.1";
}
const SERVER_VERSION = readVersion();
const DEFAULT_PROTOCOL_VERSION = "2024-11-05";
const DEFAULT_TIMEOUT_MS = 30_000;
const DEFAULT_AUTH_TIMEOUT_MS = 90_000;
const DEFAULT_MAX_BUFFER_BYTES = 1_048_576;
const DEFAULT_MAX_RESULT_BYTES = 131_072;
const DEFAULT_MAX_IMAGE_BYTES = 8 * 1_048_576;

const READ_ANNOTATIONS = {
  readOnlyHint: true,
  destructiveHint: false,
  idempotentHint: true,
  openWorldHint: false,
};
const MUTATION_ANNOTATIONS = {
  readOnlyHint: false,
  destructiveHint: false,
  idempotentHint: false,
  openWorldHint: false,
};

export const TOOL_DEFINITIONS = Object.freeze([
  {
    name: "computer_move",
    description: "Move the pointer to selected-screenshot pixels without clicking. Requires a control lease. This records a commanded position; use computer_surroundings for visual feedback.",
    inputSchema: { type: "object", additionalProperties: false, required: ["x","y"], properties: {
      x: { type: "integer", minimum: 0 }, y: { type: "integer", minimum: 0 },
    } }, annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_surroundings",
    description: "Observe a cropped region, nearby OCR text and an invisible change grid. Defaults to a recent commanded pointer estimate, not observed human movement. Supply x/y for an explicit screenshot anchor. Text boxes are not verified widgets or keyboard focus. Eight regions retain exact-pixel OCR caches. Optional waitForText polls observations without repeating input; check wait.matched. An unmet wait returns an error with the last observation.",
    inputSchema: { type: "object", additionalProperties: false, properties: {
      x: { type: "integer", minimum: 0 }, y: { type: "integer", minimum: 0 },
      width: { type: "integer", minimum: 64, maximum: 1024 }, height: { type: "integer", minimum: 64, maximum: 1024 },
      ocr: { type: "boolean", description: "Recognize nearby text; defaults to true. Disable for fastest visual feedback." },
      includeImage: { type: "boolean", description: "Include the cropped image; defaults to true." },
      waitForText: { type: "string", minLength: 1, maxLength: 300 },
      timeoutSeconds: { type: "number", minimum: .05, maximum: 10 },
    } }, annotations: READ_ANNOTATIONS,
  },
  ...["artifact", "wait_artifact"].map(operation => ({
    name: `computer_${operation}`,
    description: operation === "artifact" ? "Read a local export's revision, hash and size without returning its contents. Capture this baseline before the UI action. Optional PNG/JSON/ZIP structural validation; max 64 MiB." : "Wait for a nonempty stable local export without repeating input. Pass the baseline revision (or 'missing') as changedSince to prove a new output. Optional PNG/JSON/ZIP validation; file mode proves bytes only, not application meaning.",
    inputSchema: { type: "object", additionalProperties: false, required: ["path"], properties: {
      path: { type: "string", minLength: 1, maxLength: 4096 },
      format: { type: "string", enum: ["file", "png", "json", "zip"] },
      ...(operation === "wait_artifact" ? {
        changedSince: { type: "string", minLength: 1, maxLength: 64 },
        timeoutSeconds: { type: "number", minimum: .05, maximum: 120 },
        stableSeconds: { type: "number", minimum: .05, maximum: 10 },
      } : {}),
    } }, annotations: READ_ANNOTATIONS,
  })),
  {
    name: "computer_claim_control",
    description: "Claim exclusive desktop input for this agent after screen access is authorized. Refuses another active owner. Input renews the lease; inactivity expires it. Claim again explicitly after expiry or recovery.",
    inputSchema: { type: "object", additionalProperties: false, properties: {
      label: { type: "string", minLength: 1, maxLength: 128 },
      ttlSeconds: { type: "number", minimum: 5, maximum: 300 },
    } }, annotations: MUTATION_ANNOTATIONS,
  },
  ...["renew", "release"].map(operation => ({
    name: `computer_${operation}_control`,
    description: operation === "renew" ? "Extend this agent's existing control lease. Cannot reacquire expired ownership." : "Release this agent's control lease, interrupting further input. Keeps the saved OS screen permission.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} }, annotations: MUTATION_ANNOTATIONS,
  })),
  {
    name: "computer_recover_capture",
    description: "Reopen the existing approved PipeWire stream after capture/display interruption. Requires ownership; never opens a permission prompt. Observe again afterward.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} }, annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_status",
    description: "Passively inspect ComputerCTRL backend, dependencies, and desktop-input authorization. Never opens an OS consent dialog.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_authorize_input",
    description: "Reuse existing Wayland screen permission, or explicitly start a session that may ask for OS approval. Does not claim ownership or perform input. Call computer_claim_control afterward.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_screenshot",
    description: "Capture the current desktop as a PNG. On an authorized Wayland session prefers the live PipeWire stream (fast); falls back to the Screenshot portal. Use a region to reduce image size when the target area is known.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        grid: { type: "boolean", description: "Overlay a coordinate grid." },
        region: { type: "string", pattern: "^-?[0-9]+,-?[0-9]+,[0-9]+,[0-9]+$", description: "Optional x,y,width,height crop." },
        includeImage: { type: "boolean", description: "Return MCP image content; defaults to true." },
      },
    },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_frame",
    description: "Grab the latest live PipeWire frame from the authorized Wayland session (no portal screenshot). Returns ageMs/size metadata and optional image. Supports format='jpeg' and maxWidth to cut image payload size and token cost while preserving screenSize/coordinateScale. Requires computer_authorize_input first.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        includeImage: { type: "boolean", description: "Return image content; defaults to true." },
        metaOnly: { type: "boolean", description: "Only return frame buffer metadata (ageMs, size); defaults to false." },
        format: { type: "string", enum: ["png", "jpeg"], description: "Image encoding; jpeg is ~4x smaller for fast observation loops (default png)." },
        maxWidth: { type: "integer", minimum: 320, maximum: 4096, description: "Optional max image width in pixels; coordinateScale maps image pixels back to screenSize." },
      },
    },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_scan",
    description: "Build fast screenshot-pixel OCR targets. Use computer_inspect for semantic controls. Optional thorough mode adds slower OCR/form heuristics; region limits work to a screenshot crop.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      properties: {
        diff: { type: "boolean", description: "Report appeared/vanished text since this session's prior scan." },
        grid: { type: "boolean" },
        icons: { type: "boolean", description: "Include icon-region proposals." },
        window: { type: "string", minLength: 1, maxLength: 200 },
        force: { type: "boolean", description: "Bypass the unchanged-screen OCR cache." },
        thorough: { type: "boolean", description: "Enable slower multi-pass OCR and form heuristics." },
        region: { type: "string", pattern: "^[0-9]+,[0-9]+,[0-9]+,[0-9]+$", description: "Screenshot x,y,width,height. Returned targets use original screenshot coordinates." },
        maxMarks: { type: "integer", minimum: 1, maximum: 500, description: "Maximum targets returned; defaults to 200." },
        includeImage: { type: "boolean", description: "Return the annotated PNG; defaults to false." },
      },
    },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_find",
    description: "Find cached grounded targets by visible text. Run computer_scan first.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["text"],
      properties: { text: { type: "string", minLength: 1, maxLength: 500 } },
    },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_wait_for",
    description: "Poll fresh grounding scans until visible text appears or a bounded timeout expires.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["text"],
      properties: {
        text: { type: "string", minLength: 1, maxLength: 500 },
        timeoutSeconds: { type: "number", minimum: 0.5, maximum: 120 },
        window: { type: "string", minLength: 1, maxLength: 200 },
      },
    },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_cursor",
    description: "Read the last commanded pointer position (Wayland) or current pointer position (X11).",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_wait_text",
    description: "Wait for expected accessible text in one exact window. Verifies an application outcome without repeating the action; password values are never read.",
    inputSchema: { type: "object", additionalProperties: false, required: ["text", "window"], properties: {
      text: { type: "string", minLength: 1, maxLength: 500 },
      window: { type: "string", minLength: 1, maxLength: 300 },
      timeoutSeconds: { type: "number", minimum: 0.05, maximum: 120 },
    } },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_windows",
    description: "List windows: geometry on X11; accessible app/window names and active state on Wayland. Applications without accessibility support may be absent.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_screens",
    description: "List only screen sources approved in the current Wayland session, including the selected view and its pixel size.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_select_screen",
    description: "Select an already-approved screen for capture and pointer coordinates. Take a fresh screenshot/scan afterward. Keyboard input still follows the active desktop window.",
    inputSchema: { type: "object", additionalProperties: false, required: ["index"], properties: {
      index: { type: "integer", minimum: 0 },
    } },
    annotations: { ...MUTATION_ANNOTATIONS, idempotentHint: true },
  },
  {
    name: "computer_inspect",
    description: "Inspect semantic controls in the active or named window: IDs, names, roles, supported actions and focus. No guessed Wayland coordinates. Use screenshots for visual verification.",
    inputSchema: { type: "object", additionalProperties: false, properties: {
      window: { type: "string", maxLength: 200 },
      includeText: { type: "boolean", description: "Include accessible non-password field text." },
    } },
    annotations: READ_ANNOTATIONS,
  },
  {
    name: "computer_interact",
    description: "Invoke an inspected control's supported action or focus it. Checks target name and role to reject a changed target. Requires approved input; inspect/screenshot afterward to verify effects.",
    inputSchema: { type: "object", additionalProperties: false, required: ["target", "name", "role", "action"], properties: {
      target: { type: "string", pattern: "^a11y:[0-9]+(\\.[0-9]+)*@[a-f0-9]{16}$" },
      name: { type: "string", maxLength: 300 }, role: { type: "string", maxLength: 80 },
      action: { type: "string", enum: ["click", "press", "activate", "toggle", "focus", "doDefault", "jump"] },
    } },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_tap",
    description: "Activate a grounded mark number or visible text, optionally verifying expected text. human=true uses a guarded Bezier/Fitts pointer path and hover; teleport remains the default. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["target"],
      properties: {
        target: { oneOf: [{ type: "integer", minimum: 1 }, { type: "string", minLength: 1, maxLength: 500 }] },
        button: { type: "string", enum: ["left", "right", "middle"] },
        double: { type: "boolean" },
        expect: { type: "string", minLength: 1, maxLength: 500 },
        human: { type: "boolean", description: "Use the opt-in guarded humanized pointer path; default false (teleport)." },
        hoverMs: { type: "integer", minimum: 0, maximum: 5000, description: "Dwell before mouse-down when humanizing." },
      },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_fill",
    description: "Fill via a grounded entry mark when available (including iframe/srcdoc), otherwise a label-relative offset. Clears with Ctrl+A before typing. Text is never echoed.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["label", "text"],
      properties: {
        label: { type: "string", minLength: 1, maxLength: 500 },
        text: { type: "string", maxLength: 20_000 },
        dx: { type: "integer", minimum: -2000, maximum: 2000 },
        dy: { type: "integer", minimum: -2000, maximum: 2000 },
        expectWindow: { type: "string", maxLength: 300 },
      },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_slider",
    description: "Set an HTML range input to an integer value through guarded focus plus Home/Right keys, or an optional track-percent click.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["value"],
      properties: {
        value: { type: "integer" },
        x: { type: "integer" }, y: { type: "integer" },
        min: { type: "integer" }, max: { type: "integer" },
        width: { type: "integer", minimum: 1, description: "Track width in px when via=track." },
        via: { type: "string", enum: ["keys", "track"] },
      },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_paste",
    description: "Paste sensitive text through the OS clipboard path. The text is never echoed. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["text"],
      properties: { text: { type: "string", maxLength: 100_000 },
        expectWindow: { type: "string", maxLength: 300 }, expectField: { type: "string", maxLength: 300 } },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_type",
    description: "Type sensitive text into the focused control without echoing it. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["text"],
      properties: { text: { type: "string", maxLength: 20_000 },
        expectWindow: { type: "string", maxLength: 300 }, expectField: { type: "string", maxLength: 300 } },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_key",
    description: "Press a named key or chord such as Escape or ctrl+l. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["sequence"],
      properties: { sequence: { type: "string", minLength: 1, maxLength: 100 },
        expectWindow: { type: "string", maxLength: 300 }, expectField: { type: "string", maxLength: 300 } },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_scroll",
    description: "Scroll the focused desktop surface by a bounded amount. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["amount"],
      properties: { amount: { type: "integer", minimum: -100, maximum: 100, not: { const: 0 } } },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_click",
    description: "Low-level coordinate click for controls that cannot be grounded. Nearby tiny controls are rescanned for labels. human=true uses a guarded Bezier/Fitts path and hover; teleport remains default. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["x", "y"],
      properties: {
        x: { type: "integer", minimum: 0, maximum: 100_000 },
        y: { type: "integer", minimum: 0, maximum: 100_000 },
        button: { type: "string", enum: ["left", "right", "middle"] },
        double: { type: "boolean" },
        human: { type: "boolean", description: "Use the opt-in guarded humanized pointer path; default false (teleport)." },
        hoverMs: { type: "integer", minimum: 0, maximum: 5000, description: "Dwell before mouse-down when humanizing." },
      },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_switch_window",
    description: "Focus a window by title using the backend's supported path. Requires approved desktop input.",
    inputSchema: {
      type: "object",
      additionalProperties: false,
      required: ["title"],
      properties: { title: { type: "string", minLength: 1, maxLength: 500 } },
    },
    annotations: MUTATION_ANNOTATIONS,
  },
  {
    name: "computer_end_session",
    description: "Release this agent's control and stop its private worker/session. Keeps a tray-owned service and saved OS permission active. Safe if no control is held.",
    inputSchema: { type: "object", additionalProperties: false, properties: {} },
    annotations: MUTATION_ANNOTATIONS,
  },
]);

const MUTATION_TOOL_NAMES = new Set([
  "computer_move",
  "computer_interact",
  "computer_tap",
  "computer_fill",
  "computer_slider",
  "computer_paste",
  "computer_type",
  "computer_key",
  "computer_scroll",
  "computer_click",
  "computer_switch_window",
  "computer_end_session",
]);

class AdapterError extends Error {
  constructor(code, message) {
    super(message);
    this.name = "AdapterError";
    this.code = code;
  }
}

function integerEnv(env, name, fallback, minimum, maximum) {
  const parsed = Number(env[name]);
  return Number.isInteger(parsed) ? Math.max(minimum, Math.min(maximum, parsed)) : fallback;
}

function safeSessionId(value) {
  const normalized = String(value || "").replace(/[^A-Za-z0-9_-]/g, "-").slice(0, 48);
  return normalized || `pid-${process.pid}`;
}

function ensureRecord(value) {
  if (value === undefined) return {};
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    throw new AdapterError("INVALID_ARGUMENTS", "Tool arguments must be an object.");
  }
  return value;
}

function rejectUnknown(args, allowed) {
  const unknown = Object.keys(args).filter((key) => !allowed.includes(key));
  if (unknown.length) throw new AdapterError("INVALID_ARGUMENTS", `Unknown argument: ${unknown[0]}.`);
}

function stringArg(args, name, options = {}) {
  const value = args[name];
  if (value === undefined && options.optional) return undefined;
  if (typeof value !== "string" || (!options.allowEmpty && value.length === 0)) {
    throw new AdapterError("INVALID_ARGUMENTS", `${name} must be ${options.allowEmpty ? "a" : "a non-empty"} string.`);
  }
  if (value.length > (options.max ?? 500)) {
    throw new AdapterError("INVALID_ARGUMENTS", `${name} is too long.`);
  }
  return value;
}

function booleanArg(args, name, fallback = false) {
  const value = args[name];
  if (value === undefined) return fallback;
  if (typeof value !== "boolean") throw new AdapterError("INVALID_ARGUMENTS", `${name} must be a boolean.`);
  return value;
}

function numberArg(args, name, options) {
  const value = args[name];
  if (value === undefined && options.optional) return undefined;
  if (typeof value !== "number" || !Number.isFinite(value) || (options.integer && !Number.isInteger(value))) {
    throw new AdapterError("INVALID_ARGUMENTS", `${name} must be ${options.integer ? "an integer" : "a number"}.`);
  }
  if (value < options.min || value > options.max || (options.nonzero && value === 0)) {
    throw new AdapterError("INVALID_ARGUMENTS", `${name} is outside the supported range.`);
  }
  return value;
}

function enumArg(args, name, values, fallback) {
  const value = args[name] ?? fallback;
  if (!values.includes(value)) throw new AdapterError("INVALID_ARGUMENTS", `${name} is unsupported.`);
  return value;
}

function redact(text, sensitive = []) {
  let safe = String(text || "");
  for (const value of sensitive) {
    if (typeof value === "string" && value.length > 0) safe = safe.split(value).join("[redacted]");
  }
  return safe;
}

function truncateUtf8(text, maxBytes) {
  const value = String(text || "");
  if (Buffer.byteLength(value) <= maxBytes) return value;
  let end = Math.min(value.length, maxBytes);
  while (end > 0 && Buffer.byteLength(value.slice(0, end)) > maxBytes - 32) end -= 1;
  return `${value.slice(0, end)}\n[truncated]`;
}

function jsonContent(payload, maxBytes, isError = false) {
  const text = truncateUtf8(JSON.stringify(payload, null, 2), maxBytes);
  return { content: [{ type: "text", text }], ...(isError ? { isError: true } : {}) };
}

function parseJsonOutput(stdout, label) {
  try {
    return JSON.parse(stdout.trim());
  } catch {
    throw new AdapterError("INVALID_COMPUTERCTRL_OUTPUT", `${label} returned malformed JSON.`);
  }
}

function executableOnPath(command, env) {
  if (command.includes("/") || (process.platform === "win32" && command.includes("\\"))) {
    try {
      accessSync(command, constants.X_OK);
      return true;
    } catch {
      return false;
    }
  }
  return String(env.PATH || "").split(delimiter).some((entry) => {
    if (!entry) return false;
    try {
      accessSync(join(entry, command), constants.X_OK);
      return true;
    } catch {
      return false;
    }
  });
}

function resolveBackend(env) {
  const explicit = env.COMPUTERCTRL_BACKEND?.trim().toLowerCase();
  if (explicit === "wayland" || explicit === "x11") return explicit;
  if (env.XDG_SESSION_TYPE?.toLowerCase() === "wayland" || env.WAYLAND_DISPLAY) return "wayland";
  return "x11";
}

/** Default Wayland control socket — mirrors computerctrl/wayland_input runtime_dir(). Never /tmp. */
function defaultWaylandSocket(env) {
  if (env.COMPUTERCTRL_WL_SOCK?.trim()) return env.COMPUTERCTRL_WL_SOCK.trim();
  if (env.COMPUTERCTRL_STATE_DIR?.trim()) {
    return join(resolve(env.COMPUTERCTRL_STATE_DIR.trim()), "wayland.sock");
  }
  const runtimeHome = env.XDG_RUNTIME_DIR?.trim() || env.XDG_STATE_HOME?.trim() || join(homedir(), ".local", "state");
  return join(runtimeHome, "computerctrl", "wayland.sock");
}

/** Default sock_token path — under XDG_STATE_HOME/computerctrl (or COMPUTERCTRL_STATE_DIR). */
function defaultSockTokenPath(env) {
  if (env.COMPUTERCTRL_STATE_DIR?.trim()) {
    return join(resolve(env.COMPUTERCTRL_STATE_DIR.trim()), "sock_token");
  }
  const stateHome = env.XDG_STATE_HOME?.trim() || join(homedir(), ".local", "state");
  return join(stateHome, "computerctrl", "sock_token");
}

function probeSocket(socketPath, tokenPath, timeoutMs = 750, request = ["status"]) {
  return new Promise((resolveProbe) => {
    if (!existsSync(socketPath) || !existsSync(tokenPath)) {
      resolveProbe({ ready: false, state: "not_running" });
      return;
    }
    let settled = false;
    const finish = (value) => {
      if (settled) return;
      settled = true;
      socket.destroy();
      resolveProbe(value);
    };
    const socket = net.createConnection(socketPath);
    socket.setTimeout(timeoutMs);
    socket.once("connect", () => {
      let token;
      try {
        token = readFileSync(tokenPath, "utf8").trim();
      } catch {
        finish({ ready: false, state: "token_unavailable" });
        return;
      }
      socket.write(`${token}\n${JSON.stringify(request)}`);
    });
    let response = "";
    socket.on("data", (chunk) => {
      response += chunk.toString();
      if (Buffer.byteLength(response) > 65536) {
        finish({ ready: false, state: "oversized_status" });
        return;
      }
      if (response.length < 3) return;
      if (!response.startsWith("ok ")) {
        finish({ ready: false, state: response.startsWith("err auth") ? "authentication_failed" : "unhealthy" });
        return;
      }
      try {
        const detail = JSON.parse(response.slice(3));
        const ready = detail.alive !== false && detail.session === true &&
          detail.inputAuthorised === true && !detail.killed;
        finish({ ready, state: ready ? "ready" : detail.killed ? "stopped" : "unauthorized", detail });
      } catch {
        // Wait for the next chunk; Unix stream sockets do not preserve frames.
      }
    });
    socket.once("end", () => finish({ ready: false, state: "malformed_status" }));
    socket.once("timeout", () => finish({ ready: false, state: "timeout" }));
    socket.once("error", () => finish({ ready: false, state: "unreachable" }));
  });
}

export class ComputerCtrlAdapter {
  constructor(options = {}) {
    this.env = { ...process.env, ...(options.env ?? {}) };
    this.platform = options.platform ?? process.platform;
    this.python = this.env.COMPUTERCTRL_PYTHON?.trim() || "python3";
    this.script = resolve(this.env.COMPUTERCTRL_SCRIPT?.trim() || join(MODULE_DIR, "computerctrl.py"));
    this.helper = resolve(this.env.COMPUTERCTRL_WAYLAND_HELPER?.trim() || join(MODULE_DIR, "wayland_input.py"));
    this.timeoutMs = integerEnv(this.env, "COMPUTERCTRL_TIMEOUT_MS", DEFAULT_TIMEOUT_MS, 100, 120_000);
    this.authorizationTimeoutMs = integerEnv(
      this.env,
      "COMPUTERCTRL_AUTH_TIMEOUT_MS",
      DEFAULT_AUTH_TIMEOUT_MS,
      1_000,
      180_000,
    );
    this.maxBufferBytes = integerEnv(
      this.env,
      "COMPUTERCTRL_MAX_BUFFER_BYTES",
      DEFAULT_MAX_BUFFER_BYTES,
      1_024,
      16 * 1_048_576,
    );
    this.maxResultBytes = integerEnv(
      this.env,
      "COMPUTERCTRL_MAX_RESULT_BYTES",
      DEFAULT_MAX_RESULT_BYTES,
      1_024,
      1_048_576,
    );
    this.maxImageBytes = integerEnv(
      this.env,
      "COMPUTERCTRL_MAX_IMAGE_BYTES",
      DEFAULT_MAX_IMAGE_BYTES,
      1_024,
      32 * 1_048_576,
    );
    const artifactBase = resolve(
      this.env.COMPUTERCTRL_ARTIFACTS_DIR?.trim() ||
      join(this.env.XDG_STATE_HOME?.trim() || join(homedir(), ".local", "state"), "computerctrl", "mcp"),
    );
    this.sessionId = safeSessionId(this.env.COMPUTERCTRL_SESSION_ID);
    this.artifactDir = join(artifactBase, this.sessionId);
    mkdirSync(this.artifactDir, { recursive: true, mode: 0o700 });
    this.childEnv = {
      ...this.env,
      COMPUTERCTRL_SESSION_ID: this.sessionId,
      COMPUTERCTRL_MARKS: join(this.artifactDir, "marks.json"),
      COMPUTERCTRL_DIFF: join(this.artifactDir, "previous.json"),
      COMPUTERCTRL_TRACE: join(this.artifactDir, "trace.jsonl"),
    };
    this.artifactSequence = 0;
    this.daemon = null;
    this.privateSocket = null;
    this.privateToken = null;
    this.worker = null;
    this.workerPending = null;
    this.workerQueue = Promise.resolve();
    this.workerSequence = 0;
    this.workerEpoch = 0;
    this.inputReadyOverride = options.inputReadyOverride === true;
    this.lockHelper = join(MODULE_DIR, "session_lock.py");
    this._depCache = null;
  }

  _resolveDependencies(backend) {
    const key = `${backend}|${this.python}|${this.env.PATH || ""}`;
    if (this._depCache && this._depCache.key === key) {
      return this._depCache.value;
    }
    const value = backend === "wayland"
      ? {
          python: executableOnPath(this.python, this.env),
          tesseract: executableOnPath("tesseract", this.env),
          convert: executableOnPath("convert", this.env),
          wlCopy: executableOnPath("wl-copy", this.env),
        }
      : {
          python: executableOnPath(this.python, this.env),
          tesseract: executableOnPath("tesseract", this.env),
          import: executableOnPath("import", this.env),
          convert: executableOnPath("convert", this.env),
          xdotool: executableOnPath("xdotool", this.env),
        };
    this._depCache = { key, value };
    return value;
  }

  async sessionLock(action) {
    // Coordination only — not a security boundary. Uses session_lock.py next to the adapter.
    if (!existsSync(this.lockHelper)) {
      return { kind: "unavailable", message: "session_lock.py missing" };
    }
    try {
      const { stdout } = await new Promise((resolveRun, rejectRun) => {
        execFile(
          this.python,
          [
            "-c",
            "import json,sys; sys.path.insert(0, sys.argv[1]); import session_lock as sl; "
            + "a=sys.argv[2]; sid=sys.argv[3]; "
            + "print(json.dumps(sl.acquire(sid,'mcp') if a=='acquire' else sl.release(sid) if a=='release' else sl.check(sid)))",
            MODULE_DIR,
            action,
            this.sessionId,
          ],
          {
            env: this.childEnv,
            encoding: "utf8",
            timeout: 5_000,
            maxBuffer: 64_000,
            windowsHide: true,
          },
          (error, stdout, stderr) => {
            if (error) {
              rejectRun(new Error(stderr || error.message));
              return;
            }
            resolveRun({ stdout: String(stdout) });
          },
        );
      });
      return JSON.parse(stdout.trim());
    } catch (error) {
      return { kind: "error", message: truncateUtf8(String(error.message || error), 500) };
    }
  }

  nextArtifact(prefix) {
    this.artifactSequence += 1;
    return join(this.artifactDir, `${prefix}-${String(this.artifactSequence).padStart(4, "0")}.png`);
  }

  async run(args, options = {}) {
    if (!existsSync(this.script)) {
      throw new AdapterError("COMPUTERCTRL_NOT_FOUND", "ComputerCTRL is not installed or the configured script is unavailable.");
    }
    const sensitive = options.sensitive ?? [];
    const workerPath = join(dirname(this.script), "command_worker.py");
    if (this.env.COMPUTERCTRL_WORKER !== "0" && basename(this.script) === "computerctrl.py" && existsSync(workerPath)) {
      const epoch = this.workerEpoch;
      const task = this.workerQueue.then(async () => {
        if (epoch !== this.workerEpoch)
          throw new AdapterError("PREVIOUS_COMMAND_INTERRUPTED", "A previous command was interrupted. Inspect the desktop before submitting another action.");
        const result = await this.runWorker(workerPath, args, options);
        if (result.code !== 0)
          throw new AdapterError("COMPUTERCTRL_COMMAND_FAILED", truncateUtf8(redact(result.stderr, sensitive), 2000) || "Command failed; inspect before retrying.");
        return { stdout: result.stdout, stderr: redact(result.stderr, sensitive) };
      });
      this.workerQueue = task.catch(() => {});
      return task;
    }
    return new Promise((resolveRun, rejectRun) => {
      execFile(
        this.python,
        [this.script, ...args.map(String)],
        {
          env: this.childEnv,
          encoding: "utf8",
          timeout: options.timeoutMs ?? this.timeoutMs,
          maxBuffer: this.maxBufferBytes,
          windowsHide: true,
        },
        (error, stdout, stderr) => {
          if (error) {
            const code = error.killed || error.signal
              ? "COMPUTERCTRL_TIMEOUT"
              : error.code === "ERR_CHILD_PROCESS_STDIO_MAXBUFFER"
                ? "COMPUTERCTRL_OUTPUT_LIMIT"
                : "COMPUTERCTRL_COMMAND_FAILED";
            const detail = truncateUtf8(redact(stderr, sensitive).trim(), 2_000);
            rejectRun(new AdapterError(code, detail || "ComputerCTRL could not complete the requested action."));
            return;
          }
          resolveRun({ stdout: String(stdout), stderr: redact(stderr, sensitive) });
        },
      );
    });
  }

  stopWorker(message = "Worker stopped; the last action may have been delivered.", cancelLease = true) {
    if (cancelLease) this.cancelControl();
    this.workerEpoch++;
    if (this.worker) this.worker.kill("SIGTERM");
    this.worker = null;
    if (this.workerPending) {
      const pending = this.workerPending;
      this.workerPending = null;
      clearTimeout(pending.timer);
      pending.reject(new AdapterError("COMPUTERCTRL_WORKER_INTERRUPTED", message));
    }
  }

  runWorker(workerPath, args, options) {
    if (!this.worker) {
      const child = spawn(this.python, ["-u", workerPath], {
        env: this.childEnv, stdio: ["pipe", "pipe", "pipe"], windowsHide: true,
      });
      this.worker = child;
      let buffer = "";
      child.stdout.on("data", chunk => {
        if (this.worker !== child) return;
        buffer += chunk.toString();
        if (Buffer.byteLength(buffer) > this.maxBufferBytes * 2 + 4096) {
          this.stopWorker("Worker output exceeded its limit; do not retry input blindly.");
          return;
        }
        let end;
        while ((end = buffer.indexOf("\n")) >= 0) {
          const line = buffer.slice(0,end); buffer = buffer.slice(end+1);
          let result;
          try { result = JSON.parse(line); } catch {
            this.stopWorker("Invalid worker response; inspect the desktop before retrying."); return;
          }
          const pending = this.workerPending;
          if (!pending || result.id !== pending.id) {
            this.stopWorker("Worker response did not match the pending command."); return;
          }
          this.workerPending = null;
          clearTimeout(pending.timer);
          pending.resolve(result);
        }
      });
      child.stderr.on("data", () => {}); // Native library diagnostics cannot corrupt JSON output.
      child.once("error", () => { if (this.worker === child) this.stopWorker("Could not start the command worker."); });
      child.once("exit", () => { if (this.worker === child) this.stopWorker(); });
      child.stdin.on("error", () => { if (this.worker === child) this.stopWorker(); });
    }
    return new Promise((resolveRun, rejectRun) => {
      const id = ++this.workerSequence;
      const timer = setTimeout(() => this.stopWorker("Command timed out; input may have arrived. Inspect before retrying."), options.timeoutMs ?? this.timeoutMs);
      this.workerPending = { id, timer, resolve: resolveRun, reject: rejectRun };
      this.worker.stdin.write(JSON.stringify({ id, args: args.map(String), limit: this.maxBufferBytes }) + "\n");
    });
  }

  statePaths() {
    return {
      socketPath: this.privateSocket || defaultWaylandSocket(this.env),
      tokenPath: this.privateToken || defaultSockTokenPath(this.env),
    };
  }

  receiptPath() {
    const base = this.childEnv.XDG_RUNTIME_DIR || this.childEnv.XDG_STATE_HOME || join(homedir(), ".local", "state");
    const directory = this.childEnv.COMPUTERCTRL_STATE_DIR || join(base, "computerctrl");
    return join(directory, "leases", createHash("sha256").update(this.sessionId).digest("hex") + ".json");
  }

  receipt() {
    try { return JSON.parse(readFileSync(this.receiptPath(), "utf8")); } catch { return {}; }
  }

  cancelControl(removeReceipt = true) {
    const receipt = this.receipt();
    if (!/^[a-f0-9]{32}$/.test(receipt.leaseId || "")) return;
    const directory = join(dirname(dirname(this.receiptPath())), "control-cancel");
    mkdirSync(directory, { recursive: true, mode: 0o700 });
    writeFileSync(join(directory, receipt.leaseId), "", { mode: 0o600 });
    if (removeReceipt) { try { unlinkSync(this.receiptPath()); } catch {} }
  }

  async control(operation, label = this.sessionId, ttl = 60) {
    // Bypass the worker queue: release must fence an in-flight typing command.
    if (operation === "claim") {
      this.stopWorker("A new control claim cancels commands queued under the previous lease.");
    }
    if (operation === "release") {
      this.cancelControl(false); // Fence immediately, before Python startup.
      this.stopWorker("Control released; prior input may have arrived. Observe before continuing.", false);
    }
    const { stdout } = await new Promise((resolveRun, rejectRun) => {
      execFile(this.python, ["-c", "import json,sys;sys.path.insert(0,sys.argv[1]);import control_client as c;op=sys.argv[2];print(json.dumps(c.claim(sys.argv[3],float(sys.argv[4])) if op=='claim' else c.release() if op=='release' else c.request(['control_'+op])))", MODULE_DIR, operation, label, String(ttl)],
        { env: this.childEnv, encoding: "utf8", timeout: 7000, maxBuffer: 65536 },
        (error, stdout, stderr) => error ? rejectRun(new AdapterError("CONTROL_UNAVAILABLE", truncateUtf8(stderr || error.message, 1500))) : resolveRun({ stdout }));
    });
    return parseJsonOutput(stdout, "ComputerCTRL control");
  }

  async status() {
    const backend = resolveBackend(this.env);
    const supported = this.platform === "linux";
    const scriptAvailable = existsSync(this.script);
    const dependencies = this._resolveDependencies(backend);
    const observationReady = supported && scriptAvailable && dependencies.python &&
      dependencies.tesseract && dependencies.convert &&
      (backend === "wayland" || dependencies.import);
    let input;
    if (!supported) {
      input = { ready: false, state: "unsupported_platform", consentRequired: false };
    } else if (this.inputReadyOverride) {
      input = { ready: true, state: "test_override", consentRequired: false };
    } else if (backend === "x11") {
      input = {
        ready: Boolean(dependencies.xdotool),
        state: dependencies.xdotool ? "ready" : "dependency_missing",
        consentRequired: false,
      };
    } else {
      const paths = this.statePaths();
      const probe = await probeSocket(paths.socketPath, paths.tokenPath, 750,
        { protocol: 2, session: this.sessionId, lease: this.receipt().leaseToken, args: ["status"] });
      const ownership = probe.detail?.control;
      const ready = probe.ready && (!ownership?.supported || ownership.heldByCaller) && !probe.detail?.captureRecoveryRequired;
      input = {
        ...probe,
        ready,
        state: !probe.ready ? probe.state : probe.detail?.captureRecoveryRequired ? "capture_recovery_required" : ready ? "ready" : "control_required",
        control: ownership,
        backend: probe.detail?.inputBackend,
        consentRequired: (probe.detail?.inputBackend === "wlroots" || this.env.COMPUTERCTRL_WAYLAND_INPUT === "wlroots")
          ? false : !probe.ready && !probe.detail?.portalSession,
        recovery: ready
          ? undefined
          : probe.detail?.killed ? "Use Resume screen access in the ComputerCtrl menu; the saved permission is still valid."
          : probe.detail?.sessionRestartRequired ? "The display changed. Use Resume screen access in the ComputerCtrl menu to refresh the portal source; a newly selected monitor may require OS approval."
          : probe.detail?.captureRecoveryRequired ? "Claim control, call computer_recover_capture, then observe again."
          : (probe.detail?.inputSession || probe.detail?.portalSession) ? "Call computer_claim_control. If another agent owns control, wait for release or expiry."
          : "Call computer_authorize_input to start Wayland input and approve any portal prompt shown.",
      };
    }
    const lock = backend === "wayland" && input.detail?.control?.supported ? { kind: "broker", purpose: "daemon singleton; agent ownership is input.control" } : await this.sessionLock("check");
    return {
      adapter: { name: "computerctrl-mcp", version: SERVER_VERSION },
      platform: this.platform,
      supported,
      backend,
      inputBackend: input.detail?.inputBackend || (backend === "x11" ? "x11" : undefined),
      script: { available: scriptAvailable, name: basename(this.script) },
      dependencies,
      observation: {
        ready: Boolean(observationReady),
        state: supported ? (observationReady ? "ready" : "dependency_missing") : "unsupported_platform",
      },
      input,
      sessionLock: lock,
      artifactSession: this.sessionId,
      ...(supported ? {} : { recovery: "ComputerCTRL currently supports Linux Wayland and X11 only." }),
    };
  }

  async requireObservation() {
    const status = await this.status();
    if (!status.supported) throw new AdapterError("UNSUPPORTED_PLATFORM", status.recovery);
    if (!status.observation.ready) {
      throw new AdapterError("OBSERVATION_UNAVAILABLE", "ComputerCTRL observation dependencies are incomplete; inspect computer_status.");
    }
  }

  async requireInput() {
    const status = await this.status();
    if (!status.supported) throw new AdapterError("UNSUPPORTED_PLATFORM", status.recovery);
    if (!status.input.ready) {
      throw new AdapterError(
        "INPUT_AUTHORIZATION_REQUIRED",
        status.input.recovery || "ComputerCTRL desktop input is unavailable; inspect computer_status.",
      );
    }
  }

  async requireCapture() {
    const status = await this.status();
    if (!status.supported || status.backend !== "wayland" ||
        (!this.inputReadyOverride && !(status.input.detail?.inputSession || status.input.detail?.portalSession))) {
      throw new AdapterError("CAPTURE_AUTHORIZATION_REQUIRED", "Start screen access before using the shared screen stream.");
    }
  }

  async authorizeInput() {
    const current = await this.status();
    if (!current.supported) throw new AdapterError("UNSUPPORTED_PLATFORM", current.recovery);
    if (current.backend === "x11" || current.input.ready || current.input.detail?.inputSession || current.input.detail?.portalSession) return current;
    if (!existsSync(this.helper)) {
      throw new AdapterError("WAYLAND_HELPER_NOT_FOUND", "The ComputerCTRL Wayland helper is unavailable.");
    }
    if (this.daemon) throw new AdapterError("AUTHORIZATION_IN_PROGRESS", "Wayland input authorization is already in progress.");

    // Fail early if another agent already holds the exclusive desktop lock.
    const lock = await this.sessionLock("check");
    if (lock.kind === "blocked") {
      throw new AdapterError(
        "SESSION_LOCKED",
        lock.message || (
          `ComputerCTRL input is in use by session ${lock.by || "?"} `
          + `(pid ${lock.pid || "?"}). Call computer_end_session there, or wait.`
        ),
      );
    }

    const runtimeStateHome = join(this.artifactDir, "runtime-state");
    mkdirSync(join(runtimeStateHome, "computerctrl"), { recursive: true, mode: 0o700 });
    this.privateSocket = join(this.artifactDir, "wayland.sock");
    this.privateToken = join(runtimeStateHome, "computerctrl", "sock_token");
    this.stopWorker(); // The private session changes environment and control paths.
    this.childEnv = {
      ...this.childEnv,
      COMPUTERCTRL_SESSION_ID: this.sessionId,
      XDG_STATE_HOME: runtimeStateHome,
      COMPUTERCTRL_WL_SOCK: this.privateSocket,
    };

    return new Promise((resolveAuthorization, rejectAuthorization) => {
      const daemon = spawn(this.python, [this.helper, "daemon"], {
        env: this.childEnv,
        stdio: ["ignore", "pipe", "pipe"],
        windowsHide: true,
      });
      this.daemon = daemon;
      let stdout = "";
      let stderr = "";
      let settled = false;
      const finish = async (error) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        if (error) {
          daemon.kill("SIGTERM");
          this.daemon = null;
          rejectAuthorization(error);
          return;
        }
        const next = await this.status();
        if (!next.input.detail?.inputAuthorised) {
          daemon.kill("SIGTERM");
          this.daemon = null;
          rejectAuthorization(new AdapterError("WAYLAND_AUTHORIZATION_FAILED", "The Wayland input session did not become ready."));
          return;
        }
        resolveAuthorization(next);
      };
      const timer = setTimeout(() => finish(new AdapterError(
        "WAYLAND_AUTHORIZATION_TIMEOUT",
        "Timed out waiting for the Wayland consent prompt. Retry and approve screen sharing plus remote control.",
      )), this.authorizationTimeoutMs);
      daemon.stdout.on("data", (chunk) => {
        stdout = truncateUtf8(stdout + chunk.toString(), 8_192);
        if (stdout.includes("DAEMON_LOCKED")) {
          void finish(new AdapterError(
            "SESSION_LOCKED",
            "Another ComputerCTRL session holds the exclusive desktop lock.",
          ));
        } else if (stdout.includes("DAEMON_HOLLOW")) {
          void finish(new AdapterError(
            "WAYLAND_AUTHORIZATION_DENIED",
            "The Wayland consent prompt was denied or only partly approved.",
          ));
        } else if (stdout.includes("DAEMON_READY")) {
          setTimeout(() => void finish(), 50);
        }
      });
      daemon.stderr.on("data", (chunk) => {
        stderr = truncateUtf8(stderr + chunk.toString(), 8_192);
      });
      daemon.once("error", () => void finish(new AdapterError(
        "WAYLAND_DAEMON_FAILED",
        "The Wayland input daemon could not start.",
      )));
      daemon.once("exit", (code) => {
        if (!settled) void finish(new AdapterError(
          "WAYLAND_DAEMON_FAILED",
          code === 0 && /HOLLOW_SESSION/.test(stderr)
            ? "The Wayland consent prompt was not fully approved."
            : /DAEMON_LOCKED|session locked|in use by session/i.test(stderr)
              ? "Another ComputerCTRL session holds the exclusive desktop lock."
            : "The Wayland input daemon exited before becoming ready.",
        ));
      });
    });
  }

  async endSession() {
    const hadDaemon = Boolean(this.daemon && !this.daemon.killed);
    this.close();
    // The tray owns an external desktop daemon. Do not remove its lock merely
    // because this client used the same cooperative desktop session identity.
    const lock = await this.sessionLock(hadDaemon ? "release" : "check");
    const status = await this.status();
    return {
      success: true,
      action: "end_session",
      stoppedDaemon: hadDaemon,
      sessionLock: lock,
      input: status.input,
      artifactSession: this.sessionId,
    };
  }

  imageContent(path, includeImage, mimeType = "image/png") {
    if (!includeImage) return [];
    if (!existsSync(path)) throw new AdapterError("CAPTURE_MISSING", "ComputerCTRL did not produce the expected image artifact.");
    const size = statSync(path).size;
    if (size > this.maxImageBytes) {
      throw new AdapterError("IMAGE_LIMIT", "The captured image exceeds the configured MCP image limit.");
    }
    return [{ type: "image", data: readFileSync(path).toString("base64"), mimeType }];
  }

  async call(name, rawArguments = {}) {
    try {
      const args = ensureRecord(rawArguments);
      if (name === "computer_status") {
        rejectUnknown(args, []);
        return jsonContent(await this.status(), this.maxResultBytes);
      }
      if (name === "computer_surroundings") {
        rejectUnknown(args, ["x", "y", "width", "height", "ocr", "includeImage", "waitForText", "timeoutSeconds"]);
        const x = numberArg(args, "x", { optional: true, integer: true, min: 0 });
        const y = numberArg(args, "y", { optional: true, integer: true, min: 0 });
        if ((x == null) !== (y == null)) throw new AdapterError("INVALID_ARGUMENTS", "Supply both x and y, or neither.");
        const width = numberArg(args, "width", { optional: true, integer: true, min: 64, max: 1024 }) ?? 480;
        const height = numberArg(args, "height", { optional: true, integer: true, min: 64, max: 1024 }) ?? 320;
        await this.requireCapture();
        const path = this.nextArtifact("surroundings");
        const command = ["surroundings", path, "--width", String(width), "--height", String(height)];
        if (x != null) command.push("--x", String(x), "--y", String(y));
        const ocr = booleanArg(args, "ocr", true);
        if (!ocr) command.push("--no-ocr");
        const waitText=stringArg(args,"waitForText",{optional:true,max:300});
        const seconds=numberArg(args,"timeoutSeconds",{optional:true,integer:false,min:.05,max:10}) ?? 3;
        if (waitText && !ocr) throw new AdapterError("INVALID_ARGUMENTS","Waiting for text requires OCR.");
        if (waitText) command.push(`--wait-text=${waitText}`,"--timeout",String(seconds));
        const { stdout } = await this.run(command,{timeoutMs:Math.max(this.timeoutMs,seconds*1000+5000),sensitive:waitText?[waitText]:[]});
        const detail = parseJsonOutput(stdout, "ComputerCTRL surroundings");
        return { content: [...this.imageContent(path, booleanArg(args, "includeImage", true)),
          ...jsonContent(detail, this.maxResultBytes).content], ...(detail.wait?.matched===false?{isError:true}:{}) };
      }
      if (name === "computer_artifact" || name === "computer_wait_artifact") {
        const waiting = name === "computer_wait_artifact";
        rejectUnknown(args, waiting ? ["path", "format", "changedSince", "timeoutSeconds", "stableSeconds"] : ["path", "format"]);
        const path = stringArg(args, "path", { max: 4096 });
        const format = stringArg(args, "format", { optional: true, max: 8 }) || "file";
        if (!["file", "png", "json", "zip"].includes(format)) throw new AdapterError("INVALID_ARGUMENTS", "Invalid artifact format");
        const command = [waiting ? "wait-artifact" : "artifact", `--format=${format}`];
        const seconds = waiting ? numberArg(args, "timeoutSeconds", { optional: true, integer: false, min: .05, max: 120 }) ?? 10 : 5;
        if (waiting) {
          command.push("--timeout", String(seconds), "--stable-for", String(numberArg(args, "stableSeconds", { optional: true, integer: false, min: .05, max: 10 }) ?? .5));
          const baseline = stringArg(args, "changedSince", { optional: true, max: 64 });
          if (baseline) command.push(`--changed-since=${baseline}`);
        }
        const { stdout } = await this.run([...command, "--", path], { timeoutMs: seconds * 1000 + 3000 });
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL artifact"), this.maxResultBytes);
      }
      if (name === "computer_authorize_input") {
        rejectUnknown(args, []);
        return jsonContent(await this.authorizeInput(), this.maxResultBytes);
      }
      if (name === "computer_end_session") {
        rejectUnknown(args, []);
        return jsonContent(await this.endSession(), this.maxResultBytes);
      }
      if (["computer_claim_control", "computer_renew_control", "computer_release_control"].includes(name)) {
        const operation = name.split("_")[1];
        rejectUnknown(args, operation === "claim" ? ["label", "ttlSeconds"] : []);
        const label = stringArg(args, "label", { optional: true, max: 128 }) || this.sessionId;
        const ttl = numberArg(args, "ttlSeconds", { optional: true, integer: false, min: 5, max: 300 }) ?? 60;
        return jsonContent(await this.control(operation, label, ttl), this.maxResultBytes);
      }
      if (name === "computer_recover_capture") {
        rejectUnknown(args, []);
        const { stdout } = await this.run(["recover-capture"]);
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL capture recovery"), this.maxResultBytes);
      }
      if (name === "computer_screenshot") {
        rejectUnknown(args, ["grid", "region", "includeImage"]);
        await this.requireObservation();
        const path = this.nextArtifact("screenshot");
        const command = ["screenshot", path];
        if (booleanArg(args, "grid")) command.push("--grid");
        const region = stringArg(args, "region", { optional: true, max: 100 });
        if (region) {
          if (!/^-?\d+,-?\d+,\d+,\d+$/.test(region)) {
            throw new AdapterError("INVALID_ARGUMENTS", "region must be x,y,width,height.");
          }
          command.push("--region", region);
        }
        await this.run(command);
        const includeImage = booleanArg(args, "includeImage", true);
        return {
          content: [
            ...this.imageContent(path, includeImage),
            { type: "text", text: JSON.stringify({ success: true, artifact: path, imageIncluded: includeImage }) },
          ],
        };
      }
      if (name === "computer_frame") {
        rejectUnknown(args, ["includeImage", "metaOnly", "format", "maxWidth"]);
        const status = await this.status();
        if (!status.supported) throw new AdapterError("UNSUPPORTED_PLATFORM", status.recovery);
        if (!status.observation.ready) {
          throw new AdapterError("OBSERVATION_UNAVAILABLE", "ComputerCTRL observation dependencies are incomplete; inspect computer_status.");
        }
        // Emergency stop blocks input, not observation of an approved stream.
        if (status.backend !== "wayland" ||
            (!this.inputReadyOverride && !(status.input.detail?.inputSession || status.input.detail?.portalSession))) {
          throw new AdapterError("CAPTURE_AUTHORIZATION_REQUIRED", "Start screen access before using the shared screen stream.");
        }
        const metaOnly = booleanArg(args, "metaOnly", false);
        if (metaOnly) {
          const { stdout } = await this.run(["frame", "--meta"]);
          return jsonContent(
            { success: true, ...(parseJsonOutput(stdout, "ComputerCTRL frame --meta") || {}) },
            this.maxResultBytes,
          );
        }
        const format = stringArg(args, "format", { optional: true, max: 10 }) || "png";
        if (format !== "png" && format !== "jpeg") {
          throw new AdapterError("INVALID_ARGUMENTS", "format must be png or jpeg.");
        }
        const maxWidth = numberArg(args, "maxWidth", { optional: true, integer: true, min: 320, max: 4096 });
        const ext = format === "jpeg" ? "jpg" : "png";
        const path = this.nextArtifact("frame").replace(/\.png$/, `.${ext}`);
        const command = ["frame", path];
        if (format !== "png") command.push("--format", format);
        if (maxWidth != null) command.push("--max-width", String(maxWidth));
        const { stdout } = await this.run(command);
        const detail = parseJsonOutput(stdout, "ComputerCTRL frame") || {};
        if (detail.ok === false) {
          throw new AdapterError(
            "FRAME_UNAVAILABLE",
            detail.error || detail.message || "Live PipeWire frame is unavailable; authorize input and ensure GStreamer pipewiresrc works.",
          );
        }
        const includeImage = booleanArg(args, "includeImage", true);
        const mimeType = detail.mimeType || (format === "jpeg" ? "image/jpeg" : "image/png");
        return {
          content: [
            ...this.imageContent(path, includeImage, mimeType),
            {
              type: "text",
              text: JSON.stringify({
                success: true,
                artifact: path,
                imageIncluded: includeImage,
                mimeType,
                ageMs: detail.ageMs,
                width: detail.width,
                height: detail.height,
                screenSize: detail.screenSize,
                coordinateScale: detail.coordinateScale ?? 1,
                source: detail.source || "pipewire",
                captureId: detail.captureId,
                screenIndex: detail.screenIndex,
              }),
            },
          ],
        };
      }
      if (name === "computer_scan") {
        rejectUnknown(args, ["diff", "grid", "icons", "window", "force", "maxMarks", "includeImage", "thorough", "region"]);
        await this.requireObservation();
        const path = this.nextArtifact("scan");
        const command = ["scan", path];
        if (booleanArg(args, "diff")) command.push("--diff");
        if (booleanArg(args, "grid")) command.push("--grid");
        if (booleanArg(args, "icons")) command.push("--icons");
        const window = stringArg(args, "window", { optional: true, max: 200 });
        if (window) command.push(`--window=${window}`);
        if (booleanArg(args, "force")) command.push("--no-cache");
        if (booleanArg(args, "thorough")) command.push("--thorough");
        const region = stringArg(args, "region", { optional: true, max: 100 });
        if (region) {
          if (!/^\d+,\d+,\d+,\d+$/.test(region)) throw new AdapterError("INVALID_ARGUMENTS", "region must be x,y,width,height.");
          command.push("--region", region);
        }
        const { stdout } = await this.run(command, { timeoutMs: Math.max(this.timeoutMs, 60_000) });
        const arrayStart = stdout.lastIndexOf("\n[") + 1;
        if (arrayStart < 0) throw new AdapterError("INVALID_COMPUTERCTRL_OUTPUT", "ComputerCTRL scan returned no mark list.");
        const marks = parseJsonOutput(stdout.slice(arrayStart), "ComputerCTRL scan");
        if (!Array.isArray(marks)) throw new AdapterError("INVALID_COMPUTERCTRL_OUTPUT", "ComputerCTRL scan marks were malformed.");
        const diffLine = stdout.match(/^DIFF (.+)$/m)?.[1];
        const maxMarks = numberArg(args, "maxMarks", { optional: true, integer: true, min: 1, max: 500 }) ?? 200;
        const includeImage = booleanArg(args, "includeImage", false);
        const payload = {
          success: true,
          totalMarks: marks.length,
          marks: marks.slice(0, maxMarks),
          truncated: marks.length > maxMarks,
          artifact: path,
          imageIncluded: includeImage,
          ...(diffLine ? { diff: parseJsonOutput(diffLine, "ComputerCTRL scan diff") } : {}),
        };
        return {
          content: [
            ...this.imageContent(path, includeImage),
            { type: "text", text: truncateUtf8(JSON.stringify(payload, null, 2), this.maxResultBytes) },
          ],
        };
      }
      if (name === "computer_find") {
        rejectUnknown(args, ["text"]);
        const text = stringArg(args, "text", { max: 500 });
        const { stdout } = await this.run(["find", "--", text]);
        return jsonContent({ success: true, matches: parseJsonOutput(stdout, "ComputerCTRL find") }, this.maxResultBytes);
      }
      if (name === "computer_wait_for") {
        rejectUnknown(args, ["text", "timeoutSeconds", "window"]);
        await this.requireObservation();
        const text = stringArg(args, "text", { max: 500 });
        const timeoutSeconds = numberArg(args, "timeoutSeconds", { optional: true, integer: false, min: 0.5, max: 120 }) ?? 15;
        const command = ["wait_for", "--timeout", String(timeoutSeconds)];
        const window = stringArg(args, "window", { optional: true, max: 200 });
        if (window) command.push(`--window=${window}`);
        command.push("--", text);
        const { stdout } = await this.run(command, { timeoutMs: Math.ceil(timeoutSeconds * 1_000) + 5_000 });
        return jsonContent({ success: true, mark: parseJsonOutput(stdout, "ComputerCTRL wait_for") }, this.maxResultBytes);
      }
      if (name === "computer_cursor") {
        rejectUnknown(args, []);
        if (resolveBackend(this.env) === "wayland") await this.requireCapture();
        const { stdout } = await this.run(["cursorpos"]);
        return jsonContent({ success: true, cursor: parseJsonOutput(stdout, "ComputerCTRL cursor") }, this.maxResultBytes);
      }
      if (name === "computer_wait_text") {
        rejectUnknown(args, ["text", "window", "timeoutSeconds"]);
        const text = stringArg(args, "text", { max: 500 });
        const window = stringArg(args, "window", { max: 300 });
        const seconds = numberArg(args, "timeoutSeconds", { optional: true, integer: false, min: .05, max: 120 }) ?? 5;
        const { stdout } = await this.run(["wait-text", `--window=${window}`, "--timeout", String(seconds), "--", text],
          { timeoutMs: seconds * 1000 + 3000, sensitive: [text] });
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL outcome"), this.maxResultBytes);
      }
      if (name === "computer_windows") {
        rejectUnknown(args, []);
        const { stdout } = await this.run(["windows"]);
        return jsonContent({ success: true, windows: parseJsonOutput(stdout, "ComputerCTRL windows") }, this.maxResultBytes);
      }
      if (name === "computer_screens" || name === "computer_select_screen") {
        rejectUnknown(args, name === "computer_screens" ? [] : ["index"]);
        await this.requireCapture();
        const command = name === "computer_screens" ? ["screens"] : ["select-screen", String(numberArg(args, "index", { integer: true, min: 0, max: 63 }))];
        const { stdout } = await this.run(command);
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL screens"), this.maxResultBytes);
      }
      if (name === "computer_inspect") {
        rejectUnknown(args, ["window", "includeText"]);
        const command = ["inspect"];
        const window = stringArg(args, "window", { optional: true, max: 200 });
        if (window) command.push(`--window=${window}`);
        if (booleanArg(args, "includeText")) command.push("--include-text");
        const { stdout } = await this.run(command);
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL inspect"), this.maxResultBytes);
      }
      if (name === "computer_interact") {
        rejectUnknown(args, ["target", "name", "role", "action"]);
        await this.requireInput();
        const target = stringArg(args, "target", { max: 300 });
        const label = stringArg(args, "name", { allowEmpty: true, max: 300 });
        const role = stringArg(args, "role", { max: 80 });
        const action = stringArg(args, "action", { max: 20 });
        if (!/^a11y:\d+(\.\d+)*@[a-f0-9]{16}$/.test(target) || !["click", "press", "activate", "toggle", "focus", "doDefault", "jump"].includes(action))
          throw new AdapterError("INVALID_ARGUMENTS", "Invalid semantic target or action.");
        const { stdout } = await this.run(["interact", target, `--name=${label}`, `--role=${role}`, `--action=${action}`]);
        return jsonContent(parseJsonOutput(stdout, "ComputerCTRL interact"), this.maxResultBytes);
      }

      if (!MUTATION_TOOL_NAMES.has(name)) {
        throw new AdapterError("UNKNOWN_TOOL", `Unknown ComputerCTRL tool: ${name}.`);
      }
      await this.requireInput();
      if (name === "computer_move") {
        rejectUnknown(args, ["x","y"]);
        const x=numberArg(args,"x",{integer:true,min:0,max:100000});
        const y=numberArg(args,"y",{integer:true,min:0,max:100000});
        await this.run(["move",String(x),String(y)]);
        return jsonContent({success:true,action:"move",commandedPosition:[x,y],deliveryVerified:false},this.maxResultBytes);
      }
      if (name === "computer_tap") {
        rejectUnknown(args, ["target", "button", "double", "expect", "human", "hoverMs"]);
        const target = args.target;
        if (!((Number.isInteger(target) && target >= 1) || (typeof target === "string" && target.length > 0 && target.length <= 500))) {
          throw new AdapterError("INVALID_ARGUMENTS", "target must be a mark number or visible text.");
        }
        const command = ["tap"];
        const button = enumArg(args, "button", ["left", "right", "middle"], "left");
        if (button !== "left") command.push("--button", button);
        if (booleanArg(args, "double")) command.push("--double");
        const expect = stringArg(args, "expect", { optional: true, max: 500 });
        if (expect) command.push(`--expect=${expect}`);
        if (booleanArg(args, "human")) command.push("--human");
        const hoverMs = numberArg(args, "hoverMs", { optional: true, integer: true, min: 0, max: 5000 });
        if (hoverMs != null) command.push("--hover-ms", String(hoverMs));
        command.push("--", String(target));
        const { stdout } = await this.run(command);
        return jsonContent({ success: true, result: truncateUtf8(stdout.trim(), 4_000) }, this.maxResultBytes);
      }
      if (name === "computer_fill") {
        rejectUnknown(args, ["label", "text", "dx", "dy", "expectWindow"]);
        const label = stringArg(args, "label", { max: 500 });
        const text = stringArg(args, "text", { allowEmpty: true, max: 20_000 });
        const dx = numberArg(args, "dx", { optional: true, integer: true, min: -2_000, max: 2_000 }) ?? 0;
        const dy = numberArg(args, "dy", { optional: true, integer: true, min: -2_000, max: 2_000 }) ?? 18;
        const command = ["fill", "--dx", String(dx), "--dy", String(dy)];
        const expected = stringArg(args, "expectWindow", { optional: true, max: 300 });
        if (expected) command.push(`--expect-window=${expected}`);
        command.push("--", label, text);
        await this.run(command, { sensitive: [text] });
        return jsonContent({ success: true, action: "fill", label, characters: text.length }, this.maxResultBytes);
      }
      if (name === "computer_slider") {
        rejectUnknown(args, ["value", "x", "y", "min", "max", "width", "via"]);
        const value = numberArg(args, "value", { integer: true });
        const command = ["slider", String(value)];
        for (const [key, flag] of [["x", "--x"], ["y", "--y"], ["min", "--min"], ["max", "--max"]]) {
          const parsed = numberArg(args, key, { optional: true, integer: true });
          if (parsed != null) command.push(flag, String(parsed));
        }
        const width = numberArg(args, "width", { optional: true, integer: true, min: 1 });
        if (width != null) command.push("--width", String(width));
        const via = enumArg(args, "via", ["keys", "track"], "keys");
        if (via !== "keys") command.push("--via", via);
        const { stdout } = await this.run(command);
        return jsonContent({ success: true, action: "slider", result: truncateUtf8(stdout.trim(), 2_000) }, this.maxResultBytes);
      }
      if (name === "computer_paste" || name === "computer_type") {
        rejectUnknown(args, ["text", "expectWindow", "expectField"]);
        const maximum = name === "computer_paste" ? 100_000 : 20_000;
        const text = stringArg(args, "text", { allowEmpty: true, max: maximum });
        const command = [name === "computer_paste" ? "paste" : "type"];
        for (const [key, flag] of [["expectWindow", "--expect-window"], ["expectField", "--expect-field"]]) {
          const expected = stringArg(args, key, { optional: true, max: 300 });
          if (expected) command.push(`${flag}=${expected}`);
        }
        command.push("--", text);
        await this.run(command, { sensitive: [text] });
        return jsonContent({ success: true, action: name.slice("computer_".length), characters: text.length }, this.maxResultBytes);
      }
      if (name === "computer_key") {
        rejectUnknown(args, ["sequence", "expectWindow", "expectField"]);
        const sequence = stringArg(args, "sequence", { max: 100 });
        const command = ["key"];
        for (const [key, flag] of [["expectWindow", "--expect-window"], ["expectField", "--expect-field"]]) {
          const expected = stringArg(args, key, { optional: true, max: 300 });
          if (expected) command.push(`${flag}=${expected}`);
        }
        command.push("--", sequence);
        await this.run(command);
        return jsonContent({ success: true, action: "key", sequence }, this.maxResultBytes);
      }
      if (name === "computer_scroll") {
        rejectUnknown(args, ["amount"]);
        const amount = numberArg(args, "amount", { integer: true, min: -100, max: 100, nonzero: true });
        await this.run(["scroll", String(amount)]);
        return jsonContent({ success: true, action: "scroll", amount }, this.maxResultBytes);
      }
      if (name === "computer_click") {
        rejectUnknown(args, ["x", "y", "button", "double", "human", "hoverMs"]);
        const x = numberArg(args, "x", { integer: true, min: 0, max: 100_000 });
        const y = numberArg(args, "y", { integer: true, min: 0, max: 100_000 });
        const button = enumArg(args, "button", ["left", "right", "middle"], "left");
        const command = ["click", String(x), String(y), "--button", button];
        if (booleanArg(args, "double")) command.push("--double");
        if (booleanArg(args, "human")) command.push("--human");
        const hoverMs = numberArg(args, "hoverMs", { optional: true, integer: true, min: 0, max: 5000 });
        if (hoverMs != null) command.push("--hover-ms", String(hoverMs));
        await this.run(command);
        return jsonContent({ success: true, action: "click", x, y, button, human: booleanArg(args, "human") }, this.maxResultBytes);
      }
      if (name === "computer_switch_window") {
        rejectUnknown(args, ["title"]);
        const title = stringArg(args, "title", { max: 500 });
        const { stdout } = await this.run(["switchwin", "--", title]);
        return jsonContent({ success: true, result: parseJsonOutput(stdout, "ComputerCTRL switchwin") }, this.maxResultBytes);
      }
      throw new AdapterError("UNKNOWN_TOOL", `Unknown ComputerCTRL tool: ${name}.`);
    } catch (error) {
      const code = error instanceof AdapterError ? error.code : "INTERNAL_ERROR";
      const message = error instanceof AdapterError ? error.message : "ComputerCTRL adapter failed safely.";
      return jsonContent({ success: false, code, error: truncateUtf8(message, 2_000) }, this.maxResultBytes, true);
    }
  }

  close() {
    this.cancelControl();
    this.stopWorker();
    if (this.daemon && !this.daemon.killed) this.daemon.kill("SIGTERM");
    this.daemon = null;
  }
}

export function createRequestHandler(adapter = new ComputerCtrlAdapter()) {
  return async function handleRequest(request) {
    if (!request || typeof request !== "object" || Array.isArray(request)) {
      return { jsonrpc: "2.0", id: null, error: { code: -32600, message: "Invalid Request" } };
    }
    const { id, method, params } = request;
    if (id === undefined) return null;
    if (method === "initialize") {
      return {
        jsonrpc: "2.0",
        id,
        result: {
          protocolVersion: params?.protocolVersion || DEFAULT_PROTOCOL_VERSION,
          capabilities: { tools: {} },
          serverInfo: { name: "computerctrl-mcp", version: SERVER_VERSION },
        },
      };
    }
    if (method === "ping") return { jsonrpc: "2.0", id, result: {} };
    if (method === "tools/list") {
      return { jsonrpc: "2.0", id, result: { tools: TOOL_DEFINITIONS } };
    }
    if (method === "tools/call") {
      const name = params?.name;
      if (typeof name !== "string" || name.length === 0) {
        return { jsonrpc: "2.0", id, error: { code: -32602, message: "Missing tool name" } };
      }
      return {
        jsonrpc: "2.0",
        id,
        result: await adapter.call(name, params?.arguments),
      };
    }
    return { jsonrpc: "2.0", id, error: { code: -32601, message: `Method not found: ${method}` } };
  };
}

export function startStdioServer(adapter = new ComputerCtrlAdapter()) {
  const handleRequest = createRequestHandler(adapter);
  const write = (message) => process.stdout.write(`${JSON.stringify(message)}\n`);
  let buffer = "";
  let inFlight = 0;
  let endRequested = false;
  let shuttingDown = false;
  const shutdown = () => {
    if (shuttingDown) return;
    shuttingDown = true;
    adapter.close();
    // Flush responses already queued on stdout before exiting. This matters
    // for one-shot protocol probes that close stdin immediately after calls.
    process.stdout.write("", () => process.exit(0));
  };
  const maybeShutdown = () => {
    if (endRequested && inFlight === 0) shutdown();
  };
  process.stdin.setEncoding("utf8");
  process.stdin.on("data", (chunk) => {
    buffer += chunk;
    const lines = buffer.split("\n");
    buffer = lines.pop() || "";
    for (const raw of lines) {
      const line = raw.trim();
      if (!line) continue;
      let request;
      try {
        request = JSON.parse(line);
      } catch {
        write({ jsonrpc: "2.0", id: null, error: { code: -32700, message: "Parse error" } });
        continue;
      }
      inFlight += 1;
      void handleRequest(request)
        .then((response) => {
          if (response) write(response);
        })
        .catch(() => write({ jsonrpc: "2.0", id: request?.id ?? null, error: { code: -32603, message: "Internal error" } }))
        .finally(() => {
          inFlight -= 1;
          maybeShutdown();
        });
    }
  });
  process.stdin.on("end", () => {
    endRequested = true;
    maybeShutdown();
  });
  process.once("SIGINT", shutdown);
  process.once("SIGTERM", shutdown);
  return adapter;
}

const invokedPath = process.argv[1] && existsSync(resolve(process.argv[1])) ? realpathSync(resolve(process.argv[1])) : "";
if (invokedPath === realpathSync(fileURLToPath(import.meta.url))) startStdioServer();
