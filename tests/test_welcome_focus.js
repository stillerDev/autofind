const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const vm = require("node:vm");
const source = fs.readFileSync(path.join(__dirname, "..", "web", "welcome-focus.js"), "utf8");

for (const id of ["setup-screen", "onboard"]) {
  test(id + ": opening focuses welcome, Tab wraps, closing releases search", () => {
    const listeners = {};
    let observe;
    const doc = { addEventListener(type, cb) { listeners[type] = cb; } };
    function node() {
      return { tabIndex:0, getClientRects() { return [1]; }, focus() { doc.activeElement = this; } };
    }
    const heading = node(), first = node(), last = node(), outside = node();
    const box = { hidden:true, isConnected:true, classList:{contains:() => false},
      contains:el => [heading, first, last].includes(el),
      querySelector:() => heading, querySelectorAll:() => [first, last] };
    doc.getElementById = key => key === id ? box : null;
    vm.runInNewContext(source, {
      document:doc, window:{addEventListener(type, cb) { listeners[type] = cb; }},
      getComputedStyle:() => ({visibility:"visible"}),
      MutationObserver:class {constructor(cb) {observe = cb;} observe() {}}
    });
    function tab(shiftKey=false) {
      let prevented=false;
      listeners.keydown({key:"Tab",shiftKey,preventDefault(){prevented=true;}});
      return prevented;
    }
    outside.focus(); box.hidden=false; observe(); assert.equal(doc.activeElement,heading);
    assert.ok(tab()); assert.equal(doc.activeElement,first);
    assert.ok(tab(true)); assert.equal(doc.activeElement,last);
    assert.ok(tab()); assert.equal(doc.activeElement,first);
    box.hidden=true; outside.focus(); listeners.focusin(); assert.equal(doc.activeElement,outside);
    assert.equal(tab(),false);
  });
}
