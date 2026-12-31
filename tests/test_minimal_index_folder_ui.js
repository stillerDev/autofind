const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal.js"),"utf8");
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function fixture(api){
  let click;
  const status={textContent:""};
  const ctx=vm.createContext({
    $:id=>id==="status"?status:{addEventListener:(_event,fn)=>click=fn},
    api,openMenu(){},t:(key,args)=>key+(args?":"+args.path:"")
  });
  const a=source.indexOf("async function showIndexFolder(");
  if(a>=0)vm.runInContext(source.slice(a,source.indexOf('$("menu").addEventListener',a)),ctx);
  const start=source.indexOf('$("menu").addEventListener("click"');
  vm.runInContext(source.slice(start,source.indexOf("/* The detailed menu",start)),ctx);
  return {status,click:()=>click({target:{closest:()=>({dataset:{action:"folder"}})}})};
}
test("Index folder menu displays the actual configured index directory",async()=>{
  const f=fixture(async()=>({db:"D:\\Archive\\PortableAutoFind\\index.db"}));
  f.click();await flush();
  assert.equal(f.status.textContent,"minimal.status.indexFolder:D:\\Archive\\PortableAutoFind");
});
test("Index folder menu does not claim the default path when status is unavailable",async()=>{
  const f=fixture(async()=>{throw Error("offline");});
  f.click();await flush();
  assert.equal(f.status.textContent,"minimal.status.indexUnavailable");
});

test("root-level index directory retains its root separator",async()=>{
  for(const [db,folder] of [["D:\\index.db","D:\\"],["/index.db","/"]]){
    const f=fixture(async()=>({db}));f.click();await flush();
    assert.equal(f.status.textContent,"minimal.status.indexFolder:"+folder);
  }
});
