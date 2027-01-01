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
