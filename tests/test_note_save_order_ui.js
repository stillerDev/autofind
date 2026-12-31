const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  const area={value:"first"},requests=[],notes={},toasts=[];
  const ctx=vm.createContext({
    state:{previewSeq:1,previewId:1},$:id=>id==="note-input"?area:{querySelector:()=>({})},ui:String,toast:n=>toasts.push(n),
    api(_,opts){
      if(!opts)return Promise.resolve({notes:{...notes}});
      const body=JSON.parse(opts.body);
      let resolve,reject;
      const p=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
      requests.push({body,resolve(saved=body.text){notes[body.id]=saved;resolve({text:saved});},reject});
      return p;
    }
  });
  const a=source.indexOf("async function loadNoteInto(");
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

test("reopening a file while its note save is pending loads the confirmed latest text",async()=>{
  const f=fixture(),save=vm.runInContext("saveNote(1)",f.ctx);
  f.ctx.state.previewSeq++;
  f.area.value="";
  const reload=vm.runInContext("loadNoteInto(1)",f.ctx);
  // Let any old immediate GET paint before the pending server write.
  await Promise.resolve();
  f.requests[0].resolve();
  await Promise.all([save,reload]);
  assert.equal(f.area.value,"first");
});
test("a reopened note still loads persisted content when its prior save fails",async()=>{
  const f=fixture();f.notes[1]="previous";
  const save=vm.runInContext("saveNote(1)",f.ctx);
  f.ctx.state.previewSeq++;
  f.area.value="";
  const reload=vm.runInContext("loadNoteInto(1)",f.ctx);
  f.requests[0].reject(new Error("not saved"));
  await Promise.all([save,reload]);
  assert.equal(f.area.value,"previous");
});


test("successful note save shows confirmed normalized text rather than unsaved original",async()=>{
  const f=fixture();f.area.value="  first   note  ";
  const save=vm.runInContext("saveNote(1)",f.ctx);
  f.requests[0].resolve("first note");await save;
  assert.equal(f.area.value,"first note");
  assert.equal(f.ctx.state.noteText,"first note");
});
test("normalized save response does not overwrite next unsaved draft",async()=>{
  const f=fixture();f.area.value="  first   note  ";
  const save=vm.runInContext("saveNote(1)",f.ctx);
  f.area.value="new draft";
  f.requests[0].resolve("first note");await save;
  assert.equal(f.area.value,"new draft");
  assert.equal(f.ctx.state.noteText,"first note");
});
