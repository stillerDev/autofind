const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-settings.js"),"utf8");
function deferred(){let resolve;const promise=new Promise(ok=>{resolve=ok;});return {promise,resolve};}
function uploadFixture(readAsDataUrl,post){
  const calls=[],applied=[];
  const ctx=vm.createContext({
    WALL_MAX_MB:5,DEFAULT_HUE:100,WALLS:[{id:"preset"}],
    readAsDataUrl,api:(_url,args)=>{const data=JSON.parse(args.body).data;calls.push(data);return post(data);},
    loadImage:async()=>({}),tokenUrl:x=>x,hueOfImage:()=>10,
    applyTheme:x=>applied.push(x),saveTheme(){},renderWalls(){},toast(){},t:x=>x
  });
  const a=source.indexOf("function chooseWall(");
  const added=source.indexOf("let wallRevision");
  vm.runInContext(source.slice(added>=0?added:a,source.indexOf("function loadImage(",a)),ctx);
  const b=source.indexOf("async function useWallFile(");
  vm.runInContext(source.slice(b,source.indexOf("/* ------------------------------------------------------------ wall editor */",b)),ctx);
  return {ctx,calls,applied,upload:name=>vm.runInContext("useWallFile({size:1,name:"+JSON.stringify(name)+"})",ctx)};
}
test("a slower older file read cannot replace a newer wallpaper",async()=>{
  const first=deferred(),second=deferred();
  const f=uploadFixture(file=>file.name==="A"?first.promise:second.promise,async data=>({url:data}));
  const a=f.upload("A"),b=f.upload("B");
  second.resolve("B");await b;
  first.resolve("A");await a;
  assert.deepEqual(f.calls,["B"]);
  assert.equal(f.applied.at(-1).wall,'url("B")');
});
test("wallpaper writes are serialized so the latest selection is stored last",async()=>{
  const pending=deferred();
  const f=uploadFixture(async file=>file.name,data=>data==="A"?pending.promise:Promise.resolve({url:data}));
  const a=f.upload("A");
  await new Promise(resolve=>setImmediate(resolve));
  const b=f.upload("B");
  await new Promise(resolve=>setImmediate(resolve));
  assert.deepEqual(f.calls,["A"]);
  pending.resolve({url:"A"});await Promise.all([a,b]);
  assert.deepEqual(f.calls,["A","B"]);
  assert.equal(f.applied.at(-1).wall,'url("B")');
});
test("changing to a preset while upload is pending keeps the selected preset",async()=>{
  const pending=deferred();
  const f=uploadFixture(()=>pending.promise,async data=>({url:data}));
  const a=f.upload("A");
  vm.runInContext('chooseWall("preset")',f.ctx);
  pending.resolve("A");await a;
  assert.equal(f.applied.at(-1).id,"preset");
});
test("old wallpaper editor image cannot overwrite newer editor geometry",async()=>{
  const first=deferred(),second=deferred();
  const imageA={naturalWidth:10},imageB={naturalWidth:20};
  const ctx=vm.createContext({
    theme:{id:"custom",wall:'url("A")',scale:1},tokenUrl:x=>x,
    $:()=>({classList:{add(){},remove(){}}}),clampScale:x=>x,
    loadImage:url=>url==="A"?first.promise:second.promise
  });
  const a=source.indexOf("const editor =");
  vm.runInContext(source.slice(a,source.indexOf("function stageCover(",a)),ctx);
  const old=vm.runInContext("openWallEditor()",ctx);
  vm.runInContext("closeWallEditor()",ctx);
  ctx.theme.wall='url("B")';
  const fresh=vm.runInContext("openWallEditor()",ctx);
  second.resolve(imageB);await fresh;
  first.resolve(imageA);await old;
  assert.equal(vm.runInContext("editor.image.naturalWidth",ctx),20);
});

test("closed wallpaper editor cannot keep focus and returns it to opener",async()=>{
  const doc={activeElement:null};
  const origin={isConnected:true,focus(){doc.activeElement=this;}};
  const close={focus(){doc.activeElement=this;}};
  const panel={hidden:true,contains:node=>node===close,classList:{add(){},remove(){}}};
  origin.focus();
  const ctx=vm.createContext({
    theme:{id:"custom",wall:'url("fixture")',scale:1},tokenUrl:x=>x,
    document:doc,$:id=>id==="wall-editor"?panel:id==="wall-editor-close"?close:{},
    clampScale:x=>x,loadImage:async()=>({naturalWidth:10})
  });
  const a=source.indexOf("const editor =");
  vm.runInContext(source.slice(a,source.indexOf("function stageCover(",a)),ctx);
  await ctx.openWallEditor();
  assert.equal(panel.hidden,false);
  assert.equal(doc.activeElement,close);
  ctx.closeWallEditor();
  assert.equal(panel.hidden,true);
  assert.equal(doc.activeElement,origin);
  const html=fs.readFileSync(path.join(__dirname,"..","web","index.html"),"utf8");
  assert.match(html,/<div class="modal" id="wall-editor"[^>]*\bhidden\b/);
});
