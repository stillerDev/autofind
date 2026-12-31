const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(){
  const nodes={},pending=[],posts=[],starts=[];
  let click;
  const get=id=>nodes[id]??={disabled:false,value:"",textContent:"",innerHTML:"",querySelectorAll:()=>[],addEventListener:(_event,fn)=>click=fn};
  const ctx=vm.createContext({
    $:get,esc:String,t:key=>key,
    api:()=>{const p=deferred();pending.push(p);return p.promise;},
    postJSON:(_url,payload)=>{const p=deferred();posts.push({payload,p});return p.promise;},
    startIndex:(_advance,roots)=>starts.push(Array.from(roots)),indexBusy:false
  });
  vm.runInContext(source.slice(source.indexOf("function rootPathKey("),source.indexOf("function renderRoots(")),ctx);
  vm.runInContext(source.slice(source.indexOf("function setIndexBusy("),source.indexOf("async function startIndex(")),ctx);
  const a=source.indexOf("const setupState");
  vm.runInContext(source.slice(a,source.indexOf('$("setup-scan").addEventListener',a)),ctx);
  const b=source.indexOf("function addSetupFolder(");
  vm.runInContext(source.slice(b,source.indexOf('$("setup-add").addEventListener',b)),ctx);
  const c=source.indexOf('$("setup-start").addEventListener');
  vm.runInContext(source.slice(c,source.indexOf('$("setup-next").addEventListener',c)),ctx);
  return {ctx,get,pending,posts,starts,start:()=>click(),sync:()=>vm.runInContext("syncSetup()",ctx)};
}
test("setup does not accept edits to a folder list that is still loading",async()=>{
  const f=fixture(), sync=f.sync();
  const input=f.get("setup-path");input.value="custom";
  assert.equal(f.get("setup-add").disabled,true);
  assert.equal(f.get("setup-start").disabled,true);
  vm.runInContext("addSetupFolder()",f.ctx);
  assert.equal(input.value,"custom");
  f.pending[0].resolve({roots:{}});f.pending[1].resolve({default_roots:["default"]});
  await sync;
  assert.equal(f.get("setup-add").disabled,false);
  vm.runInContext("addSetupFolder()",f.ctx);
  assert.match(f.get("setup-roots").innerHTML,/data-root="custom"/);
});
test("older setup load cannot replace newer root rules",async()=>{
  const f=fixture(),first=f.sync(),second=f.sync();
  f.pending[2].resolve({roots:{newer:{enabled:true}}});f.pending[3].resolve({default_roots:[]});await second;
  f.pending[0].resolve({roots:{old:{enabled:true}}});f.pending[1].resolve({default_roots:[]});await first;
  assert.match(f.get("setup-roots").innerHTML,/newer/);
  assert.doesNotMatch(f.get("setup-roots").innerHTML,/data-root="old"/);
});
test("setup cannot overwrite existing rules when the initial rules request fails",async()=>{
  const f=fixture();f.get("setup-roots").querySelectorAll=()=>[{dataset:{root:"stale"},checked:true}];
  const sync=f.sync();f.pending[0].reject(Error("offline"));f.pending[1].resolve({default_roots:[]});await sync;
  const start=f.start();
  if(f.posts.length)f.posts[0].p.resolve({});
  await start;
  assert.equal(f.posts.length,0);
  assert.equal(f.get("setup-start").disabled,true);
});

test("setup start ignores another click while the selected rules are being saved",async()=>{
  const f=fixture(), sync=f.sync();
  const box={dataset:{root:"custom"},checked:true};
  f.get("setup-roots").querySelectorAll=()=>[box];
  f.pending[0].resolve({roots:{custom:{enabled:true}}});f.pending[1].resolve({default_roots:[]});await sync;
  const first=f.start(), second=f.start();
  for(const post of f.posts)post.p.resolve({});
  await Promise.all([first,second]);
  assert.equal(f.posts.length,1);
  assert.deepEqual(f.starts,[["custom"]]);
});

test("setup save failure allows correcting the root list and retrying",async()=>{
  const f=fixture(), sync=f.sync();
  const box={dataset:{root:"custom"},checked:true};
  f.get("setup-roots").querySelectorAll=()=>[box];
  f.pending[0].resolve({roots:{custom:{enabled:true}}});f.pending[1].resolve({default_roots:[]});await sync;
  const first=f.start();
  assert.equal(f.get("setup-start").disabled,true);
  assert.equal(box.disabled,true);
  f.posts[0].p.reject(Error("offline"));await first;
  assert.equal(f.get("setup-start").disabled,false);
  assert.equal(box.disabled,false);
  assert.equal(f.starts.length,0);
  const retry=f.start();f.posts[1].p.resolve({});await retry;
  assert.deepEqual(f.starts,[["custom"]]);
});


test("successful root refresh cannot enable setup start while an index is running",async()=>{
  const f=fixture();f.ctx.indexBusy=true;
  const sync=f.sync();
  f.pending[0].resolve({roots:{custom:{enabled:true}}});f.pending[1].resolve({default_roots:[]});await sync;
  assert.equal(f.get("setup-start").disabled,true);
  vm.runInContext("setIndexBusy(false)",f.ctx);
  assert.equal(f.get("setup-start").disabled,false);
});
test("index completion cannot enable setup start while its roots are unavailable",async()=>{
  const f=fixture();const sync=f.sync();
  vm.runInContext("setIndexBusy(false)",f.ctx);
  assert.equal(f.get("setup-start").disabled,true);
  f.pending[0].reject(Error("offline"));f.pending[1].resolve({default_roots:[]});await sync;
  assert.equal(f.get("setup-start").disabled,true);
});
