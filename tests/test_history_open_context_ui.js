const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const filters=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
const user=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");
function deferred(){let resolve;const promise=new Promise(ok=>{resolve=ok;});return {promise,resolve};}
function fixture(api){
  const ctx=vm.createContext({
    $:()=>null,state:{queryLog:[],query:"first",hits:[{file_id:7,name:"seven.txt"}]},api,
    storageGet:()=>[],storageSet(){},HISTORY_LIMIT:20,hideHoverPreview(){},t:k=>k,toast(){}
  });
  vm.runInContext(filters.slice(filters.indexOf('const HISTORY_KEY ='),filters.indexOf("/* Context the server cannot know")),ctx);
  vm.runInContext(user.slice(user.indexOf("async function openFile("),user.indexOf("function openConfirm(")),ctx);
  vm.runInContext('recordHistory("first",1)',ctx);
  return ctx;
}
test("opening a result via DOM string ID records the opened filename",async()=>{
  const ctx=fixture(()=>Promise.resolve({}));
  await vm.runInContext('openFile("7",false)',ctx);
  assert.equal(ctx.state.queryLog[0].opened,"seven.txt");
});
test("late result open records the query that supplied the file, not the new search",async()=>{
  const pending=deferred();
  const ctx=fixture(()=>pending.promise);
  const old=vm.runInContext("openFile(7,false)",ctx);
  ctx.state.query="second";
  vm.runInContext('recordHistory("second",1)',ctx);
  pending.resolve({});
  await old;
  assert.equal(ctx.state.queryLog[0].opened,"");
  assert.equal(ctx.state.queryLog[1].opened,"seven.txt");
});
test("opening a result after its history was removed does not annotate another row",async()=>{
  const pending=deferred();
  const ctx=fixture(()=>pending.promise);
  const old=vm.runInContext("openFile(7,false)",ctx);
  vm.runInContext('clearHistory(); recordHistory("new",1)',ctx);
  pending.resolve({});
  await old;
  assert.equal(ctx.state.queryLog[0].opened,"");
});
