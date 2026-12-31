const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
function fixture(){
  const nodes={},posts=[];
  const ctx=vm.createContext({
    $:id=>nodes[id]??={textContent:"",style:{},hidden:false,disabled:false},
    api:async url=>url==="/api/status"?{default_roots:["default-a","default-b"]}:{roots:{"default-a":{enabled:false},custom:{enabled:true}}},
    postJSON:async(url,payload)=>{posts.push({url,roots:Array.from(payload.roots)});},
    setTimeout(){return 1;},clearTimeout(){},JOB_POLL_MS:100,PROGRESS_HIDE_MS:1000,progressTimer:0,setupState:{ready:true,saving:false},
    t:key=>key,dateLocale:()=>"en",fmtEta:()=>"",statusLabel:k=>k
  });
  vm.runInContext(source.slice(source.indexOf("function rootPathKey("),source.indexOf("function renderRoots(")),ctx);
  vm.runInContext(source.slice(source.indexOf("let hideProgressTimer"),source.indexOf('$("launcher-start").addEventListener')),ctx);
  return {ctx,nodes,posts};
}
test("setup passes exact explicitly selected roots to indexing",async()=>{
  const f=fixture();
  await vm.runInContext('startIndex(true,["custom"])',f.ctx);
  assert.deepEqual(f.posts[0].roots,["custom"]);
});
test("launcher reindex includes persisted custom roots and excludes disabled defaults",async()=>{
  const f=fixture();
  await vm.runInContext("startIndex()",f.ctx);
  assert.deepEqual(new Set(f.posts[0].roots),new Set(["default-b","custom"]));
});
test("empty explicitly selected roots do not silently index default folders",async()=>{
  const f=fixture();
  await vm.runInContext("startIndex(true,[])",f.ctx);
  assert.equal(f.posts.length,0);
  assert.equal(f.nodes["idx-status"].textContent,"minimal.progress.error");
});
test("adding a folder preserves unchecked selections in setup",()=>{
  const boxes=[{dataset:{root:"default-a"},checked:false}];
  const rootList={innerHTML:"",querySelectorAll:()=>boxes};
  const input={value:"custom"};
  const ctx=vm.createContext({
    $:id=>({"setup-roots":rootList,"setup-path":input,"setup-state":{}})[id],
    esc:String,t:key=>key
  });
  vm.runInContext(source.slice(source.indexOf("function rootPathKey("),source.indexOf("function renderRoots(")),ctx);
  const a=source.indexOf("const setupState");
  vm.runInContext(source.slice(a,source.indexOf('$("setup-scan").addEventListener',a)),ctx);
  const b=source.indexOf("function addSetupFolder(");
  vm.runInContext(source.slice(b,source.indexOf('$("setup-add").addEventListener',b)),ctx);
  vm.runInContext('setupState.ready=true; setupState.defaultRoots=["default-a"]; addSetupFolder()',ctx);
  assert.match(rootList.innerHTML,/data-root="default-a">/);
  assert.match(rootList.innerHTML,/data-root="custom" checked/);
});
test("setup Start forwards checked roots after saving rules",async()=>{
  let click,started;
  const ctx=vm.createContext({
    $:()=>({addEventListener:(_type,fn)=>{click=fn;}}),
    setupState:{ready:true},indexBusy:false,setSetupRootsReady(){},postJSON:async()=>{},setupRootsFromBoxes:()=>({"default-a":{enabled:false},custom:{enabled:true}}),
    setupNote(){},t:k=>k,startIndex:(...args)=>{started=args;}
  });
  const a=source.indexOf('$("setup-start").addEventListener');
  vm.runInContext(source.slice(a,source.indexOf('$("setup-next").addEventListener',a)),ctx);
  await click();
  assert.equal(started[0],true);
  assert.deepEqual(Array.from(started[1]),["custom"]);
});
