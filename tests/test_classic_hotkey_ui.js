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
  vm.runInContext(source.slice(source.indexOf("async function saveHotkeys("),source.indexOf("/* ---------------------------------------------------------------- drawer */")),ctx);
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
