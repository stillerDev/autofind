const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web = path.join(__dirname, "..", "web");
const minimal = fs.readFileSync(path.join(web, "minimal-screens.js"), "utf8");
const classic = fs.readFileSync(path.join(web, "app.js"), "utf8");
function fixture(progress, submit = async () => {}) {
  const nodes = {}, timers = [];
  let starts = 0, finished = 0, refreshed = 0, stats = 0, screens = [];
  const ctx = vm.createContext({
    $: id => nodes[id] ??= {textContent:"", style:{}, disabled:false},
    api: async url => url === "/api/status" ? {default_roots:["fixture-root"]} : url === "/api/rules" ? {roots:{}} : progress(),
    postJSON: async (url,payload) => { if (url === "/api/index") starts++; return await submit(url,payload); },
    setTimeout: fn => { timers.push(fn); return timers.length; },
    setInterval: fn => { timers.push(fn); return timers.length; },
    clearTimeout(){}, clearInterval(){},
    PROGRESS_HIDE_MS: 1000, JOB_POLL_MS: 100, progressTimer:0,setupState:{ready:true,saving:false},
    t: key=>key, dateLocale:()=> "en", fmtEta:()=>"", statusLabel: v=>v,
    setupNote(){},finishOnboarding(){finished++;}, showScreen(name){screens.push(name);}, load(){refreshed++;}, loadStats(){stats++;}
  });
  vm.runInContext(minimal.slice(minimal.indexOf("function rootPathKey("),minimal.indexOf("function renderRoots(")),ctx);
  vm.runInContext(minimal.slice(minimal.indexOf("let hideProgressTimer"),minimal.indexOf('$("launcher-start").addEventListener')),ctx);
  return {ctx,nodes, timers, starts:()=>starts, finished:()=>finished, refreshed:()=>refreshed, stats:()=>stats,screens};
}
test("centre stop only cancels its own job once; partial results refresh without 100% or onboarding",async()=>{
  const posts=[]; const replies=[
    {running:true,job_id:"A",position:4,total:12,status:"scan"},
    {running:false,job_id:"A",position:5,total:12,status:"cancelled",result:null}
  ];
  const f=fixture(()=>replies.shift(),async(u,p)=>{posts.push([u,p]);return {job_id:"A"};});
  await vm.runInContext("startIndex(true)",f.ctx); f.nodes["setup-screen"]={hidden:false};
  assert.equal(f.nodes["idx-cancel"].hidden,false);
  await vm.runInContext("Promise.all([stopActiveIndex(),stopActiveIndex()])",f.ctx);
  assert.equal(posts.length,2);
  assert.equal(posts[1][0],"/api/index/cancel"); assert.equal(posts[1][1].job_id,"A");
  await f.timers.shift()();
  assert.equal(f.nodes["idx-cancel"].disabled,true);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.cancelling");
  await f.timers.shift()();
  assert.equal(f.nodes["idx-cancel"].hidden,true);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.stopped");
  assert.notEqual(f.nodes["idx-percent"].textContent,"100%");
  assert.equal(f.finished(),0); assert.equal(f.refreshed(),1); assert.equal(f.stats(),1);
});

test("a replacement job is never adopted by a stale card",async()=>{
  const f=fixture(()=>({running:true,job_id:"B"}),async()=>({job_id:"A"}));
  await vm.runInContext("startIndex(true)",f.ctx);
  await f.timers.shift()();
  assert.equal(f.nodes["idx-progress"].hidden,true);
  await vm.runInContext("stopActiveIndex()",f.ctx);
  assert.equal(f.finished(),0);
});

