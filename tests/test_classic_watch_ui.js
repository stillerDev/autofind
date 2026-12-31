const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(){
  const nodes={},posts=[],reads=[],toasts=[];
  let tick;
  const ctx=vm.createContext({
    state:{watchRunning:true,watchTimer:0,watchAdded:0,watchSnapshot:"old"},
    $:id=>nodes[id]??={value:"fixture-root",disabled:false,classList:{toggle(){}}},
    api:async(_,opts)=>{
      const req=deferred();
      if(opts){posts.push({body:JSON.parse(opts.body),...req});}
      else reads.push(req);
      return req.promise;
    },
    clearInterval(){},setInterval(fn){tick=fn;return 1;},t:key=>key,toast:key=>toasts.push(key),loadRecent(){}
  });
  const a=source.indexOf("async function toggleWatch(");
  vm.runInContext(source.slice(a,source.indexOf("/* --------------------------------",a)),ctx);
  vm.runInContext("startWatchPoll()",ctx);
  return {ctx,nodes,posts,reads,toasts,tick:()=>tick()};
}
test("a delayed classic watcher poll cannot undo a confirmed stop",async()=>{
  const f=fixture(),old=f.tick();
  const off=vm.runInContext("toggleWatch()",f.ctx);
  f.posts[0].resolve({running:false});await off;
  f.reads[0].resolve({running:true,added:3,removed:0});await old;
  assert.equal(f.ctx.state.watchRunning,false);
  assert.equal(f.toasts.includes("toast.newFiles"),false);
});
test("classic watcher toggle is single-flight and unlocks after rejection",async()=>{
  const f=fixture(),first=vm.runInContext("toggleWatch()",f.ctx);
  const locked=f.nodes["watch-btn"]?.disabled;
  const second=vm.runInContext("toggleWatch()",f.ctx);
  f.posts.forEach(req=>req.reject(Error("offline")));
  await Promise.all([first,second]);
  assert.equal(locked,true);
  assert.equal(f.posts.length,1);
  assert.equal(f.nodes["watch-btn"].disabled,false);
  assert.equal(f.ctx.state.watchRunning,true);
});
test("slow classic watcher reads do not accumulate overlapping polls",async()=>{
  const f=fixture(),first=f.tick(),second=f.tick();
  const reads=f.reads.length;
  f.reads.forEach(req=>req.resolve({running:true,added:0}));
  await Promise.all([first,second]);
  assert.equal(reads,1);
});
