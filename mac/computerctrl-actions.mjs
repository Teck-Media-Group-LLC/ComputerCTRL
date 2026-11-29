#!/usr/bin/env node
/** Provider-neutral adapter for Responses-style computer_call action batches. */
import { ComputerCtrlAdapter } from "./computerctrl-mcp.mjs";

export class ComputerActionError extends Error {
  constructor(code, message, detail = {}) {
    super(message);
    this.name = "ComputerActionError";
    this.code = code;
    this.detail = detail;
  }
}

function textPayload(result) {
  const text = result?.content?.find((entry) => entry?.type === "text")?.text;
  if (!text) return null;
  try { return JSON.parse(text); } catch { return { text }; }
}

function screenshotBlock(result) {
  return result?.content?.find(
    (entry) => entry?.type === "image" && entry.mimeType === "image/png" && typeof entry.data === "string",
  );
}

export function safeActionPreview(actions) {
  return (Array.isArray(actions) ? actions : []).map((action, index) => {
    const preview = { index, type: action?.type || "unknown" };
    for (const key of ["x", "y", "button", "scroll_x", "scroll_y"]) {
      if (action?.[key] !== undefined) preview[key] = action[key];
    }
    if (Array.isArray(action?.path)) preview.points = action.path.length;
    if (Array.isArray(action?.keys)) preview.keys = action.keys;
    if (typeof action?.text === "string") preview.characters = action.text.length;
    return preview;
  });
}

export class ComputerActionAdapter {
  constructor(options = {}) {
    this.adapter = options.adapter || new ComputerCtrlAdapter(options.adapterOptions);
  }

  async status() {
    const result = await this.adapter.call("computer_status", {});
    if (result?.isError) {
      const failure = textPayload(result) || {};
      throw new ComputerActionError(failure.code || "STATUS_FAILED", failure.error || "ComputerCTRL status failed.");
    }
    return textPayload(result);
  }

  async authorize() {
    const result = await this.adapter.call("computer_session", { action: "authorize" });
    const failure = textPayload(result) || {};
    if (result?.isError || failure.success === false) {
      throw new ComputerActionError(failure.code || "AUTHORIZATION_FAILED", failure.error || "ComputerCTRL authorization failed.");
    }
    return failure;
  }

  async endSession() {
    return textPayload(await this.adapter.call("computer_session", { action: "end" }));
  }

  async executeActions(actions, options = {}) {
    const observe = options.observe || "screenshot";
    const result = await this.adapter.call("computer_act", { actions, observe });
    const payload = textPayload(result);
    if (result?.isError) {
      throw new ComputerActionError(
        payload?.code || "ACTION_BATCH_FAILED",
        payload?.error || "ComputerCTRL rejected the computer action batch.",
        { preview: safeActionPreview(actions) },
      );
    }
    return { result, payload, preview: safeActionPreview(actions) };
  }

  async executeComputerCall(computerCall) {
    if (!computerCall || typeof computerCall.call_id !== "string" || !Array.isArray(computerCall.actions)) {
      throw new ComputerActionError("INVALID_COMPUTER_CALL", "computer_call requires call_id and actions[].");
    }
    const executed = await this.executeActions(computerCall.actions, { observe: "screenshot" });
    const screenshot = screenshotBlock(executed.result);
    if (!screenshot) {
      throw new ComputerActionError("SCREENSHOT_MISSING", "ComputerCTRL returned no PNG after the action batch.");
    }
    return {
      callId: computerCall.call_id,
      preview: executed.preview,
      localResult: executed.payload,
      output: {
        type: "computer_screenshot",
        image_url: `data:image/png;base64,${screenshot.data}`,
        detail: "original",
      },
    };
  }

  usage(lastCalls = 100) {
    return this.adapter.usageSummary(lastCalls);
  }

  async close() {
    try { await this.endSession(); }
    catch { /* host process death remains a bounded lease fallback */ }
    finally { this.adapter.close(); }
  }
}
