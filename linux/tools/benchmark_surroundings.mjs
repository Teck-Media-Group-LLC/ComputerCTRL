/** Uses an explicitly started disposable ComputerCtrl Surroundings Test window. */
import assert from 'node:assert/strict';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
const {ComputerCtrlAdapter}=await import(pathToFileURL(process.env.TEST_ADAPTER));
const root=process.env.TEST_ROOT, title='ComputerCtrl Surroundings Test';
const adapter=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`surroundings-${process.pid}`}});
const samples=[];const parse=r=>JSON.parse(r.content.find(c=>c.type==='text').text);
async function call(name,args={}){const t=performance.now();const r=await adapter.call(name,args);if(r.isError)throw Error(JSON.stringify(parse(r)));samples.push({name,ms:Math.round((performance.now()-t)*100)/100});return parse(r);}
try{
 const state=JSON.parse(readFileSync(join(root,'fixture.json'),'utf8'));
 const view=await call('computer_inspect',{window:title});assert.equal(view.windows[0].pid,state.pid);
 await call('computer_claim_control',{label:'Surroundings benchmark',ttlSeconds:300});
 await call('computer_switch_window',{title});
 const apply=view.controls.find(c=>c.name==='Apply test');
 await call('computer_interact',{target:apply.id,name:apply.name,role:apply.role,action:'focus'});
 const scans=[];let mark;
 for(let i=0;i<3;i++){
  const scan=await call('computer_scan',{force:true});scans.push(samples.at(-1).ms);
  mark=scan.marks.find(m=>m.text==='Apply test');
 }
 assert.ok(mark,'Button label found in full-screen scan');
 const cold=[],warm=[],visual=[];let last;
 for(let i=0;i<3;i++){
  last=await call('computer_surroundings',{x:mark.cx+i,y:mark.cy,height:480,includeImage:false});cold.push(samples.at(-1).ms);
  assert.ok(last.targets.some(t=>t.text.includes('Apply')),'Local OCR includes the fixture button');
  assert.equal(last.pointer.observed,false);assert.equal(last.focusVerified,false);
 }
 const args={x:mark.cx+2,y:mark.cy,height:480,includeImage:false};
 for(let i=0;i<3;i++){
  last=await call('computer_surroundings',args);warm.push(samples.at(-1).ms);
  assert.ok(last.ocrCacheHit);assert.equal(last.grid.changedCellCount,0);
 }
 await call('computer_interact',{target:apply.id,name:apply.name,role:apply.role,action:'click'});
 // Exactly one Apply was sent; focus is not a submit. Read independent state.
 await call('computer_wait_text',{window:title,text:'Applied 1:',timeoutSeconds:3});
 const count=JSON.parse(readFileSync(join(root,'fixture.json'),'utf8')).clicks;
 assert.equal(count,1);
 const changed=await call('computer_surroundings',args);
 assert.ok(changed.grid.changedCellCount>0);assert.equal(changed.ocrCacheHit,false);
 for(let i=0;i<3;i++){await call('computer_surroundings',{...args,ocr:false});visual.push(samples.at(-1).ms);}
 await call('computer_move',{x:mark.cx,y:mark.cy});
 const pointer=await call('computer_surroundings',{ocr:false,includeImage:false});
 assert.equal(pointer.anchor.source,'last-commanded-estimate');assert.equal(pointer.pointer.observed,false);
 const median=xs=>[...xs].sort((a,b)=>a-b)[Math.floor(xs.length/2)];
 const report={passed:true,samplesPerMode:3,medianMs:{fullScan:median(scans),coldLocalOcr:median(cold),unchangedLocalOcr:median(warm),localImageOnly:median(visual)},
  checks:{localTextFound:true,unchangedOcrReused:true,changedCellsDetected:true,pointerEstimateLabeled:true},
  example:last,changedCells:changed.grid.changedCellCount,samples};
 writeFileSync(join(root,'results.json'),JSON.stringify(report,null,2),{mode:0o600});console.log(JSON.stringify(report));
}finally{adapter.close();}
