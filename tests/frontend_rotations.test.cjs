const {test}=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const vm=require('node:vm');
const path=require('node:path');

function frontend(bootstrap){
 const source=fs.readFileSync(path.join(__dirname,'../static/app.js'),'utf8');
 const ctx=vm.createContext({TextDecoder,TextEncoder,document:{addEventListener(){}},window:{addEventListener(){}}});
 vm.runInContext(source.slice(0,source.lastIndexOf('reload().catch')),ctx);
 ctx.bootstrap=bootstrap;
 vm.runInContext('B=bootstrap',ctx);
 return expression=>vm.runInContext(expression,ctx);
}

test('old bootstrap without rotation_sites renders all rotations',()=>{
 const run=frontend({members:[]});
 for(const kind of ['anesthesia','internal_c','outpatient','psychiatry','community']){
  const html=run(`rotationRow({kind:'${kind}',hospital:'',start:'2027-04-01',end:'2027-04-30'})`);
  assert.match(html,/name="hospital"/);
  if(kind==='internal_c')assert.match(html,/value="internal_c" selected>内科C/);
 }
 assert.match(run("placementOptions('anesthesia','shin_abuyama')"),/value="" selected>院内/);
 assert.doesNotMatch(run("placementOptions('anesthesia','')"),/新阿武山/);
 assert.match(run("placementOptions('psychiatry','shin_abuyama')"),/value="shin_abuyama" selected/);
 assert.match(run("placementOptions('community','remote')"),/value="remote" selected>へき地/);
});

test('missing, null and empty option lists use the default mapping',()=>{
 for(const bootstrap of [null,{}, {rotation_sites:null},{rotation_sites:{}},{rotation_sites:{anesthesia:[]}},{rotation_sites:{anesthesia:[null]}}]){
  assert.match(frontend(bootstrap)("placementOptions('anesthesia','')"),/>院内/);
 }
});

test('new metadata is used when available',()=>{
 const run=frontend({rotation_sites:{anesthesia:[['','院内']]}});
 assert.equal(run("placementOptions('anesthesia','')"),'<option value="" selected>院内</option>');
});

test('old servers receive remote kind so the prohibition remains effective',()=>{
 const run=frontend({});
 const payload=JSON.parse(run("JSON.stringify(rotationPayload([{kind:'community',hospital:'remote'},{kind:'community',hospital:'takatsuki_nearby'},{kind:'psychiatry',hospital:'shin_abuyama'}]))"));
 assert.deepEqual(payload,[{kind:'remote',hospital:''},{kind:'community',hospital:''},{kind:'psychiatry',hospital:'shin_abuyama'}]);
 assert.match(run("rotationRow({kind:'remote',hospital:'',start:'2027-04-01',end:'2027-04-30'})"),/value="remote" selected>へき地/);
});

test('new servers keep community placements unchanged',()=>{
 const run=frontend({rotation_sites:{community:[['takatsuki_nearby','高槻病院近傍'],['remote','へき地']]}});
 assert.equal(run("JSON.stringify(rotationPayload([{kind:'community',hospital:'remote'}]))"),'[{"kind":"community","hospital":"remote"}]');
});

test('anesthesia status renders both fulfilled and unmet priorities',()=>{
 const run=frontend({});
 const row={name:'麻酔科担当',start:'2027-04-01',end:'2027-04-30',all_met:false,checks:{weekday_night:{count:1,target:2,met:false},holiday_duty:{count:2,target:2,met:true},friday_night:{count:1,target:1,met:true}}};
 const html=run(`renderAnesthesiaStatus(${JSON.stringify([row])})`);
 assert.match(html,/麻酔科担当/);assert.match(html,/1 \/ 2回/);assert.match(html,/未達/);assert.match(html,/達成/);assert.match(html,/要確認/);
 assert.equal(run('renderAnesthesiaStatus([])'),'');
 assert.match(run('renderAnesthesiaStatus(undefined)'),/サーバーを再起動/);
});

test('working day settings show overrides and restore controls',()=>{
 const run=frontend({});
 const html=run(`renderWorkingDays({'2027-05-03':false,'2027-12-29':'休業'})`);
 assert.match(html,/2027-05-03/);
 assert.match(html,/data-action="reset-working-day"/);
 assert.match(html,/data-date="2027-05-03"/);
 assert.doesNotMatch(html,/2027-12-29/);
 assert.match(run('renderWorkingDays({})'),/平日扱いの指定はありません/);
});

