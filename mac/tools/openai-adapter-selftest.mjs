#!/usr/bin/env node
import assert from "node:assert/strict";
import test from "node:test";

import { ComputerActionAdapter, safeActionPreview } from "../computerctrl-actions.mjs";
import { OpenAIComputerRunner, OpenAIResponsesClient } from "../computerctrl-openai.mjs";

const PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

test("computer action adapter converts a computer_call into original-detail screenshot output", async () => {
  const calls = [];
  const adapter = {
    async call(name, args) {
      calls.push({ name, args });
      return {
        content: [
          { type: "image", mimeType: "image/png", data: PNG_BASE64 },
          { type: "text", text: JSON.stringify({ success: true }) },
        ],
      };
    },
    close() {},
  };
  const computer = new ComputerActionAdapter({ adapter });
  const result = await computer.executeComputerCall({
    type: "computer_call",
    call_id: "call_1",
    actions: [{ type: "type", text: "private" }],
  });
  assert.equal(result.callId, "call_1");
  assert.equal(result.output.type, "computer_screenshot");
  assert.equal(result.output.detail, "original");
  assert.match(result.output.image_url, /^data:image\/png;base64,/);
  assert.deepEqual(calls[0], {
    name: "computer_act",
    args: { actions: [{ type: "type", text: "private" }], observe: "screenshot" },
  });
  assert.equal(JSON.stringify(result.preview).includes("private"), false);
  assert.equal(result.preview[0].characters, 7);
});

test("computer action adapter stops when authorization returns a structured denial", async () => {
  const adapter = {
    async call(name) {
      assert.equal(name, "computer_session");
      return {
        content: [{
          type: "text",
          text: JSON.stringify({ success: false, code: "MACOS_AUTHORIZATION_REQUIRED", error: "Grant permissions." }),
        }],
      };
    },
    close() {},
  };
  const computer = new ComputerActionAdapter({ adapter });
  await assert.rejects(
    computer.authorize(),
    (error) => error.code === "MACOS_AUTHORIZATION_REQUIRED" && /Grant permissions/.test(error.message),
  );
});

test("computer action adapter releases its native session when closed", async () => {
  const calls = [];
  let closed = false;
  const adapter = {
    async call(name, args) {
      calls.push({ name, args });
      return { content: [{ type: "text", text: JSON.stringify({ success: true, released: true }) }] };
    },
    close() { closed = true; },
  };
  const computer = new ComputerActionAdapter({ adapter });
  await computer.close();
  assert.deepEqual(calls, [{ name: "computer_session", args: { action: "end" } }]);
  assert.equal(closed, true);
});

test("Responses runner handles screenshot-first and batched turns with exact provider usage", async () => {
  const responses = [
    {
      id: "resp_1", usage: { input_tokens: 10, output_tokens: 2, total_tokens: 12 },
      output: [{ type: "computer_call", call_id: "call_1", actions: [{ type: "screenshot" }] }],
    },
    {
      id: "resp_2", usage: { input_tokens: 20, output_tokens: 4, total_tokens: 24 },
      output: [{
        type: "computer_call", call_id: "call_2",
        actions: [{ type: "click", x: 10, y: 20 }, { type: "type", text: "secret" }],
      }],
    },
    {
      id: "resp_3", usage: { input_tokens: 5, output_tokens: 3, total_tokens: 8 },
      output: [{ type: "message", content: [{ type: "output_text", text: "done" }] }],
    },
  ];
  const requestBodies = [];
  const client = { async createResponse(body) { requestBodies.push(body); return responses.shift(); } };
  const executed = [];
  const computer = {
    async authorize() { this.authorized = true; },
    async executeComputerCall(call) {
      executed.push(call);
      return {
        callId: call.call_id,
        output: { type: "computer_screenshot", image_url: `data:image/png;base64,${PNG_BASE64}`, detail: "original" },
      };
    },
    usage() { return { totals: { calls: executed.length } }; },
    close() {},
  };
  const approvals = [];
  const runner = new OpenAIComputerRunner({
    client, computer, usageLogPath: null,
    confirm: async (preview) => { approvals.push(preview); return true; },
  });
  const result = await runner.run("test the desktop");
  assert.equal(computer.authorized, true);
  assert.equal(executed.length, 2);
  assert.equal(approvals.length, 1, "screenshot-only turns do not prompt");
  assert.equal(JSON.stringify(approvals).includes("secret"), false);
  assert.equal(approvals[0][1].characters, 6);
  assert.equal(requestBodies[0].tools[0].type, "computer");
  assert.equal(requestBodies[1].previous_response_id, "resp_1");
  assert.equal(requestBodies[1].input[0].type, "computer_call_output");
  assert.equal(requestBodies[1].input[0].output.detail, "original");
  assert.equal(result.text, "done");
  assert.equal(result.turns, 3);
  assert.deepEqual(result.providerUsage, { input_tokens: 35, output_tokens: 9, total_tokens: 44 });
});

test("Responses runner stops when an actionable batch is denied", async () => {
  const client = {
    async createResponse() {
      return {
        id: "resp_denied",
        output: [{ type: "computer_call", call_id: "call_denied", actions: [{ type: "click", x: 1, y: 2 }] }],
      };
    },
  };
  let executed = false;
  const computer = {
    async authorize() {},
    async executeComputerCall() { executed = true; },
    usage() { return {}; },
    close() {},
  };
  const runner = new OpenAIComputerRunner({ client, computer, usageLogPath: null, confirm: async () => false });
  await assert.rejects(runner.run("click once"), /not approved/);
  assert.equal(executed, false);
});

test("HTTP client sends bearer auth without exposing it in errors", async () => {
  let captured;
  const client = new OpenAIResponsesClient({
    apiKey: "sk-private",
    fetch: async (url, options) => {
      captured = { url, options };
      return { ok: true, async json() { return { id: "resp_ok", output: [] }; } };
    },
  });
  await client.createResponse({ model: "gpt-test", input: "hello" });
  assert.equal(captured.url, "https://api.openai.com/v1/responses");
  assert.equal(captured.options.headers.authorization, "Bearer sk-private");
  assert.equal(captured.options.method, "POST");
});

test("safe previews never contain typed text", () => {
  const preview = safeActionPreview([{ type: "type", text: "top secret" }, { type: "drag", path: [{}, {}] }]);
  assert.equal(JSON.stringify(preview).includes("top secret"), false);
  assert.deepEqual(preview, [{ index: 0, type: "type", characters: 10 }, { index: 1, type: "drag", points: 2 }]);
});
