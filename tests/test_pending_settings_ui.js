const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","minimal-screens.js"),"utf8");
function fixture(state){
  const posts=[],handlers={};
  const rootList={querySelectorAll:()=>[{dataset:{root:"custom"},checked:false}]};
  const exclusions={value:""};
  const ctx=vm.createContext({
    screenState:{rules:{custom:{enabled:true,max_file_mb:5}},...state},
    $:id=>id==="scr-roots"?Object.assign(rootList,{addEventListener(type,fn){handlers[id+":"+type]=fn;}}):Object.assign(exclusions,{addEventListener(type,fn){handlers[id+":"+type]=fn;}}),
    t:key=>key,postJSON:async(url,payload)=>{posts.push({url,payload:JSON.parse(JSON.stringify(payload))});}
  });
  const a=source.indexOf("async function savePending(");
  vm.runInContext(source.slice(a,source.indexOf('$("scr-watch").addEventListener',a)),ctx);
  return {ctx,posts,exclusions,handlers};
}
test("Save never overwrites unknown unloaded lists with blank content",async()=>{
  const f=fixture({rootsReady:false,exclusionsReady:false,rootsDirty:false,exclusionsDirty:false});
  await vm.runInContext("savePending()",f.ctx);
  assert.deepEqual(f.posts,[]);
});
test("editing only known exclusions writes that list and not unchanged roots",async()=>{
  const f=fixture({rootsReady:false,exclusionsReady:true,rootsDirty:false,exclusionsDirty:true});
  f.exclusions.value="tmp\ncache";
  await vm.runInContext("savePending()",f.ctx);
  assert.deepEqual(f.posts,[{url:"/api/exclusions",payload:{exclusions:["tmp","cache"]}}]);
});
test("editing root toggles preserves root rule fields and does not clear failed exclusion load",async()=>{
  const f=fixture({rootsReady:true,exclusionsReady:false,rootsDirty:true,exclusionsDirty:false});
  await vm.runInContext("savePending()",f.ctx);
  assert.deepEqual(f.posts,[{url:"/api/rules",payload:{roots:{custom:{enabled:false,exclusions:[],excluded_dirs:[],max_file_mb:5}}}}]);
});
test("a dirty field without a confirmed load cannot be written",async()=>{
  const f=fixture({rootsReady:true,exclusionsReady:false,rootsDirty:true,exclusionsDirty:true});
  await assert.rejects(vm.runInContext("savePending()",f.ctx),/minimal.note.settingsUnavailable/);
  assert.deepEqual(f.posts,[]);
});

test("actual form change handlers mark only editable known fields dirty",async()=>{
  const f=fixture({rootsReady:true,exclusionsReady:false,rootsDirty:false,exclusionsDirty:false});
  f.handlers["scr-roots:change"]();
  f.handlers["scr-exclusions:input"]();
  await vm.runInContext("savePending()",f.ctx);
  assert.equal(f.posts.length,1);
  assert.equal(f.posts[0].url,"/api/rules");
});