test('empty slot offers checked lock and assigned slot keeps existing controls',()=>{
 const run=frontend({});
 run(`P={status:'draft',slots:[{id:1,date:'2027-04-03',kind:'day',number:1,member_id:null,locked:0}],members:[{id:2,name:'担当',color:'#ffffff',periods:[{start:'2026-04-01',end:'2028-03-31'}]}],summaries:{}}; modal=(title,body)=>{globalThis.body=body;}; slotModal(1);`);
 assert.match(run('body'),/type="checkbox" id="assign-locked" checked/);
 run('P.slots[0].member_id=2;slotModal(1)');
 assert.doesNotMatch(run('body'),/id="assign-locked"/);
 assert.match(run('body'),/この割り当てを固定/);
});

test('assignment sends checkbox value in the same request',async()=>{
 const run=frontend({});
 run(`perform=async(path,body)=>{globalThis.sent=body;};toast=()=>{};document.querySelector=()=>({checked:true});`);
 await run("action('assign',{dataset:{id:'1',member:'2'}})");
 assert.equal(run('sent.locked'),true);
 run('document.querySelector=()=>({checked:false})');
 await run("action('assign',{dataset:{id:'1',member:'2'}})");
 assert.equal(run('sent.locked'),false);
 run('document.querySelector=()=>null');
 await run("action('assign',{dataset:{id:'1',member:'2'}})");
 assert.equal(run("'locked' in sent"),false);
});

test('generation stream handles split UTF-8 and final result',async()=>{
 const run=frontend({});
 run(`globalThis.seen=[];globalThis.cancelled=false;globalThis.released=false;
 const encoded=new TextEncoder().encode(JSON.stringify({type:'progress',stage:'休日枠を充足中'})+'\\n'+JSON.stringify({type:'heartbeat'})+'\\n'+JSON.stringify({type:'result',plan:{id:12}}));
 let offset=0;globalThis.response={ok:true,body:{getReader:()=>({read:async()=>offset<encoded.length?{value:encoded.slice(offset,offset+=3),done:false}:{done:true},cancel:async()=>{cancelled=true},releaseLock:()=>{released=true}})}};`);
 const result=await run('readGenerationStream(response,e=>seen.push(e.stage))');
 assert.equal(result.id,12);
 assert.equal(run('seen[0]'),'休日枠を充足中');
 assert.equal(run('seen.length'),1);
 assert.equal(run('cancelled&&released'),true);
});

test('generation stream rejects errors and missing completion',async()=>{
 for(const event of [{type:'error',detail:['条件を確認してください']},{type:'progress',stage:'探索中'}]){
  const run=frontend({});
  run(`let done=false;const encoded=new TextEncoder().encode(${JSON.stringify(JSON.stringify(event)+'\n')});globalThis.response={ok:true,body:{getReader:()=>({read:async()=>done?{done:true}:(done=true,{value:encoded,done:false}),cancel:async()=>{},releaseLock:()=>{}})}};`);
  await assert.rejects(run('readGenerationStream(response,()=>{})'),event.type==='error'?/条件を確認/:/接続が途切れ/);
 }
});

test('cancelled stream reports cancellation and releases the reader',async()=>{
 const run=frontend({});
 run(`globalThis.released=false;globalThis.cancelled=false;let done=false;
 const encoded=new TextEncoder().encode(JSON.stringify({type:'cancelled'})+'\\n');
 globalThis.response={ok:true,body:{getReader:()=>({read:async()=>done?{done:true}:(done=true,{value:encoded,done:false}),cancel:async()=>{cancelled=true},releaseLock:()=>{released=true}})}};`);
 await assert.rejects(run('readGenerationStream(response,()=>{})'),{name:'GenerationCancelled'});
 assert.equal(run('released&&cancelled'),true);
});

