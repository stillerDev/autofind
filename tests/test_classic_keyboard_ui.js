const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web = path.join(__dirname, "..", "web");
const source = fs.readFileSync(path.join(web,"app.js"),"utf8");
const searchSource = fs.readFileSync(path.join(web,"app-search.js"),"utf8");
function fixture() {
  let keydown, opens=[];
  const nodes={};
  class Element {
    constructor(kind = "") {this.kind=kind;}
    closest(selector) {return selector.split(",").some(s=>s.trim()===this.kind)?this:null;}
  }
  const ctx=vm.createContext({
    Element,
    state:{selected:0, selectedId:7, hits:[{file_id:7},{file_id:8},{file_id:9}], picked:new Set()},
    document:{
      querySelectorAll:()=>[], querySelector:()=>null,
      addEventListener(type, cb){keydown=cb;}
    },
    $:id=>nodes[id]??={hidden:true,classList:{contains:()=>false}},
    visibleHits:()=>[{file_id:7}],
    chordOfEvent:event=>event.key,
    actionForChord:key=>({Enter:"open", ArrowDown:"next", ArrowUp:"prev"})[key],
    openFile:(id,reveal)=>opens.push(id), runHotkey:()=>false
  });
  const a=source.indexOf("function selectCard("),b=source.indexOf("function paintKindChips(",a);
  vm.runInContext(source.slice(a,b),ctx);
  const c=source.indexOf('document.addEventListener("keydown"',source.indexOf("async function toggleGroup("));
  vm.runInContext(source.slice(c,source.indexOf("/* ------------------------------------------------- 5:",c)),ctx);
  return {ctx,nodes,opens,press: (key,target="",extra={})=>{
    const e={key,target:new Element(target),preventDefault(){this.defaultPrevented=true;},...extra};
    keydown(e); return e;
  }};
}
test("focused classic button Enter does not open a different selected file", ()=>{
  const f=fixture();
  const e=f.press("Enter","button");
  assert.deepEqual(f.opens,[]);
  assert.equal(e.defaultPrevented,undefined);
});
test("classic keyboard navigation clamps to filtered visible hits", ()=>{
  const f=fixture();
  f.press("ArrowDown");
  assert.equal(f.ctx.state.selected,0);
  f.press("Enter");
  assert.deepEqual(f.opens,[7]);
});
test("classic result shortcut does not operate behind a modal",()=>{
  const f=fixture();
  f.nodes.settings={classList:{contains:s=>s==="open"}};
  f.press("Enter");
  assert.deepEqual(f.opens,[]);
});
test("classic ignores Enter from IME composition or handled event",()=>{
  const f=fixture();
  f.press("Enter","",{isComposing:true});
  f.press("Enter","",{defaultPrevented:true});
  assert.deepEqual(f.opens,[]);
});
test("classic new query clears old result selection",async()=>{
  const ctx=vm.createContext({
    state:{selected:1,selectedId:5, searchSeq:0, hits:[{file_id:4},{file_id:5}]},
    clearTimeout(){}, document:{querySelectorAll:()=>[]},
    $:id=>({q:{value:"new"}, "save-btn":{classList:{toggle(){}}}, meta:{}})[id],
    naturalDateCompile:query=>({query,changes:[]}), URLSearchParams, RESULT_PAGE_SIZE:12,
    api:async()=>({hits:[{file_id:8},{file_id:9}],ms:1}), clearPicks(){},pushFilterHistory(){},
    recordHistory(){},t:k=>k,toast(){},localStorage:{getItem:()=>"[]",setItem(){}}
  });
  vm.runInContext(searchSource,ctx);
  vm.runInContext("renderResults = () => {}; visibleHits = () => state.hits;",ctx);
  await vm.runInContext("runSearch()",ctx);
  assert.equal(ctx.state.selected,-1);
  assert.equal(ctx.state.selectedId,null);
});

test("comparison workbench never opens old classic-search selection",()=>{
  const f=fixture();
  f.ctx.state.compareActive=true;
  f.press("Enter");
  assert.deepEqual(f.opens,[]);
});

test("Escape closes wallpaper editor before its parent Settings dialog",()=>{
  const f=fixture(),closed=[];
  const get=f.ctx.$;
  f.ctx.$=id=>id==="boot"?null:get(id);
  f.nodes.settings={classList:{contains:s=>s==="open"}};
  f.nodes["wall-editor"]={classList:{contains:s=>s==="open"}};
  f.ctx.closeWallEditor=()=>{closed.push("wall-editor");f.nodes["wall-editor"].classList.contains=()=>false;};
  f.ctx.setSettings=()=>closed.push("settings");
  f.press("Escape");
  assert.deepEqual(closed,["wall-editor"]);
  f.press("Escape");
  assert.deepEqual(closed,["wall-editor","settings"]);
});


test("modified classic shortcuts retain Latin bindings on a Cyrillic keyboard layout",()=>{
  const f=fixture(),actions=[];
  f.ctx.state.hotkeys={search:["ctrl+k"],settings:[],panel:["ctrl+alt+k"]};
  f.ctx.HOTKEY_ACTIONS=["search","settings","panel"];
  f.ctx.runHotkey=action=>{if(action)actions.push(action);return Boolean(action);};
  vm.runInContext(source.slice(source.indexOf("const MODIFIER_KEYS"),source.indexOf("function chordLabel(")),f.ctx);
  vm.runInContext(source.slice(source.indexOf("function actionForChord("),source.indexOf("function runHotkey(")),f.ctx);
  const cyrillic="\u043b"; // Russian layout's physical K
  f.press(cyrillic,"",{ctrlKey:true,code:"KeyK"});
  assert.deepEqual(actions,["search"]);
  // An explicitly configured layout-specific chord always takes precedence.
  f.ctx.state.hotkeys.settings=["ctrl+"+cyrillic];
  f.press(cyrillic,"",{ctrlKey:true,code:"KeyK"});
  assert.deepEqual(actions,["search","settings"]);
  f.press(cyrillic,"",{ctrlKey:true,altKey:true,code:"KeyK",getModifierState:n=>n==="AltGraph"});
  f.press(cyrillic,"",{code:"KeyK"});
  // Don't reinterpret an ASCII key from another Latin layout.
  f.press("a","",{ctrlKey:true,code:"KeyK"});
  f.press("\u00e9","",{ctrlKey:true,code:"KeyK"});
  f.press("k","",{ctrlKey:true,code:"KeyK"});
  assert.deepEqual(actions,["search","settings","search"]);
});
