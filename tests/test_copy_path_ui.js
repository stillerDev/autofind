const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(clipboard){
  const messages=[],events={};
  const ctx=vm.createContext({
    navigator:{clipboard},t:key=>key,toast:msg=>messages.push(msg),
    selectedHit:()=>({path:"synthetic-path"}),
    document:{addEventListener:(type,fn)=>{events[type]=fn;}},
  });
  const a=source.indexOf("function copyText(");
  const added=source.lastIndexOf("async function copyText(",a);
  vm.runInContext(source.slice(added>=0?added:a,source.indexOf("/*",a)),ctx);
  const b=source.indexOf('document.addEventListener("keydown", async (event) =>',source.indexOf("// Ctrl+Shift+1..9"));
  const c=source.indexOf('if (!(event.ctrlKey && event.shiftKey && /^[1-9]$',b);
  vm.runInContext(source.slice(b,c)+"});",ctx);
  return {ctx,messages,events};
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));

test("copy path reports unavailable clipboard rather than silently doing nothing",async()=>{
  const f=fixture(undefined);
  await vm.runInContext('copyText("synthetic-path")',f.ctx);
  await settle();
  assert.deepEqual(f.messages,["toast.failed"]);
});
test("copy path reports synchronous browser clipboard failure",async()=>{
  const f=fixture({writeText(){throw Error("unavailable");}});
  await vm.runInContext('copyText("synthetic-path")',f.ctx);
  await settle();
  assert.deepEqual(f.messages,["toast.failed"]);
});
test("keyboard copy reports success for the selected path",async()=>{
  const writes=[];
  const f=fixture({async writeText(text){writes.push(text);}});
  let prevented=false;
  await f.events.keydown({ctrlKey:true,shiftKey:true,key:"C",preventDefault(){prevented=true;}});
  await settle();
  assert.equal(prevented,true);
  assert.deepEqual(writes,["synthetic-path"]);
  assert.deepEqual(f.messages,["copied"]);
});
test("copy path reports currently rejected clipboard promise",async()=>{
  const f=fixture({async writeText(){throw Error("unavailable");}});
  await vm.runInContext('copyText("synthetic-path")',f.ctx);
  await settle();
  assert.deepEqual(f.messages,["toast.failed"]);
});
