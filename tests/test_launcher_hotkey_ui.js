const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "..", "web", "minimal-screens.js"), "utf8");
const configured = {toggle:["ctrl+alt+space"], focus:["ctrl+j"], screenshot:[]};
function fixture(save) {
  let click, capture, posted, remembered=0;
  const keys = [{textContent:"Ctrl"},{textContent:"Alt"},{textContent:"Space"}];
  const btn = {textContent:"change", disabled:false, addEventListener(type, cb){click=cb;}};
  const hosts = {"hotkey-change":btn, "launcher-hotkey":{innerHTML:""}, "scr-hotkey":{innerHTML:""}, "launcher-hotkey-note":{textContent:""}};
  const ctx=vm.createContext({
    $:id=>hosts[id], esc:String, t:k=>k, capturingHotkey:false,
    api:async()=>({hotkeys:configured}),
    postJSON:async(url,payload)=>{posted=payload; return save(payload);},
    remember(){remembered++;},
    document:{
      querySelectorAll:()=>keys.slice(0,2),
      addEventListener(type,fn){capture=fn;},
      removeEventListener(){capture=null;}
    },
    setTimeout(){return 1;},clearTimeout(){}
  });
  vm.runInContext(source.slice(source.indexOf("function hotkeyLabel"),source.indexOf("/* ------------------------------------------------------- settings content")),ctx);
  const event=(key, extra={})=>({key,repeat:false,preventDefault(){},stopImmediatePropagation(){},...extra});
  return {ctx,hosts,btn,start:()=>click({currentTarget:btn,stopImmediatePropagation(){}}),
    key: (key,extra)=>capture(event(key,extra)), posted:()=>posted, remembered:()=>remembered};
}
test("launcher hotkey change preserves custom bindings and reads server result",async()=>{
  const f=fixture(payload=>({hotkeys:payload.hotkeys}));
  f.start();
  f.key("Alt");
  await f.key("Space");
  assert.deepEqual(Array.from(f.posted().hotkeys.focus),["ctrl+j"]);
  assert.deepEqual(Array.from(f.posted().hotkeys.screenshot),[]);
  assert.deepEqual(Array.from(f.posted().hotkeys.toggle),["alt+space"]);
  assert.match(f.hosts["scr-hotkey"].innerHTML,/Alt/);
});
test("invalid two ordinary keys are not accepted as a global combination",()=>{
  const f=fixture(()=>({}));
  f.start();
  f.key("a");
  if(f.btn.textContent!=="minimal.change") f.key("b");
  assert.equal(f.posted(),undefined);
});
test("capture supports more than one modifier without saving a partial chord",async()=>{
  const f=fixture(payload=>({hotkeys:payload.hotkeys}));
  f.start();
  f.key("Control");
  f.key("Alt");
  assert.equal(f.posted(),undefined);
  await f.key("p");
  assert.deepEqual(Array.from(f.posted().hotkeys.toggle),["ctrl+alt+p"]);
});
test("supported chord is acknowledged only after the save succeeds",async()=>{
  const f=fixture(()=>({hotkeys:configured}));
  f.start();
  f.key("Alt");
  await f.key("Space");
  assert.match(f.hosts["launcher-hotkey"].innerHTML,/Ctrl/);
  assert.match(f.hosts["launcher-hotkey-note"].textContent,/error/);
});
