const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const app = fs.readFileSync(path.join(__dirname, "..", "web", "app.js"), "utf8");

test("visible Smart Collection is actually runnable by click and native keyboard activation", () => {
  const handlers = {}, searches = [], settings = [];
  const input = {value: "old", focus() {}};
  const smart = {innerHTML: "", addEventListener: (type, cb) => {handlers[type] = cb;}};
  const query = 'type:pdf "invoice report"';
  const ctx = vm.createContext({
    $: id => ({"q": input, "smart-list": smart})[id],
    state: {personal: {saved: [{id: 7, label: "Invoices", query}]}},
    ui: String, esc: s => String(s).replace(/"/g, "&quot;"),
    document: {addEventListener() {}}, wireHover() {}, wireDnD() {},
    setSettings: open => settings.push(open), runSearch: () => searches.push(input.value),
  });
  vm.runInContext(app.slice(app.indexOf("function renderSmartCollections("), app.indexOf("function renderCollectionTargets(")), ctx);
  vm.runInContext(app.slice(app.indexOf("function wireFeatures()"), app.indexOf("function currentPreviewId()")), ctx);
  ctx.renderSmartCollections();
  ctx.wireFeatures();
  const row = {dataset: {savedRun: query}};
  assert.equal(typeof handlers.click, "function", "smart-list needs its own click delegation outside results content");
  handlers.click({target: {closest: s => s === "[data-saved-run]" ? row : null}});
  assert.deepEqual(searches, [query]);
  assert.deepEqual(settings, [false]);
  assert.match(smart.innerHTML, /<button[^>]+type="button"[^>]+data-saved-run=/);
});
