#!/usr/bin/env node
/** Deterministic local A/B benchmark for granular, compact, and native schemas. */
import { mkdtemp, readFile, rm, writeFile } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { performance } from "node:perf_hooks";

import { ComputerActionAdapter } from "../computerctrl-actions.mjs";
import {
  COMPACT_TOOL_DEFINITIONS,
  ComputerCtrlAdapter,
  GRANULAR_TOOL_DEFINITIONS,
} from "../computerctrl-mcp.mjs";

const PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
const iterations = Math.max(1, Math.min(100, Number(process.argv[2] || 10)));

function percentile(values, q) {
  const sorted = [...values].sort((a, b) => a - b);
  return sorted[Math.max(0, Math.ceil(sorted.length * q) - 1)] || 0;
}

function summary(name, latencies, calls, schema) {
  const schemaBytes = schema ? Buffer.byteLength(JSON.stringify(schema)) : 0;
  return {
    name,
    iterations: latencies.length,
    successRate: 1,
    latencyMs: {
      average: Math.round(latencies.reduce((sum, value) => sum + value, 0) / latencies.length * 100) / 100,
      p50: Math.round(percentile(latencies, 0.5) * 100) / 100,
      p95: Math.round(percentile(latencies, 0.95) * 100) / 100,
    },
    localProcessCallsPerWorkflow: calls / latencies.length,
    publishedSchemaBytes: schemaBytes,
    estimatedPublishedSchemaTokens: Math.ceil(schemaBytes / 4),
  };
}

async function main() {
  const root = await mkdtemp(join(tmpdir(), "computerctrl-benchmark-"));
  try {
    const fixture = join(root, "fixture.py");
    const log = join(root, "calls.jsonl");
    await writeFile(fixture, `
import base64, json, os, sys
cmd = sys.argv[1]
with open(os.environ['BENCH_LOG'], 'a') as stream:
    stream.write(json.dumps({'cmd': cmd}) + '\\n')
if cmd == 'actions':
    plan = json.load(open(sys.argv[2]))
    print(json.dumps({'success': True, 'optimized': True, 'count': len(plan['actions'])}))
elif cmd == 'screenshot':
    open(sys.argv[2], 'wb').write(base64.b64decode('${PNG_BASE64}'))
    print('OK')
else:
    print(cmd + ' ok')
`, { mode: 0o700 });
    const baseEnv = {
      ...process.env,
      COMPUTERCTRL_BACKEND: "x11",
      COMPUTERCTRL_SCRIPT: fixture,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      COMPUTERCTRL_USAGE: "0",
      BENCH_LOG: log,
    };
    const granular = new ComputerCtrlAdapter({
      platform: "linux", profile: "full", inputReadyOverride: true,
      env: { ...baseEnv, COMPUTERCTRL_SESSION_ID: "bench-granular" },
    });
    const compact = new ComputerCtrlAdapter({
      platform: "linux", profile: "compact", inputReadyOverride: true,
      env: { ...baseEnv, COMPUTERCTRL_SESSION_ID: "bench-compact" },
    });
    const nativeCore = new ComputerCtrlAdapter({
      platform: "linux", profile: "compact", inputReadyOverride: true,
      env: { ...baseEnv, COMPUTERCTRL_SESSION_ID: "bench-native" },
    });
    const native = new ComputerActionAdapter({ adapter: nativeCore });
    const actions = [
      { type: "click", x: 12, y: 34 },
      { type: "type", text: "benchmark" },
      { type: "keypress", keys: ["ENTER"] },
    ];
    const rows = { granular: [], compact: [], native: [] };
    const callCounts = { granular: 0, compact: 0, native: 0 };
    const countLog = async () => {
      try { return (await readFile(log, "utf8")).trim().split("\n").filter(Boolean).length; }
      catch { return 0; }
    };
    for (let index = 0; index < iterations; index += 1) {
      let before = await countLog();
      let started = performance.now();
      await granular.call("computer_click", { x: 12, y: 34 });
      await granular.call("computer_type", { text: "benchmark" });
      await granular.call("computer_key", { sequence: "ENTER" });
      await granular.call("computer_screenshot", {});
      rows.granular.push(performance.now() - started);
      callCounts.granular += await countLog() - before;

      before = await countLog();
      started = performance.now();
      await compact.call("computer_act", { actions, observe: "screenshot" });
      rows.compact.push(performance.now() - started);
      callCounts.compact += await countLog() - before;

      before = await countLog();
      started = performance.now();
      await native.executeComputerCall({ call_id: `call_${index}`, actions });
      rows.native.push(performance.now() - started);
      callCounts.native += await countLog() - before;
    }
    granular.close(); compact.close(); native.close();
    const report = {
      version: 1,
      note: "Local deterministic harness; provider-network time and model accuracy require live eval tasks.",
      results: [
        summary("granular-mcp", rows.granular, callCounts.granular, GRANULAR_TOOL_DEFINITIONS),
        summary("compact-mcp", rows.compact, callCounts.compact, COMPACT_TOOL_DEFINITIONS),
        summary("provider-native-actions", rows.native, callCounts.native, null),
      ],
    };
    process.stdout.write(`${JSON.stringify(report, null, 2)}\n`);
  } finally {
    await rm(root, { recursive: true, force: true });
  }
}

main().catch((error) => {
  process.stderr.write(`benchmark-adapters: ${error.message}\n`);
  process.exitCode = 1;
});