test('cancel button targets the active generation only once',async()=>{
 const run=frontend({});
 run(`globalThis.elements={};document.querySelector=s=>elements[s]??(elements[s]={});
 globalThis.requests=[];api=async(...args)=>{requests.push(args);return {requested:true};};
 generationJob={pid:7,id:'active-job',requested:false};`);
 await run('cancelGeneration()');await run('cancelGeneration()');
 assert.equal(run('requests.length'),1);
 assert.equal(run('requests[0][0]'),'/plans/7/generation/active-job/cancel');
 assert.equal(run("elements['#cancel-generation'].disabled"),true);
 assert.equal(run('generationJob.requested'),true);
});

test('cancel request failure allows retry',async()=>{
 const run=frontend({});
 run(`globalThis.elements={};document.querySelector=s=>elements[s]??(elements[s]={});
 api=async()=>{throw Error('通信失敗');};generationJob={pid:7,id:'active-job',requested:false};`);
 await assert.rejects(run('cancelGeneration()'),/通信失敗/);
 assert.equal(run('generationJob.requested'),false);
 assert.equal(run("elements['#cancel-generation'].disabled"),false);
});

test('generation cancellation resets the overlay and permits another run',async()=>{
 const run=frontend({});
 run(`globalThis.elements={};document.querySelector=s=>elements[s]??(elements[s]={replaceChildren(){}});
 close=()=>{};showGenerationProgress=()=>{};globalThis.messages=[];toast=m=>messages.push(m);
 globalThis.setInterval=()=>1;globalThis.clearInterval=()=>{};
 P={id:7,version:2,months:['2027-04']};fetch=async()=>({});api=async()=>({requested:true});
 readGenerationStream=async(response,progress)=>{progress({generation_id:'active-job'});await cancelGeneration();const e=Error('cancelled');e.name='GenerationCancelled';throw e;};`);
 await run('generateWithProgress()');
 assert.equal(run('generationJob'),null);
 assert.equal(run("elements['#busy'].hidden"),true);
 assert.match(run('messages[0]'),/途中の結果は保存していません/);
 await run('generateWithProgress()');
 assert.equal(run('messages.length'),2);
});

test('completed save wins a cancellation race and displays the saved result',async()=>{
 const run=frontend({});
 run(`globalThis.elements={};document.querySelector=s=>elements[s]??(elements[s]={replaceChildren(){}});
 close=()=>{};showGenerationProgress=()=>{};globalThis.message='';toast=m=>{message=m;};renderCalendar=()=>{};
 globalThis.setInterval=()=>1;globalThis.clearInterval=()=>{};
 P={id:7,version:2,months:['2027-04']};fetch=async()=>({});api=async()=>({requested:false});
 readGenerationStream=async(response,progress)=>{progress({generation_id:'active-job'});await cancelGeneration();return {id:7,version:3};};`);
 await run('generateWithProgress()');
 assert.equal(run('P.version'),3);
 assert.match(run('message'),/保存が完了/);
 assert.equal(run('generationJob'),null);
});

test('approval retries only the original request with the reviewed scopes',async()=>{
 const run=frontend({});
 run(`globalThis.calls=[];
  confirmExceptions=async items=>items[0].message==='翌日';
  fetch=async(path,options)=>{
   calls.push([path,JSON.parse(options.body)]);
   return calls.length===1?{ok:false,json:async()=>({detail:{code:'confirmation_required',violations:[{token:'exact',message:'翌日'}]}})}:{ok:true,json:async()=>({version:5})};
  };`);
 const result=await run("api('/plans/3/assignment','POST',{version:4,slot_id:5,target_id:8})");
 assert.equal(result.version,5);
 assert.deepEqual(JSON.parse(run("JSON.stringify(calls)")),[
  ['/api/plans/3/assignment',{version:4,slot_id:5,target_id:8}],
  ['/api/plans/3/assignment',{version:4,slot_id:5,target_id:8,confirmations:['exact']}]
 ]);
});

test('cancel and non-waivable errors never retry',async()=>{
 const run=frontend({});
 run(`globalThis.calls=0;globalThis.prompts=0;
  confirmExceptions=async()=>{prompts++;return false;};
  fetch=async()=>({ok:false,json:async()=>({detail:++calls===1?{code:'confirmation_required',violations:[{token:'t'}]}:'固定中'})});`);
 await assert.rejects(run("api('/plans/3/assignment','POST',{})"),{name:'ReviewCancelled'});
 assert.equal(run('calls'),1);
 await assert.rejects(run("api('/plans/3/assignment','POST',{})"),/固定中/);
 assert.equal(run('calls'),2);assert.equal(run('prompts'),1);
});

