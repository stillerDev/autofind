const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const web=path.join(__dirname,"..","web");

function fixture(minimal){
  const source=fs.readFileSync(path.join(web,minimal?"minimal.js":"app.js"),"utf8");
  const nodes={},requests=[],painted=[];
  const ctx=vm.createContext({
    $:id=>nodes[id]??={},t:(key,args)=>args?.n??key,dateLocale:()=>"en-US",
    lastChange:0,renderLastUpdate(){painted.push(ctx.lastChange);},
    sizeLabel:String,setStatusPill:data=>painted.push(data.files),
    api(url){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});requests.push({url,resolve,reject});return promise;}
  });
  const a=source.indexOf("async function loadStats(");
  const marker=source.lastIndexOf("let statsRevision",a);
  const b=minimal?source.indexOf("setInterval(renderLastUpdate",a):source.indexOf("/* --------------------------------",a);
  vm.runInContext(source.slice(marker<0?a:marker,b),ctx);
  const request=()=>vm.runInContext("loadStats()",ctx);
  function reply(start,n){requests[start].resolve({files:n,last_change:n});if(!minimal)requests[start+1].resolve({});}
  return {ctx,nodes,requests,painted,request,reply,count:()=>minimal?nodes.status?.textContent:nodes["s-files"]?.textContent};
}
for(const minimal of [false,true]){
  const label=minimal?"minimal":"classic",step=minimal?1:2;
  test(label+" late initial stats cannot replace the post-index file count",async()=>{
    const f=fixture(minimal),old=f.request(),fresh=f.request();
    f.reply(step,12);await fresh;
    f.reply(0,1);await old;
    assert.equal(String(f.count()),"12");
    assert.deepEqual(f.painted,[12]);
  });
  test(label+" late failed stats cannot hide a successful newer status",async()=>{
    const f=fixture(minimal),old=f.request(),fresh=f.request();
    f.reply(step,12);await fresh;
    f.requests[0].reject(Error("late offline"));
    if(!minimal)f.requests[1].resolve({});
    await old;
    assert.notEqual(f.nodes[minimal?"status":"status-text"]?.textContent,minimal?"minimal.status.indexUnavailable":"status.down");
  });
}
