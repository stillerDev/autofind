const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(api){
  const grid={children:[]},body={children:[]};
  const find=node=>node.children.find(item=>item.className==="group-list")||null;
  for(const node of [grid,body]){
    node.querySelector=()=>find(node);
    node.appendChild=item=>{node.children.push(item);item.parent=node;};
  }
  const card={parentElement:grid,dataset:{index:"0"},querySelector(selector){
    return selector===".gbody"?body:find(body);
  }};
  const classes=new Set(),attrs={};
  const button={
    dataset:{group:"1"},closest:()=>card,
    classList:{add:name=>classes.add(name),remove:name=>classes.delete(name)},
    setAttribute:(name,value)=>attrs[name]=value
  };
  const ctx=vm.createContext({
    visibleHits:()=>[{file_id:1,group_members:[2,3]}],api,
    document:{createElement:()=>({dataset:{},remove(){this.parent.children.splice(this.parent.children.indexOf(this),1);}})},
    esc:String,t:(key,attrs)=>attrs?.error?key+": "+attrs.error:key,fmtSize:String,fmtDate:String
  });
  const a=source.indexOf("async function toggleGroup(");
  vm.runInContext(source.slice(a,source.indexOf('document.addEventListener("keydown"',a)),ctx);
  ctx.button=button;
  return {ctx,grid,body,attrs,classes};
}
const row=id=>({file_id:id,name:"fixture "+id,size:1,mtime:1});
test("expanded group belongs to its own result card, not the end of the grid",async()=>{
  const f=fixture(async url=>row(url.includes("id=2")?2:3));
  await vm.runInContext("toggleGroup(button)",f.ctx);
  assert.equal(f.grid.children.length,0);
  assert.equal(f.body.children.length,1);
  assert.match(f.body.children[0].innerHTML,/fixture 2/);
  assert.match(f.body.children[0].innerHTML,/fixture 3/);
  assert.equal(f.attrs["aria-expanded"],"true");
  await vm.runInContext("toggleGroup(button)",f.ctx);
  assert.equal(f.body.children.length,0);
  assert.equal(f.attrs["aria-expanded"],"false");
});
test("failed group metadata loads show retryable error instead of empty expanded area",async()=>{
  const f=fixture(async()=>{throw Error("fixture unavailable");});
  await vm.runInContext("toggleGroup(button)",f.ctx);
  const list=f.body.children[0]||f.grid.children[0];
  assert.match(list.innerHTML,/fixture unavailable/);
  await vm.runInContext("toggleGroup(button)",f.ctx);
  assert.equal(f.body.children.length+f.grid.children.length,0);
});
test("partial group metadata failure preserves successful members and explains omission",async()=>{
  const f=fixture(async url=>{
    if(url.includes("id=3"))throw Error("fixture unavailable");
    return row(2);
  });
  await vm.runInContext("toggleGroup(button)",f.ctx);
  const list=f.body.children[0]||f.grid.children[0];
  assert.match(list.innerHTML,/fixture 2/);
  assert.match(list.innerHTML,/fixture unavailable/);
});
