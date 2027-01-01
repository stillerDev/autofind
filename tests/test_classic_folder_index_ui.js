const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
const filters=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
const flush=()=>new Promise(resolve=>setImmediate(resolve));

function fixture(){
  const nodes={"index-btn":{disabled:false},"reindex-folder-btn":{disabled:false},roots:{value:"fixture/full"},prune:{checked:false}};
  const req=[],toasts=[];
  let polls=0;
  const ctx=vm.createContext({
    $:id=>nodes[id], folderFromQuery:()=>"fixture/nested", ui:key=>key,toast:value=>toasts.push(value),
    pollJob(){polls++;},
    api(url,args){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});req.push({url,args,resolve,reject});return promise;}
  });
  const a=app.indexOf("function indexNow(");
  const marker=app.lastIndexOf("function setClassicIndexBusy(",a);
  // Only the shared busy helper and index submit functions, not timers.
  if(marker>=0)vm.runInContext(app.slice(marker,app.indexOf("\nfunction ",marker+1)),ctx);
  vm.runInContext(app.slice(a,app.indexOf("async function toggleWatch(",a)),ctx);
  const b=filters.indexOf("async function reindexFolder(");
  vm.runInContext(filters.slice(b,filters.indexOf("/* -------------------------------------------------------------- filter UI",b)),ctx);
  return {ctx,nodes,req,toasts,polls:()=>polls,folder:()=>vm.runInContext("reindexFolder()",ctx),full:()=>vm.runInContext("indexNow()",ctx)};
}

test("folder reindex locks both index entrypoints until progress confirms completion",async()=>{
  const f=fixture(),first=f.folder();
  f.folder();f.full();
  assert.equal(f.req.length,1);
  assert.equal(f.nodes["index-btn"].disabled,true);
  assert.equal(f.nodes["reindex-folder-btn"].disabled,true);
  assert.deepEqual(JSON.parse(f.req[0].args.body),{roots:["fixture/nested"],prune:false});
  f.req[0].resolve({});await first;
  assert.equal(f.polls(),1);
  assert.equal(f.nodes["index-btn"].disabled,true);
});

test("full index submission also blocks concurrent folder reindex",async()=>{
  const f=fixture();f.full();f.folder();f.full();
  assert.equal(f.req.length,1);
  assert.equal(f.nodes["reindex-folder-btn"].disabled,true);
  f.req[0].resolve({});await flush();
  assert.equal(f.polls(),1);
});

test("lost folder-start response still checks authoritative progress",async()=>{
  const f=fixture(),first=f.folder();
  f.req[0].reject(Error("offline"));await first;
  assert.equal(f.polls(),1);
  assert.equal(f.nodes["index-btn"].disabled,true);
});
