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


function settingsAuditFixture(){
  const nodes={settings:{classList:{toggle(){}}},about:{innerHTML:""},"audit-breakdown":{innerHTML:""}};
  const requests=[];
  const ctx=vm.createContext({
    $:id=>nodes[id],t:key=>key,esc:String,fmtSize:String,
    api:url=>{const wait=deferred();requests.push({url,...wait});return wait.promise;},
    loadStats:async()=>({}),loadCompareAvailability(){},renderTelemetryBadge(){},
    renderPortableBadge(){},loadExclusions(){}
  });
  const a=source.indexOf("function renderAuditBreakdown(");
  vm.runInContext(source.slice(a,source.indexOf("let diagnosticsRevision")),ctx);
  const settings=fs.readFileSync(path.join(__dirname,"..","web","app-settings.js"),"utf8");
  const b=settings.indexOf("function setSettings(");
  const revision=settings.lastIndexOf("let auditRevision",b);
  vm.runInContext(settings.slice(revision>=0?revision:b,settings.indexOf("function paintLang(",b)),ctx);
  return {ctx,nodes,requests};
}
function audit(files){
  return {db:"synthetic",total_bytes:0,files,chunks:1,images:1,vectors:1,
    personal:{pins:0,saved:0,aliases:0,tags:0,collections:0},sensitive:{enabled:false}};
}
const settle=()=>new Promise(resolve=>setImmediate(resolve));

test("opening settings uses one audit snapshot for both count panels",async()=>{
  const f=settingsAuditFixture();
  vm.runInContext("setSettings(true)",f.ctx);await settle();
  const calls=f.requests.length;
  for(let i=0;i<calls;i++)f.requests[i].resolve(audit(i===0?12:99));
  await settle();
  assert.equal(calls,1);
  assert.match(f.nodes.about.innerHTML,/audit.files<\/dt><dd>12<\/dd>/);
  assert.match(f.nodes["audit-breakdown"].innerHTML,/<b>12<\/b>/);
});
test("a previous settings opening cannot repaint current audit counts",async()=>{
  const f=settingsAuditFixture();
  vm.runInContext("setSettings(true)",f.ctx);await settle();
  const count=f.requests.length;
  vm.runInContext("setSettings(false); setSettings(true)",f.ctx);await settle();
  for(const req of f.requests.slice(count))req.resolve(audit(12));
  await settle();
  for(const req of f.requests.slice(0,count))req.resolve(audit(99));
  await settle();
  assert.match(f.nodes.about.innerHTML,/audit.files<\/dt><dd>12<\/dd>/);
  assert.match(f.nodes["audit-breakdown"].innerHTML,/<b>12<\/b>/);
});


test("current audit failure leaves previous About values and reports error in breakdown",async()=>{
  const f=settingsAuditFixture();
  vm.runInContext("setSettings(true)",f.ctx);await settle();
  f.requests[0].resolve(audit(12));await settle();
  vm.runInContext("setSettings(false); setSettings(true)",f.ctx);await settle();
  f.requests[1].reject(Error("audit unavailable"));await settle();
  assert.match(f.nodes.about.innerHTML,/audit.files<\/dt><dd>12<\/dd>/);
  assert.match(f.nodes["audit-breakdown"].innerHTML,/audit unavailable/);
});
