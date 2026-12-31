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
  const b=source.indexOf("function queuePinWrite(");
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

test("rapid pin toggles for one file cannot paint an older state after the later toggle",async()=>{
  const requests=[];
  const ctx=fixture(()=>{const req=deferred();requests.push(req);return req.promise;});
  ctx.state.hits=[{file_id:1,pinned:false}];
  const first=vm.runInContext("togglePin(1)",ctx),second=vm.runInContext("togglePin(1)",ctx);
  const started=requests.length;
  if(started===2){requests[1].resolve({pinned:false});await second;}
  requests[0].resolve({pinned:true});
  await first;
  if(started===1)requests[1].resolve({pinned:false});
  await second;
  assert.equal(ctx.state.hits[0].pinned,false);
  assert.equal(started,1);
});
test("pin toggles for distinct files can proceed independently",async()=>{
  const requests=[];
  const ctx=fixture(()=>{const req=deferred();requests.push(req);return req.promise;});
  ctx.state.hits=[{file_id:1,pinned:false},{file_id:2,pinned:false}];
  const first=vm.runInContext("togglePin(1)",ctx),second=vm.runInContext("togglePin(2)",ctx);
  assert.equal(requests.length,2);
  requests[1].resolve({pinned:true});requests[0].resolve({pinned:true});
  await Promise.all([first,second]);
  assert.equal(ctx.state.hits[0].pinned,true);
  assert.equal(ctx.state.hits[1].pinned,true);
});

test("failed pin request does not block the next queued operation",async()=>{
  let n=0;
  const ctx=fixture(()=>n++===0?Promise.reject(Error("offline")):Promise.resolve({pinned:true}));
  ctx.state.hits=[{file_id:1,pinned:false}];
  await Promise.all([vm.runInContext("togglePin(1)",ctx),vm.runInContext("togglePin(1)",ctx)]);
  assert.equal(n,2);
  assert.equal(ctx.state.hits[0].pinned,true);
});


function smartCollectionFixture(){
  const nodes={"smart-list":{innerHTML:""},"save-btn":{classList:{add(){},remove(){}},offsetWidth:0}};
  const server={saved:[]},requests=[];
  const ctx=vm.createContext({
    $:id=>nodes[id],state:{personal:{saved:[]}},esc:s=>String(s),t:key=>key,ui:key=>key,
    toast(){},setTimeout(){},
    async api(url,opts){
      requests.push(url);
      if(url==="/api/saved"){
        server.saved=[{id:1,label:"Invoice",query:JSON.parse(opts.body).query}];
      }else if(url==="/api/saved/drop"){
        server.saved=[];
      }
      return {saved:server.saved.slice()};
    }
  });
  const a=source.indexOf("let personalRevision");
  vm.runInContext(source.slice(a,source.indexOf("let metaRevisions",a)),ctx);
  const b=source.indexOf("function paintPersonal(");
  vm.runInContext(source.slice(b,source.indexOf("function renderAliases(",b)),ctx);
  const c=source.indexOf("async function saveSearch(");
  vm.runInContext(source.slice(c,source.indexOf("async function addAlias(",c)),ctx);
  const app=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
  const d=app.indexOf("function renderSmartCollections(");
  vm.runInContext(app.slice(d,app.indexOf("function renderCollectionTargets(",d)),ctx);
  return {ctx,nodes,server,requests};
}
test("bookmark saved during active search immediately updates smart collections without idle host",async()=>{
  const f=smartCollectionFixture();
  await vm.runInContext('saveSearch("invoice")',f.ctx);
  assert.deepEqual(f.requests,["/api/saved","/api/personal"]);
  assert.match(f.nodes["smart-list"].innerHTML,/data-saved-run="invoice"/);
  assert.match(f.nodes["smart-list"].innerHTML,/>Invoice</);
});
test("dropping a saved search after leaving idle clears smart collection sidebar",async()=>{
  const f=smartCollectionFixture();
  f.server.saved=[{id:1,label:"Invoice",query:"invoice"}];
  await vm.runInContext("loadPersonal(true)",f.ctx);
  vm.runInContext("renderSmartCollections()",f.ctx);
  assert.match(f.nodes["smart-list"].innerHTML,/Invoice/);
  await vm.runInContext("dropSaved(1)",f.ctx);
  assert.match(f.nodes["smart-list"].innerHTML,/history.empty/);
  assert.doesNotMatch(f.nodes["smart-list"].innerHTML,/Invoice/);
});
test("idle personal section and smart collection sidebar still render together when available",()=>{
  const f=smartCollectionFixture();
  f.nodes.personal={hidden:true,innerHTML:""};
  f.ctx.state.personal={saved:[{id:1,label:"Invoice",query:"invoice"}]};
  vm.runInContext("paintPersonal()",f.ctx);
  assert.equal(f.nodes.personal.hidden,false);
  assert.match(f.nodes.personal.innerHTML,/data-saved-run="invoice"/);
  assert.match(f.nodes["smart-list"].innerHTML,/data-saved-run="invoice"/);
});
