const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");

function fixture(){
  const storage=new Map([["autofind.minimal.lang","en"]]);
  let lang="en",refreshes=0,change;
  const select={value:"en",addEventListener(_,fn){change=fn;}};
  const chips=["en","ru","zh"].map(code=>({
    dataset:{lang:code},classList:{toggle(){}},setAttribute(_,v){this.checked=v;},addEventListener(_,fn){this.click=fn;}
  }));
  const ctx=vm.createContext({
    localStorage:{getItem:key=>storage.get(key),setItem:(k,v)=>storage.set(k,v)},
    remember:(k,v)=>storage.set(k,v),
    $:()=>select,document:{querySelectorAll:()=>chips},I18N:{en:{},ru:{},zh:{}},
    currentLang:()=>lang,setLang(code){const changed=lang!==code;lang=code;return changed;},
    applyMinimalLanguage(){refreshes++;}
  });
  const a=source.indexOf("function chosenLang(");
  vm.runInContext(source.slice(a,source.indexOf("/* Capture a global chord",a)),ctx);
  const b=source.indexOf("function syncSetupLang(");
  vm.runInContext(source.slice(b,source.indexOf("// On the very first launch",b)),ctx);
  return {ctx,storage,select,chips,getLang:()=>lang,refreshes:()=>refreshes,change:()=>change()};
}
test("setup language selection updates the remembered minimal choice, settings selector and dynamic text",()=>{
  const f=fixture(),before=f.refreshes();
  f.chips[2].click();
  assert.equal(f.getLang(),"zh");
  assert.equal(f.storage.get("autofind.minimal.lang"),"zh");
  assert.equal(f.select.value,"zh");
  assert.equal(f.refreshes(),before+1);
  assert.equal(f.chips[2].checked,"true");
});
test("changing full settings language updates onboarding chips before replay",()=>{
  const f=fixture();
  f.select.value="ru";f.change();
  assert.equal(f.chips[1].checked,"true");
  assert.equal(f.chips[0].checked,"false");
});
