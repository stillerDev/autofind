const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "..", "web", "minimal.js"), "utf8");

function section(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, start);
  return source.slice(a, b);
}

function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => {resolve = ok; reject = fail;});
  return {promise, resolve, reject};
}

function detailsEnvironment() {
  const requests = [];
  const panel = {hidden: true};
  const body = {innerHTML: ""};
  const ctx = vm.createContext({
    state: {detailsSeq: 0, selected: 0, items: [
      {file_id: 1, name: "first.txt", path: "first.txt", kind: "text"},
      {file_id: 2, name: "second.txt", path: "second.txt", kind: "text"},
    ], query: ""},
    current() {return ctx.state.items[ctx.state.selected];},
    $: id => id === "details" ? panel : body,
    closeHover() {},
    esc: String, t: key => key, size: String, dateLocale: () => "en-US",
    PREVIEW_CHARS: 100,
    api() {const req = deferred(); requests.push(req); return req.promise;},
    paintOcrBoxes() {},
  });
  vm.runInContext(section("function closeDetails()", "function openMenu("), ctx);
  return {ctx, requests, panel, body};
}

test("closing the details panel invalidates a late preview response", async () => {
  const {ctx, requests, panel, body} = detailsEnvironment();
  const old = vm.runInContext("showDetails()", ctx);
  vm.runInContext("closeDetails()", ctx);
  requests[0].resolve({name: "first.txt", path: "first.txt", text: "late body"});
  await old;
  assert.equal(panel.hidden, true);
  assert.equal(body.innerHTML, "");
});

test("late failed details request cannot overwrite a newer successful preview", async () => {
  const {ctx, requests, body} = detailsEnvironment();
  const old = vm.runInContext("showDetails()", ctx);
  ctx.state.selected = 1;
  const fresh = vm.runInContext("showDetails()", ctx);
  requests[1].resolve({name: "second.txt", path: "second.txt", text: "current body"});
  await fresh;
  requests[0].reject(new Error("late error"));
  await old;
  assert.match(body.innerHTML, /current body/);
  assert.doesNotMatch(body.innerHTML, /late error/);
});

test("search response arriving while settings cover the grid is rescheduled", async () => {
  const result = deferred();
  let suspended = false, renders = 0;
  const ctx = vm.createContext({
    state: {pending: false, seq: 0, query: "new", searchSort: "best", filter: "", order: "desc", timer: 0},
    searchSuspended: () => suspended,
    clearTimeout() {}, syncSortChip() {}, closeDetails() {}, MINIMAL_PAGE_SIZE: 48,
    api: () => result.promise, normalise: data => data.hits, render() {renders++;},
  });
  vm.runInContext(section("async function load()", "let lastChange"), ctx);
  const old = vm.runInContext("load()", ctx);
  suspended = true;
  result.resolve({hits: [{file_id: 2}]});
  await old;
  assert.equal(renders, 0);
  assert.equal(ctx.state.pending, true);
});

test("typing immediately invalidates earlier searches before debounce fires", () => {
  let callback;
  const q = {addEventListener(_, cb) {callback = cb;}};
  const ctx = vm.createContext({
    state: {seq: 4, query: "old", timer: 0, pending: false},
    $: id => id === "q" ? q : {},
    syncSortChip() {}, clearTimeout() {}, closeHover() {}, closeDetails() {},
    searchSuspended: () => false, SEARCH_DEBOUNCE_MS: 140,
    setTimeout: () => 1,
    load() {},
  });
  vm.runInContext(section('$(\"q\").addEventListener(\"input\"', '$(\"q\").addEventListener(\"keydown\"'), ctx);
  callback({target: {value: "new"}});
  assert.equal(ctx.state.seq, 5);
  assert.equal(ctx.state.query, "new");
});

