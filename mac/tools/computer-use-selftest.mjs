#!/usr/bin/env node
import assert from "node:assert/strict";
import { chmod, mkdtemp, readFile, symlink, writeFile, stat } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import { ComputerCtrlComputerUse, ComputerCtrlUseError, MacHostTransport } from "../computerctrl-computer-use.mjs";

const PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

class FakeTransport {
  constructor() {
    this.sessionId = "computer-use-test";
    this.calls = [];
  }

  async call(method, params) {
    this.calls.push({ method, params });
    if (method === "authorize") return { ready: true };
    if (method === "status") {
      return { adaptiveLearning: { profileCount: 2, recoveries: 1, contentStored: false } };
    }
    if (method === "endSession") return { released: true };
    if (method === "computerUseListApps") {
      return { apps: [{ id: "com.apple.calculator", displayName: "Calculator", isRunning: true }] };
    }
    if (method === "computerUseGetAppState") {
      return {
        app: "com.apple.calculator",
        displayName: "Calculator",
        windowTitle: "Calculator",
        text: "Window: \"Calculator\", App: Calculator.\n0 application Calculator\n\t1 push button All Clear",
        elementCount: 2,
        truncated: false,
        screenshotBase64: PNG_BASE64,
      };
    }
    if (method === "computerUseAction") return { success: true, type: params.type };
    throw new Error(`unexpected method ${method}`);
  }
}

test("mirrors Computer Use app discovery and app-state shape", async () => {
  const transport = new FakeTransport();
  const root = await mkdtemp(join(tmpdir(), "computerctrl-use-test-"));
  const computer = new ComputerCtrlComputerUse({ transport, artifactDirectory: root });
  assert.equal((await computer.list_apps())[0].id, "com.apple.calculator");
  assert.deepEqual(await computer.get_learning_state(), {
    profileCount: 2, recoveries: 1, contentStored: false,
  });
  const state = await computer.get_app_state({ app: "Calculator", disableDiff: true });
  assert.equal(state.app, "com.apple.calculator");
  assert.match(state.text, /1 push button All Clear/);
  assert.match(state.screenshot.url, /^file:/);
  const screenshotPath = new URL(state.screenshot.url);
  assert.deepEqual(await readFile(screenshotPath), Buffer.from(PNG_BASE64, "base64"));
  assert.equal((await stat(screenshotPath)).mode & 0o777, 0o600);
  const stateCall = transport.calls.find((call) => call.method === "computerUseGetAppState");
  assert.equal(stateCall.params.includeValues, true);
});

test("unchanged state uses a compact diff message", async () => {
  const transport = new FakeTransport();
  const root = await mkdtemp(join(tmpdir(), "computerctrl-use-diff-"));
  const computer = new ComputerCtrlComputerUse({ transport, artifactDirectory: root, includeScreenshot: false });
  await computer.get_app_state({ app: "Calculator" });
  const second = await computer.get_app_state({ app: "Calculator" });
  assert.match(second.text, /no change/i);
});

test("screenshot artifacts and state hashes stay bounded", async () => {
  const transport = new FakeTransport();
  const root = await mkdtemp(join(tmpdir(), "computerctrl-use-retention-"));
  const computer = new ComputerCtrlComputerUse({
    transport, artifactDirectory: root, maxArtifacts: 2, maxTotalArtifacts: 2,
  });
  const paths = [];
  for (let index = 0; index < 3; index += 1) {
    const state = await computer.get_app_state({ app: "Calculator", disableDiff: true });
    paths.push(new URL(state.screenshot.url));
  }
  await assert.rejects(() => stat(paths[0]), (error) => error.code === "ENOENT");
  assert.equal((await stat(paths[1])).mode & 0o777, 0o600);
  assert.equal((await stat(paths[2])).mode & 0o777, 0o600);
  assert.equal(computer.previousStates.size, 1);
  await computer.close();
  assert.equal(transport.calls.at(-1).method, "endSession");
});

test("element-only operations require a current element index", async () => {
  const computer = new ComputerCtrlComputerUse({ transport: new FakeTransport() });
  await assert.rejects(
    () => computer.set_value({ app: "Calculator", value: "test" }),
    (error) => error instanceof ComputerCtrlUseError && error.code === "INVALID_ARGUMENTS",
  );
  assert.throws(
    () => new ComputerCtrlComputerUse({ transport: new FakeTransport(), movement: "teleport" }),
    (error) => error instanceof ComputerCtrlUseError && error.code === "INVALID_ARGUMENTS",
  );
});

test("rejects a symlinked native-host handshake", async () => {
  const root = await mkdtemp(join(tmpdir(), "computerctrl-use-handshake-"));
  const target = join(root, "target.json");
  await writeFile(target, JSON.stringify({ version: 1, token: "0".repeat(64), socketPath: "/tmp/missing" }));
  await chmod(target, 0o600);
  await symlink(target, join(root, "broker.json"));
  const transport = new MacHostTransport({ stateDirectory: root });
  await assert.rejects(
    () => transport.handshake(),
    (error) => error instanceof ComputerCtrlUseError && error.code === "UNSAFE_HANDSHAKE",
  );
});

test("target-bound actions authorize once and preserve app plus element index", async () => {
  const transport = new FakeTransport();
  const computer = new ComputerCtrlComputerUse({ transport, movement: "smooth" });
  await computer.get_app_state({ app: "Calculator", includeScreenshot: false });
  await computer.click({ app: "Calculator", element_index: 1 });
  await computer.type_text({ app: "Calculator", element_index: 1, text: "private" });
  await computer.set_value({ app: "Calculator", element_index: 1, value: "" });
  await computer.select_text({ app: "Calculator", element_index: 1, text: "vat", prefix: "pri", suffix: "e" });
  await computer.press_key({ app: "Calculator", key: "ENTER" });
  const authorizeCalls = transport.calls.filter((call) => call.method === "authorize");
  const actions = transport.calls.filter((call) => call.method === "computerUseAction");
  assert.equal(authorizeCalls.length, 1);
  assert.deepEqual(actions[0].params, {
    app: "Calculator", type: "click", movement: "smooth",
    elementIndex: 1, button: "left", clickCount: 1,
  });
  assert.equal(actions[1].params.elementIndex, 1);
  assert.equal(actions[1].params.text, "private");
  assert.equal(actions[2].params.elementIndex, 1);
  assert.equal(actions[2].params.value, "");
  assert.deepEqual(actions[3].params, {
    app: "Calculator", type: "select_text", movement: "smooth",
    elementIndex: 1, text: "vat", prefix: "pri", suffix: "e", selectionType: "text",
  });
  assert.equal(actions[4].params.key, "ENTER");
  await computer.close();
  assert.equal(transport.calls.at(-1).method, "endSession");
});
