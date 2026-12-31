const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-user-data.js"),"utf8");
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(api){
  const ctx=vm.createContext({
    state:{personal:null,hits:[]},api,$:()=>null,document:{querySelectorAll:()=>[]},
    t:key=>key,toast(){},paintPersonal(){}
  });
  const a=source.indexOf("async function loadPersonal(");
  const added=source.indexOf("let personalRevision");
  vm.runInContext(source.slice(added>=0?added:a,source.indexOf("let metaRevisions",a)),ctx);
  const b=source.indexOf("async function togglePin(");
  vm.runInContext(source.slice(b,source.indexOf("async function saveSearch(",b)),ctx);
  return ctx;
}
test("a delayed personal refresh cannot replace a newer saved-search list",async()=>{
  const first=deferred(),second=deferred();let n=0;
  const ctx=fixture(()=>n++?second.promise:first.promise);
  const old=vm.runInContext("loadPersonal(true)",ctx);
  const fresh=vm.runInContext("loadPersonal(true)",ctx);
  second.resolve({saved:[{label:"new"}]});await fresh;
  first.resolve({saved:[{label:"old"}]});await old;
  assert.equal(ctx.state.personal.saved[0].label,"new");
});
test("failed refresh retains last confirmed pins and aliases",async()=>{
  const ctx=fixture(async()=>{throw Error("offline");});
  ctx.state.personal={pins:[{file_id:1}],aliases:[{alias:"a"}]};
  await vm.runInContext("loadPersonal(true)",ctx);
  assert.equal(ctx.state.personal.pins[0].file_id,1);
});
test("pin action invalidates an older personal fetch outside the idle screen",async()=>{
  const pending=deferred();
  const ctx=fixture(url=>url==="/api/personal"?pending.promise:Promise.resolve({pinned:true}));
  const old=vm.runInContext("loadPersonal()",ctx);
  await vm.runInContext("togglePin(1,true)",ctx);
  pending.resolve({pins:[]});await old;
  assert.equal(ctx.state.personal,null);
});

function aliasFixture(){
  const nodes={"alias-word":{value:"first"},"alias-means":{value:"meaning"},"alias-add":{disabled:false}};
  const pending=deferred(),posts=[],errors=[];
  const ctx=vm.createContext({
    $:id=>nodes[id],t:key=>key,toast:error=>errors.push(error),
    api:async(url,opts)=>{posts.push(JSON.parse(opts.body));return pending.promise;},
    loadPersonal:async()=>{},renderAliases(){}
  });
  const a=source.lastIndexOf("async function addAlias(");
  vm.runInContext(source.slice(a,source.indexOf("async function dropAlias(",a)),ctx);
  return {ctx,nodes,pending,posts,errors};
}
test("a completed alias save does not clear a new draft typed during its request",async()=>{
  const f=aliasFixture();
  const first=vm.runInContext('addAlias("first","meaning")',f.ctx);
  f.nodes["alias-word"].value="second";
  f.nodes["alias-means"].value="new meaning";
  f.pending.resolve({});
  await first;
  assert.equal(f.nodes["alias-word"].value,"second");
  assert.equal(f.nodes["alias-means"].value,"new meaning");
});
test("alias save has one active submission and a failed write preserves inputs for retry",async()=>{
  const f=aliasFixture();
  const first=vm.runInContext('addAlias("first","meaning")',f.ctx);
  const locked=f.nodes["alias-add"].disabled;
  const second=vm.runInContext('addAlias("first","meaning")',f.ctx);
  f.pending.reject(Error("offline"));
  await Promise.all([first,second]);
  assert.equal(locked,true);
  assert.equal(f.posts.length,1);
  assert.equal(f.nodes["alias-add"].disabled,false);
  assert.equal(f.nodes["alias-word"].value,"first");
  assert.equal(f.nodes["alias-means"].value,"meaning");
});
