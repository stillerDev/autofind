const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(){
  const nodes={},gets=[],posts=[];
  const ctx=vm.createContext({
    $:id=>nodes[id]??={disabled:false,value:""},state:{exclusions:["old"]},
    api:(_url,options)=>{const p=deferred();if(options)posts.push({patterns:JSON.parse(options.body).exclusions,p});else gets.push(p);return p.promise;},
    toast(){},ui:key=>key,t:key=>key
  });
  const a=source.indexOf("let exclusionsRevision");
  vm.runInContext(source.slice(a<0?source.indexOf("async function loadExclusions("):a,source.indexOf("/* 26: portable-mode indicator")),ctx);
  return {ctx,nodes,gets,posts,load:()=>vm.runInContext("loadExclusions()",ctx),save:()=>vm.runInContext("saveExclusions()",ctx)};
}
test("classic exclusions cannot save after failed load",async()=>{
  const f=fixture(),load=f.load();
  f.gets[0].reject(Error("offline"));await load;
  const save=f.save();
  for(const post of f.posts)post.p.resolve({exclusions:[]});
  await save;
  assert.equal(f.posts.length,0);
  assert.equal(f.nodes["exclusions-save"].disabled,true);
});
test("classic exclusions ignores the older of two delayed loading replies",async()=>{
  const f=fixture(),first=f.load(),second=f.load();
  f.gets[1].resolve({exclusions:["new"]});await second;
  f.gets[0].resolve({exclusions:["old"]});await first;
  assert.equal(f.nodes["exclusions-editor"].value,"new");
});
test("classic exclusion save is single-flight, restores editor on failure and keeps the draft",async()=>{
  const f=fixture(),load=f.load();f.gets[0].resolve({exclusions:["old"]});await load;
  f.nodes["exclusions-editor"].value="new";
  const first=f.save(),second=f.save();
  const locked=f.nodes["exclusions-editor"].disabled;
  for(const post of f.posts)post.p.reject(Error("offline"));
  await Promise.all([first,second]);
  assert.equal(f.posts.length,1);
  assert.equal(locked,true);
  assert.equal(f.nodes["exclusions-editor"].disabled,false);
  assert.equal(f.nodes["exclusions-editor"].value,"new");
  const retry=f.save();f.posts.at(-1).p.resolve({exclusions:["new"]});await retry;
  assert.deepEqual(f.ctx.state.exclusions,["new"]);
});
