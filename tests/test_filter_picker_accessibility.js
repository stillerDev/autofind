const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const app = fs.readFileSync(path.join(__dirname, "..", "web", "app.js"), "utf8");

for (const unit of [false, true]) {
  test("filter picker announces opening and closes with focus restored: " + unit, () => {
    const listeners = [];
    let focused = false;
    const attrs = {"aria-expanded": "false"};
    const select = {value: unit ? "mb" : ""}, label = {textContent: "old"};
    const trigger = {
      setAttribute: (key, value) => {attrs[key] = value;},
      focus: () => {focused = true;},
    };
    const field = {querySelector: selector => ({
      ".filter-menu, .unit-menu": menu,
      ".filter-picker-btn, .unit-trigger": trigger,
      "select": select, "input[type=hidden]": select,
      ".unit-value": label, ".filter-picker-value": label,
    })[selector]};
    const choices = [{"aria-selected": "true"}, {"aria-selected": "false"}];
    const other = {setAttribute: (key, value) => {choices[0][key] = value;}};
    const menu = {hidden: true, closest: () => field, parentElement: field, querySelectorAll: () => [other, option]};
    trigger.parentElement = field;
    const option = {parentElement: menu, dataset: unit ? {unit: "gb"} : {value: "pdf"}, textContent: unit ? "GB" : "PDF",
      setAttribute: (key, value) => {choices[1][key] = value;}};
    const builder = {addEventListener: (type, cb) => {if (type === "click") listeners.push(cb);}};
    const ctx = vm.createContext({$: () => builder, paintFilterPreview() {}});
    const start = app.indexOf('  $("filter-builder").addEventListener("click", (event) => {');
    const end = app.indexOf('  $("filter-apply").addEventListener', start);
    vm.runInContext(app.slice(start, end), ctx);
    function click(node, selector) {
      for (const listener of listeners) listener({target: {closest: s => s === selector ? node : null}});
    }
    const triggerSelector = ".filter-picker-btn, .unit-trigger";
    click(trigger, triggerSelector);
    assert.equal(menu.hidden, false);
    assert.equal(attrs["aria-expanded"], "true");
    click(option, ".filter-menu button, .unit-menu button");
    assert.equal(menu.hidden, true);
    assert.equal(attrs["aria-expanded"], "false");
    assert.equal(focused, true);
    assert.deepEqual(choices.map(choice => choice["aria-selected"]), ["false", "true"]);
    assert.equal(select.value, unit ? "gb" : "pdf");
    assert.equal(label.textContent, unit ? "GB" : "PDF");
  });
}


test("filter picker announces actual selected option when built or repainted", () => {
  const filters = fs.readFileSync(path.join(__dirname, "..", "web", "app-filters.js"), "utf8");
  const select = {value: "pdf", options: [{value: "", textContent: "Any"}, {value: "pdf", textContent: "PDF"}]};
  const menu = {innerHTML: ""};
  const label = {textContent: ""};
  const field = {querySelector: s => ({"select": select, ".filter-menu": menu, ".filter-picker-value": label})[s]};
  const ctx = vm.createContext({$: () => ({querySelectorAll: s => s === "[data-picker]" ? [field] : []}), esc: String});
  vm.runInContext(filters.slice(filters.indexOf("function populateFilterMenus("), filters.indexOf("function syncFilterMetadata(")), ctx);
  ctx.populateFilterMenus();
  assert.match(menu.innerHTML, /data-value="pdf" aria-selected="true"/);
  assert.match(menu.innerHTML, /data-value="" aria-selected="false"/);
  select.value = "";
  ctx.populateFilterMenus();
  assert.match(menu.innerHTML, /data-value="" aria-selected="true"/);
  assert.match(menu.innerHTML, /data-value="pdf" aria-selected="false"/);
});
