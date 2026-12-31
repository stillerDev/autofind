const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
function fixture(storage) {
  const close={dataset:{},setAttribute(){}}, native=[];
  const ctx=vm.createContext({
    localStorage:storage, document:{getElementById:()=>close, querySelectorAll:()=>[]},
    window:{pywebview:{api:{set_close_mode:mode=>native.push(mode)}},addEventListener(){}},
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
