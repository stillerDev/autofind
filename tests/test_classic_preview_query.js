const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "..", "web", "app-preview.js"), "utf8");

for (const kind of ["text", "code", "image"]) {
  test("classic " + kind + " preview uses the same query for fetching and highlighting", async () => {
    let finish;
    const pending = new Promise(resolve => { finish = resolve; });
    const requests = [], highlights = [];
    const body = { innerHTML: "", querySelector: () => ({}) };
    const mark = (text, query) => { highlights.push(query); return text; };
    const ctx = vm.createContext({
      state: { query: "original words" },
      hideHoverPreview() {},
      $: id => id === "preview-body" ? body : { classList: { add() {} } },
      api: url => {
        requests.push(new URL(url, "http://fixture.invalid").searchParams.get("q"));
        return url.startsWith("/api/preview?") ? pending : Promise.resolve({});
      },
      QUICKLOOK_PREVIEW_CHARS: 200,
      esc: String, t: String, fmtSize: String, fmtDate: String,
      highlight: mark, numberedCode: mark, ocrWords: mark,
      notesEditor: () => "", loadNoteInto() {}, paintBoxesInto() {}
    });
    vm.runInContext(source.slice(source.indexOf("async function openPreview("), source.indexOf("function closePreview(")), ctx);
    const open = vm.runInContext("openPreview(7)", ctx);
    ctx.state.query = "later search";
    finish({
      name: "fixture", path: "fixture", size: 12, mtime: 1, opens: 0,
      kind, exists: true, text: "original words",
      image: kind === "image" ? { thumb: "fixture", ocr: "original words" } : null,
    });
    await open;
    assert.deepEqual(highlights, ["original words"]);
    assert.deepEqual(requests, kind === "image" ? ["original words", "original words"] : ["original words"]);
    assert.match(body.innerHTML, /original words/);
  });
}


for (const query of ["target", ""]) {
  test("code Quick Look only shows source line numbers for a known file prefix: " + query, async () => {
    const body = {innerHTML: "", querySelector: () => ({})};
    const excerpt = query ? "…middle of a line\nconst target = 42;" : "// file begins here\nconst target = 42;";
    const rendered = [];
    const ctx = vm.createContext({
      state: {query}, hideHoverPreview() {},
      $: id => id === "preview-body" ? body : {classList: {add() {}}},
      api: async () => ({name: "fixture.js", path: "fixture.js", size: 2000, mtime: 1, opens: 0,
        kind: "code", exists: true, text: excerpt}),
      QUICKLOOK_PREVIEW_CHARS: 200, esc: String, t: String, fmtSize: String, fmtDate: String,
      highlight: text => {rendered.push("excerpt"); return text;},
      numberedCode: (text, q, first) => {rendered.push(first); return text;},
      notesEditor: () => "", loadNoteInto() {},
    });
    vm.runInContext(source.slice(source.indexOf("async function openPreview("), source.indexOf("function closePreview(")), ctx);
    await ctx.openPreview(7);
    assert.deepEqual(rendered, [query ? "excerpt" : 1]);
    assert.match(body.innerHTML, /const target = 42;/);
  });
}

test("closed Quick Look is not an invisible focusable dialog", async()=>{
  const html=fs.readFileSync(path.join(__dirname,"..","web","index.html"),"utf8");
  const doc={activeElement:null};
  const origin={isConnected:true,focus(){doc.activeElement=this;}};
  const close={focus(){doc.activeElement=this;}};
  origin.focus();
  const panel={hidden:true,open:false,contains:node=>node===close,
    classList:{add(){panel.open=true;},remove(){panel.open=false;}}};
  const body={innerHTML:"",querySelector:()=>({})};
  const ctx=vm.createContext({
    state:{query:""}, document:doc, hideHoverPreview(){},
    $:id=>id==="preview-body"?body:id==="preview"?panel:close,
    api:async()=>({name:"fixture",path:"fixture",kind:"text",size:1,mtime:1,exists:true,text:"fixture"}),
    QUICKLOOK_PREVIEW_CHARS:200,esc:String,t:String,fmtSize:String,fmtDate:String,
    highlight:text=>text,notesEditor:()=>"",loadNoteInto(){}
  });
  vm.runInContext(source.slice(source.indexOf("async function openPreview("),
    source.indexOf("/* ---------------------------------------------------------------- similar */")),ctx);
  await ctx.openPreview(7);
  assert.equal(panel.hidden,false);
  assert.equal(doc.activeElement,close);
  ctx.closePreview();
  assert.equal(panel.hidden,true);
  assert.equal(doc.activeElement,origin);
  assert.equal(panel.open,false);
  const elsewhere={focus(){doc.activeElement=this;}};
  await ctx.openPreview(7);
  elsewhere.focus();
  ctx.closePreview();
  assert.equal(doc.activeElement,elsewhere); // do not steal focus from another control
  assert.match(html,/<div class="modal" id="preview"[^>]*\bhidden\b/);
});
