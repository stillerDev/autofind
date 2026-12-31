const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  let handler,resolve,invalidated=0;
  const posts=[];
  const stars=[1,2].map(id=>({dataset:{pin:String(id)},on:false,classList:{add(){this.owner.on=true;}},setAttribute(){}}));
  stars.forEach(star=>star.classList.owner=star);
  const state={picked:new Set([1]),hits:[{file_id:1,pinned:false},{file_id:2,pinned:false}],query:"search"};
  const ctx=vm.createContext({
    state,$:id=>id==="bulk-pin"?{addEventListener(_,fn){handler=fn;}}:null,document:{querySelectorAll:()=>stars},
    api:async(_,opts)=>{posts.push(JSON.parse(opts.body));return new Promise(ok=>{resolve=ok;});},
    invalidatePersonal(){invalidated++;},updateBulkBar(){},renderResults(){},t:key=>key,toast(){}
  });
  const a=source.indexOf('$("bulk-pin").addEventListener');
  vm.runInContext(source.slice(a,source.indexOf('$("bulk-tag").addEventListener',a)),ctx);
  return {state,stars,posts,click:()=>handler(),resolve:()=>resolve({pinned:true}),invalidated:()=>invalidated};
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
