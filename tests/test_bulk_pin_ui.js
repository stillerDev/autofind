const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  let handler,invalidated=0;
  const posts=[],requests=[];
  const stars=[1,2].map(id=>({dataset:{pin:String(id)},on:false,classList:{add(k){if(k==="on")this.owner.on=true;},remove(k){if(k==="on")this.owner.on=false;},toggle(k,on){if(k==="on")this.owner.on=on;}},setAttribute(){}}));
  stars.forEach(star=>star.classList.owner=star);
  const state={picked:new Set([1]),hits:[{file_id:1,pinned:false},{file_id:2,pinned:false}],query:"search"};
  const ctx=vm.createContext({
    state,$:id=>id==="bulk-pin"?{addEventListener(_,fn){handler=fn;}}:null,document:{querySelectorAll:selector=>selector==="[data-pin]"?stars:stars.filter(star=>selector.includes(star.dataset.pin))},
    api:async(_,opts)=>{posts.push(JSON.parse(opts.body));return new Promise(ok=>requests.push(ok));},
    invalidatePersonal(){invalidated++;},updateBulkBar(){},renderResults(){},t:key=>key,toast(){}
  });
  const a=source.indexOf('$("bulk-pin").addEventListener');
  vm.runInContext(source.slice(a,source.indexOf('$("bulk-tag").addEventListener',a)),ctx);
  const user=fs.readFileSync(path.join(__dirname,"..","web","app-user-data.js"),"utf8");
  const helper=user.indexOf("function queuePinWrite("),single=user.indexOf("async function togglePin(");
  vm.runInContext(user.slice(helper<0?single:helper,user.indexOf("async function saveSearch(",single)),ctx);
  return {ctx,state,stars,posts,requests,click:()=>handler(),resolve:()=>requests[0]({pinned:true}),invalidated:()=>invalidated};
}
test("bulk pin completion updates original files without clearing newly selected files",async()=>{
  const f=fixture(),pending=f.click();
  f.state.picked.delete(1);f.state.picked.add(2);
  f.resolve();await pending;
  assert.deepEqual(f.posts,[{ids:[1],pinned:true}]);
  assert.equal(f.state.hits[0].pinned,true);
  assert.equal(f.state.hits[1].pinned,false);
  assert.equal(f.stars[0].on,true);
  assert.equal(f.stars[1].on,false);
  assert.deepEqual([...f.state.picked],[2]);
});
test("successful bulk pin invalidates the cached personal/pin list",async()=>{
  const f=fixture(),pending=f.click();
  f.resolve();await pending;
  assert.equal(f.invalidated(),1);
  assert.equal(f.state.picked.size,0);
});

test("bulk and individual pin operations on the same file obey click order",async()=>{
  const f=fixture();
  const bulk=f.click(),single=vm.runInContext("togglePin(1,false)",f.ctx);
  const started=f.requests.length;
  if(started===2){f.requests[1]({pinned:false});await single;}
  f.requests[0]({pinned:true});await bulk;
  if(started===1)f.requests[1]({pinned:false});
  await single;
  assert.equal(f.state.hits[0].pinned,false);
  assert.equal(started,1);
});

test("an overlapping bulk request waits for both predecessors, not disjoint files",async()=>{
  const f=fixture();
  const first=vm.runInContext("togglePin(1,false)",f.ctx);
  const second=vm.runInContext("togglePin(2,false)",f.ctx);
  f.state.picked.add(2);
  const bulk=f.click();
  const separate=vm.runInContext("togglePin(3,true)",f.ctx);
  assert.deepEqual(f.posts.map(post=>post.id),[1,2,3]);
  f.requests[0]({pinned:false});await first;
  assert.equal(f.posts.length,3);
  f.requests[1]({pinned:false});await second;
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(f.posts[3],{ids:[1,2],pinned:true});
  f.requests[3]({pinned:true});await bulk;
  f.requests[2]({pinned:true});await separate;
  assert.equal(f.ctx.state.pinWrites.size,0);
});
