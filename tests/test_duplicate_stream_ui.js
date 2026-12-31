const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-user-data.js"),"utf8");
const encode=raw=>new TextEncoder().encode(raw);
function deferred(){let resolve;const promise=new Promise(ok=>{resolve=ok;});return {promise,resolve};}
function fixture(fetch){
  const nodes={},renders=[];
  const get=id=>nodes[id]??={hidden:false,textContent:"",innerHTML:"old",style:{},classList:{toggle(){},contains(){return false;}},setAttribute(){}};
  const ctx=vm.createContext({
    $:get,state:{dupCache:{},dupStream:null,dupMode:"images"},fetch,tokenUrl:p=>p,
    AbortController,TextDecoder,t:key=>key,renderDuplicates:groups=>renders.push(groups),
    updateActionButtons(){},document:{querySelectorAll:()=>[]}
  });
  vm.runInContext(source.slice(source.indexOf("function setDups("),source.indexOf("function renderDuplicates(")),ctx);
  return {ctx,get,renders};
}
function response(read){return {ok:true,body:{getReader:()=>({read,cancel:async()=>{}})}};}
test("switching to cached duplicate mode hides the aborted previous progress",async()=>{
  const f=fixture(()=>{throw Error("unexpected fetch");});
  f.ctx.state.dupStream=new AbortController();
  f.ctx.state.dupCache.docs=[{marker:"docs"}];
  await vm.runInContext('loadDuplicates("docs")',f.ctx);
  assert.equal(f.get("dups-progress").hidden,true);
  assert.equal(f.renders[0][0].marker,"docs");
});
test("buffered result from aborted duplicate scan cannot repaint different mode",async()=>{
  const first=deferred();
  let reads=0;
  const f=fixture(async()=>response(()=>reads++?Promise.resolve({done:true}):first.promise));
  const old=vm.runInContext('loadDuplicates("images")',f.ctx);
  await Promise.resolve();
  f.ctx.state.dupCache.docs=[{marker:"docs"}];
  await vm.runInContext('loadDuplicates("docs")',f.ctx);
  first.resolve({done:false,value:encode('{"type":"done","mode":"images","groups":[{"marker":"stale"}]}\n')});
  await old;
  assert.equal(f.renders.length,1);
  assert.equal(f.renders[0][0].marker,"docs");
});
test("final NDJSON result without trailing newline is rendered",async()=>{
  let reads=0;
  const f=fixture(async()=>response(async()=>reads++?{done:true}:{done:false,value:encode('{"type":"done","groups":[{"marker":"ok"}]}')}));
  await vm.runInContext('loadDuplicates("images")',f.ctx);
  assert.equal(f.renders[0][0].marker,"ok");
  assert.equal(f.get("dups-progress").hidden,true);
});
test("new duplicate scan clears the previous mode while loading and EOF reports incomplete",async()=>{
  const pending=deferred();
  const f=fixture(async()=>response(()=>pending.promise));
  const request=vm.runInContext('loadDuplicates("docs")',f.ctx);
  assert.equal(f.get("dups-body").innerHTML,"");
  pending.resolve({done:true});
  await request;
  assert.equal(f.get("dups-progress-label").textContent,"dups.incomplete");
});

test("reopening duplicate drawer refreshes old cached groups",async()=>{
  let reads=0, requests=0;
  const f=fixture(async()=>{requests++;return response(async()=>reads++?{done:true}:{done:false,value:encode('{"type":"done","groups":[]}\\n')});});
  f.ctx.state.dupCache.images=[{marker:"old"}];
  vm.runInContext("setDups(true)",f.ctx);
  assert.equal(requests,1);
  assert.equal(f.ctx.state.dupCache.images,undefined);
  await new Promise(resolve=>setImmediate(resolve));
});
