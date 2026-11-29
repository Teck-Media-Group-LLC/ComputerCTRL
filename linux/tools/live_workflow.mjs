#!/usr/bin/env node
/** Uses the two explicitly started disposable Desktop Workflow A/B fixtures. */
import {ComputerCtrlAdapter} from '../computerctrl-mcp.mjs';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {homedir} from 'node:os';

const directory=process.argv[2] || join(homedir(),'.local/state/computerctrl/workflow-pass');
const adapter=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`workflow-${process.pid}`,COMPUTERCTRL_BACKEND:'wayland'}});
const timings=[];
const readState=letter=>JSON.parse(readFileSync(join(directory,`${letter.toLowerCase()}.json`),'utf8'));
const initial={A:readState('A'),B:readState('B')};
function payload(result) { return JSON.parse(result.content.find(item=>item.type==='text').text); }
async function call(name,args) {
  const start=performance.now();
  const result=await adapter.call(name,args);
  timings.push({name,ms:Math.round((performance.now()-start)*100)/100,ok:!result.isError});
  if(result.isError) throw new Error(JSON.stringify(payload(result)));
  return payload(result);
}
try {
  await call('computer_claim_control',{label:'Disposable workflow test'});
  for(const letter of ['A','B']) {
    const view=await call('computer_inspect',{window:`Desktop Workflow ${letter}`});
    if(view.windows.length!==1 || view.windows[0].pid!==initial[letter].pid)
      throw new Error('The expected owned fixture is not available; no input sent');
  }
  const start=performance.now();
  for(let round=1;round<=3;round++) {
    for(const letter of ['A','B']) {
      const title=`Desktop Workflow ${letter}`;
      const text=`Round ${round} ${letter} 2468`;
      const focus=await call('computer_switch_window',{title});
      if(!focus.result.verified) throw new Error('Window focus was not verified');
      await call('computer_fill',{label:'Test text',text,expectWindow:title});
      const view=await call('computer_inspect',{window:title,includeText:true});
      const field=view.controls.find(control=>control.name==='Test text');
      if(field.value!==text) throw new Error('Field readback differs');
      const apply=view.controls.find(control=>control.name==='Apply test');
      await call('computer_interact',{target:apply.id,name:apply.name,role:apply.role,action:'click'});
      await call('computer_wait_text',{window:title,text:`Applied ${initial[letter].clicks+round}: ${text}`,timeoutSeconds:2});
      const actual=readState(letter);
      if(actual.text!==text || actual.clicks!==initial[letter].clicks+round)
        throw new Error('Application state did not confirm the operation');
    }
  }
  const totalMs=Math.round(performance.now()-start);
  await call('computer_fill',{label:'Test text',text:'--help',expectWindow:'Desktop Workflow B'});
  await call('computer_wait_text',{window:'Desktop Workflow B',text:'--help',timeoutSeconds:2});
  if(readState('B').text!=='--help') throw new Error('Literal option-like text was not delivered');
  await call('computer_fill',{label:'Test text',text:'',expectWindow:'Desktop Workflow B'});
  if(readState('B').text!=='') throw new Error('Field was not cleared');
  const exportPath=join(directory,'b.png');
  const baseline=await call('computer_artifact',{path:exportPath});
  const view=await call('computer_inspect',{window:'Desktop Workflow B'});
  const exportButton=view.controls.find(control=>control.name==='Export test PNG');
  await call('computer_interact',{target:exportButton.id,name:exportButton.name,role:exportButton.role,action:'click'});
  const exported=await call('computer_wait_artifact',{path:exportPath,format:'png',changedSince:baseline.revision,timeoutSeconds:5});
  if(!exported.verified || exported.width!==320 || exported.height!==160 || !exported.changedSinceBaseline)
    throw new Error('Export did not match the expected PNG output');
  await call('computer_wait_text',{window:'Desktop Workflow B',text:'Export complete',timeoutSeconds:2});
  const report={completedForms:6,totalMs,literalOptionValueVerified:true,clearingVerified:true,exportVerified:exported,timings};
  writeFileSync(join(directory,'workflow-results.json'),JSON.stringify(report,null,2));
  console.log(JSON.stringify(report));
} finally { adapter.close(); }
