#!/usr/bin/env node
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { mkdtemp, readFile, rm, writeFile, mkdir, stat } from "node:fs/promises";
import { dirname } from "node:path";
import { homedir, tmpdir } from "node:os";
import { delimiter, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";
import net from "node:net";

import {
  ComputerCtrlAdapter,
  TOOL_DEFINITIONS,
  createRequestHandler,
} from "../computerctrl-mcp.mjs";

const REPO_ROOT = resolve(fileURLToPath(new URL("..", import.meta.url)));
const PNG_BASE64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";

function resolveTestPython() {
  if (process.env.COMPUTERCTRL_PYTHON?.trim()) {
    return process.env.COMPUTERCTRL_PYTHON.trim();
  }
  const candidates = [
    "python3",
    "computerctrl-python",
    join(homedir(), ".local", "bin", "computerctrl-python"),
  ];
  for (const candidate of candidates) {
    try {
      execFileSync(candidate, ["-c", "import PIL"], { stdio: "ignore", timeout: 3000 });
      return candidate;
    } catch {
      // Try next candidate.
    }
  }
  return "python3";
}

const TEST_PYTHON = resolveTestPython();

const roots = [];
test.afterEach(async () => {
  await Promise.all(roots.splice(0).map((root) => rm(root, { recursive: true, force: true })));
});

async function fixture() {
  const root = await mkdtemp(join(tmpdir(), "computerctrl-mcp-test-"));
  roots.push(root);
  const binDir = join(root, "bin");
  await mkdir(binDir, { recursive: true });
  for (const tool of ["tesseract", "import", "convert", "xdotool"]) {
    await writeFile(join(binDir, tool), "#!/bin/sh\nexit 0\n", { mode: 0o755 });
  }
  const env = {
    ...process.env,
    COMPUTERCTRL_PYTHON: TEST_PYTHON,
    PATH: `${binDir}${delimiter}${process.env.PATH || ""}`,
  };
  const script = join(root, "computerctrl-fixture.py");
  const log = join(root, "calls.jsonl");
  await writeFile(script, `
import base64, json, os, sys
cmd = sys.argv[1]
rawargs = sys.argv[1:]
positionals = rawargs[rawargs.index('--')+1:] if '--' in rawargs else rawargs[1:]
with open(os.environ['FIXTURE_LOG'], 'a') as f:
    f.write(json.dumps({'argv': sys.argv[1:], 'marks': os.environ.get('COMPUTERCTRL_MARKS')}) + '\\n')
png = base64.b64decode('${PNG_BASE64}')
if cmd == 'screenshot':
    open(sys.argv[2], 'wb').write(png)
    print('OK')
elif cmd == 'scan':
    out = sys.argv[2]
    open(out, 'wb').write(png)
    marks = [{'id': 1, 'text': 'Ready', 'cx': 12, 'cy': 34, 'src': 'ocr'}]
    open(os.environ['COMPUTERCTRL_MARKS'], 'w').write(json.dumps(marks))
    print('1 marks -> ' + out)
    if '--diff' in sys.argv:
        print('DIFF ' + json.dumps({'appeared': ['Ready'], 'vanished': [], 'changed': True}))
    print(json.dumps(marks, indent=1))
elif cmd == 'find':
    if positionals[0] == 'overflow':
        print('x' * 20000)
    else:
        print(json.dumps([{'id': 1, 'text': positionals[0], 'cx': 12, 'cy': 34}]))
elif cmd == 'wait_for':
    print(json.dumps({'id': 1, 'text': positionals[0], 'cx': 12, 'cy': 34}))
elif cmd == 'cursorpos':
    print(json.dumps({'x': 12, 'y': 34}))
elif cmd == 'windows':
    print(json.dumps([{'id': 'w1', 'title': 'Fixture'}]))
elif cmd == 'inspect':
    print(json.dumps({'windows': [{'name': 'Fixture'}], 'controls': [{'id': 'a11y:0.0@0123456789abcdef', 'name': '', 'role': 'button'}]}))
elif cmd == 'interact':
    print(json.dumps({'ok': True, 'id': sys.argv[2], 'via': 'accessibility'}))
elif cmd in ('type', 'paste', 'fill'):
    secret = positionals[0] if cmd != 'fill' else positionals[1]
    if os.environ.get('FAIL_SENSITIVE') == '1':
        print('fixture rejected ' + secret, file=sys.stderr)
        sys.exit(4)
    print('accepted ' + secret)
elif cmd == 'switchwin':
    print(json.dumps({'via': 'fixture', 'title': positionals[0]}))
elif cmd == 'frame':
    if sys.argv[2] != '--meta': open(sys.argv[2],'wb').write(png)
    print(json.dumps({'ok':True,'hasFrame':True,'running':True,'captureId':'test-capture','screenIndex':0,'width':1,'height':1}))
elif cmd in ('screens','select-screen'):
    print(json.dumps({'screens':[{'index':0,'selected':True}],'selectedIndex':0,'captureId':'test-capture'}))
elif cmd == 'wait-text':
    print(json.dumps({'matched':True,'via':'accessibility'}))
elif cmd == 'surroundings':
    open(sys.argv[2],'wb').write(png)
    detail={'ok':True,'region':[10,20,1,1],'imageOrigin':[10,20],'pointer':{'observed':False},'targets':[],'grid':{'changedCellCount':1}}
    if '--wait-text=missing' in rawargs: detail['wait']={'matched':False,'attempts':2}
    print(json.dumps(detail))
else:
    print(cmd + ' ok')
`, { mode: 0o600 });
  return { root, script, log, env };
}

function textPayload(result) {
  const text = result.content?.find((entry) => entry.type === "text")?.text;
  return text ? JSON.parse(text) : null;
}

test("persistent worker reuses its process and aborts queued actions after timeout", async () => {
  const { root, log, env } = await fixture();
  const script=join(root,'computerctrl.py');
  await writeFile(script, `
import json,os,time
be=None
count=0
def main(args):
    global count
    count+=1
    if args[0]=='inspect':
        print(json.dumps({'pid':os.getpid(),'count':count}))
    else:
        with open(os.environ['FIXTURE_LOG'],'a') as out: out.write(args[1]+'\\n')
        if args[1]=='hang': time.sleep(5)
    return 0
`);
  await writeFile(join(root,'command_worker.py'),await readFile(new URL('../command_worker.py',import.meta.url)));
  const adapter=new ComputerCtrlAdapter({env:{...env,COMPUTERCTRL_SCRIPT:script,
    COMPUTERCTRL_WORKER:'1',COMPUTERCTRL_STATE_DIR:root,COMPUTERCTRL_ARTIFACTS_DIR:root,FIXTURE_LOG:log}});
  try {
    const a=JSON.parse((await adapter.run(['inspect'])).stdout);
    const b=JSON.parse((await adapter.run(['inspect'])).stdout);
    assert.equal(a.pid,b.pid);assert.equal(b.count,2);
    await mkdir(dirname(adapter.receiptPath()),{recursive:true});
    await writeFile(adapter.receiptPath(),JSON.stringify({leaseId:'b'.repeat(32),leaseToken:'test-private'}),{mode:0o600});
    const interrupted=adapter.run(['key','hang'],{timeoutMs:100});
    const queued=adapter.run(['key','must-not-run']);
    const results=await Promise.allSettled([interrupted,queued]);
    assert.equal(results[0].status,'rejected');assert.equal(results[1].status,'rejected');
    assert.equal((await readFile(log,'utf8')).trim(),'hang');
    assert.equal((await stat(join(root,'control-cancel','b'.repeat(32)))).mode & 0o777,0o600);
    await assert.rejects(readFile(adapter.receiptPath()),{code:'ENOENT'});
  } finally {adapter.close();}
});

test("fragmented daemon status distinguishes emergency stop and preserves external locks", async () => {
  const { root, script, log, env } = await fixture();
  const socketPath = join(root, 'wayland.sock');
  await writeFile(join(root, 'sock_token'), 'test-token', { mode: 0o600 });
  const server = net.createServer(socket => {
    socket.once('data', () => {
      socket.write('ok {"alive":true,');
      setTimeout(() => socket.end('"session":true,"portalSession":true,"inputAuthorised":true,"killed":true}'), 10);
    });
  });
  await new Promise(resolve => server.listen(socketPath, resolve));
  try {
    const adapter = new ComputerCtrlAdapter({ platform: 'linux', env: {
      ...env, COMPUTERCTRL_BACKEND: 'wayland', COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_STATE_DIR: root, COMPUTERCTRL_WL_SOCK: socketPath,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      FIXTURE_LOG: log,
    } });
    const status = await adapter.status();
    assert.equal(status.input.ready, false);
    assert.equal(status.input.state, 'stopped');
    assert.equal(status.input.consentRequired, false);
    const observation = await adapter.call('computer_frame', {metaOnly:true});
    assert.ok(!observation.isError);
    assert.equal(textPayload(observation).captureId,'test-capture');
    const input = await adapter.call('computer_key', {sequence:'Return'});
    assert.equal(input.isError,true);
    const operations = [];
    adapter.sessionLock = async action => { operations.push(action); return { kind: 'held_by_self' }; };
    await adapter.endSession();
    assert.ok(!operations.includes('release'));
  } finally {
    await new Promise(resolve => server.close(resolve));
  }
});

test("publishes a unique allowlist with no arbitrary command surface", () => {
  const names = TOOL_DEFINITIONS.map((tool) => tool.name);
  assert.equal(new Set(names).size, names.length);
  assert.ok(names.includes("computer_status"));
  assert.ok(names.includes("computer_authorize_input"));
  assert.ok(names.includes("computer_end_session"));
  assert.ok(names.includes("computer_frame"));
  assert.ok(names.includes("computer_slider"));
  assert.ok(names.includes("computer_scan"));
  assert.ok(names.includes("computer_inspect"));
  assert.ok(names.includes("computer_interact"));
  assert.ok(names.includes("computer_tap"));
  assert.ok(!names.some((name) => /shell|command|exec/.test(name)));
  assert.equal(TOOL_DEFINITIONS.find((tool) => tool.name === "computer_scan")?.annotations.readOnlyHint, true);
  assert.equal(TOOL_DEFINITIONS.find((tool) => tool.name === "computer_type")?.annotations.readOnlyHint, false);
  assert.equal(TOOL_DEFINITIONS.find((tool) => tool.name === "computer_fill")?.inputSchema.additionalProperties, false);
  for (const name of ["computer_tap", "computer_click"]) {
    const properties = TOOL_DEFINITIONS.find((tool) => tool.name === name)?.inputSchema.properties;
    assert.equal(properties?.human?.type, "boolean");
    assert.equal(properties?.hoverMs?.type, "integer");
  }
});

test("surroundings returns a cropped image and rejects incomplete anchors before execution", async () => {
  const {root,script,log,env}=await fixture();
  const adapter=new ComputerCtrlAdapter({platform:'linux',inputReadyOverride:true,env:{...env,
    COMPUTERCTRL_BACKEND:'wayland',COMPUTERCTRL_SCRIPT:script,COMPUTERCTRL_ARTIFACTS_DIR:root,FIXTURE_LOG:log}});
  try {
    const result=await adapter.call('computer_surroundings',{x:100,y:80,width:300,height:200});
    assert.ok(!result.isError,JSON.stringify(result));
    assert.equal(result.content[0].type,'image');assert.equal(textPayload(result).pointer.observed,false);
    const calls=(await readFile(log,'utf8')).trim().split('\n');
    assert.equal(JSON.parse(calls[0]).argv[0],'surroundings');
    assert.equal((await adapter.call('computer_surroundings',{x:100})).isError,true);
    assert.equal((await readFile(log,'utf8')).trim().split('\n').length,1);
    const timeout=await adapter.call('computer_surroundings',{x:100,y:80,waitForText:'missing',timeoutSeconds:.1});
    assert.equal(timeout.isError,true);assert.equal(textPayload(timeout).wait.matched,false);
    assert.equal(timeout.content[0].type,'image');
    assert.equal((await adapter.call('computer_surroundings',{x:100,y:80,waitForText:'missing',ocr:false})).isError,true);
  } finally {adapter.close();}
});

test("permission is independent of ownership, private receipts are used, and close fences input", async () => {
  const { root, script, env } = await fixture();
  const socketPath=join(root,'broker.sock');
  await writeFile(join(root,'sock_token'),'test-token',{mode:0o600});
  let owner=null;
  const server=net.createServer(socket=>{
    socket.once('data', data=>{
      const request=JSON.parse(data.toString().split('\n').slice(1).join('\n'));
      assert.equal(request.protocol,2);
      const held=owner && request.session===owner.session && request.lease==='private-test-lease';
      let result;
      if(request.args[0]==='control_claim') {
        owner={session:request.session,label:request.args[1],leaseId:'a'.repeat(32),expiresInMs:60000};
        result={supported:true,epoch:'test',owner,heldByCaller:true,leaseToken:'private-test-lease'};
      } else {
        result={alive:true,session:true,portalSession:true,inputAuthorised:true,killed:false,
          control:{supported:true,owner,heldByCaller:Boolean(held)}};
      }
      socket.end('ok '+JSON.stringify(result));
    });
  });
  await new Promise(resolve=>server.listen(socketPath,resolve));
  const adapter=new ComputerCtrlAdapter({platform:'linux',env:{...env,COMPUTERCTRL_BACKEND:'wayland',
    COMPUTERCTRL_SCRIPT:script,COMPUTERCTRL_STATE_DIR:root,COMPUTERCTRL_WL_SOCK:socketPath,COMPUTERCTRL_ARTIFACTS_DIR:root}});
  try {
    const before=await adapter.status();
    assert.equal(before.input.ready,false);assert.equal(before.input.consentRequired,false);
    assert.equal((await adapter.authorizeInput()).input.state,'control_required');
    assert.equal(adapter.daemon,null);
    const claimed=await adapter.call('computer_claim_control',{label:'Testing ownership',ttlSeconds:10});
    assert.ok(!claimed.isError,JSON.stringify(claimed));
    assert.ok(!JSON.stringify(claimed).includes('private-test-lease'));
    assert.equal((await stat(adapter.receiptPath())).mode & 0o777,0o600);
    assert.equal((await adapter.status()).input.ready,true);
    adapter.close();
    assert.equal((await stat(join(root,'control-cancel','a'.repeat(32)))).mode & 0o777,0o600);
    await assert.rejects(readFile(adapter.receiptPath()),{code:'ENOENT'});
  } finally {adapter.close();await new Promise(resolve=>server.close(resolve));}
});

test("artifact tools validate real outputs without sending desktop input", async () => {
  const { root, env }=await fixture();
  const adapter=new ComputerCtrlAdapter({env:{...env,COMPUTERCTRL_SCRIPT:join(REPO_ROOT,'computerctrl.py'),
    COMPUTERCTRL_BACKEND:'x11',COMPUTERCTRL_STATE_DIR:root,COMPUTERCTRL_ARTIFACTS_DIR:root}});
  try {
    const path=join(root,'export.png');
    const baseline=textPayload(await adapter.call('computer_artifact',{path}));
    assert.equal(baseline.revision,'missing');
    await writeFile(path,Buffer.from(PNG_BASE64,'base64'));
    const result=await adapter.call('computer_wait_artifact',{path,format:'png',changedSince:baseline.revision,stableSeconds:.05,timeoutSeconds:1});
    assert.ok(!result.isError,JSON.stringify(result));
    assert.equal(textPayload(result).structureVerified,true);
    const stale=await adapter.call('computer_wait_artifact',{path,changedSince:textPayload(result).revision,stableSeconds:.05,timeoutSeconds:.1});
    assert.equal(stale.isError,true);
  } finally {adapter.close();}
});

test("semantic tools preserve identity and scan forwards explicit region/mode", async () => {
  const { root, script, log, env } = await fixture();
  const adapter = new ComputerCtrlAdapter({
    platform: "linux", inputReadyOverride: true,
    env: { ...env, COMPUTERCTRL_BACKEND: "x11", COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_ARTIFACTS_DIR: root, FIXTURE_LOG: log },
  });
  const inspection = textPayload(await adapter.call("computer_inspect", { window: "Fixture", includeText: true }));
  assert.equal(inspection.controls[0].id, "a11y:0.0@0123456789abcdef");
  const action = textPayload(await adapter.call("computer_interact", { target: "a11y:0.0@0123456789abcdef", name: "", role: "button", action: "click" }));
  assert.equal(action.ok, true);
  await adapter.call("computer_scan", { region: "10,20,30,40", thorough: true });
  const calls = (await readFile(log, "utf8")).trim().split("\n").map(JSON.parse);
  assert.deepEqual(calls[0].argv, ["inspect", "--window=Fixture", "--include-text"]);
  assert.deepEqual(calls[1].argv, ["interact", "a11y:0.0@0123456789abcdef", "--name=", "--role=button", "--action=click"]);
  assert.ok(calls[2].argv.includes("--thorough"));
  assert.ok(calls[2].argv.includes("10,20,30,40"));
  await adapter.call("computer_fill", {label:"Field",text:"test",expectWindow:"Fixture"});
  const last=(await readFile(log,"utf8")).trim().split("\n").map(JSON.parse).at(-1);
  assert.ok(last.argv.includes("--expect-window=Fixture"));
  const invalid = await adapter.call("computer_interact", { target: "a11y:0.0@0123456789abcdef;bad", name: "", role: "button", action: "click" });
  assert.equal(invalid.isError, true);
});

test("status is passive and reports Linux capability without invoking ComputerCTRL", async () => {
  const { root, script, log, env } = await fixture();
  const adapter = new ComputerCtrlAdapter({
    platform: "linux",
    env: {
      ...env,
      COMPUTERCTRL_BACKEND: "x11",
      COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      COMPUTERCTRL_SESSION_ID: "passive-status",
      FIXTURE_LOG: log,
    },
  });
  const payload = textPayload(await adapter.call("computer_status", {}));
  assert.equal(payload.platform, "linux");
  assert.equal(payload.backend, "x11");
  assert.equal(payload.script.available, true);
  assert.ok(payload.sessionLock, "status includes sessionLock");
  assert.equal(payload.artifactSession, "passive-status");
  const ended = textPayload(await adapter.call("computer_end_session", {}));
  assert.equal(ended.success, true);
  assert.equal(ended.action, "end_session");
  await assert.rejects(readFile(log, "utf8"), /ENOENT/);
});

test("default Wayland control paths are under XDG runtime/state, not /tmp", async () => {
  const { root, script, env } = await fixture();
  const xdgState = join(root, "xdg-state");
  const xdgRuntime = join(root, "xdg-runtime");
  const adapter = new ComputerCtrlAdapter({
    platform: "linux",
    env: {
      ...env,
      COMPUTERCTRL_BACKEND: "wayland",
      COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      COMPUTERCTRL_SESSION_ID: "paths",
      XDG_STATE_HOME: xdgState,
      XDG_RUNTIME_DIR: xdgRuntime,
      // Ensure legacy /tmp override is not inherited from the host shell.
      COMPUTERCTRL_WL_SOCK: "",
      COMPUTERCTRL_STATE_DIR: "",
    },
  });
  const paths = adapter.statePaths();
  assert.equal(paths.socketPath, join(xdgRuntime, "computerctrl", "wayland.sock"));
  assert.equal(paths.tokenPath, join(xdgState, "computerctrl", "sock_token"));
  // Must not use the pre-hardening defaults (fixture roots may live under /tmp).
  assert.notEqual(paths.socketPath, "/tmp/computerctrl_wayland.sock");
  assert.notEqual(paths.tokenPath, "/tmp/computerctrl/sock_token");
  assert.match(paths.socketPath, /computerctrl\/wayland\.sock$/);
  assert.match(paths.tokenPath, /computerctrl\/sock_token$/);
});

test("scan and screenshot keep artifacts session-isolated and return bounded native image content", async () => {
  const { root, script, log, env } = await fixture();
  const adapter = new ComputerCtrlAdapter({
    platform: "linux",
    env: {
      ...env,
      COMPUTERCTRL_BACKEND: "x11",
      COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      COMPUTERCTRL_SESSION_ID: "session-A/unsafe",
      FIXTURE_LOG: log,
    },
  });
  const scan = await adapter.call("computer_scan", { diff: true, includeImage: false, maxMarks: 1 });
  const scanPayload = textPayload(scan);
  assert.equal(scanPayload.success, true);
  assert.equal(scanPayload.totalMarks, 1);
  assert.equal(scanPayload.marks[0].text, "Ready");
  assert.equal(scanPayload.diff.changed, true);
  assert.match(scanPayload.artifact, /session-A-unsafe\/scan-0001\.png$/);
  assert.equal(scan.content.some((entry) => entry.type === "image"), false);

  const screenshot = await adapter.call("computer_screenshot", {});
  assert.equal(screenshot.isError, undefined);
  assert.equal(screenshot.content[0].type, "image");
  assert.equal(screenshot.content[0].mimeType, "image/png");
  assert.ok(screenshot.content[0].data.length > 20);

  const calls = (await readFile(log, "utf8")).trim().split("\n").map(JSON.parse);
  assert.equal(calls.length, 2);
  assert.match(calls[0].marks, /session-A-unsafe\/marks\.json$/);
  assert.ok(calls.every((call) => !call.argv.includes(";")));
});

test("sensitive input is never echoed on success or failure", async () => {
  const { root, script, log, env } = await fixture();
  const secret = "private value with spaces ; $(not-a-shell)";
  const baseEnv = {
    ...env,
    COMPUTERCTRL_BACKEND: "x11",
    COMPUTERCTRL_SCRIPT: script,
    COMPUTERCTRL_ARTIFACTS_DIR: root,
    COMPUTERCTRL_SESSION_ID: "sensitive",
    FIXTURE_LOG: log,
  };
  const successAdapter = new ComputerCtrlAdapter({ platform: "linux", env: baseEnv, inputReadyOverride: true });
  const success = await successAdapter.call("computer_type", { text: secret });
  assert.equal(success.isError, undefined);
  assert.equal(JSON.stringify(success).includes(secret), false);
  assert.equal(textPayload(success).characters, secret.length);

  const failureAdapter = new ComputerCtrlAdapter({
    platform: "linux",
    env: { ...baseEnv, FAIL_SENSITIVE: "1", COMPUTERCTRL_SESSION_ID: "sensitive-failure" },
    inputReadyOverride: true,
  });
  const failure = await failureAdapter.call("computer_fill", { label: "Password", text: secret });
  assert.equal(failure.isError, true);
  assert.equal(JSON.stringify(failure).includes(secret), false);
  assert.match(textPayload(failure).error, /\[redacted\]/);

  const calls = (await readFile(log, "utf8")).trim().split("\n").map(JSON.parse);
  assert.deepEqual(calls[0].argv, ["type", "--", secret]);
  assert.equal(calls[0].argv.length, 3);
});

test("rejects unknown arguments/tools and converts oversized child output into a bounded error", async () => {
  const { root, script, log, env } = await fixture();
  const adapter = new ComputerCtrlAdapter({
    platform: "linux",
    env: {
      ...env,
      COMPUTERCTRL_BACKEND: "x11",
      COMPUTERCTRL_SCRIPT: script,
      COMPUTERCTRL_ARTIFACTS_DIR: root,
      COMPUTERCTRL_SESSION_ID: "bounds",
      COMPUTERCTRL_MAX_BUFFER_BYTES: "1024",
      FIXTURE_LOG: log,
    },
  });
  assert.equal((await adapter.call("computer_status", { surprise: true })).isError, true);
  assert.equal(textPayload(await adapter.call("computer_nope", {})).code, "UNKNOWN_TOOL");
  const overflow = await adapter.call("computer_find", { text: "overflow" });
  assert.equal(overflow.isError, true);
  assert.equal(textPayload(overflow).code, "COMPUTERCTRL_OUTPUT_LIMIT");
});

test("handles initialize/notification/list/call protocol messages", async () => {
  const { root, script, log, env } = await fixture();
  const adapter = new ComputerCtrlAdapter({ platform: "linux", env: {
    ...env,
    COMPUTERCTRL_BACKEND: "x11",
    COMPUTERCTRL_SCRIPT: script,
    COMPUTERCTRL_ARTIFACTS_DIR: root,
    COMPUTERCTRL_SESSION_ID: "stdio",
    FIXTURE_LOG: log,
  }});
  const handler = createRequestHandler(adapter);
  const initialized = await handler({ jsonrpc: "2.0", id: 1, method: "initialize", params: { protocolVersion: "2024-11-05" } });
  assert.equal(initialized.result.serverInfo.name, "computerctrl-mcp");
  assert.equal(await handler({ jsonrpc: "2.0", method: "notifications/initialized", params: {} }), null);
  const listed = await handler({ jsonrpc: "2.0", id: 2, method: "tools/list", params: {} });
  assert.equal(listed.result.tools.length, TOOL_DEFINITIONS.length);
  const scan = await handler({ jsonrpc: "2.0", id: 3, method: "tools/call", params: { name: "computer_scan", arguments: { maxMarks: 1 } } });
  assert.equal(textPayload(scan.result).marks[0].text, "Ready");
});

test("request handler returns protocol errors without leaking internal exceptions", async () => {
  const handler = createRequestHandler({ call: async () => { throw new Error("secret-internal"); } });
  const missing = await handler({ jsonrpc: "2.0", id: 1, method: "tools/call", params: {} });
  assert.equal(missing.error.code, -32602);
  const absent = await handler({ jsonrpc: "2.0", id: 2, method: "not-real" });
  assert.equal(absent.error.code, -32601);
});
