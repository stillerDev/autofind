const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-filters.js"),"utf8");

function fixture(){
  const nodes=[],timers=[];
  const host={querySelector:()=>null,get nextElementSibling(){return nodes[0]||null;},after(node){nodes.unshift(node);}};
  const ctx=vm.createContext({
    $:()=>host,ui:(_,opts)=>opts.phrase,
    document:{createElement(){return {className:"",matches(selector){return selector==="."+this.className;},remove(){const i=nodes.indexOf(this);if(i>=0)nodes.splice(i,1);}};}},
    setTimeout:fn=>timers.push(fn)
  });
  const a=source.indexOf("function noteNaturalDate(");
  vm.runInContext(source.slice(a,source.indexOf("/* --------------------------------",a)),ctx);
  return {ctx,nodes,timers};
}
test("a second date conversion replaces the earlier note instead of stacking stale labels",()=>{
  const f=fixture();
  vm.runInContext('noteNaturalDate([{phrase:"yesterday"}]);noteNaturalDate([{phrase:"today"}])',f.ctx);
  assert.deepEqual(f.nodes.map(n=>n.textContent),["today"]);
  f.timers.shift()();
  assert.deepEqual(f.nodes.map(n=>n.textContent),["today"]);
  f.timers.shift()();
  assert.deepEqual(f.nodes,[]);
});
