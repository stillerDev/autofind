const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const {I18N} = require("../web/i18n.js");

test("classic all-images category is labeled like the all-images minimal category, not screenshots", () => {
  for (const locale of ["en", "ru", "zh"]) {
    assert.equal(I18N[locale]["kind.image"], I18N[locale]["minimal.filter.image"], locale);
    assert.notEqual(I18N[locale]["kind.image"], I18N[locale]["minimal.filter.screenshot"], locale);
  }
  const html = fs.readFileSync(path.join(__dirname, "..", "web", "index.html"), "utf8");
  assert.match(html, /data-kind="image" data-i18n="kind.image">Images<\/button>/);
  assert.match(html, /value="image" data-i18n="kind.image">Images<\/option>/);
});
