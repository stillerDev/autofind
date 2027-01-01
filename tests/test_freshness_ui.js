const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  const req=[], badge={hidden:true,classList:{toggle(name,value){badge[name]=value;}}};
  const ctx=vm.createContext({
    $:()=>badge, ui:(key,args)=>args?.age??key, fmtAge:String,
    api(url){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});req.push({url,resolve,reject});return promise;}
  });
  const a=source.indexOf("async function refreshFreshness(");
  const marker=source.lastIndexOf("let freshnessRevision",a);
  const b=source.indexOf("/* -------------------------- 22/23",a);
  vm.runInContext(source.slice(marker<0?a:marker,b),ctx);
  const poll=()=>vm.runInContext("refreshFreshness()",ctx);
  const reply=(start,running,age)=>{req[start].resolve({running});req[start+1].resolve({last_index_age_s:age});};
  return {req,badge,poll,reply};
}

test("late watcher freshness poll cannot replace the newer on and age display",async()=>{
  const f=fixture(),old=f.poll(),fresh=f.poll();
  f.reply(2,true,2);await fresh;
  f.reply(0,false,600);await old;
  assert.equal(f.badge.on,true);
  assert.match(f.badge.textContent,/fresh\.watching.*2$/);
});

test("late failed watcher freshness poll cannot hide a successful newer status",async()=>{
  const f=fixture(),old=f.poll(),fresh=f.poll();
  f.reply(2,true,2);await fresh;
  f.req[0].reject(Error("late offline"));f.req[1].resolve({});await old;
  assert.equal(f.badge.hidden,false);
});

test("a current failed poll still hides the unavailable status",async()=>{
  const f=fixture(),first=f.poll();
  f.reply(0,true,2);await first;
  const second=f.poll();
  f.req[2].reject(Error("offline"));f.req[3].resolve({});await second;
  assert.equal(f.badge.hidden,true);
});
