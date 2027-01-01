const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web=path.join(__dirname,"..","web");
const source=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
const app=fs.readFileSync(path.join(web,"app.js"),"utf8");
const search=fs.readFileSync(path.join(web,"app-search.js"),"utf8");
function fixture(query){
  const fields={q:{value:query}, "f-type":{value:""}, "f-tag":{value:""}, "f-folder":{value:""}};
  const ctx=vm.createContext({$:id=>fields[id],runSearch(){}});
  vm.runInContext(app.slice(app.indexOf("const FILTER_TOKEN_RE"),app.indexOf("/* Token autocomplete")),ctx);
  vm.runInContext(source.slice(source.indexOf("const SIZE_UNITS"),source.indexOf("/* --------------------------------------------------------------- calendar")),ctx);
  vm.runInContext("openFilters=()=>{}",ctx);
  return {ctx,fields,apply:()=>vm.runInContext("applyFilters()",ctx)};
}
test("applying filter builder preserves literal quoted filter-looking text, negated filters and manual tokens",()=>{
  const f=fixture('"literal type:pdf text" -type:exe ext:txt');
  f.fields["f-tag"].value="work";f.apply();
  assert.equal(f.fields.q.value,'"literal type:pdf text" -type:exe ext:txt tag:"work"');
});
test("reapplying then clearing builder removes only previous builder tokens",()=>{
  const f=fixture("report type:pdf");
  f.fields["f-tag"].value="one";f.apply();
  f.fields.q.value+=" extra";
  f.fields["f-tag"].value="two";f.apply();
  assert.equal(f.fields.q.value,"report type:pdf extra tag:\"two\"");
  f.fields["f-tag"].value="";f.apply();
  assert.equal(f.fields.q.value,"report type:pdf extra");
});
test("builder escapes a trailing Windows path backslash so later filter stays separate",()=>{
  const f=fixture("report");
  f.fields["f-folder"].value="C:\\";
  f.fields["f-tag"].value="work";
  f.apply();
  assert.equal(f.fields.q.value,'report in:"C:\\\\" tag:"work"');
});

function tokenFixture(input){
  const q={value:input,focus(){}};
  const ctx=vm.createContext({$:()=>q,state:{},runSearch(){},clearTimeout(){}});
  vm.runInContext(app.slice(app.indexOf("const FILTER_TOKEN_RE"),app.indexOf("/* Token autocomplete")),ctx);
  vm.runInContext(search.slice(search.indexOf("function chipSourceSpans("),search.indexOf("/* -------------------------------------------------------------- result card")),ctx);
  return {ctx,q};
}
test("quoted literal filter-looking text is not emitted as a removable chip",()=>{
  const f=tokenFixture('"literal type:pdf text" type:pdf');
  const tokens=vm.runInContext("filterTokens($().value)",f.ctx);
  assert.equal(tokens.length,1);
  assert.equal(tokens[0].start,24);
});
test("escaped Windows path is decoded back to its actual directory value",()=>{
  const f=tokenFixture('in:"C:' + String.fromCharCode(92,92) + '" tag:"work"');
  const tokens=vm.runInContext("filterTokens($().value)",f.ctx);
  assert.equal(tokens[0].value,"C:" + String.fromCharCode(92));
  assert.equal(tokens[1].value,"work");
});
test("removing a real chip leaves its same text inside a quoted phrase intact",()=>{
  const f=tokenFixture('"literal type:pdf text" type:pdf');
  vm.runInContext('clearChip("type:pdf")',f.ctx);
  assert.equal(f.q.value,'"literal type:pdf text"');
});

test("removing an alias chip removes its real case-insensitive words, not substrings or filter values",()=>{
  const f=tokenFixture('cvs CV in:"C:\\cv files" cv-notes cv');
  vm.runInContext('clearChip("cv","alias")',f.ctx);
  assert.equal(f.q.value.replace(/\s+/g," "), 'cvs in:"C:\\cv files" cv-notes');
});
test("removing a stale alias chip cannot alter a similar longer word or protected path",()=>{
  const f=tokenFixture('cvs in:"C:\\cv files"');
  vm.runInContext('clearChip("cv","alias")',f.ctx);
  assert.equal(f.q.value,'cvs in:"C:\\cv files"');
});

test("removing a stale explicit chip never strips filter-shaped text inside a literal phrase",()=>{
  const f=tokenFixture('"literal type:pdf text" report');
  vm.runInContext('clearChip("type:pdf","type")',f.ctx);
  assert.equal(f.q.value,'"literal type:pdf text" report');
});
test("removing negated and regex chips keeps their non-negated counterparts intact",()=>{
  const f=tokenFixture('old -old re:"draft text" "draft text"');
  vm.runInContext('clearChip("-old","exclude");clearChip(\'re:"draft text"\',"filter")',f.ctx);
  assert.equal(f.q.value.replace(/\s+/g," "),'old "draft text"');
});

