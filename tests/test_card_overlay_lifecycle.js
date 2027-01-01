const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs"),path=require("node:path"),vm=require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-search.js"),"utf8");
const boxes={width:10,height:10,boxes:[{x:0,y:0,w:1,h:1}]};
function holder(id){return {isConnected:true,dataset:{q:"invoice"},innerHTML:"",closest:()=>({dataset:{file:String(id)}})};}
function fixture(){
  const nodes=[holder(1),holder(2)],requests=[];
  const ctx=vm.createContext({
    document:{querySelectorAll:()=>nodes},
    api(url){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});requests.push({url,resolve,reject});return promise;}
  });
  vm.runInContext(source.slice(source.indexOf("async function paintOcrBoxes(")),ctx);
  return {nodes,requests,paint:()=>vm.runInContext("paintOcrBoxes()",ctx)};
}
const flush=()=>new Promise(resolve=>setImmediate(resolve));

test("an obsolete image grid cannot request or paint remaining old OCR overlays",async()=>{
  const f=fixture(),pending=f.paint();
  f.nodes.forEach(node=>node.isConnected=false);
  f.requests[0].resolve(boxes);await flush();
  assert.equal(f.requests.length,1);
  assert.equal(f.nodes[0].innerHTML,"");
  await pending;
});

test("appending results requests only the new image overlay, not old success or empty response",async()=>{
  const f=fixture(),first=f.paint();
  f.requests[0].resolve(boxes);await flush();
  f.requests[1].resolve({width:10,height:10,boxes:[]});await first;
  f.nodes.push(holder(3));
  const next=f.paint();
  assert.match(f.requests[2].url,/id=3&/);
  f.requests[2].resolve(boxes);await next;
  assert.equal(f.requests.length,3);
});

test("overlapping overlay passes do not repeat pending card queries but a failed one may retry",async()=>{
  const f=fixture(),first=f.paint(),second=f.paint();
  assert.match(f.requests[0].url,/id=1&/);
  assert.match(f.requests[1].url,/id=2&/);
  f.requests[0].reject(Error("temporary"));await flush();
  assert.equal(f.requests.length,2);
  f.requests[1].resolve(boxes);
  await Promise.all([first,second]);
  const retry=f.paint();
  assert.match(f.requests[2].url,/id=1&/);
  f.requests[2].resolve(boxes);await retry;
  assert.equal(f.requests.length,3);
});
