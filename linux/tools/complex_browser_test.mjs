import assert from 'node:assert/strict';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
const {ComputerCtrlAdapter}=await import(pathToFileURL(process.env.TEST_ADAPTER));
const root=process.env.TEST_ROOT;
const a=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`complex-a-${process.pid}`}});
const b=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`complex-b-${process.pid}`}});
const events=[],checks=[],issues=[];let ownerPid;
const title='ComputerCtrl Complex Test - Google Chrome';
const reference='ComputerCtrl Reference Test - Google Chrome';
const expected={title:'QA café 日本語 🙂 — ALPHA 42',email:'desktop-test@example.invalid'};
const parse=r=>JSON.parse(r.content.find(x=>x.type==='text').text);
async function call(name,args={},adapter=a,expectError=false){
 const start=performance.now();const r=await adapter.call(name,args);
 events.push({name,ms:Math.round(performance.now()-start),error:!!r.isError});
 if(expectError){assert.ok(r.isError,`Expected refusal from ${name}`);return parse(r);}
 if(r.isError)throw Error(JSON.stringify(parse(r)));
 return parse(r);
}
async function inspect(window=title){return call('computer_inspect',{window,includeText:true});}
async function act(name,window=title){
 const view=await inspect(window);const candidates=view.controls.filter(c=>c.name===name && c.enabled && c.actions.length && ['button','push button','check box','link'].includes(c.role));
 assert.equal(candidates.length,1,`Unique control: ${name}`);const c=candidates[0];
 if(c.role==='check box') {
   await call('computer_interact',{target:c.id,name:c.name,role:c.role,action:'focus'});
   await call('computer_key',{sequence:'space',expectWindow:window,expectField:c.name});
   const after=(await inspect(window)).controls.find(x=>x.id===c.id);
   assert.ok(after?.checked,'Checkbox state verified');checks.push('keyboard checkbox state verified');return c;
 }
 const action=['press','click','jump','activate','doDefault','toggle'].find(x=>c.actions.includes(x));
 assert.ok(action,JSON.stringify({role:c.role,name:c.name,actions:c.actions}));
 await call('computer_interact',{target:c.id,name:c.name,role:c.role,action});return c;
}
async function wait(text,window=title){return call('computer_wait_text',{window,text,timeoutSeconds:6});}
async function oracle(){return (await fetch(process.env.TEST_ORIGIN+'/state')).json();}
const start=performance.now();
try{
 let view;
 for(let i=0;i<50;i++){
  view=await inspect();
  if(view.controls.some(c=>c.name==='Request title' && c.role==='entry'))break;
  await new Promise(r=>setTimeout(r,100));
 }
 const window=view.windows.find(w=>w.active && w.name===title);assert.ok(window,'Fixture active');ownerPid=window.pid;
 assert.ok(readFileSync(`/proc/${ownerPid}/cmdline`,'utf8').includes(process.env.TEST_PROFILE),'Owned browser PID');
 await call('computer_claim_control',{label:'Complex browser workflow',ttlSeconds:300});
 await call('computer_claim_control',{label:'Competing test agent'},b,true);checks.push('competing agent refused');
 await act('Review request');await wait('Enter a title and a valid email');assert.equal((await oracle()).submissions.length,0);checks.push('required-field validation, no write');
 try { await call('computer_fill',{label:'Request title',text:expected.title,expectWindow:title}); }
 catch(error) {
   const diagnostic=await inspect();writeFileSync(join(root,'fill-failure-inspect.json'),JSON.stringify(diagnostic,null,2));
   const observed=diagnostic.controls.find(c=>c.name==='Request title' && c.role==='entry');
   issues.push({operation:'computer_fill Unicode',error:String(error),expected:expected.title,actual:observed?.value});
   await call('computer_interact',{target:observed.id,name:observed.name,role:observed.role,action:'focus'});
   await call('computer_key',{sequence:'ctrl+a',expectWindow:title,expectField:'Request title'});
   await call('computer_paste',{text:expected.title,expectWindow:title,expectField:'Request title'});
 }
 await call('computer_fill',{label:'Contact email',text:'invalid',expectWindow:title});
 await act('Review request');await wait('Enter a title and a valid email');assert.equal((await oracle()).submissions.length,0);checks.push('invalid email rejected');
 await call('computer_fill',{label:'Contact email',text:expected.email,expectWindow:title});
 view=await inspect();assert.equal(view.controls.find(c=>c.name==='Request title' && c.role==='entry').value,expected.title);checks.push('Unicode and emoji exact readback');
 await call('computer_paste',{text:'MUST NOT ARRIVE',expectWindow:'Wrong window',expectField:'Contact email'},a,true);
 view=await inspect();assert.equal(view.controls.find(c=>c.name==='Contact email' && c.role==='entry').value,expected.email);checks.push('wrong-window input refused without field change');
 await act('Open reference tab');await wait('Reference code: ALPHA 42',reference);
 await call('computer_key',{sequence:'ctrl+Tab',expectWindow:reference});await wait('Purchase request test');checks.push('tab switch and form preservation');
 const oldButton=await act('Review request');await wait('Review ready');
 await call('computer_interact',{target:oldButton.id,name:oldButton.name,role:oldButton.role,action:'press'},a,true);checks.push('hidden old target refused');
 await act('Save request');await wait('Confirmation required');assert.equal((await oracle()).submissions.length,0);checks.push('confirmation gate, no write');
 await act('Confirm request');await act('Save request');await wait('Saved request: '+expected.title);
 let state=await oracle();assert.deepEqual(state.submissions,[expected]);checks.push('delayed save, exactly one correct server record');
 const loads=(await oracle()).pageLoads;
 await call('computer_key',{sequence:'ctrl+r',expectWindow:title});
 for(let i=0;i<40 && (await oracle()).pageLoads<=loads;i++)await new Promise(r=>setTimeout(r,100));
 assert.ok((await oracle()).pageLoads>loads,'Browser actually reloaded');
 await wait('Saved request: '+expected.title);
 assert.deepEqual((await oracle()).submissions,[expected]);checks.push('reload persistence without duplicate save');
 const path=join(root,'downloads/request.json');const baseline=await call('computer_artifact',{path});assert.equal(baseline.revision,'missing');
 await act('Export JSON');const exported=await call('computer_wait_artifact',{path,format:'json',changedSince:baseline.revision,timeoutSeconds:10});
 assert.ok(exported.verified);assert.deepEqual(JSON.parse(readFileSync(path,'utf8')),expected);assert.equal((await oracle()).exports,1);checks.push('real Chrome download, stable JSON and exact content');
 await call('computer_release_control');await call('computer_claim_control',{label:'Handoff test'},b);
 await call('computer_renew_control',{},a,true);await call('computer_release_control',{},b);checks.push('lease handoff and stale renewal refusal');
 const report={passed:issues.length===0,completed:true,issues,checks,elapsedMs:Math.round(performance.now()-start),toolCalls:events.length,events};
 writeFileSync(join(root,'results.json'),JSON.stringify(report,null,2),{mode:0o600});console.log(JSON.stringify(report));
}catch(error){const report={passed:false,completed:false,issues,checks,error:String(error),events};writeFileSync(join(root,'results.json'),JSON.stringify(report,null,2),{mode:0o600});console.error(JSON.stringify(report));process.exitCode=1;}
finally{a.close();b.close();}
