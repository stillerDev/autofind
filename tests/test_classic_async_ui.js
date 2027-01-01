const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const web = path.join(__dirname, "..", "web");
const searchSource = fs.readFileSync(path.join(web, "app-search.js"), "utf8");
const recentSource = fs.readFileSync(path.join(web, "app-user-data.js"), "utf8");
function deferred() {
  let resolve;
  const promise = new Promise(ok => { resolve = ok; });
  return { promise, resolve };
}
function searchContext(api) {
  const q = { value: "first" }, calls = [];
  const ctx = vm.createContext({
    state: {
      searchSeq: 0, query: "first", timer: 0, nextOffset: 12,
      pageKey: "q=first&limit=12&offset=0",
      hits: [{file_id: 1}], total: 15, compareActive: false
    },
    document: {querySelectorAll: () => []},
    $: id => ({
      q, "save-btn": {classList: {toggle() {}}},
      "more-btn": {remove() {}}, meta: {}
    })[id],
    naturalDateCompile: query => ({query, changes: []}),
    api: url => { calls.push(url); return api(url); },
    RESULT_PAGE_SIZE: 12, URLSearchParams, SEARCH_DEBOUNCE_MS: 100,
    clearTimeout() {}, setTimeout() { return 1; },
    t: key => key, toast() {}, clearPicks() {}, recordHistory() {}, pushFilterHistory() {},
    localStorage: {getItem: () => "[]", setItem() {}}
  });
  vm.runInContext(searchSource, ctx);
  vm.runInContext("renderResults = () => {}; visibleHits = () => state.hits;", ctx);
  return {ctx, q, calls};
}
test("a pending search cannot paint after editing the query before debounce", async () => {
  const pending = deferred();
  const {ctx, q} = searchContext(() => pending.promise);
  const old = vm.runInContext("runSearch()", ctx);
  q.value = "second";
  vm.runInContext("scheduleSearch()", ctx);
  pending.resolve({hits: [{file_id: 9}], ms: 1});
  await old;
  assert.equal(ctx.state.hits[0].file_id, 1);
});
test("More from a stale query starts fresh at offset zero", async () => {
  const {ctx, q, calls} = searchContext(() => Promise.resolve({hits: [{file_id: 2}], ms: 1}));
  q.value = "second";
  await vm.runInContext("runSearch({append:true})", ctx);
  assert.match(calls[0], /offset=0$/);
  assert.equal(ctx.state.hits.length, 1);
  assert.equal(ctx.state.hits[0].file_id, 2);
});
test("overlapping next-page results cannot duplicate existing cards", async () => {
  const {ctx, calls} = searchContext(() => Promise.resolve({hits: [{file_id:1}, {file_id:2}, {file_id:2}], ms:1}));
  await vm.runInContext("runSearch({append:true})", ctx);
  assert.match(calls[0], /offset=12$/);
  assert.deepEqual(Array.from(ctx.state.hits, hit => hit.file_id), [1, 2]);
});
function recentContext(api) {
  let host = {hidden:true, innerHTML:""};
  const ctx = vm.createContext({
    $: () => host, api, RECENT_IMAGES_LIMIT: 12,
    state: {query:""}, esc: String, t: key=>key
  });
  vm.runInContext(recentSource, ctx);
  return {ctx, host: () => host, replace: () => {host={hidden:true, innerHTML:""};}};
}
test("classic recent gallery refreshes after an initially empty index", async () => {
  let n = 0;
  const {ctx, host} = recentContext(() => Promise.resolve({images: n++ ? [{file_id:1, path:"new.png", thumb:"/new.png"}] : []}));
  await vm.runInContext("loadRecent()", ctx);
  await vm.runInContext("loadRecent()", ctx);
  assert.match(host().innerHTML, /new.png/);
  assert.equal(host().hidden, false);
});
test("older recent request cannot overwrite a newer idle screen", async () => {
  const earlier = deferred(), later = deferred();
  let n = 0;
  const {ctx, host, replace} = recentContext(() => n++ ? later.promise : earlier.promise);
  const a = vm.runInContext("loadRecent()", ctx);
  replace();
  const b = vm.runInContext("loadRecent()", ctx);
  later.resolve({images:[{file_id:2, path:"new.png", thumb:"/new.png"}]});
  await b;
  earlier.resolve({images:[{file_id:1, path:"old.png", thumb:"/old.png"}]});
  await a;
  assert.match(host().innerHTML, /new.png/);
  assert.doesNotMatch(host().innerHTML, /old.png/);
});
test("empty refreshed recent gallery clears stale cards", async () => {
  let n = 0;
  const {ctx, host} = recentContext(() => Promise.resolve({images:n++ ? [] : [{file_id:1,path:"old.png",thumb:"/old.png"}]}));
  await vm.runInContext("loadRecent()", ctx);
  await vm.runInContext("loadRecent()", ctx);
  assert.equal(host().hidden, true);
  assert.equal(host().innerHTML, "");
});


