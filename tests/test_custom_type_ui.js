const test=require("node:test");
const assert=require("node:assert/strict");
const fs=require("node:fs");
const path=require("node:path");
const vm=require("node:vm");
const web=path.join(__dirname,"..","web");
const data=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
test("saved custom file types appear as usable search chips",()=>{
  const chips=[],searched=[];
  const menu={querySelectorAll:()=>[],appendChild:chip=>chips.push(chip)};
  const ctx=vm.createContext({
    $:()=>null,document:{querySelector:selector=>selector===".menu"?menu:null,createElement:()=>({dataset:{},addEventListener(_type,fn){this.click=fn;}})},
    state:{types:[{id:"fixture",name:"Fixture images",masks:["*.png"]}],kind:""},
    paintKindChips(){},runSearch:()=>searched.push(ctx.state.kind)
  });
  vm.runInContext(data.slice(data.indexOf("function paintCustomChips("),data.indexOf("/* ------------------------------------------------------------ dups drawer */")),ctx);
  vm.runInContext("paintCustomChips()",ctx);
  assert.equal(chips.length,1);
  assert.equal(chips[0].textContent,"Fixture images");
  chips[0].click();
  assert.deepEqual(searched,["custom:fixture"]);
});

function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
const flush=()=>new Promise(resolve=>setImmediate(resolve));
function editorFixture(saved=[],drafts=saved){
  const cards=[],posts=[],handlers={};let renders=0;
  function card(row){
    const name={value:row.name},masks={value:(row.masks||[]).join("\n")};
    const node={dataset:{type:row.id||""},isConnected:true,querySelector:selector=>selector.includes("name")?name:masks,
      remove(){this.isConnected=false;cards.splice(cards.indexOf(this),1);},name,masks};
    cards.push(node);return node;
  }
  drafts.forEach(card);
  const host={querySelectorAll:()=>cards,querySelector:()=>null,
    insertAdjacentHTML:()=>card({name:"",masks:[]}),addEventListener:(type,fn)=>handlers["types-list:"+type]=fn};
  const get=id=>id==="types-list"?host:id==="types-add"?{addEventListener:(type,fn)=>handlers["types-add:"+type]=fn}:{addEventListener(){}};
  const ctx=vm.createContext({
    $:get,state:{types:JSON.parse(JSON.stringify(saved)),kind:""},document:{querySelectorAll:()=>cards,activeElement:null},
    api:async(_url,options)=>{const rows=JSON.parse(options.body).types,p=deferred();posts.push({rows,p});return p.promise;},
    esc:String,t:key=>key,toast(){},paintCustomChips(){},runSearch(){},paintKindChips(){}
  });
  const a=data.indexOf("let typesReady");
  vm.runInContext(data.slice(a<0?data.indexOf("function renderTypes("):a,data.indexOf("function paintCustomChips(")),ctx);
  if(a>=0)vm.runInContext("typesReady=true",ctx);
  ctx.renderTypes=()=>{renders++;for(const node of cards)node.isConnected=false;cards.length=0;ctx.state.types.forEach(card);};
  vm.runInContext(app.slice(app.indexOf('$("types-add").addEventListener'),app.indexOf("  // keys pane")),ctx);
  return {ctx,cards,posts,renders:()=>renders,save:()=>vm.runInContext("saveTypes()",ctx),
    add:()=>handlers["types-add:click"](),remove:node=>handlers["types-list:click"]({target:{closest:()=>({closest:()=>node})}})};
}
test("blurring an incomplete new custom type preserves the draft instead of submitting an empty catalog",async()=>{
  const f=editorFixture([],[{name:"New images",masks:[]}]);
  const saving=f.save();await flush();
  const n=f.posts.length;
  for(const post of f.posts)post.p.resolve({types:post.rows});
  await saving;
  assert.equal(n,0);
  assert.equal(f.cards[0].name.value,"New images");
  assert.equal(f.renders(),0);
});
test("removing a saved custom type immediately persists the remaining catalog",async()=>{
  const rows=[{id:"one",name:"One",masks:["*.png"]},{id:"two",name:"Two",masks:["*.jpg"]}];
  const f=editorFixture(rows);f.remove(f.cards[0]);await flush();
  assert.equal(f.posts.length,1);
  assert.deepEqual(f.posts[0].rows,[rows[1]]);
  f.posts[0].p.resolve({types:[rows[1]]});await flush();
  assert.equal(f.cards.length,1);
});
test("adding another custom type preserves existing unsubmitted field edits",async()=>{
  const f=editorFixture([{id:"one",name:"Old",masks:["*.png"]}],[{id:"one",name:"Edited",masks:["*.png"]}]);
  await f.add();
  assert.equal(f.cards.length,2);
  assert.equal(f.cards[0].name.value,"Edited");
});
test("late custom type save does not erase the next draft and later saves are serialized",async()=>{
  const f=editorFixture([],[{name:"First",masks:["*.png"]}]);
  const first=f.save();await flush();
  f.cards[0].name.value="Second";const second=f.save();await flush();
  const concurrent=f.posts.length;
  f.posts[0].p.resolve({types:[{id:"first",name:"First",masks:["*.png"]}]});
  await first;await flush();
  const draft=f.cards[0]?.name.value;
  f.posts[1].p.resolve({types:[{id:"first",name:"Second",masks:["*.png"]}]});
  await second;
  assert.equal(concurrent,1);
  assert.equal(draft,"Second");
  assert.equal(f.cards[0].dataset.type,"first");
});

test("temporarily blanking an existing type does not silently delete it",async()=>{
  const saved=[{id:"fixture",name:"Original",masks:["*.png"]}];
  const f=editorFixture(saved,[{id:"fixture",name:"",masks:["*.png"]}]);
  await f.save();
  assert.equal(f.posts.length,0);
  assert.deepEqual(f.ctx.state.types,saved);
  assert.equal(f.cards[0].name.value,"");
});
test("removing the active custom type switches back to all results",()=>{
  const searched=[];
  const menu={querySelectorAll:()=>[],appendChild(){}};
  const ctx=vm.createContext({
    document:{querySelector:()=>menu},
    state:{types:[],kind:"custom:removed"},paintKindChips(){},runSearch:()=>searched.push(ctx.state.kind)
  });
  vm.runInContext(data.slice(data.indexOf("function paintCustomChips("),data.indexOf("/* ------------------------------------------------------------ dups drawer */")),ctx);
  vm.runInContext("paintCustomChips()",ctx);
  assert.equal(ctx.state.kind,"");
  assert.deepEqual(searched,[""]);
});
