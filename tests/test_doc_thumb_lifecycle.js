const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-search.js"),"utf8");

function host(id){return {isConnected:true,dataset:{textId:String(id),textVersion:"fixture"},classList:{contains:()=>false},innerHTML:""};}

function fixture(){
  const hosts=[host(1),host(2),host(3)],requests=[];
  let release;
  const first=new Promise(ok=>{release=ok;});
  const ctx=vm.createContext({
    document:{querySelectorAll:()=>hosts},
    state:{query:"alpha"},
    api(url){requests.push(url);return requests.length===1?first:Promise.resolve({text:"alpha beta"});},
    highlight:(lines,q)=>q+"|"+lines,
  });
  vm.runInContext(source.slice(source.indexOf("const TEXT_CACHE ="),source.indexOf("function kindBadges(")),ctx);
  return {ctx,hosts,requests,release,hydrate:()=>vm.runInContext("hydrateDocThumbs()",ctx)};
}

test("replaced card grid stops requesting and painting detached document thumbnails",async()=>{
  const f=fixture(),pending=f.hydrate();
  assert.equal(f.requests.length,1);
  f.hosts.forEach(node=>{node.isConnected=false;});
  f.release({text:"alpha beta"});
  await pending;
  assert.equal(f.requests.length,1);
  assert.deepEqual(f.hosts.map(node=>node.innerHTML),["","",""]);
});

test("thumbnail hydration keeps the query that belongs to the rendered card",async()=>{
  const f=fixture(),pending=f.hydrate();
  f.ctx.state.query="beta";
  f.release({text:"alpha beta"});
  await pending;
  assert.deepEqual(f.hosts.map(node=>node.innerHTML),["alpha|alpha beta","alpha|alpha beta","alpha|alpha beta"]);
});

test("overlapping hydration passes do not fetch an already owned card twice",async()=>{
  const hosts=[host(1),host(2)],requests=[];
  const ctx=vm.createContext({
    document:{querySelectorAll:()=>hosts.filter(node=>!node.dataset.hydrated)},
    state:{query:"alpha"},highlight:lines=>lines,
    api(url){let resolve;const promise=new Promise(ok=>{resolve=ok;});requests.push({url,resolve});return promise;},
  });
  vm.runInContext(source.slice(source.indexOf("const TEXT_CACHE ="),source.indexOf("function kindBadges(")),ctx);
  const a=ctx.hydrateDocThumbs(),b=ctx.hydrateDocThumbs();
  assert.equal(requests.length,2);
  requests[0].resolve({text:"alpha"});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,2);
  requests[1].resolve({text:"alpha"});
  await Promise.all([a,b]);
});