test("clearing query removes old facet counts, approximate marker and stale suggestion",async()=>{
  const {ctx,q,calls}=searchContext(async()=>{throw Error("unexpected search");});
  const chip={dataset:{kind:"pdf",i18n:"kind.pdf"},textContent:"PDF",
    hasAttribute:()=>true,removeAttribute(name){delete this[name];}};
  let removed=0;
  ctx.document.querySelectorAll=selector=>selector===".chip[data-kind]"?[chip]:
    selector===".suggestion-inline"?[{remove(){removed++;}}]:[];
  ctx.state.facets={all:15,pdf:3};ctx.state.approx=true;
  ctx.state.chips=[{kind:"type",raw:"type:pdf"}];
  vm.runInContext("renderIdle=()=>paintFacets(); clearPicks=()=>{}",ctx);
  q.value="";
  await vm.runInContext("runSearch()",ctx);
  assert.deepEqual(calls,[]);
  assert.equal(chip.textContent,"kind.pdf");
  assert.equal(chip.title,undefined);
  assert.equal(ctx.state.approx,false);
  assert.equal(Object.keys(ctx.state.facets).length,0);
  assert.equal(ctx.state.chips.length,0);
  assert.equal(removed,1);
});

test("Undo after clearing a classic query restores the last query, Redo clears again", async()=>{
  const {ctx,q,calls}=searchContext(async()=>({hits:[{file_id:1}],ms:1}));
  ctx.state.filterStack=[];
  ctx.state.filterPos=-1;
  const filterSource=fs.readFileSync(path.join(web,"app-filters.js"),"utf8");
  vm.runInContext(filterSource.slice(filterSource.indexOf("function pushFilterHistory("),
    filterSource.indexOf("const HISTORY_KEY")),ctx);
  vm.runInContext("renderIdle=()=>{}; clearPicks=()=>{};",ctx);
  q.value="";
  await vm.runInContext("runSearch()",ctx);
  assert.equal(ctx.state.filterStack.length,0);
  q.value="alpha";
  await vm.runInContext("runSearch()",ctx);
  q.value="beta";
  await vm.runInContext("runSearch()",ctx);
  q.value="";
  await vm.runInContext("runSearch()",ctx);
  await vm.runInContext("runSearch()",ctx); // repeated idle refresh is not a new edit
  vm.runInContext("undoFilter()",ctx);
  assert.equal(q.value,"beta");
  assert.equal(ctx.state.filterPos,1);
  await new Promise(resolve=>setImmediate(resolve));
  vm.runInContext("redoFilter()",ctx);
  assert.equal(q.value,"");
  assert.equal(ctx.state.filterPos,2);
  assert.deepEqual(Array.from(ctx.state.filterStack),["alpha","beta",""]);
  assert.equal(ctx.state.hits.length,0);
  assert.equal(calls.length,3); // alpha, beta, undo beta; idle is local
});
