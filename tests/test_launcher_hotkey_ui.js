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

function deferred(){
  let resolve,reject;
  const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
  return {promise,resolve,reject};
}
test("a stale launcher hotkey refresh cannot replace a newer confirmed binding",async()=>{
  const f=fixture(payload=>({hotkeys:payload.hotkeys}));
  const old=deferred(),fresh=deferred();
  const replies=[old,fresh];
  f.ctx.api=()=>replies.shift().promise;
  const a=f.ctx.refreshToggleHotkey(),b=f.ctx.refreshToggleHotkey();
  fresh.resolve({hotkeys:{toggle:["alt+p"]}});await b;
  old.resolve({hotkeys:{toggle:["ctrl+j"]}});await a;
  assert.equal(f.hosts["launcher-hotkey"].innerHTML,"<kbd>Alt</kbd><kbd>P</kbd>");
  assert.equal(f.hosts["scr-hotkey"].innerHTML,"<kbd>Alt</kbd><kbd>P</kbd>");
});

test("a refresh failure arriving after a hotkey save cannot erase the restart notice",async()=>{
  const f=fixture(payload=>({hotkeys:payload.hotkeys}));
  const old=deferred();
  f.ctx.api=()=>old.promise;
  const pending=f.ctx.refreshToggleHotkey();
  f.ctx.api=async()=>({hotkeys:configured});
  f.start();
  f.key("Alt");
  await f.key("Space");
  assert.equal(f.hosts["launcher-hotkey-note"].textContent,"minimal.hotkey.restart");
  old.reject(Error("late offline"));await pending;
  assert.equal(f.hosts["launcher-hotkey-note"].textContent,"minimal.hotkey.restart");
});

test("an authoritative hotkey refresh error is still shown",async()=>{
  const f=fixture(()=>({}));
  f.ctx.api=async()=>{throw Error("offline");};
  await f.ctx.refreshToggleHotkey();
  assert.equal(f.hosts["launcher-hotkey-note"].textContent,"minimal.note.error");
});
