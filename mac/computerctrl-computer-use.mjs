#!/usr/bin/env node
/** Computer Use-style client for the native ComputerCTRL macOS host. */
import { createHash, randomUUID } from "node:crypto";
import { constants } from "node:fs";
import { chmod, lstat, mkdir, open, readdir, unlink, writeFile } from "node:fs/promises";
import net from "node:net";
import os from "node:os";
import { isAbsolute, join, resolve } from "node:path";
import { pathToFileURL } from "node:url";

const PROTOCOL_VERSION = 1;
const MAX_RESPONSE_BYTES = 8 * 1024 * 1024;
const MAX_HANDSHAKE_BYTES = 64 * 1024;
const MAX_STATE_CACHE_ENTRIES = 64;
export const COMPUTERCTRL_COMPUTER_USE_VERSION = "0.9.0";

export class ComputerCtrlUseError extends Error {
  constructor(code, message, detail = {}) {
    super(message);
    this.name = "ComputerCtrlUseError";
    this.code = code || "COMPUTERCTRL_USE_ERROR";
    this.detail = detail;
  }
}

function requiredString(value, name, maximum = 20_000) {
  if (typeof value !== "string" || value.length < 1 || value.length > maximum) {
    throw new ComputerCtrlUseError("INVALID_ARGUMENTS", `${name} must be a non-empty string.`);
  }
  return value;
}

function stringValue(value, name, maximum = 20_000) {
  if (typeof value !== "string" || value.length > maximum) {
    throw new ComputerCtrlUseError("INVALID_ARGUMENTS", `${name} must be a string no longer than ${maximum} characters.`);
  }
  return value;
}

function optionalIndex(value, name = "element_index") {
  if (value === undefined) return undefined;
  if (!Number.isInteger(value) || value < 0 || value > 999) {
    throw new ComputerCtrlUseError("INVALID_ARGUMENTS", `${name} must be a current element index.`);
  }
  return value;
}

function requiredIndex(value, name = "element_index") {
  const index = optionalIndex(value, name);
  if (index === undefined) {
    throw new ComputerCtrlUseError("INVALID_ARGUMENTS", `${name} is required.`);
  }
  return index;
}

