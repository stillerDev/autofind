const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
const minimal=fs.readFileSync(path.join(web,"minimal.js"),"utf8");

function classicFixture(compareActive,query){
  let click;
  const calls=[];
  const ctx=vm.createContext({
    document:{body:{addEventListener:(_,fn)=>click=fn}},
    state:{compareActive,query,hits:[{file_id:123}]},
    setLang:()=>true,paintLang(){},paintSince(){},paintDynamicLabels(){},
    runSearch:()=>calls.push("compare-search"),renderResults:()=>calls.push("normal-results"),
    renderIdle:()=>calls.push("idle"),
  });
  const a=app.lastIndexOf('document.body.addEventListener("click", (event) => {',app.indexOf("// The annotate popover lives outside"));
  const b=app.indexOf('$("replay-onboarding")',a);
  vm.runInContext(app.slice(a,b),ctx);
  click({target:{closest:s=>s==="[data-lang]"?{dataset:{lang:"ru"}}:null}});
  return calls;
}

test("classic language switch keeps comparison mode workbench rather than replacing it with normal hits",()=>{
  assert.deepEqual(classicFixture(true,"invoice"),["compare-search"]);
  assert.deepEqual(classicFixture(true,""),["compare-search"]);
  assert.deepEqual(classicFixture(false,"invoice"),["normal-results"]);
  assert.deepEqual(classicFixture(false,""),["idle"]);
});

test("minimal language switch refreshes comparison rather than the hidden normal grid",()=>{
  const calls=[];
  const ctx=vm.createContext({
    document:{documentElement:{dataset:{theme:"dark"}}},state:{compareActive:true},
    $:()=>({hidden:true}),applyTheme(){},loadSettings(){},renderLastUpdate(){},loadStats(){},syncSortChip(){},
    render:()=>calls.push("normal-grid"),load:()=>calls.push("compare-search"),showDetails(){},
  });
  vm.runInContext(minimal.slice(minimal.indexOf("function refreshMinimalText("),minimal.indexOf("\nload();",minimal.indexOf("function refreshMinimalText("))),ctx);
  ctx.refreshMinimalText();
  assert.deepEqual(calls,["compare-search"]);
  ctx.state.compareActive=false;
  ctx.refreshMinimalText();
  assert.deepEqual(calls,["compare-search","normal-grid"]);
});
