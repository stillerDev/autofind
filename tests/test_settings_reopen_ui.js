const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");

function fixture(){
  let resolve,reject;
  const write=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
  const box={dataset:{root:"custom"},checked:false};
  const editor={value:"new-pattern"};
  const rootList={querySelectorAll:()=>[box]};
  const reads=[];
  const ctx=vm.createContext({
    screenState:{rules:{custom:{enabled:true}},defaultRoots:[],revision:3,rootsReady:true,exclusionsReady:true,rootsDirty:true,exclusionsDirty:true,saving:false},
    $:id=>id==="scr-roots"?rootList:id==="scr-exclusions"?editor:{},
    watchRevision:0,prefs:{},custom:{},refreshAutostart:async()=>{},acceptWatchState(){},syncToggle(){},renderRoots(){},renderStats(){},screenNote(){},esc:String,t:String,
    api:async url=>{reads.push(url);return url==="/api/exclusions"?{exclusions:["old-pattern"]}:{};},
    postJSON:()=>write
  });
  const a=source.indexOf("async function syncScreenSettings(");
  vm.runInContext(source.slice(a,source.indexOf("async function applyScreenPrivacy",a)),ctx);
  const b=source.indexOf("async function savePending(");
  vm.runInContext(source.slice(b,source.indexOf('$("scr-roots").addEventListener',b)),ctx);
  return {ctx,box,editor,reads,resolve,reject};
}
test("reopening settings during a save cannot load earlier values or unlock edits",async()=>{
  const f=fixture(),save=vm.runInContext("savePending()",f.ctx);
  await vm.runInContext("syncScreenSettings()",f.ctx);
  const during=[...f.reads,f.editor.value,f.box.disabled,f.editor.disabled];
  f.resolve();
  await save;
  assert.deepEqual(during,["new-pattern",true,true]);
  assert.equal(f.editor.disabled,false);
  assert.equal(f.ctx.screenState.exclusionsDirty,false);
});
test("failed in-flight save retains draft for retry after screen reopens",async()=>{
  const f=fixture(),save=vm.runInContext("savePending()",f.ctx);
  await vm.runInContext("syncScreenSettings()",f.ctx);
  f.reject(new Error("write failed"));
  await assert.rejects(save,/write failed/);
  assert.equal(f.editor.value,"new-pattern");
  assert.equal(f.ctx.screenState.rootsDirty,true);
  assert.equal(f.ctx.screenState.exclusionsDirty,true);
});
