const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  const area={value:"first"},requests=[],notes={},toasts=[];
  const ctx=vm.createContext({
    state:{previewSeq:1,previewId:1},$:()=>area,ui:String,toast:n=>toasts.push(n),
    api(_,opts){
      const body=JSON.parse(opts.body);
      let resolve,reject;
      const p=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
      requests.push({body,resolve(){notes[body.id]=body.text;resolve();},reject});
      return p;
    }
  });
  const a=source.indexOf("async function saveNote(");
  vm.runInContext(source.slice(a,source.indexOf("/* --------------------------------",a)),ctx);
  return {ctx,area,requests,notes,toasts};
}
test("a second save of the same note must not reach the server before its predecessor",async()=>{
  const f=fixture(),first=vm.runInContext("saveNote(1)",f.ctx);
  f.area.value="second";
  const second=vm.runInContext("saveNote(1)",f.ctx);
  const started=f.requests.length;
  // Simulate the server processing the later save before the earlier one.
  if(started===2)f.requests[1].resolve();
  f.requests[0].resolve();
  await first;
  if(started===1)f.requests[1].resolve();
  await second;
  assert.equal(f.notes[1],"second");
  assert.equal(started,1);
});
test("failed note write does not block the next captured draft; different files can save independently",async()=>{
  const f=fixture(),first=vm.runInContext("saveNote(1)",f.ctx);
  f.area.value="second";
  const second=vm.runInContext("saveNote(1)",f.ctx);
  f.ctx.state.previewId=2;f.ctx.state.previewSeq++;
  f.area.value="other file";
  const other=vm.runInContext("saveNote(2)",f.ctx);
  const started=f.requests.map(r=>r.body.id);
  f.requests.find(r=>r.body.id===2).resolve();
  await other;
  f.requests[0].reject(new Error("write failed"));
  await first;
  f.requests.find(r=>r.body.text==="second").resolve();
  await second;
  assert.deepEqual(started,[1,2]);
  assert.equal(f.notes[1],"second");
  assert.equal(f.notes[2],"other file");
});
