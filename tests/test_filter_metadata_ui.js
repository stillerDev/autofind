const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const filters=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
const user=fs.readFileSync(path.join(web,"app-user-data.js"),"utf8");
function deferred(){let resolve,reject;const promise=new Promise((ok,fail)=>{resolve=ok;reject=fail;});return {promise,resolve,reject};}
test("a populated filter picker rebuilds after new collection options arrive",()=>{
  const menu={children:[{}],innerHTML:"old options"};
  const select={options:[{value:"",textContent:"Any"},{value:"new",textContent:"New collection"}],value:"new"};
  const label={textContent:"old"};
  const ctx=vm.createContext({
    $:()=>({querySelectorAll:()=>[{querySelector:s=>({"select":select,".filter-menu":menu,".filter-picker-value":label})[s]}]}),
    esc:String
  });
  vm.runInContext(filters.slice(filters.indexOf("function populateFilterMenus("),filters.indexOf("function applyFilters(")),ctx);
  vm.runInContext("populateFilterMenus()",ctx);
  assert.match(menu.innerHTML,/New collection/);
  assert.equal(label.textContent,"New collection");
});
function metaFixture(api){
  const ctx=vm.createContext({state:{metaTags:[],metaCollections:[]},api,syncFilterMetadata(){},renderCollectionTargets(){}});
  const start=user.indexOf("async function loadMeta(");
  const added=user.indexOf("let metaRevisions");
  vm.runInContext(user.slice(added>=0?added:start,user.indexOf("function paintPersonal(",start)),ctx);
  return ctx;
}
test("late old metadata responses cannot overwrite newer tags or collections",async()=>{
  const a=deferred(),b=deferred(),c=deferred(),d=deferred();
  const replies=[a,b,c,d];let i=0;
  const ctx=metaFixture(()=>replies[i++].promise);
  const old=vm.runInContext("loadMeta(true)",ctx);
  const fresh=vm.runInContext("loadMeta(true)",ctx);
  c.resolve({tags:["new"]});d.resolve({collections:[{name:"new"}]});await fresh;
  a.resolve({tags:["old"]});b.resolve({collections:[{name:"old"}]});await old;
  assert.equal(ctx.state.metaTags[0],"new");
  assert.equal(ctx.state.metaCollections[0].name,"new");
});
test("failed collection reload does not discard successful tag refresh",async()=>{
  const ctx=metaFixture(async url=>{
    if(url.endsWith("/collections")) throw Error("offline");
    return {tags:["new"]};
  });
  ctx.state.metaCollections=[{name:"existing"}];
  await vm.runInContext("loadMeta(true)",ctx);
  assert.equal(ctx.state.metaTags[0],"new");
  assert.equal(ctx.state.metaCollections[0].name,"existing");
});


test("actual tag API objects become selectable names in filter datalist and query completion",async()=>{
  const ctx=metaFixture(async url=>url.endsWith("/tags")
    ?{tags:[{tag:"Work project",count:3},{tag:"Home",count:1}]}
    :{collections:[{id:2,name:"Archive"}]});
  await vm.runInContext("loadMeta(true)",ctx);
  const datalist={innerHTML:""};
  ctx.$=id=>id==="filter-tag-list"?datalist:null;
  ctx.esc=String;
  const start=filters.indexOf("const SIZE_UNITS");
  vm.runInContext(filters.slice(start,filters.indexOf("function applyFilters(",start)),ctx);
  vm.runInContext("syncFilterMetadata()",ctx);
  assert.match(datalist.innerHTML,/value="Work project"/);
  assert.doesNotMatch(datalist.innerHTML,/\[object Object\]/);
  const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
  ctx.ui=String;
  vm.runInContext(app.slice(app.indexOf("const FILTER_TOKEN_RE"),app.indexOf("const MONTH_NUMBERS")),ctx);
  assert.deepEqual(Array.from(vm.runInContext('tokenValues("tag")',ctx)),["Work project","Home"]);
  assert.deepEqual(Array.from(vm.runInContext('tokenCompletions("tag:wo")',ctx),item=>item.value),['tag:"Work project"']);
  assert.equal(ctx.state.metaCollections[0].name,"Archive");
});

test("language repaint restores actual selected filter and size unit labels",()=>{
  // applyStaticText has just reset the data-i18n labels to generic defaults.
  const unit={value:"gb"},unitLabel={textContent:"MB"};
  const select={value:"pdf",options:[{value:"",textContent:"Any"},{value:"pdf",textContent:"PDF"}]};
  const typeLabel={textContent:"Any"},menu={innerHTML:""};
  const fields={
    "[data-picker]":[{querySelector:s=>({"select":select,".filter-menu":menu,".filter-picker-value":typeLabel})[s]}],
    ".unit-picker":[{querySelector:s=>({"input[type=hidden]":unit,".unit-value":unitLabel})[s]}],
  };
  const ctx=vm.createContext({
    $:id=>id==="filter-builder"?{querySelectorAll:s=>fields[s]||[]}:null,
    state:{sort:"best"},esc:String,t:key=>key==="unit.gb"?"GB":key,
  });
  const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
  vm.runInContext(filters.slice(filters.indexOf("function populateFilterMenus("),filters.indexOf("function syncFilterMetadata(")),ctx);
  vm.runInContext(app.slice(app.indexOf("function paintDynamicLabels("),app.indexOf("function updateActionButtons(")),ctx);
  ctx.paintDynamicLabels();
  assert.equal(unitLabel.textContent,"GB");
  assert.equal(typeLabel.textContent,"PDF");
  assert.equal(unit.value,"gb");
  assert.equal(select.value,"pdf");
});
