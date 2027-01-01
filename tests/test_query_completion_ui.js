const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
const filters=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
function helpers(){
  const ctx=vm.createContext({
    state:{folder:"C:\\Program Files\\",metaTags:["work project"],metaCollections:[]},
    recentQueries:()=>[],ui:k=>k
  });
  vm.runInContext(app.slice(app.indexOf("const FILTER_TOKEN_RE"),app.indexOf("const MONTH_NUMBERS")),ctx);
  return ctx;
}
test("folder completion quotes spaces and escapes the trailing Windows separator",()=>{
  const ctx=helpers();
  const options=vm.runInContext('tokenCompletions("report in:")',ctx);
  const slash=String.fromCharCode(92);
  assert.equal(options[0].value,'in:"C:'+slash+slash+'Program Files'+slash+slash+'"');
});
test("quoted partial paths containing a space still offer folder suggestions",()=>{
  const ctx=helpers();
  ctx.query='report in:"C:\\Program F';
  assert.ok(vm.runInContext("tokenCompletions(query).some(option => option.value.startsWith(\"in:\"))",ctx));
});
test("autocomplete replaces only the token under caret instead of the final query word",()=>{
  const ctx=helpers();
  ctx.query="report ext:p trailing";
  const options=vm.runInContext('tokenCompletions(query,12)',ctx);
  assert.equal(options[0].value,"ext:py");
  assert.equal(options[0].start,7);
  assert.equal(options[0].end,12);
});
function suggestFixture(){
  const input={value:"old",selectionStart:3,focus(){},setSelectionRange(a,b){this.selection=[a,b];}};
  const box={hidden:true,innerHTML:""};
  const ctx=vm.createContext({
    $:id=>id==="q"?input:box, state:{},t:k=>k,esc:String,runSearch(){},
    tokenCompletions:text=>text==="old"?[{value:"one"},{value:"two"},{value:"three"}]:[{value:"new"}],
    recentQueries:()=>[]
  });
  vm.runInContext(filters.slice(filters.indexOf("let suggestIndex =")),ctx);
  return {ctx,input,box};
}
test("first ArrowUp chooses last suggestion, not second-to-last",()=>{
  const f=suggestFixture();
  vm.runInContext("moveSuggest(-1)",f.ctx);
  assert.equal(vm.runInContext("suggestIndex",f.ctx),2);
});
test("typing a new query resets stale highlighted suggestion",()=>{
  const f=suggestFixture();
  vm.runInContext("moveSuggest(1);moveSuggest(1)",f.ctx);
  f.input.value="new";f.input.selectionStart=3;
  vm.runInContext("paintSuggest()",f.ctx);
  assert.equal(vm.runInContext("suggestIndex",f.ctx),-1);
});
test("applying a token in the middle keeps caret immediately after it",()=>{
  const f=suggestFixture();f.input.value="report ext:p trailing";
  vm.runInContext('applySuggestion({start:7,end:12,value:"ext:py"})',f.ctx);
  assert.equal(f.input.value,"report ext:py trailing");
  assert.deepEqual(f.input.selection,[13,13]);
});

test("Enter activates the visibly highlighted suggestion even when saved metadata changes",()=>{
  const f=suggestFixture();
  let keydown;
  f.input.addEventListener=(_,fn)=>{keydown=fn;};
  f.ctx.q=f.input;
  const a=app.indexOf('q.addEventListener("keydown"');
  vm.runInContext(app.slice(a,app.indexOf('q.addEventListener("click"',a)),f.ctx);
  f.ctx.tokenCompletions=()=>[];
  f.ctx.state.personal={saved:[{query:"old visible"},{query:"old other"}]};
  vm.runInContext("moveSuggest(1)",f.ctx);
  assert.match(f.box.innerHTML,/old visible/);
  // A background metadata refresh changes order while the dropdown is open.
  f.ctx.state.personal={saved:[{query:"old new first"},{query:"old visible"}]};
  keydown({key:"Enter",preventDefault(){}});
  assert.equal(f.input.value,"old visible");
});

test("Enter does not activate a stale suggestion after input changes without repaint",()=>{
  const f=suggestFixture();
  let keydown;
  f.input.addEventListener=(_,fn)=>{keydown=fn;};
  f.ctx.q=f.input;
  const a=app.indexOf('q.addEventListener("keydown"');
  vm.runInContext(app.slice(a,app.indexOf('q.addEventListener("click"',a)),f.ctx);
  vm.runInContext("moveSuggest(1)",f.ctx);
  f.input.value="new";
  keydown({key:"Enter",preventDefault(){assert.fail("no stale selection");}});
  assert.equal(f.input.value,"new");
  assert.equal(f.box.hidden,true);
});


test("language completion offers supported programming languages, not invalid spoken languages", () => {
  const ctx = helpers();
  const options = Array.from(vm.runInContext('tokenCompletions("lang:")', ctx), option => option.value);
  assert.ok(options.includes("lang:python"));
  assert.ok(options.includes("lang:rust"));
  assert.ok(!options.includes("lang:ru"));
  assert.ok(!options.includes("lang:en"));
  assert.ok(!options.includes("lang:zh"));
  assert.deepEqual(Array.from(vm.runInContext('tokenCompletions("lang:jav")', ctx), option => option.value),
    ["lang:javascript", "lang:java"]);
});
