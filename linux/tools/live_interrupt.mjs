#!/usr/bin/env node
/** Acts only on the explicitly running, PID-checked Desktop Workflow B fixture. */
import assert from 'node:assert/strict';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {ComputerCtrlAdapter} from '../computerctrl-mcp.mjs';
const directory=process.argv[2];
if(!directory)throw new Error('Owned fixture directory required');
const state=()=>JSON.parse(readFileSync(join(directory,'b.json'),'utf8'));
const initial=state();
const adapter=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_BACKEND:'wayland',COMPUTERCTRL_SESSION_ID:`interrupt-${process.pid}`}});
const title='Desktop Workflow B';
const guards={expectWindow:title,expectField:'Test text'};
const payload=result=>JSON.parse(result.content.find(item=>item.type==='text').text);
async function call(name,args={}) {
  const result=await adapter.call(name,args);
  if(result.isError)throw new Error(JSON.stringify(payload(result)));
  return payload(result);
}
try {
  const view=await call('computer_inspect',{window:title});
  assert.equal(view.windows.length,1);assert.equal(view.windows[0].pid,initial.pid);
  await call('computer_claim_control',{label:'Disposable interruption test',ttlSeconds:30});
  await call('computer_switch_window',{title});
  await call('computer_fill',{label:'Test text',text:'',expectWindow:title});
  const pending=adapter.call('computer_type',{text:'cancel'.repeat(500),...guards});
  for(let i=0;i<100 && state().text.length<5;i++) await new Promise(resolve=>setTimeout(resolve,10));
  const before=state().text.length;
  assert.ok(before>0,'Typing did not begin in the fixture');
  const start=performance.now();
  await call('computer_release_control');
  const releaseMs=Math.round(performance.now()-start);
  assert.equal((await pending).isError,true);
  const atReply=state().text.length;
  // Portal completion stops new emission; events already queued in the
  // compositor/application can still arrive. Wait for that bounded drain.
  await new Promise(resolve=>setTimeout(resolve,400));
  const after=state().text.length;
  assert.ok(after<3000);
  await new Promise(resolve=>setTimeout(resolve,400));
  assert.equal(state().text.length,after);
  await call('computer_claim_control',{label:'Unicode paste verification'});
  await call('computer_fill',{label:'Test text',text:'',expectWindow:title});
  const text='café 日本語 ✓ — fixture only';
  await call('computer_paste',{text,...guards});
  assert.equal(state().text,text);
  const report={cancelledDuringTyping:true,charactersBeforeRelease:before,charactersAtReleaseReply:atReply,charactersAfterDrain:after,
    stableAfterRelease:true,releaseMs,unicodePasteVerified:true};
  writeFileSync(join(directory,'interruption-results.json'),JSON.stringify(report,null,2),{mode:0o600});
  console.log(JSON.stringify(report));
} finally {adapter.close();}
