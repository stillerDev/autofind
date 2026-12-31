const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function fixture(localDone=false,postJSON=()=>Promise.resolve({})){
  const screens=[],saved=[],status={textContent:""};
  let resolveStatus;
  const pending=new Promise(resolve=>resolveStatus=resolve);
  const ctx=vm.createContext({
    $:()=>status,t:key=>key,localStorage:{getItem:()=>localDone?"1":null,removeItem(){saved.push("removed");}},
    remember:(_key,value)=>saved.push(value),showScreen:name=>screens.push(name),postJSON,api:()=>pending
  });
  vm.runInContext(source.slice(source.indexOf("function finishOnboarding("),source.indexOf("function syncThemeControls(")),ctx);
  vm.runInContext(source.slice(source.indexOf("let onboarded = false;")),ctx);
  return {ctx,screens,saved,status,resolveStatus,finish:()=>vm.runInContext("finishOnboarding()",ctx)};
}
test("a delayed initial onboarding status cannot reopen setup after the user finishes",async()=>{
  const f=fixture();
  assert.deepEqual(f.screens,["setup"]);
  f.finish();
  f.resolveStatus({first_run:true});await flush();
  assert.deepEqual(f.screens,["setup"]);
  assert.deepEqual(f.saved,["1"]);
});
test("an older local completion still replays when server requires setup",async()=>{
  const f=fixture(true);
  assert.deepEqual(f.screens,[]);
  f.resolveStatus({first_run:true});await flush();
  assert.deepEqual(f.screens,["setup"]);
  assert.deepEqual(f.saved,["removed"]);
});
test("onboarding completion attaches an asynchronous failure handler",async()=>{
  let guarded=false;
  const f=fixture(false,()=>({catch(fn){guarded=true;fn(Error("offline"));}}));
  f.finish();
  assert.equal(guarded,true);
  assert.equal(f.status.textContent,"minimal.status.error");
  assert.deepEqual(f.saved,["1"]);
});
