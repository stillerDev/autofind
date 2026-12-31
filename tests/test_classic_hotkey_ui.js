const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
function fixture(){
  const handlers={},posts=[];
  const inputs=[
    {dataset:{hotkey:"settings"},value:"ctrl+,",},
    {dataset:{hotkey:"toggle"},value:"ctrl+alt+space"},
    {dataset:{hotkey:"search"},value:"ctrl+k, ctrl+f"}
  ];
  const ctx=vm.createContext({
    $:id=>({addEventListener:(type,fn)=>handlers[id+":"+type]=fn}),
    document:{querySelectorAll:()=>inputs},
    state:{hotkeys:{settings:["ctrl+,"],toggle:["ctrl+alt+space"],search:["ctrl+k","ctrl+f"]}},
    api:async(_url,options)=>{const payload=JSON.parse(options.body);posts.push(payload.hotkeys);return payload;},
    renderHotkeys(){},toast(){},t:key=>key
  });
  vm.runInContext(source.slice(source.indexOf("let hotkeySaveChain"),source.indexOf("/* ---------------------------------------------------------------- drawer */")),ctx);
  vm.runInContext(source.slice(source.indexOf("  // keys pane"),source.indexOf("  // appearance pane")),ctx);
  return {ctx,inputs,posts,blur:()=>handlers["hotkeys-list:focusout"]()};
}
test("saving another classic shortcut preserves the comma shortcut and multiple chords",async()=>{
  const f=fixture();f.inputs[1].value="ctrl+alt+p";f.inputs[1].dataset.dirty="1";
  await vm.runInContext("saveHotkeys()",f.ctx);
  assert.deepEqual(f.posts[0].settings,["ctrl+,"]);
  assert.deepEqual(f.posts[0].toggle,["ctrl+alt+p"]);
  assert.deepEqual(f.posts[0].search,["ctrl+k","ctrl+f"]);
});
test("blurring an unchanged shortcut field does not rewrite all hotkeys",async()=>{
  const f=fixture();f.blur();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(f.posts.length,0);
});
test("captured literal comma is retained alongside another chord",async()=>{
  const f=fixture();f.inputs[0].value=",, ctrl+k";
  await vm.runInContext("saveHotkeys()",f.ctx);
  assert.deepEqual(f.posts[0].settings,[",","ctrl+k"]);
});

function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function asyncFixture(){
  const handlers={},posts=[],nodes={};
  const inputs=[
    {dataset:{hotkey:"settings"},value:"ctrl+,"},
    {dataset:{hotkey:"toggle"},value:"ctrl+alt+space"},
    {dataset:{hotkey:"search"},value:"ctrl+k"}
  ];
  const document={querySelectorAll:()=>inputs,activeElement:null};
  const ctx=vm.createContext({
    $:id=>nodes[id]??={disabled:false,addEventListener:(type,fn)=>handlers[id+":"+type]=fn},
    document,
    state:{hotkeys:{settings:["ctrl+,"],toggle:["ctrl+alt+space"],search:["ctrl+k"]}},
    FALLBACK_HOTKEYS:{settings:["ctrl+,"],toggle:["ctrl+alt+space"],search:["ctrl+k"]},
    api:async(_url,options)=>{
      const hotkeys=JSON.parse(options.body).hotkeys,p=deferred();
      posts.push({hotkeys,p});return p.promise;
    },
    renderHotkeys(updateInputs=true){
      if(updateInputs)for(const input of inputs)input.value=ctx.state.hotkeys[input.dataset.hotkey].join(", ");
    },
    toast(){},t:key=>key
  });
  const a=source.indexOf("let hotkeySaveChain");
  vm.runInContext(source.slice(a<0?source.indexOf("async function saveHotkeys("):a,source.indexOf("/* ---------------------------------------------------------------- drawer */")),ctx);
  vm.runInContext(source.slice(source.indexOf("  // keys pane"),source.indexOf("  // appearance pane")),ctx);
  return {ctx,inputs,document,posts,nodes,save:()=>vm.runInContext("saveHotkeys()",ctx),reset:()=>handlers["hotkeys-reset:click"]()};
}
test("a save response does not erase the next shortcut being edited",async()=>{
  const f=asyncFixture();f.inputs[1].value="ctrl+alt+p";
  const first=f.save();await flush();
  f.document.activeElement=f.inputs[2];f.inputs[2].value="ctrl+j";
  f.posts[0].p.resolve({hotkeys:f.posts[0].hotkeys});await first;
  assert.equal(f.inputs[2].value,"ctrl+j");
});
test("classic hotkey saves are serialized, preserving the latest full map",async()=>{
  const f=asyncFixture();f.inputs[1].value="ctrl+alt+p";const first=f.save();await flush();
  f.inputs[2].value="ctrl+j";const second=f.save();await flush();
  const concurrent=f.posts.length;
  f.posts[0].p.resolve({hotkeys:f.posts[0].hotkeys});await first;await flush();
  f.posts[1].p.resolve({hotkeys:f.posts[1].hotkeys});await second;
  assert.equal(concurrent,1);
  assert.deepEqual(f.ctx.state.hotkeys.search,["ctrl+j"]);
});
test("reset waits for an earlier save and prevents editing until defaults arrive",async()=>{
  const f=asyncFixture();f.inputs[1].value="ctrl+alt+p";const first=f.save();await flush();
  const reset=f.reset();await flush();
  const concurrent=f.posts.length, locked=f.inputs.every(input=>input.disabled);
  f.posts[0].p.resolve({hotkeys:f.posts[0].hotkeys});await first;await flush();
  f.posts[1].p.resolve({hotkeys:f.posts[1].hotkeys});await reset;
  assert.equal(concurrent,1);
  assert.equal(locked,true);
  assert.equal(f.inputs[1].disabled,false);
  assert.equal(f.inputs[1].value,"ctrl+alt+space");
});

test("a failed shortcut save does not poison subsequent queued changes",async()=>{
  const f=asyncFixture();f.inputs[1].value="ctrl+alt+p";const first=f.save();await flush();
  f.inputs[2].value="ctrl+j";const second=f.save();
  f.posts[0].p.reject(Error("offline"));await first;await flush();
  f.posts[1].p.resolve({hotkeys:f.posts[1].hotkeys});await second;
  assert.deepEqual(f.ctx.state.hotkeys.toggle,["ctrl+alt+p"]);
  assert.deepEqual(f.ctx.state.hotkeys.search,["ctrl+j"]);
});
