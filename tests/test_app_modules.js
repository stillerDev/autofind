const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web", "index.html"), "utf8");
const spec = fs.readFileSync(path.join(root, "AutoFind.spec"), "utf8");
const app = fs.readFileSync(path.join(root, "web", "app.js"), "utf8");
const settings = fs.readFileSync(path.join(root, "web", "app-settings.js"), "utf8");
const filters = fs.readFileSync(path.join(root, "web", "app-filters.js"), "utf8");
const preview = fs.readFileSync(path.join(root, "web", "app-preview.js"), "utf8");
const search = fs.readFileSync(path.join(root, "web", "app-search.js"), "utf8");
const userData = fs.readFileSync(path.join(root, "web", "app-user-data.js"), "utf8");
const scripts = [...html.matchAll(/<script\s+src="([^"]+)"\s*><\/script>/g)]
  .map((match) => match[1]);

test("classic page loads UI declarations before app initialization", () => {
  assert.ok(scripts.includes("/i18n.js"));
  assert.ok(scripts.includes("/app-settings.js"));
  assert.ok(scripts.includes("/app-filters.js"));
  assert.ok(scripts.includes("/app-preview.js"));
  assert.ok(scripts.includes("/app-search.js"));
  assert.ok(scripts.includes("/app-user-data.js"));
  assert.ok(scripts.includes("/app.js"));
  assert.ok(scripts.indexOf("/i18n.js") < scripts.indexOf("/app-settings.js"));
  assert.ok(scripts.indexOf("/app-settings.js") < scripts.indexOf("/app-filters.js"));
  assert.ok(scripts.indexOf("/app-filters.js") < scripts.indexOf("/app-preview.js"));
  assert.ok(scripts.indexOf("/app-preview.js") < scripts.indexOf("/app-search.js"));
  assert.ok(scripts.indexOf("/app-search.js") < scripts.indexOf("/app-user-data.js"));
  assert.ok(scripts.indexOf("/app-user-data.js") < scripts.indexOf("/app.js"));
  assert.ok(filters.includes("function renderQueryChips()"));
  assert.ok(filters.includes("async function loadServerHistory()"));
  assert.ok(filters.includes("function builtFilterTokens()"));
  assert.ok(filters.includes("function paintCalendar()"));
  assert.ok(filters.includes("function suggestItems("));
  assert.ok(!app.includes("function builtFilterTokens("));
  assert.ok(!app.includes("function renderQueryChips()"));
  assert.ok(settings.includes("function loadLook()"));
  assert.ok(settings.includes("function setSettings("));
  assert.ok(settings.includes("function renderPrivacy("));
  assert.ok(settings.includes("async function pollSeal("));
  assert.ok(!app.includes("function renderPrivacy("));
  assert.ok(settings.includes("const DEFAULT_HUE = 205;"));
  assert.ok(!app.includes("function loadLook("));
  assert.ok(preview.includes("async function openPreview("));
  assert.ok(preview.includes("async function openSimilar("));
  assert.ok(preview.includes("function openWhy("));
  assert.ok(!app.includes("function openPreview("));
  assert.ok(search.includes("async function runSearch("));
  assert.ok(search.includes("function renderResults("));
  assert.ok(!app.includes("async function runSearch("));
  assert.ok(userData.includes("function renderIdle("));
  assert.ok(userData.includes("async function loadPersonal("));
  assert.ok(userData.includes("function paintPersonal("));
  assert.ok(userData.includes("async function togglePin("));
  assert.ok(userData.includes("async function addAlias("));
  assert.ok(userData.includes("async function submitAnnotate("));
  assert.ok(!app.includes("async function togglePin("));
  assert.ok(!app.includes("function renderIdle("));
});

test("web directory remains part of the one-folder package", () => {
  assert.match(spec, /\('web',\s*'web'\)/);
});
