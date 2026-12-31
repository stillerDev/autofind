const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const source=fs.readFileSync(path.join(web,"app.js"),"utf8");
const filters=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
const search=fs.readFileSync(path.join(web,"app-search.js"),"utf8");
function fixture(){
  const nodes=[{classList:{add(){},remove(){}}},{classList:{add(){},remove(){}}}];
  const grid={innerHTML:""};
  let hovers=0;
  const ctx=vm.createContext({
    state:{hits:[{file_id:1,name:"alpha"},{file_id:2,name:"beta"}],withinText:"",selected:0,selectedId:1},
    $:id=>id==="content"?{querySelector:()=>grid}:null,
    document:{querySelectorAll:()=>nodes,querySelector:()=>null},card:hit=>hit.name,
    paintOcrBoxes(){},hydrateDocThumbs(){},hideHoverPreview(){hovers++;}
  });
  vm.runInContext(search.slice(search.indexOf("function visibleHits("),search.indexOf("function paintFacets(")),ctx);
  vm.runInContext(source.slice(source.indexOf("function selectCard("),source.indexOf("function paintKindChips(")),ctx);
  vm.runInContext(filters.slice(filters.indexOf("function applyWithin("),filters.indexOf("/* ------------------------------------------------ 19:",filters.indexOf("function applyWithin("))),ctx);
  return {ctx,grid,hovers:()=>hovers};
}
test("within filter clears selection when the selected file is excluded",()=>{
  const f=fixture();
  vm.runInContext('applyWithin("beta")',f.ctx);
  assert.equal(f.grid.innerHTML,"beta");
  assert.equal(f.ctx.state.selected,-1);
  assert.equal(vm.runInContext("selectedHit()",f.ctx),null);
  assert.equal(f.hovers(),1);
});
test("within filter follows selected file ID when its visible index changes",()=>{
  const f=fixture();
  f.ctx.state.selected=1;f.ctx.state.selectedId=2;
  vm.runInContext('applyWithin("beta")',f.ctx);
  assert.equal(f.ctx.state.selected,0);
  assert.equal(vm.runInContext("selectedHit()",f.ctx).file_id,2);
});
test("keyboard bulk pick updates the actual checkbox, not only its CSS class",()=>{
  const checkbox={checked:false}, card={classList:{toggle(){}},querySelector:()=>checkbox};
  const ctx=vm.createContext({state:{picked:new Set()},document:{querySelectorAll:()=>[card]},updateBulkBar(){}});
  vm.runInContext(source.slice(source.indexOf("function togglePick("),source.indexOf("async function copyText(")),ctx);
  vm.runInContext("togglePick(7,true)",ctx);
  assert.equal(checkbox.checked,true);
  vm.runInContext("togglePick(7,false)",ctx);
  assert.equal(checkbox.checked,false);
});
