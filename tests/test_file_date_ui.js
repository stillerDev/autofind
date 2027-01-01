const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");
test("classic file dates display epoch as a real date, not missing metadata",()=>{
  const ctx=vm.createContext({});
  vm.runInContext(source.slice(source.indexOf("function fmtDate("),source.indexOf("const KIND_LABEL")),ctx);
  const expected=new Date(0).toLocaleDateString(undefined,{day:"numeric",month:"short",year:"numeric"});
  assert.equal(ctx.fmtDate(0),expected);
  assert.equal(ctx.fmtDate(null),"");
  assert.equal(ctx.fmtDate(undefined),"");
});