test("a backend chip with semantic raw and exact quoted source renders only once",()=>{
  const f=tokenFixture('in:"C:\\Two Spaces"');
  const host={};
  f.ctx.state={query:f.q.value,chips:[{kind:"place",raw:"in:C:\\Two Spaces",source:f.q.value}]};
  f.ctx.$=id=>id==="query-chips"?host:null;
  f.ctx.esc=String;f.ctx.ui=String;
  f.ctx.updateUndoButtons=()=>{};f.ctx.updateWithinCount=()=>{};
  const start=source.indexOf("function renderQueryChips(");
  vm.runInContext(source.slice(start,source.indexOf("function applyWithin(",start)),f.ctx);
  vm.runInContext("renderQueryChips()",f.ctx);
  assert.equal(host._chips.length,1);
});

function editFixture(input,chip){
  const f=tokenFixture(input);
  let onClick;
  const bar={_chips:[chip],addEventListener(_,fn){onClick=fn;}};
  f.q.setSelectionRange=(a,b)=>{f.q.selection=[a,b];};
  f.ctx.$=id=>id==="q"?f.q:bar;
  const a=app.indexOf('const bar = $("query-chips");',app.indexOf("// Query toolbar: chips"));
  vm.runInContext(app.slice(a,app.indexOf('bar?.addEventListener("input"',a)),f.ctx);
  onClick({target:{closest:selector=>selector==="[data-chip-edit]"?{dataset:{chipEdit:"0"}}:null}});
  return f.q;
}
test("editing a filter chip selects its actual token, not earlier identical text in a literal",()=>{
  const text='"literal type:pdf" type:pdf';
  const q=editFixture(text,{kind:"type",source:"type:pdf"});
  const at=text.lastIndexOf("type:pdf");
  assert.deepEqual(q.selection,[at,at+"type:pdf".length]);
});
test("editing an alias chip selects a real case-insensitive alias rather than a longer word",()=>{
  const q=editFixture("cvs CV",{kind:"alias",source:"cv"});
  assert.deepEqual(q.selection,[4,6]);
});
test("editing an obsolete explicit chip does not select unrelated literal text",()=>{
  const q=editFixture('"literal type:pdf"',{kind:"type",source:"type:pdf"});
  assert.equal(q.selection,undefined);
});


test("mixed-case explicit filters retain source spelling while exposing canonical kind",()=>{
  const f=tokenFixture('IN:"C:\\Fixture" Ext:PDF "literal TAG:wrong" TAG:Work');
  const tokens=vm.runInContext("filterTokens($().value)",f.ctx);
  assert.deepEqual(Array.from(tokens,token=>[token.kind,token.value,token.raw]),[
    ["in","C:\\Fixture",'IN:"C:\\Fixture"'],["ext","PDF","Ext:PDF"],["tag","Work","TAG:Work"]
  ]);
});
test("folder action recognizes mixed-case positive filter but ignores excluded folder",()=>{
  const f=tokenFixture('-IN:"C:\\Excluded" PaTh:"C:\\Fixture"');
  const a=source.indexOf("function folderFromQuery(");
  vm.runInContext(source.slice(a,source.indexOf("function renderQueryChips(",a)),f.ctx);
  f.ctx.state.query=f.q.value;
  assert.equal(vm.runInContext("folderFromQuery()",f.ctx),"C:\\Fixture");
  f.ctx.state.query='-IN:"C:\\Excluded"';
  assert.equal(vm.runInContext("folderFromQuery()",f.ctx),"");
});


test("clicking a tag chip preserves a literal quote or trailing backslash in the tag name",()=>{
  for(const name of ['Client "review"','Folder\\']){
    const f=tokenFixture("report");
    const a=app.indexOf("function runToken(");
    vm.runInContext(app.slice(a,app.indexOf("async function toggleGroup(",a)),f.ctx);
    const b=app.indexOf('const tagRun = event.target.closest("[data-tag-run]")');
    const c=app.indexOf("const savedRun",b);
    vm.runInContext("function clickTag(event){"+app.slice(b,c)+"}",f.ctx);
    f.ctx.event={target:{closest:()=>({dataset:{tagRun:name}})}};
    vm.runInContext("clickTag(event)",f.ctx);
    const tokens=vm.runInContext("filterTokens($().value)",f.ctx);
    assert.equal(tokens.length,1);
    assert.equal(tokens[0].kind,"tag");
    assert.equal(tokens[0].value,name);
    assert.equal(tokens[0].end,f.q.value.length);
    const expected="report tag:"+vm.runInContext("quoteFilterValue(event.target.closest().dataset.tagRun)",f.ctx);
    assert.equal(f.q.value,expected);
    f.q.value+=" type:pdf";
    const withNext=vm.runInContext("filterTokens($().value)",f.ctx);
    assert.equal(withNext.length,2);
    assert.equal(withNext[1].kind,"type");
  }
});

test("explicit maximum size zero means empty files, not unrestricted search",()=>{
  const f=fixture("report");
  f.fields["f-size-max"]={value:"0"};
  f.fields["f-size-max-unit"]={value:"b"};
  f.apply();
  assert.equal(f.fields.q.value,"report size:<0b");
  f.fields["f-size-max"].value="";
  f.apply();
  assert.equal(f.fields.q.value,"report");
  f.fields["f-size-max"].value="-1";
  f.apply();
  assert.equal(f.fields.q.value,"report");
  f.fields["f-size-max"].value="2";
  f.apply();
  assert.equal(f.fields.q.value,"report size:<2b");
});
