const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
const configured="c:\\data";
const alias="C:/Data/";
const other="D:\\Other";
function helpers(ctx){
  const a=source.indexOf("function rootPathKey(");
  if(a>=0)vm.runInContext(source.slice(a,source.indexOf("function renderRoots(",a)),ctx);
}
test("launcher does not re-add default Windows alias of a disabled saved root",async()=>{
  const posts=[];
  const ctx=vm.createContext({
    $:()=>({style:{}}),api:async url=>url==="/api/status"?{default_roots:[alias,other]}:{roots:{[configured]:{enabled:false}}},
    postJSON:async(_url,payload)=>posts.push(Array.from(payload.roots)),
    setTimeout:()=>1,clearTimeout(){},JOB_POLL_MS:100,PROGRESS_HIDE_MS:100,progressTimer:0,setupState:{ready:true,saving:false},
    t:key=>key,dateLocale:()=>"en",fmtEta:()=>"",statusLabel:k=>k
  });
  helpers(ctx);
  vm.runInContext(source.slice(source.indexOf("let hideProgressTimer"),source.indexOf('$("launcher-start").addEventListener')),ctx);
  await vm.runInContext("startIndex()",ctx);
  assert.deepEqual(posts,[[other]]);
});
function setupFixture(){
  const nodes={"setup-roots":{innerHTML:"",querySelectorAll:()=>[]},"setup-path":{value:""},"setup-state":{}};
  const ctx=vm.createContext({$:id=>nodes[id],esc:String,t:key=>key});
  helpers(ctx);
  const a=source.indexOf("const setupState");
  vm.runInContext(source.slice(a,source.indexOf('$("setup-scan").addEventListener',a)),ctx);
  const b=source.indexOf("function addSetupFolder(");
  vm.runInContext(source.slice(b,source.indexOf('$("setup-add").addEventListener',b)),ctx);
  ctx.initial={rules:{[configured]:{enabled:false}},defaults:[alias,other,"/Folder","/folder"]};
  vm.runInContext("setupState.rules=initial.rules;setupState.defaultRoots=initial.defaults;setupState.ready=true;renderSetupRoots()",ctx);
  return {ctx,nodes};
}
test("setup shows one saved Windows path with its actual selection and preserves distinct POSIX paths",()=>{
  const f=setupFixture(), html=f.nodes["setup-roots"].innerHTML;
  assert.ok(html.includes('data-root="'+configured+'">'));
  assert.ok(!html.includes('data-root="'+alias+'"'));
  assert.ok(html.includes('data-root="/Folder"'));
  assert.ok(html.includes('data-root="/folder"'));
});
test("adding a Windows alias does not create another conflicting folder row",()=>{
  const f=setupFixture();f.nodes["setup-path"].value="C:\\DATA";
  vm.runInContext("addSetupFolder()",f.ctx);
  assert.ok(!f.nodes["setup-roots"].innerHTML.includes('data-root="C:\\DATA"'));
});