test("failed index never reaches 100% and stays on setup", async () => {
  const f = fixture(() => ({running:false,position:30,total:100,error:"disk"}));
  await vm.runInContext("startIndex(true)",f.ctx);
  await f.timers.shift()();
  assert.notEqual(f.nodes["idx-percent"].textContent,"100%");
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.error");
  assert.equal(f.finished(),0);
});
test("cancelled index is not successful and does not finish setup", async () => {
  const f = fixture(()=>({running:false,position:30,total:100,status:"cancelled",result:null}));
  await vm.runInContext("startIndex(true)",f.ctx);
  await f.timers.shift()();
  assert.notEqual(f.nodes["idx-percent"].textContent,"100%");
  assert.notEqual(f.nodes["idx-status"].textContent,"minimal.progress.done");
  assert.equal(f.finished(),0);
});
test("second start while job is active does not resubmit", async () => {
  const f=fixture(()=>({running:true,position:20,total:100}));
  await vm.runInContext("startIndex()",f.ctx);
  await vm.runInContext("startIndex()",f.ctx);
  assert.equal(f.starts(),1);
});
test("successful zero-file index reaches 100% and finishes setup", async () => {
  const f = fixture(() => ({running:false,position:0,total:0,error:null,result:{indexed:0}}));
  await vm.runInContext("startIndex(true)",f.ctx);
  await f.timers.shift()();
  assert.equal(f.nodes["idx-percent"].textContent,"100%");
  assert.equal(f.finished(),1);
});
test("classic cancelled progress is not displayed at 100% as ready", () => {
  const nodes={};
  const ctx=vm.createContext({$:id=>nodes[id]??={style:{}},t:k=>k,shortPath:p=>p});
  vm.runInContext(classic.slice(classic.indexOf("function paintJob("),classic.indexOf("function indexNow(")),ctx);
  vm.runInContext('paintJob({running:false,position:30,total:100,status:"cancelled",result:null})',ctx);
  assert.notEqual(nodes.bar.style.width,"100%");
  assert.notEqual(nodes["progress-label"].textContent,"panel.ready");
});


test("transient minimal progress failure does not unlock a still-running index",async()=>{
  let n=0;
  const f=fixture(()=>{if(n++===0)throw Error("offline");return {running:false,result:{indexed:2}};});
  await vm.runInContext("startIndex()",f.ctx);
  await f.timers.shift()();
  assert.equal(f.nodes["launcher-start"].disabled,true);
  assert.equal(f.timers.length,1);
  await f.timers.shift()();
  assert.equal(f.nodes["launcher-start"].disabled,false);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.done");
});
test("successful minimal indexing refreshes results and file statistics",async()=>{
  const f=fixture(()=>({running:false,result:{indexed:2}}));
  await vm.runInContext("startIndex()",f.ctx);
  await f.timers.shift()();
  assert.equal(f.refreshed(),1);
  assert.equal(f.stats(),1);
});
test("finishing an index does not reopen launcher after the user dismissed setup",async()=>{
  const f=fixture(()=>({running:false,result:{indexed:2}}));
  await vm.runInContext("startIndex(true)",f.ctx);
  f.nodes["setup-screen"]={hidden:true};
  await f.timers.shift()();
  assert.equal(f.finished(),0);
  assert.deepEqual(f.screens,[]);
});

test("an ambiguous failed start resumes monitoring the running index",async()=>{
  let reads=0;
  const f=fixture(()=>reads++===0 ? {running:true,position:1,total:10} : {running:false,result:{indexed:2}},async()=>{throw Error("response lost");});
  await vm.runInContext("startIndex()",f.ctx);
  assert.equal(f.nodes["launcher-start"].disabled,true);
  assert.equal(f.timers.length,1);
  await f.timers.shift()();
  assert.equal(f.starts(),1);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.done");
});
test("failed index submission cannot present an older terminal job as a new success",async()=>{
  const f=fixture(()=>({running:false,result:{indexed:2}}),async()=>{throw Error("not started");});
  await vm.runInContext("startIndex(true)",f.ctx);
  assert.equal(f.nodes["launcher-start"].disabled,false);
  assert.equal(f.timers.length,0);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.error");
  assert.equal(f.finished(),0);
});
