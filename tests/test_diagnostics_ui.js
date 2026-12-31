const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const test=require("node:test"),assert=require("node:assert/strict");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function deferred(){
  let resolve,reject;
  const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});
  return {promise,resolve,reject};
}
function fixture(){
  const output={hidden:true,textContent:""},requests=[];
  const ctx=vm.createContext({
    $:id=>id==="diag-output"?output:null,ui:key=>key,
    api:url=>{const wait=deferred();requests.push({url,...wait});return wait.promise;}
  });
  const a=source.indexOf("async function showSelfTest(");
  const added=source.lastIndexOf("let diagnosticsRevision",a);
  vm.runInContext(source.slice(added>=0?added:a,source.indexOf("function renderTelemetryBadge(",a)),ctx);
  return {ctx,output,requests};
}
test("a slow self-test cannot replace a newer log response",async()=>{
  const f=fixture();
  const old=vm.runInContext("showSelfTest()",f.ctx);
  const fresh=vm.runInContext("showLog()",f.ctx);
  f.requests[1].resolve({lines:["new log"]});await fresh;
  f.requests[0].resolve({status:"old test"});await old;
  assert.equal(f.output.textContent,"new log");
});
test("an older log failure cannot replace a more recent successful self-test",async()=>{
  const f=fixture();
  const old=vm.runInContext("showLog()",f.ctx);
  const fresh=vm.runInContext("showSelfTest()",f.ctx);
  f.requests[1].resolve({status:"new test"});await fresh;
  f.requests[0].reject(Error("old request failed"));await old;
  assert.match(f.output.textContent,/new test/);
});
test("a current diagnostic failure remains visible",async()=>{
  const f=fixture();
  const current=vm.runInContext("showLog()",f.ctx);
  assert.equal(f.output.hidden,false);
  assert.equal(f.output.textContent,"logs.running");
  f.requests[0].reject(Error("current request failed"));await current;
  assert.equal(f.output.textContent,"current request failed");
});