test("Enter and Space on a real control must keep native button activation", () => {
  let handler, opened = 0, prevented = 0;
  function Input() {}
  function Textarea() {}
  const button = {
    closest(selector) { return selector.includes("button") ? this : null; },
  };
  const ctx = vm.createContext({
    document: {addEventListener(_, cb) {handler = cb;}},
    state: {selected: 0, items: [{file_id: 1}]},
    $: () => ({hidden: true}),
    HTMLInputElement: Input, HTMLTextAreaElement: Textarea,
    current: () => ({file_id: 1}), openFile() {opened++;},
    searchSuspended: () => false,
  });
  vm.runInContext(section('document.addEventListener(\"keydown\", (event) => {', "/* The chips"), ctx);
  for (const key of ["Enter", " "]) {
    handler({target: button, key, preventDefault() {prevented++;}});
  }
  assert.equal(opened, 0);
  assert.equal(prevented, 0);
});

test("Tab focus on a file card updates keyboard selection", () => {
  let focused;
  const selections = [];
  const ctx = vm.createContext({
    $: () => ({addEventListener(_, cb) {focused = cb;}}),
    state: {selected: 0},
    select: i => selections.push(i),
  });
  vm.runInContext(section('$(\"grid\").addEventListener(\"focusin\"', '$(\"grid\").addEventListener(\"click\"'), ctx);
  focused({target: {closest: () => ({dataset: {index: "4"}})}});
  assert.deepEqual(selections, [4]);
});

test("detailed-to-minimal mode defers image-card rebuild until settings close", () => {
  const values = new Set(["detailed"]);
  const classList = {
    contains(key) {return values.has(key);},
    toggle(key, on) {on ? values.add(key) : values.delete(key);},
  };
  const ctx = vm.createContext({
    $: () => ({classList: {toggle() {}}}),
    document: {body: {classList}},
    custom: {detailed: false, compact: false, showExt: true},
    state: {items: [{file_id: 1}], pending: false},
    searchSuspended: () => true,
    render() {assert.fail("settings still covers the grid");},
  });
  vm.runInContext(section("function applyCustom()", "function loadCustom()"), ctx);
  vm.runInContext("applyCustom()", ctx);
  assert.equal(values.has("detailed"), false);
  assert.equal(ctx.state.pending, true);
});

test("fullscreen settings suspends results and resumes the pending load once closed", () => {
  let loaded = 0;
  const panes = {
    "settings-panel": {hidden: true},
    "settings-screen": {hidden: false},
    "launcher-screen": {hidden: true},
    "setup-screen": {hidden: true},
  };
  const ctx = vm.createContext({
    $: id => panes[id], state: {pending: true, overSettings: false},
    load() {loaded++; ctx.state.pending = false;},
  });
  vm.runInContext(section("function searchSuspended()", "// Per-boot CSRF token"), ctx);
  assert.equal(vm.runInContext("searchSuspended()", ctx), true);
  vm.runInContext("resumeSearch()", ctx);
  assert.equal(loaded, 0);
  panes["settings-screen"].hidden = true;
  vm.runInContext("resumeSearch(); resumeSearch()", ctx);
  assert.equal(loaded, 1);
});

test("moving into quick settings preserves a pending debounced query", () => {
  let enter;
  const ctx = vm.createContext({
    state: {timer: 42, pending: false, overSettings: false},
    $: () => ({addEventListener(type, cb) {if (type === "mouseenter") enter = cb;}}),
    clearTimeout(id) {assert.equal(id, 42);},
  });
  vm.runInContext(section('$(\"settings-panel\").addEventListener(\"mouseenter\"', '$(\"settings-panel\").addEventListener(\"mouseleave\"'), ctx);
  enter();
  assert.equal(ctx.state.pending, true);
  assert.equal(ctx.state.timer, 0);
});

test("Escape on search input yields to the visible details panel", () => {
  let handler;
  const ctx = vm.createContext({
    state: {query: "keep me"},
    $: id => id === "q" ? {addEventListener(_, cb) {handler = cb;}} : {hidden: id !== "details"},
    clearTimeout() {assert.fail("query must remain");},
    load() {assert.fail("query must remain");},
  });
  vm.runInContext(section('$(\"q\").addEventListener(\"keydown\"', '$(\"clear\").addEventListener('), ctx);
  handler({key: "Escape", preventDefault() {assert.fail("must let document close details");}});
  assert.equal(ctx.state.query, "keep me");
});

