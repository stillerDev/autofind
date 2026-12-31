const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source=fs.readFileSync(path.join(__dirname,"..","web","app-user-data.js"),"utf8");
function deferred(){let resolve;const promise=new Promise(ok=>{resolve=ok;});return {promise,resolve};}
function fixture(api){
  const nodes={},toasts=[],calls=[];
  const ctx=vm.createContext({
    $:id=>nodes[id]??={hidden:false,style:{},addEventListener(){},focus(){}},
    state:{metaTags:[],metaCollections:[],hits:[{file_id:1},{file_id:2}],query:"search"},
    document:{querySelector:()=>null},esc:String,
    api:(url,opts)=>{calls.push(JSON.parse(opts.body));return api(url,opts);},
    loadMeta:async()=>{},t:(key,args)=>({key,args}),toast:x=>toasts.push(x),renderResults(){}
  });
  vm.runInContext(source.slice(source.indexOf("let annotateIds =")),ctx);
  const open=(id,mode="tag")=>vm.runInContext("openAnnotate("+JSON.stringify(mode)+",["+id+"])",ctx);
  return {ctx,nodes,toasts,calls,open};
}
test("creating a collection cannot add a newly selected file instead of the original target",async()=>{
  const pending=deferred();let n=0;
  const f=fixture(()=>n++ ? Promise.resolve({}) : pending.promise);
  f.open(1,"collection");
  const add=vm.runInContext('submitAnnotate("collection","new collection")',f.ctx);
  f.open(2,"collection");
  pending.resolve({id:42});await add;
  assert.deepEqual(f.calls[1].ids,[1]);
  assert.equal(f.nodes.annotate.hidden,false);
});
test("closing tag popover while request is pending does not lose successful card update or count",async()=>{
  const pending=deferred();const f=fixture(()=>pending.promise);
  f.open(1);
  const add=vm.runInContext('submitAnnotate("tag","one")',f.ctx);
  vm.runInContext("closeAnnotate()",f.ctx);
  pending.resolve({});await add;
  assert.deepEqual(Array.from(f.ctx.state.hits[0].tags||[]),["one"]);
  assert.equal(f.toasts[0].args.n,1);
});
test("late tag completion neither tags the next selected card locally nor closes its popover",async()=>{
  const pending=deferred();const f=fixture(()=>pending.promise);
  f.open(1);const add=vm.runInContext('submitAnnotate("tag","one")',f.ctx);
  f.open(2);
  pending.resolve({});await add;
  assert.deepEqual(Array.from(f.ctx.state.hits[0].tags||[]),["one"]);
  assert.deepEqual(Array.from(f.ctx.state.hits[1].tags||[]),[]);
  assert.equal(f.nodes.annotate.hidden,false);
});

test("typing a numeric collection name cannot add the file to an unrelated collection ID",async()=>{
  const f=fixture(()=>Promise.resolve({id:99}));
  f.ctx.state.metaCollections=[{id:42,name:"Unrelated"}];
  f.open(1,"collection");
  await vm.runInContext('submitAnnotate("collection","42")',f.ctx);
  assert.deepEqual(f.calls,[{action:"create",name:"42"},{action:"add",id:99,ids:[1]}]);
});
test("selecting an existing collection chip uses its explicit numeric ID without creating a name",async()=>{
  const f=fixture(()=>Promise.resolve({}));
  f.ctx.state.metaCollections=[{id:42,name:"Existing"}];
  f.open(1,"collection");
  await vm.runInContext('submitAnnotate("collection-id","42")',f.ctx);
  assert.deepEqual(f.calls,[{action:"add",id:42,ids:[1]}]);
});

test("confirmed duplicate tag with different case does not create a second result chip",async()=>{
  const f=fixture(()=>Promise.resolve({tag:"work"}));
  f.ctx.state.hits[0].tags=["Work"];
  f.open(1);
  await vm.runInContext('submitAnnotate("tag","work")',f.ctx);
  assert.deepEqual(Array.from(f.ctx.state.hits[0].tags),["Work"]);
});
test("local tag chip and success label use the normalized value returned by the backend",async()=>{
  const f=fixture(()=>Promise.resolve({tag:"my tag"}));
  f.open(1);
  await vm.runInContext('submitAnnotate("tag","my   tag")',f.ctx);
  assert.deepEqual(Array.from(f.ctx.state.hits[0].tags),["my tag"]);
  assert.equal(f.toasts[0].args.tag,"my tag");
});


test("applying existing tag chip preserves a literal quote in its actual name",async()=>{
  const name='Client "review"';
  const f=fixture((_url,opts)=>Promise.resolve({tag:JSON.parse(opts.body).tag}));
  f.ctx.state.metaTags=[name];
  f.open(1);
  f.ctx.name=name;
  await vm.runInContext('submitAnnotate("tag",name)',f.ctx);
  assert.deepEqual(f.calls,[{tag:name,ids:[1],on:true}]);
  assert.deepEqual(Array.from(f.ctx.state.hits[0].tags),[name]);
});
test("typing a quoted collection name creates that exact name, not another existing collection",async()=>{
  const name='Project "A"';
  const f=fixture((_url,opts)=>Promise.resolve({id:JSON.parse(opts.body).name===name?99:42}));
  f.ctx.state.metaCollections=[{id:42,name:"Project A"},{id:99,name}];
  f.open(1,"collection");
  f.ctx.name=name;
  await vm.runInContext('submitAnnotate("collection",name)',f.ctx);
  assert.deepEqual(f.calls,[{action:"create",name},{action:"add",id:99,ids:[1]}]);
});
