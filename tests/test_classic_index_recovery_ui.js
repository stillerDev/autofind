const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
const flush = () => new Promise(resolve => setImmediate(resolve));
function fixture() {
  const timers = [], nodes = {}, calls = [];
  let requests = 0, refreshed = 0;
  const ctx = vm.createContext({
    $: id => nodes[id] ??= {style:{},disabled:true,textContent:"",classList:{add(){}}},
    api: async () => { requests++; if(requests === 1) throw Error("offline"); return {running:false,result:{indexed:2}}; },
    t: key=>key, shortPath:p=>p, plural:n=>String(n), JOB_POLL_MS:450,
    setTimeout: fn=>timers.push(fn), paintJob:job=>calls.push(job),
    paintIndexState:()=>{}, ONBOARD:{active:true,job:{running:true}},
    loadStats:()=>refreshed++, loadRecent(){},
  });
  vm.runInContext(source.slice(source.indexOf("function pollJob("),source.indexOf("function paintJob(")),ctx);
  vm.runInContext(source.slice(source.indexOf("function pollOnboardingJob("),source.indexOf("async function finishOnboarding(")),ctx);
  return {ctx,timers,nodes,calls,requests:()=>requests,refreshed:()=>refreshed};
}
test("classic progress keeps polling after a transient outage and restores the terminal state",async()=>{
  const f=fixture();
  vm.runInContext("pollJob()",f.ctx);
  await flush();
  assert.equal(f.timers.length,1);
  assert.equal(f.nodes["progress-label"].textContent,"status.down");
  f.timers.shift()();
  await flush();
  assert.equal(f.nodes["index-btn"].disabled,false);
  assert.equal(f.calls[0].result.indexed,2);
  assert.equal(f.refreshed(),1);
});
test("onboarding stays busy during a transient outage and recovers",async()=>{
  const f=fixture();
  vm.runInContext("pollOnboardingJob()",f.ctx);
  await flush();
  assert.equal(f.timers.length,1);
  assert.equal(f.nodes["ob-index"].disabled,true);
  assert.equal(f.nodes["ob-index-state"].textContent,"status.down");
  f.timers.shift()();
  await flush();
  assert.equal(f.nodes["ob-index"].disabled,false);
  assert.equal(f.ctx.ONBOARD.job.result.indexed,2);
});