export class MacHostTransport {
  constructor(options = {}) {
    this.stateDirectory = resolve(
      options.stateDirectory
      || process.env.COMPUTERCTRL_MACOS_APP_STATE
      || join(os.homedir(), "Library", "Application Support", "ComputerCTRL"),
    );
    this.sessionId = options.sessionId ?? `computer-use-${process.pid}-${randomUUID()}`;
    requiredString(this.sessionId, "sessionId", 200);
    this.clientPid = process.pid;
    this.timeoutMs = options.timeoutMs ?? 120_000;
    if (!Number.isFinite(this.timeoutMs) || this.timeoutMs < 1 || this.timeoutMs > 300_000) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "timeoutMs must be between 1 and 300000.");
    }
  }

  async handshake() {
    const path = join(this.stateDirectory, "broker.json");
    const ownUid = typeof process.getuid === "function" ? process.getuid() : null;
    let initial;
    try {
      initial = await lstat(path);
    } catch (error) {
      const code = error?.code === "ENOENT" ? "MACOS_APP_NOT_RUNNING" : "HANDSHAKE_UNAVAILABLE";
      throw new ComputerCtrlUseError(code, "ComputerCTRL host handshake is unavailable.", { cause: error.message });
    }
    if (!initial.isFile() || initial.isSymbolicLink() || initial.size < 2
        || initial.size > MAX_HANDSHAKE_BYTES || (initial.mode & 0o077) !== 0
        || (ownUid !== null && initial.uid !== ownUid)) {
      throw new ComputerCtrlUseError("UNSAFE_HANDSHAKE", "ComputerCTRL handshake must be a private regular file.");
    }

    let handle;
    let raw;
    try {
      handle = await open(path, constants.O_RDONLY | (constants.O_NOFOLLOW || 0));
      const info = await handle.stat();
      if (!info.isFile() || info.dev !== initial.dev || info.ino !== initial.ino
          || info.size < 2 || info.size > MAX_HANDSHAKE_BYTES
          || (info.mode & 0o077) !== 0 || (ownUid !== null && info.uid !== ownUid)) {
        throw new ComputerCtrlUseError("UNSAFE_HANDSHAKE", "ComputerCTRL handshake changed or became unsafe while opening it.");
      }
      raw = await handle.readFile({ encoding: "utf8" });
    } catch (error) {
      if (error instanceof ComputerCtrlUseError) throw error;
      const code = error?.code === "ELOOP" ? "UNSAFE_HANDSHAKE" : "HANDSHAKE_UNAVAILABLE";
      throw new ComputerCtrlUseError(code, "ComputerCTRL host handshake could not be read safely.", { cause: error.message });
    } finally {
      await handle?.close().catch(() => {});
    }
    let value;
    try { value = JSON.parse(raw); }
    catch { throw new ComputerCtrlUseError("MALFORMED_HANDSHAKE", "ComputerCTRL handshake contains malformed JSON."); }
    if (value?.version !== PROTOCOL_VERSION
        || typeof value?.token !== "string" || !/^[0-9a-f]{64}$/.test(value.token)
        || typeof value?.socketPath !== "string" || !isAbsolute(value.socketPath)
        || !Number.isInteger(value?.pid) || value.pid <= 1 || value.pid > 2_147_483_647) {
      throw new ComputerCtrlUseError("MALFORMED_HANDSHAKE", "ComputerCTRL handshake is malformed or incompatible.");
    }
    try { process.kill(value.pid, 0); }
    catch (error) {
      if (error?.code !== "EPERM") {
        throw new ComputerCtrlUseError("STALE_HANDSHAKE", "ComputerCTRL.app is no longer running.");
      }
    }
    const socketInfo = await lstat(value.socketPath).catch(() => null);
    if (!socketInfo?.isSocket() || socketInfo.isSymbolicLink() || (socketInfo.mode & 0o077) !== 0
        || (ownUid !== null && socketInfo.uid !== ownUid)) {
      throw new ComputerCtrlUseError("UNSAFE_SOCKET", "ComputerCTRL socket is missing or not private.");
    }
    return value;
  }

  async call(method, params = {}, timeoutMs = this.timeoutMs) {
    requiredString(method, "method", 100);
    if (params === null || typeof params !== "object" || Array.isArray(params)) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "params must be an object.");
    }
    if (!Number.isFinite(timeoutMs) || timeoutMs < 1 || timeoutMs > 300_000) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "timeoutMs must be between 1 and 300000.");
    }
    const handshake = await this.handshake();
    const requestId = randomUUID().replaceAll("-", "");
    const request = JSON.stringify({
      version: PROTOCOL_VERSION,
      token: handshake.token,
      sessionId: this.sessionId,
      clientPid: this.clientPid,
      requestId,
      method,
      params,
    }) + "\n";
    if (Buffer.byteLength(request) > 1024 * 1024) {
      throw new ComputerCtrlUseError("REQUEST_TOO_LARGE", "ComputerCTRL request exceeds 1 MiB.");
    }
    const raw = await new Promise((resolveResponse, rejectResponse) => {
      const client = net.createConnection(handshake.socketPath);
      const chunks = [];
      let size = 0;
      let settled = false;
      const timer = setTimeout(() => {
        finish(rejectResponse, new ComputerCtrlUseError("MACOS_APP_TIMEOUT", "ComputerCTRL did not answer before the timeout."));
      }, timeoutMs);
      const finish = (callback, value) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        client.destroy();
        callback(value);
      };
      client.on("connect", () => client.write(request));
      client.on("data", (chunk) => {
        const newline = chunk.indexOf(10);
        const part = newline >= 0 ? chunk.subarray(0, newline) : chunk;
        size += part.length;
        if (size > MAX_RESPONSE_BYTES) {
          finish(rejectResponse, new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL response exceeds 8 MiB."));
          return;
        }
        chunks.push(part);
        if (newline >= 0) finish(resolveResponse, Buffer.concat(chunks).toString("utf8"));
      });
      client.on("error", (error) => finish(
        rejectResponse,
        new ComputerCtrlUseError("MACOS_APP_UNREACHABLE", "ComputerCTRL.app is not reachable.", { cause: error.message }),
      ));
      client.on("end", () => {
        finish(
          rejectResponse,
          new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned an unterminated response."),
        );
      });
    });
    let response;
    try { response = JSON.parse(raw); }
    catch { throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned malformed JSON."); }
    if (response === null || typeof response !== "object" || Array.isArray(response)
        || response.version !== PROTOCOL_VERSION || typeof response.ok !== "boolean") {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned an incompatible response envelope.");
    }
    if (response.requestId != null && response.requestId !== requestId) {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned a mismatched response.");
    }
    if (response.ok !== true) {
      throw new ComputerCtrlUseError(
        response.error?.code,
        response.error?.message || "ComputerCTRL rejected the request.",
        response.error?.detail,
      );
    }
    if (response.result === null || typeof response.result !== "object" || Array.isArray(response.result)) {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned a malformed result.");
    }
    return response.result;
  }
}

