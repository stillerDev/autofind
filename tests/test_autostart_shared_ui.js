const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const minimal=fs.readFileSync(path.join(web,"minimal.js"),"utf8");
const screens=fs.readFileSync(path.join(web,"minimal-screens.js"),"utf8");
const ids=["set-autostart","scr-autostart","setup-autostart"];
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
function fixture(){
  const handlers={},nodes={},gets=[],posts=[];
  const get=id=>nodes[id]??={checked:false,disabled:false,title:"",hidden:true,
    querySelector:()=>({hidden:true}),classList:{remove(){}},
    addEventListener:(type,fn)=>handlers[id+":"+type]=fn};
  const ctx=vm.createContext({
    $:get,prefs:{},custom:{},document:{documentElement:{dataset:{theme:"dark"}}},watchRevision:0,
    api:url=>{if(url!=="/api/autostart")return Promise.resolve({});const p=deferred();gets.push(p);return p.promise;},
    postJSON:(_url,payload)=>{const p=deferred();posts.push({payload,p});return p.promise;},
    beginWatchRead:()=>0,acceptWatchState(){},syncToggle:(id,value)=>get(id).checked=value,
    screenNote(){},setupNote(){},esc:String,t:key=>key,
    hideScreens(){},closeHover(){},closeDetails(){},syncThemeControls(){},syncMenuStyle(){},syncSetup(){},refreshToggleHotkey(){}
  });
  const a=minimal.indexOf("let autostartRevision");
  vm.runInContext(minimal.slice(a<0?minimal.indexOf("async function loadSettings("):a,minimal.indexOf("let watchBusy =")),ctx);
  const b=minimal.indexOf('$("set-autostart").addEventListener');
  vm.runInContext(minimal.slice(b,minimal.indexOf('$("set-privacy").addEventListener',b)),ctx);
  const c=screens.indexOf('$("scr-autostart").addEventListener');
  vm.runInContext(screens.slice(c,screens.indexOf('$("scr-privacy").addEventListener',c)),ctx);
  vm.runInContext(screens.slice(screens.indexOf("function showScreen("),screens.indexOf('document.querySelectorAll("[data-menu-style]")',screens.indexOf("function showScreen("))),ctx);
  return {ctx,get,gets,posts,load:()=>vm.runInContext("loadSettings()",ctx),
    showSetup:()=>vm.runInContext('showScreen("setup")',ctx),
    change:(id,wanted)=>{get(id).checked=wanted;return handlers[id+":change"]({target:get(id)});}};
}
async function initialize(f,enabled=false){const loading=f.load();f.gets[0].resolve({supported:true,enabled});await loading;}
test("first-run setup requests actual autostart status",async()=>{
  const f=fixture();f.showSetup();
  assert.equal(f.gets.length,1);
  f.gets[0].resolve({supported:true,enabled:true});await flush();
  for(const id of ids)assert.equal(f.get(id).checked,true);
});
test("all three settings surfaces display the actual response, not requested state",async()=>{
  const f=fixture();await initialize(f);
  const change=f.change("scr-autostart",true);
  f.posts[0].p.resolve({supported:true,enabled:false});await change;
  for(const id of ids)assert.equal(f.get(id).checked,false);
});
test("late settings load cannot revert a confirmed change",async()=>{
  const f=fixture();await initialize(f);
  const late=f.load();
  const change=f.change("setup-autostart",true);
  f.posts[0].p.resolve({supported:true,enabled:true});await change;
  f.gets[1].resolve({supported:true,enabled:false});await late;
  for(const id of ids)assert.equal(f.get(id).checked,true);
});
test("autostart changes are single-flight and all panels lock on failure",async()=>{
  const f=fixture();await initialize(f,true);
  const first=f.change("set-autostart",false);
  const locked=ids.every(id=>f.get(id).disabled);
  const second=f.change("scr-autostart",false);
  const count=f.posts.length;
  for(const post of f.posts)post.p.reject(Error("offline"));
  await Promise.all([first,second]);
  assert.equal(locked,true);
  assert.equal(count,1);
  for(const id of ids){assert.equal(f.get(id).checked,true);assert.equal(f.get(id).disabled,false);}
});
