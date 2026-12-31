const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
function fixture(storage, bridge) {
  const close={dataset:{},setAttribute(){}}, native=[];
  const ctx=vm.createContext({
    localStorage:storage, document:{getElementById:()=>close, querySelectorAll:()=>[]},
    window:{pywebview:{api:{set_close_mode:bridge || (mode=>native.push(mode))}},addEventListener(){}},
    t:key=>key, applyStaticText(){},refreshMinimalText(){},syncThemeControls(){},syncMenuStyle(){}
  });
  vm.runInContext(source.slice(source.indexOf("function remember("),source.indexOf("function chosenLang(")),ctx);
  return {ctx,close,native};
}
test("a session-only window mode survives language changes even if local storage is unavailable",()=>{
  const f=fixture({getItem(){throw Error("blocked");},setItem(){throw Error("blocked");}});
  vm.runInContext('selectOpenMode("window"); applyMinimalLanguage();',f.ctx);
  assert.equal(f.close.dataset.closeAction,"quit");
});
test("invalid saved mode falls back to safe launcher mode",()=>{
  const f=fixture({getItem:()=>"broken",setItem(){}});
  assert.equal(f.close.dataset.closeAction,"hide");
});

test("window mode is synchronized to native close handling",()=>{
  const f=fixture({getItem:()=>"launcher",setItem(){}});
  vm.runInContext('selectOpenMode("window");',f.ctx);
  assert.deepEqual(f.native,["launcher","window"]);
});

function asyncBridge(){
  const calls=[];
  let mode=null;
  return {calls,mode:()=>mode,send(next){
    let resolve,reject;
    const pending=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
    calls.push({next,apply(){mode=next;resolve();},reject});
    return pending;
  }};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
test("asynchronous native close-mode writes cannot finish in reverse user order",async()=>{
  const bridge=asyncBridge();
  const f=fixture({getItem:()=>"launcher",setItem(){}},bridge.send);
  vm.runInContext('selectOpenMode("window")',f.ctx);
  const started=bridge.calls.length;
  if(started===2)bridge.calls[1].apply();
  bridge.calls[0].apply();
  await flush();
  if(started===1)bridge.calls[1].apply();
  await flush();
  assert.equal(bridge.mode(),"window");
  assert.equal(started,1);
  assert.equal(f.close.dataset.closeAction,"quit");
});
test("failed asynchronous bridge operation cannot block the next close mode",async()=>{
  const bridge=asyncBridge();
  const f=fixture({getItem:()=>"launcher",setItem(){}},bridge.send);
  vm.runInContext('selectOpenMode("window")',f.ctx);
  bridge.calls[0].reject(Error("bridge failure"));
  await flush();
  bridge.calls[1].apply();
  await flush();
  assert.equal(bridge.mode(),"window");
});
