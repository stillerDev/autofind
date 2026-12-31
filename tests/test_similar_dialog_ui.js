const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const preview=fs.readFileSync(path.join(web,"app-preview.js"),"utf8");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(api){
  const nodes={},handlers={};
  const get=id=>nodes[id]??={innerHTML:"",textContent:"",dataset:{},open:false,
    setAttribute(name,value){this[name]=value;},
    classList:{add(){nodes[id].open=true;},remove(){nodes[id].open=false;},contains(){return nodes[id].open;}},
    addEventListener(type,fn){handlers[id+":"+type]=fn;}
  };
  const ctx=vm.createContext({$:get, state:{},api, RESULT_PAGE_SIZE:12, esc:String,t:key=>key,
    shot:item=>item.path,hideHoverPreview(){},basename:p=>p,toast(){}});
  vm.runInContext(preview.slice(preview.indexOf("async function openSimilar("),preview.indexOf("/* ---------------------------------------------------------------- why box")),ctx);
  const a=app.indexOf("  // similar modal"),b=app.indexOf("  // settings modal",a);
  vm.runInContext(app.slice(a,b),ctx);
  return {ctx,get,close:()=>handlers["modal-close:click"]()};
}
test("similar dialog opens immediately with loading feedback",async()=>{
  const pending=deferred();const f=fixture(()=>pending.promise);
  const request=vm.runInContext("openSimilar(1)",f.ctx);
  assert.equal(f.get("modal").open,true);
  assert.match(f.get("modal-grid").innerHTML,/status.checking/);
  pending.resolve({files:[{file_id:2,path:"x",name:"x"}]});
  await request;
});
test("closing similar dialog cancels a late result without reopening",async()=>{
  const pending=deferred();const f=fixture(()=>pending.promise);
  const request=vm.runInContext("openSimilar(1)",f.ctx);
  f.close();
  pending.resolve({files:[{file_id:2,path:"late",name:"late"}]});
  await request;
  assert.equal(f.get("modal").open,false);
  assert.doesNotMatch(f.get("modal-grid").innerHTML,/late/);
});
test("file neighbors are not labelled as image-only results",async()=>{
  const f=fixture(async()=>({files:[{file_id:2,path:"doc",name:"doc"}]}));
  await vm.runInContext("openSimilar(1)",f.ctx);
  assert.equal(f.get("modal-title").textContent,"results.similarFiles");
  assert.equal(f.get("modal")["aria-label"],"results.similarFiles");
});

test("image fallback has image label and a failed fallback shows error",async()=>{
  let failed=false;
  const f=fixture(async url=>{
    if(url.includes("similar-files")) return {files:[]};
    if(failed) throw Error("offline");
    return {images:[{path:"photo.png"}]};
  });
  await vm.runInContext("openSimilar(1)",f.ctx);
  assert.equal(f.get("modal-title").textContent,"results.similarImages");
  assert.match(f.get("modal-grid").innerHTML,/photo.png/);
  failed=true;
  await vm.runInContext("openSimilar(2)",f.ctx);
  assert.match(f.get("modal-grid").innerHTML,/preview.failed/);
  assert.doesNotMatch(f.get("modal-grid").innerHTML,/photo.png/);
});
