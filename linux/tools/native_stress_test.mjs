import assert from 'node:assert/strict';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
const {ComputerCtrlAdapter}=await import(pathToFileURL(process.env.TEST_ADAPTER));
const root=process.env.TEST_ROOT;
const a=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`stress-${process.pid}`}});
const events=[],checks=[];const state=l=>JSON.parse(readFileSync(join(root,l+'.json'),'utf8'));
const title=l=>`ComputerCtrl Stress ${l}`;
function payload(r){return JSON.parse(r.content.find(c=>c.type==='text').text);}
async function call(name,args={},refused=false){const start=performance.now();const r=await a.call(name,args);events.push({name,ms:Math.round(performance.now()-start),refused:!!r.isError});if(refused)assert.ok(r.isError);else if(r.isError)throw Error(JSON.stringify(payload(r)));return payload(r);}
const start=performance.now();
try{
 for(const l of ['A','B']){
  const v=await call('computer_inspect',{window:title(l)});
  assert.equal(v.windows.length,1);assert.equal(v.windows[0].pid,state(l).pid);
 }
 await call('computer_claim_control',{label:'Native desktop stress test',ttlSeconds:300});
 for(let round=1;round<=10;round++)for(const l of ['A','B']){
  await call('computer_switch_window',{title:title(l)});
  const text=`Round ${round} ${l} café 日本語 🙂`;
  await call('computer_fill',{label:'Test text',text,expectWindow:title(l)});
  const view=await call('computer_inspect',{window:title(l),includeText:true});
  assert.equal(view.controls.find(c=>c.name==='Test text' && ['entry','text'].includes(c.role)).value,text);
  const button=view.controls.find(c=>c.name==='Apply test' && c.actions.includes('click'));
  await call('computer_interact',{target:button.id,name:button.name,role:button.role,action:'click'});
  await call('computer_wait_text',{window:title(l),text:`Applied ${round}: ${text}`,timeoutSeconds:3});
  assert.equal(state(l).clicks,round);assert.equal(state(l).text,text);
 }
 checks.push('20 alternating-window submissions, exact Unicode and exactly-once counts');
 const beforeA=state('A').text,beforeB=state('B').text;
 await call('computer_paste',{text:'WRONG WINDOW',expectWindow:title('A'),expectField:'Test text'},true);
 assert.equal(state('A').text,beforeA);assert.equal(state('B').text,beforeB);
 checks.push('wrong-window refusal left both windows unchanged');
 await call('computer_fill',{label:'Test text',text:'',expectWindow:title('B')});
 const pending=a.call('computer_type',{text:'cancel'.repeat(1000),expectWindow:title('B'),expectField:'Test text'});
 for(let i=0;i<100 && state('B').text.length<8;i++)await new Promise(r=>setTimeout(r,10));
 assert.ok(state('B').text.length>=8,'Typing began in owned field');
 const queued=a.run(['type','QUEUED_MUST_NOT_ARRIVE']).then(()=>({resolved:true}),()=>({resolved:false}));
 const began=performance.now();await call('computer_release_control');
 const releaseMs=Math.round(performance.now()-began);
 assert.ok((await pending).isError);assert.equal((await queued).resolved,false);
 await new Promise(r=>setTimeout(r,400));const stopped=state('B').text;
 assert.ok(stopped.length<6000);assert.ok(!stopped.includes('QUEUED'));
 await new Promise(r=>setTimeout(r,400));assert.equal(state('B').text,stopped);
 checks.push('long typing interrupted, queued input rejected, stable after event drain');
 await call('computer_claim_control',{label:'Recovery after cancellation',ttlSeconds:300});
 await call('computer_fill',{label:'Test text',text:'Recovered café 🙂',expectWindow:title('B')});
 assert.equal(state('B').text,'Recovered café 🙂');
 checks.push('fresh ownership and Unicode entry recovered after interruption');
 const previous=await call('computer_frame',{metaOnly:true});
 const recovered=await call('computer_recover_capture');assert.ok(recovered.recovered);assert.notEqual(recovered.captureId,previous.captureId);
 await call('computer_frame',{includeImage:false});
 checks.push('capture recovery rotated identity and produced a fresh frame');
 await call('computer_fill',{label:'Test text',text:'Final verified value',expectWindow:title('B')});
 await call('computer_fill',{label:'Test text',text:'Final verified value',expectWindow:title('B')});
 assert.equal(state('B').text,'Final verified value');assert.equal(state('A').clicks,10);assert.equal(state('B').clicks,10);
 checks.push('repeated identical fill preserved value without extra submissions');
 await call('computer_release_control');
 const report={passed:true,checks,submissions:20,elapsedMs:Math.round(performance.now()-start),mcpCalls:events.length,releaseMs,charactersBeforeCancellationSettled:stopped.length,events};
 writeFileSync(join(root,'results.json'),JSON.stringify(report,null,2),{mode:0o600});console.log(JSON.stringify(report));
}catch(error){writeFileSync(join(root,'results.json'),JSON.stringify({passed:false,checks,error:String(error),events},null,2),{mode:0o600});console.error(String(error));process.exitCode=1;}
finally{a.close();}