export class ComputerCtrlComputerUse {
  constructor(options = {}) {
    this.transport = options.transport || new MacHostTransport(options);
    if (options.movement !== undefined && !["smooth", "instant"].includes(options.movement)) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "movement must be smooth or instant.");
    }
    this.movement = options.movement ?? "smooth";
    this.includeScreenshot = options.includeScreenshot !== false;
    this.includeValues = options.includeValues !== false;
    this.authorized = false;
    this.previousStates = new Map();
    const defaultArtifactDirectory = join(
      os.homedir(), "Library", "Application Support", "computerctrl", "computer-use",
    );
    this.usesDefaultArtifactDirectory = options.artifactDirectory === undefined;
    this.artifactDirectory = resolve(
      options.artifactDirectory || defaultArtifactDirectory,
    );
    this.artifactPrefix = createHash("sha256").update(this.transport.sessionId).digest("hex").slice(0, 16);
    this.maxArtifacts = options.maxArtifacts ?? 32;
    if (!Number.isInteger(this.maxArtifacts) || this.maxArtifacts < 1 || this.maxArtifacts > 256) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "maxArtifacts must be an integer between 1 and 256.");
    }
    this.maxTotalArtifacts = options.maxTotalArtifacts ?? 256;
    if (!Number.isInteger(this.maxTotalArtifacts) || this.maxTotalArtifacts < this.maxArtifacts
        || this.maxTotalArtifacts > 4_096) {
      throw new ComputerCtrlUseError(
        "INVALID_ARGUMENTS",
        "maxTotalArtifacts must be an integer between maxArtifacts and 4096.",
      );
    }
    this.artifactPaths = [];
    this.sequence = 0;
  }

  async pruneDefaultArtifacts() {
    if (!this.usesDefaultArtifactDirectory) return;
    const entries = await readdir(this.artifactDirectory, { withFileTypes: true }).catch(() => []);
    const candidates = [];
    for (const entry of entries) {
      if (!entry.isFile() || !/^state-[0-9a-f]{16}-[0-9]{4,}\.png$/.test(entry.name)) continue;
      const path = join(this.artifactDirectory, entry.name);
      const info = await lstat(path).catch(() => null);
      if (info?.isFile() && !info.isSymbolicLink()) candidates.push({ path, mtimeMs: info.mtimeMs });
    }
    candidates.sort((left, right) => left.mtimeMs - right.mtimeMs);
    for (const expired of candidates.slice(0, Math.max(0, candidates.length - this.maxTotalArtifacts))) {
      await unlink(expired.path).catch(() => {});
    }
  }

  async ensureArtifactDirectory() {
    await mkdir(this.artifactDirectory, { recursive: true, mode: 0o700 });
    const info = await lstat(this.artifactDirectory);
    const ownUid = typeof process.getuid === "function" ? process.getuid() : null;
    if (!info.isDirectory() || info.isSymbolicLink() || (ownUid !== null && info.uid !== ownUid)) {
      throw new ComputerCtrlUseError("UNSAFE_ARTIFACT_DIRECTORY", "Computer Use artifacts require a private owned directory.");
    }
    await chmod(this.artifactDirectory, 0o700);
  }

  async writeScreenshot(base64) {
    if (base64.length % 4 !== 0 || !/^[A-Za-z0-9+/]*={0,2}$/.test(base64)) {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned invalid screenshot data.");
    }
    const png = Buffer.from(base64, "base64");
    if (png.length < 8 || !png.subarray(0, 8).equals(Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]))) {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned a non-PNG screenshot.");
    }
    await this.ensureArtifactDirectory();
    let path;
    for (let attempt = 0; attempt < 1_000; attempt += 1) {
      this.sequence += 1;
      path = join(
        this.artifactDirectory,
        `state-${this.artifactPrefix}-${String(this.sequence).padStart(4, "0")}.png`,
      );
      try {
        await writeFile(path, png, { mode: 0o600, flag: "wx" });
        break;
      } catch (error) {
        if (error?.code !== "EEXIST") throw error;
        path = undefined;
      }
    }
    if (!path) throw new ComputerCtrlUseError("ARTIFACT_WRITE_FAILED", "Could not allocate a screenshot artifact path.");
    this.artifactPaths.push(path);
    while (this.artifactPaths.length > this.maxArtifacts) {
      const expired = this.artifactPaths.shift();
      await unlink(expired).catch(() => {});
    }
    await this.pruneDefaultArtifacts();
    return path;
  }

  async authorize() {
    const result = await this.transport.call("authorize", {});
    if (result?.ready !== true) {
      throw new ComputerCtrlUseError(
        "MACOS_AUTHORIZATION_REQUIRED",
        "ComputerCTRL needs Screen Recording, Accessibility, and Input Monitoring permissions.",
        result,
      );
    }
    this.authorized = true;
    return result;
  }

  async ensureAuthorized() {
    if (!this.authorized) await this.authorize();
  }

  async list_apps() {
    const result = await this.transport.call("computerUseListApps", {});
    return Array.isArray(result?.apps) ? result.apps : [];
  }

  async get_learning_state() {
    const status = await this.transport.call("status", {});
    return status.adaptiveLearning || {
      profileCount: 0, attempts: 0, successes: 0, failures: 0,
      recoveries: 0, contentStored: false,
    };
  }

  async get_app_state({
    app,
    disableDiff = false,
    includeScreenshot = this.includeScreenshot,
    includeValues = this.includeValues,
  } = {}) {
    const target = requiredString(app, "app", 1_000);
    const result = await this.transport.call("computerUseGetAppState", {
      app: target,
      includeScreenshot: Boolean(includeScreenshot),
      includeValues: Boolean(includeValues),
    });
    if (typeof result?.app !== "string" || typeof result?.displayName !== "string"
        || typeof result?.text !== "string" || !Number.isInteger(result?.elementCount)) {
      throw new ComputerCtrlUseError("INVALID_HOST_RESPONSE", "ComputerCTRL returned malformed application state.");
    }
    const fullText = String(result.text || "");
    const hash = createHash("sha256").update(fullText).digest("hex");
    const prior = this.previousStates.get(result.app);
    this.previousStates.delete(result.app);
    this.previousStates.set(result.app, { hash });
    while (this.previousStates.size > MAX_STATE_CACHE_ENTRIES) {
      this.previousStates.delete(this.previousStates.keys().next().value);
    }
    let text = fullText;
    if (!disableDiff && prior?.hash === hash) {
      text = `There has been no change in the accessibility tree for Window: "${result.windowTitle || ""}".`;
    }
    let screenshot = null;
    if (typeof result.screenshotBase64 === "string") {
      const path = await this.writeScreenshot(result.screenshotBase64);
      screenshot = { url: pathToFileURL(path).href };
    }
    return {
      app: result.app,
      displayName: result.displayName,
      screenshot,
      text,
      elementCount: result.elementCount,
      truncated: Boolean(result.truncated),
    };
  }

  async action(app, type, args = {}) {
    await this.ensureAuthorized();
    return this.transport.call("computerUseAction", {
      app: requiredString(app, "app", 1_000),
      type,
      movement: this.movement,
      ...args,
    });
  }

  async click({ app, element_index, x, y, mouse_button = "left", click_count = 1 } = {}) {
    const index = optionalIndex(element_index);
    if (index === undefined && (!Number.isInteger(x) || !Number.isInteger(y))) {
      throw new ComputerCtrlUseError("INVALID_ARGUMENTS", "click requires element_index or integer x/y coordinates.");
    }
    const button = { l: "left", r: "right", m: "middle" }[mouse_button] || mouse_button;
    return this.action(app, "click", {
      ...(index === undefined ? { x, y } : { elementIndex: index }),
      button,
      clickCount: click_count,
    });
  }

  async type_text({ app, text, element_index } = {}) {
    const index = optionalIndex(element_index);
    return this.action(app, "type_text", {
      text: requiredString(text, "text"),
      ...(index === undefined ? {} : { elementIndex: index }),
    });
  }

  async set_value({ app, element_index, value } = {}) {
    return this.action(app, "set_value", {
      elementIndex: requiredIndex(element_index),
      value: stringValue(value, "value", 100_000),
    });
  }

  async select_text({ app, element_index, text, prefix = "", suffix = "", selection_type = "text" } = {}) {
    return this.action(app, "select_text", {
      elementIndex: requiredIndex(element_index),
      text: requiredString(text, "text"),
      ...(prefix ? { prefix: requiredString(prefix, "prefix") } : {}),
      ...(suffix ? { suffix: requiredString(suffix, "suffix") } : {}),
      selectionType: selection_type,
    });
  }

  async press_key({ app, key } = {}) {
    return this.action(app, "press_key", { key: requiredString(key, "key", 100) });
  }

  async scroll({ app, element_index, direction = "down", pages = 1 } = {}) {
    const index = optionalIndex(element_index);
    return this.action(app, "scroll", {
      ...(index === undefined ? {} : { elementIndex: index }), direction, pages,
    });
  }

  async drag({ app, from_x, from_y, to_x, to_y } = {}) {
    for (const [name, value] of Object.entries({ from_x, from_y, to_x, to_y })) {
      if (!Number.isInteger(value)) throw new ComputerCtrlUseError("INVALID_ARGUMENTS", `${name} must be an integer.`);
    }
    return this.action(app, "drag", { fromX: from_x, fromY: from_y, toX: to_x, toY: to_y });
  }

  async perform_secondary_action({ app, element_index, action } = {}) {
    return this.action(app, "secondary_action", {
      elementIndex: requiredIndex(element_index),
      action: requiredString(action, "action", 200),
    });
  }

  async close() {
    try { await this.transport.call("endSession", {}, 5_000); } catch { /* best-effort lease and snapshot release */ }
    this.authorized = false;
  }
}

async function main() {
  const [command, app] = process.argv.slice(2);
  const computer = new ComputerCtrlComputerUse();
  try {
    if (command === "list-apps") {
      process.stdout.write(`${JSON.stringify(await computer.list_apps(), null, 2)}\n`);
      return;
    }
    if (command === "state") {
      process.stdout.write(`${JSON.stringify(await computer.get_app_state({ app, disableDiff: true }), null, 2)}\n`);
      return;
    }
    throw new ComputerCtrlUseError(
      "USAGE",
      "Usage: computerctrl-computer-use.mjs list-apps | state <app>",
    );
  } finally {
    await computer.close();
  }
}

if (import.meta.url === pathToFileURL(process.argv[1] || "").href) {
  main().catch((error) => {
    process.stderr.write(`${JSON.stringify({ success: false, code: error.code || error.name, error: error.message })}\n`);
    process.exitCode = 1;
  });
}
