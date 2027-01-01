const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-filters.js"),"utf8");

function fixture(local){
  let resolve;
  const pending=new Promise(ok=>{resolve=ok;});
  let now=100000;
  const ctx=vm.createContext({
    state:{queryLog:local},$(){return null;},HISTORY_LIMIT:40,
    Date:{now:()=>now},storageGet:()=>[],storageSet(){},api:()=>pending,
  });
  vm.runInContext(source.slice(source.indexOf("const HISTORY_KEY ="),source.indexOf("/* ------------------------------------------- 14:")),ctx);
  return {ctx,resolve,load:()=>vm.runInContext("loadServerHistory()",ctx),record(query,count,at){now=at;ctx.recordHistory(query,count);}};
}

test("late server history cannot place a newly recorded search below older rows",async()=>{
  const f=fixture([{query:"old",time:1000,count:1}]),pending=f.load();
  f.record("new",7,100000);
  f.resolve({history:[{query:"server",at:50,uses:2},{query:"old",at:1,uses:1}]});
  await pending;
  assert.deepEqual(Array.from(f.ctx.state.queryLog,x=>x.query),["new","server","old"]);
  assert.equal(f.ctx.state.queryLog[0].count,7);
});

test("merged history uses latest local execution metadata instead of older duplicate",async()=>{
  const f=fixture([
    {query:"report",time:90000,count:9,opened:"new.txt"},
    {query:"other",time:80000,count:2},
    {query:"report",time:1000,count:1,opened:"old.txt"},
  ]),pending=f.load();
  f.resolve({history:[{query:"other",at:80,uses:1},{query:"report",at:60,uses:3}]});
  await pending;
  const row=f.ctx.state.queryLog[0];
  assert.equal(row.query,"report");
  assert.equal(row.time,90000);
  assert.equal(row.count,9);
  assert.equal(row.opened,"new.txt");
  assert.equal(row.uses,3);
});
