const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");

const root = path.join(__dirname, "..", "web");
const searchSource = fs.readFileSync(path.join(root, "app-search.js"), "utf8");
const appSource = fs.readFileSync(path.join(root, "app.js"), "utf8");
function deferred() {
  let resolve, reject;
  const promise = new Promise((ok, fail) => { resolve = ok; reject = fail; });
  return { promise, resolve, reject };
}

test("late failed pagination cannot reinsert old controls or toast over newer results", async () => {
  const pending = deferred();
  let appended = 0, toasts = 0;
  const more = { remove() {} };
  const ctx = vm.createContext({
    state: { searchSeq: 0, nextOffset: 12, compareActive: false, pageKey: "q=first&limit=12&offset=0" },
    clearTimeout() {},
    document: { querySelectorAll: () => [] },
    $: (id) => ({
      q: { value: "first" },
      "save-btn": { classList: { toggle() {} } },
      "more-btn": more,
      content: { appendChild() { appended += 1; } },
    })[id],
    naturalDateCompile: query => ({ query, changes: [] }),
    api: () => pending.promise,
    RESULT_PAGE_SIZE: 12,
    URLSearchParams,
    t: key => key,
    toast: () => { toasts += 1; },
  });
  vm.runInContext(searchSource, ctx);
  const old = vm.runInContext("runSearch({append:true})", ctx);
  ctx.state.searchSeq += 1;
  pending.reject(new Error("late error"));
  await old;
  assert.equal(appended, 0);
  assert.equal(toasts, 0);
});

function noteContext(api) {
  const area = { value: "" };
  const ctx = vm.createContext({
    state: { previewSeq: 1, previewId: 5, noteText: "" },
    $: (id) => id === "note-input" ? area : { querySelector: () => ({}) },
    api, toast() {}, ui: key => key,
  });
  const start = appSource.indexOf("async function loadNoteInto(");
  const end = appSource.indexOf("/* ------------------------------------------------ 11:", start);
  assert.ok(start >= 0 && end > start);
  vm.runInContext(appSource.slice(start, end), ctx);
  return { ctx, area };
}

test("slow note fetch never overwrites text typed while waiting", async () => {
  const pending = deferred();
  const { ctx, area } = noteContext(() => pending.promise);
  const request = vm.runInContext("loadNoteInto(5)", ctx);
  area.value = "new unsaved draft";
  pending.resolve({ notes: { "5": "old saved note" } });
  await request;
  assert.equal(area.value, "new unsaved draft");
});

test("old preview response cannot alter new preview note state", async () => {
  const pending = deferred();
  const { ctx, area } = noteContext(() => pending.promise);
  const request = vm.runInContext("loadNoteInto(5)", ctx);
  ctx.state.previewSeq = 2;
  ctx.state.previewId = 6;
  ctx.state.noteText = "note for six";
  area.value = "note for six";
  pending.resolve({ notes: { "5": "stale note" } });
  await request;
  assert.equal(ctx.state.noteText, "note for six");
  assert.equal(area.value, "note for six");
});

test("document tile includes changing file version in its preview cache identity", () => {
  const ctx = vm.createContext({
    state: { query: "memo" },
    esc: value => String(value).replace(/"/g, "&quot;"),
    kindBadges: () => "",
  });
  vm.runInContext(searchSource, ctx);
  const first = vm.runInContext('thumbZone({file_id: 7, path:"memo.txt", kind:"text", mtime:1, size:2})', ctx);
  const next = vm.runInContext('thumbZone({file_id: 7, path:"memo.txt", kind:"text", mtime:2, size:2})', ctx);
  assert.match(first, /data-text-version=/);
  assert.notEqual(first, next);
});