test("comparison mode must not open or navigate the invisible previous file grid",()=>{
  let handler;const actions=[];
  const ctx=vm.createContext({
    document:{addEventListener(_,cb){handler=cb;}},
    state:{compareActive:true,selected:0,items:[{file_id:42}]},
    $:()=>({hidden:true}),searchSuspended:()=>false,current:()=>({file_id:42}),
    openFile:(id,reveal)=>actions.push(["file",id,reveal]),select:()=>actions.push(["select"]),
    showDetails:()=>actions.push(["details"])
  });
  vm.runInContext(section('document.addEventListener("keydown", (event) => {',"/* The chips"),ctx);
  for(const key of ["Enter"," ","f","p","ArrowDown","Home","End"]){
    handler({target:{closest:()=>null},key,preventDefault:()=>actions.push(["prevent"])});
  }
  assert.deepEqual(actions,[]);
});
test("hidden normal-grid selection is not exposed as the current comparison item",()=>{
  const ctx=vm.createContext({state:{compareActive:true,selected:0,items:[{file_id:42}]}});
  vm.runInContext(section("function current()","function normalise("),ctx);
  assert.equal(vm.runInContext("current()",ctx),null);
  ctx.state.compareActive=false;
  assert.equal(vm.runInContext("current().file_id",ctx),42);
});

test("visible details follow keyboard selection and reject the previous file response",async()=>{
  const requests=[];
  const panel={hidden:true},body={innerHTML:""};
  const cards=[0,1].map(()=>({setAttribute(){},classList:{add(){},remove(){}},scrollIntoView(){},focus(){}}));
  const grid={querySelectorAll:()=>cards};
  const ctx=vm.createContext({
    state:{detailsSeq:0,selected:0,items:[{file_id:1,name:"first"},{file_id:2,name:"second"}],query:"needle"},
    document:{activeElement:null},
    $:id=>({"grid":grid,"details":panel,"details-body":body})[id],
    closeHover(){},esc:String,t:key=>key,size:String,dateLocale:()=>"en-US",PREVIEW_CHARS:1400,
    api(url){const req=deferred();requests.push({url,...req});return req.promise;},paintOcrBoxes(){}
  });
  vm.runInContext(section("function select(","function normalise("),ctx);
  vm.runInContext(section("function closeDetails()","function openMenu("),ctx);
  const old=vm.runInContext("showDetails()",ctx);
  vm.runInContext("select(1,true)",ctx);
  assert.equal(requests.length,2);
  assert.match(requests[1].url,/id=2/);
  requests[1].resolve({name:"second",path:"second",text:"fresh content"});
  await new Promise(resolve=>setImmediate(resolve));
  requests[0].resolve({name:"first",path:"first",text:"stale content"});
  await old;
  assert.match(body.innerHTML,/fresh content/);
  assert.doesNotMatch(body.innerHTML,/stale content/);
});
test("minimal details request the excerpt for the current search terms",async()=>{
  const env=detailsEnvironment();
  env.ctx.state.query="invoice & report";
  let url;
  env.ctx.api=async request=>{url=request;return {text:"matching excerpt"};};
  await vm.runInContext("showDetails()",env.ctx);
  assert.equal(new URL(url,"http://fixture").searchParams.get("q"),"invoice & report");
});

test("minimal details label a missing original file even when indexed text survives",async()=>{
  const {ctx,requests,body}=detailsEnvironment();
  const result=vm.runInContext("showDetails()",ctx);
  requests[0].resolve({name:"first.txt",path:"fixture/first.txt",exists:false,text:"indexed excerpt",size:12,mtime:1700000000});
  await result;
  assert.match(body.innerHTML,/preview\.missing/);
  assert.match(body.innerHTML,/indexed excerpt/);
});

