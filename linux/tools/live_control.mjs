#!/usr/bin/env node
/** Read-only/ownership live checks; no keyboard or pointer events. */
import assert from 'node:assert/strict';
import {ComputerCtrlAdapter} from '../computerctrl-mcp.mjs';
import {execFileSync} from 'node:child_process';
import {writeFileSync,mkdirSync,statSync} from 'node:fs';
import {join} from 'node:path';
import {homedir} from 'node:os';
const directory=join(homedir(),'.local/state/computerctrl/control-pass');
mkdirSync(directory,{recursive:true,mode:0o700});
const make=letter=>new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_BACKEND:'wayland',COMPUTERCTRL_SESSION_ID:`control-test-${process.pid}-${letter}`}});
const a=make('a'),b=make('b');
const report={};
const payload=result=>JSON.parse(result.content.find(item=>item.type==='text').text);
async function call(adapter,name,args={}) {
  const result=await adapter.call(name,args);
  if(result.isError)throw new Error(JSON.stringify(payload(result)));
  return payload(result);
}
try {
  await call(a,'computer_claim_control',{label:'Ownership test A',ttlSeconds:10});
  assert.equal((await a.status()).input.ready,true);
  assert.equal((await b.status()).input.ready,false);
  assert.equal((await b.status()).input.consentRequired,false);
  assert.equal((await b.call('computer_claim_control',{label:'Ownership test B'})).isError,true);
  report.competitorRefused=true;
  await call(b,'computer_frame',{metaOnly:true});
  report.observationWhileBusy=true;
  await call(a,'computer_release_control');
  await call(b,'computer_claim_control',{label:'Ownership test B',ttlSeconds:5});
  assert.equal((await b.status()).input.ready,true);
  a.close(); // A's previous receipt cannot cancel B's newer lease.
  assert.equal((await b.status()).input.ready,true);
  report.handoff=true;
  await new Promise(resolve=>setTimeout(resolve,5200));
  assert.equal((await b.status()).input.ready,false);
  assert.equal((await b.call('computer_renew_control')).isError,true);
  report.expiredRenewRefused=true;
  await call(b,'computer_release_control');
  await call(a,'computer_claim_control',{label:'Recovery test',ttlSeconds:30});
  const before=await call(a,'computer_frame',{metaOnly:true});
  const restorePath=join(homedir(),'.local/state/computerctrl/restore_token');
  const permissionBefore=statSync(restorePath).mtimeMs;
  const recovered=await call(a,'computer_recover_capture');
  assert.equal(recovered.recovered,true);
  assert.notEqual(recovered.captureId,before.captureId);
  assert.equal(statSync(restorePath).mtimeMs,permissionBefore);
  await call(a,'computer_frame',{includeImage:false});
  report.recoveredWithoutNewPortalGrant=true;
  execFileSync('systemctl',['--user','restart','computerctrl-wayland.service'],{timeout:15000});
  let status;
  for(let i=0;i<80;i++) {
    status=await a.status();
    if(status.input.detail?.portalSession)break;
    await new Promise(resolve=>setTimeout(resolve,150));
  }
  assert.equal(status.input.detail?.portalSession,true);
  assert.equal(status.input.ready,false);
  assert.equal((await a.call('computer_renew_control')).isError,true);
  await call(b,'computer_claim_control',{label:'Restart verification'});
  await call(b,'computer_frame',{includeImage:false});
  await call(b,'computer_release_control');
  report.serviceRestartRestoredPermissionAndFencedOldLease=true;
  writeFileSync(join(directory,'results.json'),JSON.stringify(report,null,2),{mode:0o600});
  console.log(JSON.stringify(report));
} finally {a.close();b.close();}
