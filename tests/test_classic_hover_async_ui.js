const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
function deferred() {
  let resolve;
  const promise=new Promise(ok=>{resolve=ok;});
  return {promise,resolve};
}
function fixture(api) {
  const handlers={}, timers=[];
  const host={hidden:true,style:{},offsetWidth:100,offsetHeight:100,addEventListener(){}};
  const card={dataset:{file:"7"},isConnected:true,contains:()=>false,getBoundingClientRect:()=>({right:100,top:100})};
  const event={target:{closest:()=>card},relatedTarget:null};
  const ctx=vm.createContext({
    state:{hoverId:0,hoverSeq:0,hoverTimer:0,query:"old"},api,
    $:id=>id==="hover-preview"?host:{addEventListener:(type,fn)=>{handlers[type]=fn;}},
    clearTimeout(){},setTimeout(fn){timers.push(fn);return timers.length;},
    window:{innerWidth:1000,innerHeight:1000},HOVER_DELAY_MS:200,HOVER_PREVIEW_CHARS:500,
    esc:String,highlight:text=>text
  });
  const a=source.indexOf("function wireHover("),b=source.indexOf("/* ------------------------------------- 7/16",a);
  vm.runInContext(source.slice(a,b),ctx);
  vm.runInContext("wireHover()",ctx);
  return {ctx,host,card,enter:()=>handlers.mouseover(event),leave:()=>handlers.mouseout(event),
    fire:()=>timers.shift()()};
}
test("a delayed classic hover response cannot appear after leaving the card",async()=>{
  const pending=deferred();
  const f=fixture(()=>pending.promise);
  f.enter();
  const old=f.fire();
  f.leave();
  pending.resolve({name:"old",text:"old"});
  await old;
  assert.equal(f.host.hidden,true);
});
test("same-card old hover cannot replace a newer request",async()=>{
  const first=deferred(),second=deferred();
  let n=0;
  const f=fixture(()=>n++ ? second.promise : first.promise);
  f.enter(); const old=f.fire(); f.leave();
  f.enter(); const fresh=f.fire();
  second.resolve({name:"new",text:"new"}); await fresh;
  first.resolve({name:"old",text:"old"}); await old;
  assert.match(f.host.innerHTML,/new/);
  assert.doesNotMatch(f.host.innerHTML,/old/);
});
test("old disconnected card cannot paint hover after results change",async()=>{
  const pending=deferred();
  const f=fixture(()=>pending.promise);
  f.enter(); const request=f.fire(); f.card.isConnected=false;
  pending.resolve({name:"old",text:"old"});
  await request;
  assert.equal(f.host.hidden,true);
});
