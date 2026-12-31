const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname,"..","web","minimal.js"),"utf8");
function fixture(postJSON, initial) {
  const elements = {};
  let dot;
  const ctx=vm.createContext({
    prefs: {...initial, roots:["test-root"]}, postJSON,
    $: id=> elements[id]??={checked:false,disabled:false},
    syncWatchDot(){dot=ctx.prefs.watch;},
    t:key=>key
  });
  const a=source.indexOf("async function applyWatch(");
  const b=source.indexOf("async function applyPrivacy(",a);
  const helper=source.indexOf("let watchBusy =");
  vm.runInContext(source.slice(helper>=0?helper:a,b),ctx);
  return {ctx,elements,dot:()=>dot};
}
test("failed watcher start restores shared prefs and both toggles",async()=>{
  const f=fixture(async()=>{throw new Error("failed");},{watch:true,idle:true});
  await vm.runInContext("applyWatch({watch:false,idle:true})",f.ctx);
  assert.equal(f.ctx.prefs.watch,false);
  assert.equal(f.elements["set-watch"].checked,false);
  assert.equal(f.elements["scr-watch"].checked,false);
  assert.equal(f.dot(),false);
});
test("failed idle policy change does not turn watcher off onscreen",async()=>{
  const f=fixture(async()=>{throw new Error("failed");},{watch:true,idle:false});
  await vm.runInContext("applyWatch({watch:true,idle:true})",f.ctx);
  assert.equal(f.ctx.prefs.watch,true);
  assert.equal(f.ctx.prefs.idle,true);
  assert.equal(f.elements["set-watch"].checked,true);
  assert.equal(f.elements["scr-idle"].checked,true);
});
test("successful watcher start uses actual state on both panels",async()=>{
  const f=fixture(async()=>({running:true,idle_only:false,roots:["test-root"]}),{watch:true,idle:true});
  await vm.runInContext("applyWatch({watch:false,idle:true})",f.ctx);
  assert.equal(f.ctx.prefs.idle,false);
  assert.equal(f.elements["scr-watch"].checked,true);
  assert.equal(f.elements["set-watch"].checked,true);
  assert.equal(f.elements["scr-idle"].checked,false);
  assert.equal(f.dot(),true);
});

test("settings refresh cannot overwrite newer watcher change",async()=>{
  const f=fixture(async()=>({running:true,idle_only:false}),{watch:true,idle:false});
  await vm.runInContext("applyWatch({watch:false,idle:true})",f.ctx);
  vm.runInContext("acceptWatchState({running:false},0)",f.ctx);
  assert.equal(f.ctx.prefs.watch,true);
  assert.equal(f.elements["set-watch"].checked,true);
});
test("watch and idle controls are locked until request finishes",async()=>{
  let resolve;
  const f=fixture(()=>new Promise(ok=>{resolve=ok;}),{watch:true,idle:true});
  const pending=vm.runInContext("applyWatch({watch:false,idle:true})",f.ctx);
  for(const id of ["scr-watch","set-watch","scr-idle","set-idle"]) assert.equal(f.elements[id].disabled,true);
  resolve({running:true});
  await pending;
  for(const id of ["scr-watch","set-watch","scr-idle","set-idle"]) assert.equal(f.elements[id].disabled,false);
});
