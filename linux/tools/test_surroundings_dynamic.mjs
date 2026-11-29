import assert from 'node:assert/strict';
import {readFileSync,writeFileSync} from 'node:fs';
import {join} from 'node:path';
import {pathToFileURL} from 'node:url';
const {ComputerCtrlAdapter}=await import(pathToFileURL(process.env.TEST_ADAPTER));
const root=process.env.TEST_ROOT,a=new ComputerCtrlAdapter({env:{...process.env,COMPUTERCTRL_SESSION_ID:`dynamic-${process.pid}`}});
const samples=[],checks=[],observations=[];const state=()=>JSON.parse(readFileSync(join(root,'state.json'),'utf8'));
const parse=r=>JSON.parse(r.content.find(c=>c.type==='text').text);
async function call(name,args={}){const t=performance.now(),r=await a.call(name,args);samples.push({name,ms:Math.round(performance.now()-t)});if(r.isError)throw Error(JSON.stringify(parse(r)));return parse(r);}
async function local(mark,ocr=true){const result=await call('computer_surroundings',{x:mark.cx,y:mark.cy,width:360,height:260,ocr,includeImage:false});observations.push(result);return result;}
async function localText(mark,text){
 if(process.env.TEST_EXPECT_CACHE==='1')return call('computer_surroundings',{x:mark.cx,y:mark.cy,width:360,height:260,includeImage:false,waitForText:text,timeoutSeconds:4});
 const deadline=performance.now()+4000;let result;
 do{result=await local(mark);if(result.targets.some(t=>t.text.includes(text)))return result;await new Promise(r=>setTimeout(r,80));}while(performance.now()<deadline);
 throw Error('Local text not observed: '+JSON.stringify(result.targets));
}
try{
 const view=await call('computer_inspect',{window:'Surroundings Dynamic Test'});assert.equal(view.windows[0].pid,state().pid);
 await call('computer_claim_control',{label:'Dynamic surroundings validation',ttlSeconds:300});
 await call('computer_switch_window',{title:'Surroundings Dynamic Test'});
 await call('computer_move',{x:20,y:300});
 await new Promise(r=>setTimeout(r,150));
 const scan=await call('computer_scan',{force:true});
 const left=scan.marks.find(m=>m.text==='Left anchor'),right=scan.marks.find(m=>m.text==='Right anchor');assert.ok(left&&right);
 const first=await local(left);assert.ok(first.targets.some(t=>t.text==='Left anchor'));
 await local(right);const revisit=await local(left);
 await local(left,false);const afterImageOnly=await local(left);
 const cache={revisitHit:revisit.ocrCacheHit,revisitMs:samples.at(-3).ms,afterImageOnlyHit:afterImageOnly.ocrCacheHit,afterImageOnlyMs:samples.at(-1).ms};
 if(process.env.TEST_EXPECT_CACHE==='1'){assert.ok(cache.revisitHit);assert.ok(cache.afterImageOnlyHit);}
 checks.push('two separately anchored regions recognized');
 await call('computer_move',{x:left.cx+100,y:left.cy-45});
 const atPointer=await call('computer_surroundings',{includeImage:false});assert.equal(atPointer.pointer.observed,false);assert.equal(atPointer.anchor.source,'last-commanded-estimate');
 const target=atPointer.targets.find(t=>t.text==='Left anchor');assert.ok(target);
 await call('computer_click',{x:target.center[0],y:target.center[1]});
 await call('computer_wait_text',{window:'Surroundings Dynamic Test',text:'State BRAVO',timeoutSeconds:3});assert.equal(state().changes,1);
 const updated=await localText(left,'BRAVO');assert.ok(updated.grid.changedCellCount>0);assert.ok(updated.targets.some(t=>t.text.includes('BRAVO')));assert.ok(!updated.targets.some(t=>t.text.includes('ALPHA')));
 checks.push('fresh OCR coordinates drove a real click; application and region confirmed the update');
 await call('computer_move',{x:right.cx,y:right.cy});
 let aroundRight=await call('computer_surroundings',{includeImage:false});let opener=aroundRight.targets.find(t=>t.text==='Right anchor');
 let pointerOcclusionWorkaround=false;
 if(!opener){
  pointerOcclusionWorkaround=true;
  await call('computer_move',{x:Math.min(first.screenSize[0]-2,right.cx+100),y:Math.max(1,right.cy-45)});
  await new Promise(r=>setTimeout(r,100));
  aroundRight=await call('computer_surroundings',{includeImage:false});opener=aroundRight.targets.find(t=>t.text==='Right anchor');
 }
 assert.ok(opener,'Nearby blank anchor reveals label without cursor occlusion');
 await call('computer_click',{x:opener.center[0],y:opener.center[1]});
 await call('computer_wait_text',{window:'Surroundings Dialog',text:'Dialog OPEN',timeoutSeconds:3});assert.equal(state().dialog,true);
 let dialogMark;const dialogDeadline=performance.now()+5000;
 do{const dialogScan=await call('computer_scan',{force:true});dialogMark=dialogScan.marks.find(m=>m.text==='Surroundings Dialog');}while(!dialogMark&&performance.now()<dialogDeadline);
 assert.ok(dialogMark,'Locate compositor-positioned dialog');
 const covered=await localText(dialogMark,'Dialog OPEN');assert.ok(covered.targets.some(t=>t.text.includes('Dialog OPEN')));
 checks.push('visible dialog located and recognized locally');
 const dlg=await call('computer_inspect',{window:'Surroundings Dialog'});const dismiss=dlg.controls.find(c=>c.name==='Dismiss dialog');
 await call('computer_interact',{target:dismiss.id,name:dismiss.name,role:dismiss.role,action:'click'});
 await call('computer_wait_text',{window:'Surroundings Dynamic Test',text:'State BRAVO',timeoutSeconds:3});assert.equal(state().dialog,false);
 await new Promise(r=>setTimeout(r,250));
 const uncovered=await local(dialogMark);assert.ok(!uncovered.targets.some(t=>t.text.includes('Dialog OPEN')));
 await call('computer_move',{x:20,y:300});
 const restored=await localText(right,'Right anchor');assert.ok(restored.targets.some(t=>t.text==='Right anchor'));
 checks.push('original map rebuilt after closing dialog');
 const oldId=restored.captureId;await call('computer_recover_capture');const recovered=await local(right);assert.notEqual(recovered.captureId,oldId);assert.equal(recovered.ocrCacheHit,false);assert.equal(recovered.grid.reset,true);
 checks.push('capture recovery invalidated every cached region');
 const [sw,sh]=first.screenSize;const edge=await call('computer_surroundings',{x:sw-1,y:sh-1,width:128,height:128,ocr:false,includeImage:false});assert.deepEqual(edge.region,[sw-65,sh-65,65,65]);
 checks.push('bottom-right image coordinates clipped correctly');
 const report={passed:true,cache,pointerOcclusionWorkaround,checks,samples,observations};writeFileSync(join(root,'results.json'),JSON.stringify(report,null,2));console.log(JSON.stringify(report));
}catch(error){writeFileSync(join(root,'results.json'),JSON.stringify({passed:false,error:String(error),checks,samples,observations},null,2));console.error(String(error));process.exitCode=1;}
finally{a.close();}