test('streamed review pauses for approval and restarts generation with the same version',async()=>{
 const run=frontend({});
 run(`globalThis.elements={};document.querySelector=s=>elements[s]??(elements[s]={replaceChildren(){}});
  close=()=>{};showGenerationProgress=()=>{};toast=()=>{};renderCalendar=()=>{};
  globalThis.setInterval=()=>1;globalThis.clearInterval=()=>{};
  globalThis.requests=[];P={id:7,version:2,months:['2027-04']};
  confirmExceptions=async items=>items.length===1;
  fetch=async(path,options)=>{
   requests.push(JSON.parse(options.body));
   const event=requests.length===1?{type:'error',detail:{code:'confirmation_required',candidate_id:'proposal',violations:[{token:'reviewed'}]}}:{type:'result',plan:{id:7,version:3}};
   const value=new TextEncoder().encode(JSON.stringify(event));let done=false;
   return {ok:true,body:{getReader:()=>({read:async()=>done?{done:true}:(done=true,{value,done:false}),cancel:async()=>{},releaseLock(){}})}};
  };`);
 await run('generateWithProgress()');
 assert.equal(run('P.version'),3);
 assert.deepEqual(JSON.parse(run('JSON.stringify(requests)')),[{version:2},{version:2,confirmations:['reviewed'],candidate_id:'proposal'}]);
});

test('existing and approved warnings escape plan and member names',()=>{
 const run=frontend({});
 const html=run("ruleWarnings([{approved:false,message:'<img>',duties:['A']},{approved:true,message:'上限',duties:['<b>B</b>']}])");
 assert.match(html,/既存の違反 1件・許可済み 1件/);
 assert.match(html,/&lt;b&gt;/);assert.doesNotMatch(html,/<img>/);
});

test('extension choices handle any month count, year rollover and leap day',()=>{
 const run=frontend({});
 assert.equal(run("nextDate('2027-02-28')"),'2027-03-01');
 assert.equal(run("nextDate('2027-12-31')"),'2028-01-01');
 assert.equal(run("extensionEnds('2027-03-01')[2]"),'2027-05-31');
 assert.equal(run("extensionEnds('2027-03-01')[11]"),'2028-02-29');
 assert.equal(run("extensionEnds('2027-03-01').at(-1)"),'2028-03-31');
 assert.equal(run("extensionEnds('2028-04-01').length"),0);
 assert.equal(run("extensionName('当直表（〜2027/03/31）','2027-05-15')"),'当直表（〜2027/05/15）');
});

test('extension form synchronizes month and custom date and keeps the entered title',()=>{
 const run=frontend({});
 run(`P={id:8,version:12,status:'final',end:'2027-02-28',start:'2026-12-01',name:'冬の当直'};
  const form={elements:{end:{value:'2027-03-31'},name:{value:'冬の当直（〜2027/03/31）'}}},months={};
  document.querySelector=s=>s==='#extend-plan-form'?form:months;
  modal=(title,body)=>{globalThis.html=body};
  extendPlan();`);
 assert.match(run('html'),/追加開始日　2027-03-01/);
 assert.match(run('html'),/data-version="12"/);
 assert.match(run('html'),/min="2027-03-01" max="2028-03-31"/);
 run("months.value='2027-05-31';months.onchange()");
 assert.equal(run("form.elements.end.value"),'2027-05-31');
 assert.equal(run("form.elements.name.value"),'冬の当直（〜2027/05/31）');
 run("form.elements.name.value='春';form.elements.end.value='2027-05-15';form.elements.end.onchange()");
 assert.equal(run('months.value'),'');
 assert.equal(run('form.elements.name.value'),'春');
});

test('new draft opens on the added month and shows the actual generation range',()=>{
 const run=frontend({});
 run("P={months:['2026-12','2027-01','2027-02','2027-03','2027-04','2027-05'],generation_start:'2027-03-01',end:'2027-05-20'}");
 assert.equal(run('firstAddedMonth(P)'),3);
 assert.match(run('generationMessage(P)'),/2027-03-01 〜 2027-05-20/);
 assert.equal(run('firstAddedMonth({})'),0);
});