test("minimal hover labels a missing original without throwing away its indexed excerpt",async()=>{
  const host={hidden:true,innerHTML:"",querySelector:()=>null};
  const item={file_id:1,name:"first.txt",path:"fixture/first.txt",kind:"text"};
  const card={isConnected:true,dataset:{index:"0"}};
  const ctx=vm.createContext({
    $:()=>host,state:{items:[item],hoverId:1,hoverSeq:2,query:""},
    AbortController,searchSuspended:()=>false, tileGlyph:()=>"",tileKind:x=>x.kind,
    extension:()=>".txt",size:String,esc:String,t:key=>key,highlight:String,afToken:()=>"",
    HOVER_PREVIEW_CHARS:100,HOVER_TEXT_CHARS:100,HOVER_OCR_CHARS:100,
    api:async()=>({name:"first.txt",exists:false,path:"fixture/first.txt",text:"indexed excerpt",size:12,mtime:1700000000}),
    placeHover(){},paintOcrBoxes(){},ocrShotMarkup:()=>"",
  });
  vm.runInContext(section("async function showHover(","wireHover();"),ctx);
  await ctx.showHover(1,card,2);
  assert.match(host.innerHTML,/preview\.missing/);
  assert.match(host.innerHTML,/indexed excerpt/);
  ctx.api=async()=>({name:"first.txt",exists:true,text:"live excerpt"});
  await ctx.showHover(1,card,2);
  assert.doesNotMatch(host.innerHTML,/preview\.missing/);
});


for (const trigger of ["clear", "escape"]) {
  test("minimal " + trigger + " immediately dismisses preview of old search", () => {
    const handlers = {}, panes = {
      q: {value: "needle", focus() {}}, clear: {hidden: false},
      "settings-panel": {hidden: true}, "details": {hidden: trigger === "escape"},
      "menu": {hidden: true}, "hover-preview": {hidden: false},
    };
    for (const [id, pane] of Object.entries(panes)) {
      pane.addEventListener = (event, fn) => {handlers[id + ":" + event] = fn;};
    }
    const ctx = vm.createContext({
      state: {query: "needle", timer: 9}, $: id => panes[id],
      closeHover() {panes["hover-preview"].hidden = true;},
      closeDetails() {panes.details.hidden = true;},
      clearTimeout() {}, load() {}, // slow next result; must not be needed to dismiss previews
    });
    vm.runInContext(section('$("q").addEventListener("keydown"', "// Image errors are captured"), ctx);
    if (trigger === "clear") handlers["clear:click"]();
    else handlers["q:keydown"]({key: "Escape", target: panes.q, preventDefault() {}});
    assert.equal(ctx.state.query, "");
    assert.equal(panes["hover-preview"].hidden, true);
    assert.equal(panes.details.hidden, true);
  });
}


test("minimal details show a current epoch timestamp instead of stale card metadata", async () => {
  const {ctx, requests, body} = detailsEnvironment();
  ctx.state.items[0].mtime = 1700000000;
  const result = vm.runInContext("showDetails()", ctx);
  requests[0].resolve({name: "first.txt", exists: true, text: "", size: 0, mtime: 0});
  await result;
  assert.ok(body.innerHTML.includes(new Date(0).toLocaleString("en-US")));
  assert.ok(!body.innerHTML.includes(new Date(1700000000000).toLocaleString("en-US")));
});

test("minimal hover displays current zero-byte file size rather than cached card size", async () => {
  const host = {hidden: true, innerHTML: "", querySelector: () => null};
  const item = {file_id: 1, name: "fixture.txt", kind: "text", size: 12345};
  const card = {isConnected: true, dataset: {index: "0"}};
  const sizes = [];
  const ctx = vm.createContext({
    $: () => host, state: {items: [item], hoverId: 1, hoverSeq: 2, query: ""},
    AbortController, searchSuspended: () => false, tileGlyph: () => "", tileKind: x => x.kind,
    extension: () => ".txt", size: value => {sizes.push(value); return value + " B";},
    esc: String, t: key => key, highlight: String, afToken: () => "",
    HOVER_PREVIEW_CHARS: 100, HOVER_TEXT_CHARS: 100, HOVER_OCR_CHARS: 100,
    api: async () => ({name: "fixture.txt", exists: true, size: 0, text: ""}),
    placeHover() {}, paintOcrBoxes() {}, ocrShotMarkup: () => "",
  });
  vm.runInContext(section("async function showHover(", "wireHover();"), ctx);
  await ctx.showHover(1, card, 2);
  assert.deepEqual(sizes, [12345, 0]);
  assert.match(host.innerHTML, /0 B/);
  assert.doesNotMatch(host.innerHTML, /12345 B/);
});
