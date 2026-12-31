const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app.js"),"utf8");

function fixture(){
  const nodes={"regex-live":{innerHTML:"",textContent:""},"regex-builder":{hidden:false},"regex-open":{setAttribute(){}}};
  const timers=[],requests=[];
  const ctx=vm.createContext({
    $:id=>nodes[id],setTimeout:fn=>{timers.push(fn);return timers.length;},clearTimeout(){},
    ui:(k,args)=>args?.n===undefined?k:k+args.n,esc:String,paintRegexSample(){},
    api(url){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});requests.push({url,resolve,reject});return promise;}
  });
  const a=source.indexOf("let regexTimer =");
  vm.runInContext(source.slice(a,source.indexOf("function paintRegexSample(",a)),ctx);
  const b=source.indexOf("function openRegexBuilder(");
  vm.runInContext(source.slice(b,source.indexOf("/* --------------------------------",b)),ctx);
  const q=source.indexOf("function quoteFilterValue(");
  vm.runInContext(source.slice(q,source.indexOf("function querySegments(",q)),ctx);
  return {ctx,nodes,requests,timers,search(pattern){ctx.pattern=pattern;vm.runInContext("liveRegexSearch(pattern)",ctx);}};
}
test("a slow regex search cannot replace newer matches",async()=>{
  const f=fixture();f.search("old");const old=f.timers.shift()();
  f.search("new");const next=f.timers.shift()();
  f.requests[1].resolve({total:1,hits:[{file_id:2,name:"new match"}]});await next;
  f.requests[0].resolve({total:1,hits:[{file_id:1,name:"old match"}]});await old;
  assert.match(f.nodes["regex-live"].innerHTML,/new match/);
  assert.doesNotMatch(f.nodes["regex-live"].innerHTML,/old match/);
});
test("clearing or closing the regex builder invalidates earlier response",async()=>{
  const f=fixture();f.search("old");const old=f.timers.shift()();
  f.search("");f.requests[0].resolve({total:1,hits:[{file_id:1,name:"stale"}]});await old;
  assert.doesNotMatch(f.nodes["regex-live"].innerHTML,/stale/);
  f.search("another");const pending=f.timers.shift()();
  vm.runInContext("openRegexBuilder(false)",f.ctx);
  f.requests[1].resolve({total:1,hits:[{file_id:2,name:"closed"}]});await pending;
  assert.doesNotMatch(f.nodes["regex-live"].innerHTML,/closed/);
});
test("live regex search preserves literal quote and backslash in the submitted query",async()=>{
  const f=fixture();f.search('a"b\\d+');const pending=f.timers.shift()();
  const url=new URL("http://fixture"+f.requests[0].url);
  assert.equal(url.searchParams.get("q"), 're:"a\\"b\\\\d+"');
  f.requests[0].resolve({total:0});await pending;
});
