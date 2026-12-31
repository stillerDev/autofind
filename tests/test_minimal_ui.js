// Static contract for the minimal menu: the dark catalog palette, the inset card
// grid, no inline scripts (the server CSP rejects them) and real API wiring.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web/minimal.html"), "utf8");
const css = fs.readFileSync(path.join(root, "web/minimal.css"), "utf8");
const js = fs.readFileSync(path.join(root, "web/minimal.js"), "utf8");

function check(name, condition) {
  if (!condition) throw new Error(`${name} failed`);
  console.log(`${name}: OK`);
}

// Palette taken from the reference screenshot.
check("catalog canvas is near-black", css.includes("--bg: #101113"));
check("catalog card surface is dark gray", css.includes("--surface: #1c1e22"));
check("status green matches the app accent", css.includes("--green: #3ecf8e"));
check("catalog uses typed inset cards and local thumbnail layer",
  js.includes("tile-badge") && js.includes("tile-open") &&
  js.includes('loading="lazy"') && js.includes("/api/thumb?id=${id}") &&
  css.includes(".tile-visual") && css.includes(".tile-watermark"));
check("thumbnail failures retain typed placeholder", js.includes('classList.remove("has-image")'));
check("Kensaku comparison starts hidden inside the gear menu",
  /id="menu-compare"[^>]*hidden/s.test(html) &&
  !/<div class="filters"[^>]*>[\s\S]*?id="compare-toggle"[^>]*>[\s\S]*?<\/div>/.test(html.split('id="compare-settings"')[0]));

// Markup and CSP.
for (const id of ["q", "gear", "menu", "grid", "status", "refresh", "details"]) {
  check(`html has #${id}`, html.includes(`id="${id}"`));
}
check("no inline script tag", !/<script(?![^>]*\bsrc=)/.test(html));
check("script is same-origin", html.includes('<script src="/minimal.js">'));

// Behaviour.
check("recent feed", js.includes("/api/recent?limit=${MINIMAL_PAGE_SIZE}") &&
  js.includes("const MINIMAL_PAGE_SIZE = 48"));
check("search feed", js.includes("/api/search?q="));
check("open and reveal", js.includes("/api/${reveal ? \"reveal\" : \"open\"}"));
check("details from preview", js.includes("/api/preview?id="));
check("keyboard navigation", ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp", "Home", "End"]
  .every((key) => js.includes(`case "${key}"`)));
check("html is escaped before innerHTML", js.includes("const esc = (value)"));
check("reduced motion respected", css.includes("prefers-reduced-motion: reduce"));
check("responsive grid", css.includes("grid-template-columns: repeat(auto-fill"));

// Light theme toggle sits to the left of the gear and persists its choice.
check("theme button exists", html.includes('id="theme-btn"'));
check("theme button is labelled", html.includes('aria-label="Светлая тема"'));
check("theme button keeps the sun and can hide its rays",
  html.includes('class="icon-sun"') && html.includes('class="sun-rays"'));
check("theme button carries a crescent for light mode", html.includes('class="moon-core"'));
check("theme button precedes gear", html.indexOf("theme-btn") < html.indexOf('id="gear"'));
check("light theme tokens", css.includes('[data-theme="light"]'));
check("theme choice is persisted", js.includes("autofind.minimal.theme"));
check("gear is the smooth cog, not the spiky one",
  html.includes("M19.4 15a1.65") && html.includes('stroke-width="1.6"') &&
  !html.includes("M19.40 12.00"));

// Self-contained settings: every switch stays on this page and reaches an API.
for (const id of ["settings-panel", "set-watch", "set-idle", "set-autostart",
                  "set-privacy", "set-theme", "set-categories", "set-purge"]) {
  check(`settings has #${id}`, html.includes(`id="${id}"`));
}
check("settings opens in place", js.includes("openSettings(true)"));
for (const route of ["/api/watch", "/api/autostart", "/api/privacy/categories",
                     "/api/privacy/purge"]) {
  check(`settings calls ${route}`, js.includes(route));
}
check("switches are styled", css.includes('.set-row input[type="checkbox"]'));
check("dark theme drops the sun", css.includes(".sun-core { display: none"));
check("dark theme shows the crescent", css.includes(".moon-core { display: block"));
check("theme knob moves right in dark mode", css.includes("translateX(18px)"));
check("search pauses while settings are open", js.includes("searchSuspended()"));
check("small labels use the readable muted color",
  /\.count\s*\{\s*color:\s*var\(--muted\);/.test(css) &&
  /\.grid\.detailed \.details-line\s*\{[^}]*color:\s*var\(--muted\);/s.test(css));
check("search placeholder keeps the dim tone",
  /#q::placeholder\s*\{\s*color:\s*var\(--muted-dim\);/.test(css));
check("legacy palette tokens remain for detailed view",
  ["--bg: #0e0e10", "--surface: #1b1b1e", "--border: #2b2b30", "--text: #f4f4f6",
   "--muted: #8a8a92", "--green: #3ecf8e"].every((token) => css.includes(token)));
check("settings swallow the wheel", js.includes('"wheel"'));

// Detailed menu: real blurred wallpaper, search stays, five icons instead of
// the gear dropdown; the gear itself is the smooth cog in both menu styles.
check("detailed mode puts the wallpaper behind the app",
  html.includes('class="detailed-bg"') && css.includes("fon.jpg") &&
  css.includes("blur("));
check("wallpaper sits under the content",
  /\.detailed-bg\s*\{[^}]*z-index:\s*-1/.test(css));
check("detailed never hides the search field",
  !/body\.detailed[^{]*(\.search-wrap|#q)[^{]*\{[^}]*display:\s*none/.test(css));
check("detailed hides the dropdown gear and the theme pill",
  css.includes("body.detailed #gear") && css.includes("body.detailed #theme-btn"));
check("detailed shows five icon actions",
  (html.match(/class="detailed-actions"/g) || []).length === 1 &&
  ["theme", "refresh", "launcher-screen", "settings-screen", "classic"]
    .every((action) => html.includes(`data-action="${action}"`)));
check("detailed actions are wired in minimal.js",
  js.includes('detailed-actions') && js.includes("loadStats()"));
check("detailed applies on the body, not only the grid",
  js.includes('classList.toggle("detailed"') &&
  js.includes('document.body.classList.toggle("detailed"'));
check("gear is the smooth cog in both styles",
  (html.match(/M19\.4 15a1\.65/g) || []).length >= 1);

/* ------------------------------------------------- quick filters over the grid */

const i18nSource = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");

check("quick filter chips sit above the grid",
  html.indexOf('id="grid-filters"') >= 0 &&
  html.indexOf('id="grid-filters"') < html.indexOf('id="grid"'));
check("filter chips cover docs, images and screenshots",
  ["docs", "image", "screenshot"]
    .every((kind) => html.includes(`data-filter="${kind}"`)));
check("one chip starts active (all files)",
  /data-filter="" class="chip on"|class="chip on" data-filter=""/.test(html));
check("date sort chip starts on newest",
  html.includes('id="sort-order"') &&
  /id="sort-order"[\s\S]{0,200}minimal\.sort\.new/.test(html));
check("filter labels are translated",
  ["minimal.filter.all", "minimal.filter.docs", "minimal.filter.image",
   "minimal.filter.screenshot", "minimal.sort.new"]
    .every((key) => html.includes(`data-i18n="${key}"`)));
for (const lang of ["en", "ru", "zh"]) {
  const table = i18nSource.split(`I18N.${lang} = {`)[1] || i18nSource;
  check(`${lang} carries the filter labels`,
    ["minimal.filter.docs", "minimal.filter.image", "minimal.filter.screenshot",
     "minimal.sort.new", "minimal.sort.old"]
      .every((key) => new RegExp(`"${key.replace(".", "\\.")}":`).test(table)));
}
check("chips drive both endpoints",
  /state\.filter[\s\S]{0,200}state\.order[\s\S]{0,600}\/api\/search/.test(js) &&
  js.includes("state.filter") && js.includes("state.order"));
check("search starts with relevance and still allows both date directions",
  /searchSort:\s*"best"/.test(js) && js.includes('const modes = ["best", "newest", "oldest"]') &&
  js.includes('const sort = state.searchSort'));
check("recent flips with the order chip",
  js.includes("&order=asc"));
check("chip clicks reload the grid",
  js.includes('$("grid-filters").addEventListener("click"') &&
  /data-filter[\s\S]{0,300}load\(\)/.test(js));
check("sort label follows the language switch",
  js.includes("syncSortChip") && /refreshMinimalText[\s\S]{0,300}syncSortChip|syncSortChip\(\);/.test(js));

/* --------------------------------------------------- watch-mode status dot */

check("status dot is the watch indicator",
  /class="dot" id="watch-dot"|id="watch-dot"[\s\S]{0,200}class="dot"/.test(html) ||
  /id="watch-dot"[\s\S]{0,100}class="dot"|class="dot[\s\S]{0,100}id="watch-dot"/.test(html));
check("watch dot is announced to assistive tech",
  /watch-dot[\s\S]{0,300}minimal\.watch\.aria/.test(html));
check("dot mirrors the real watch state",
  js.includes("function syncWatchDot") && /syncWatchDot[\s\S]{0,300}prefs\.watch/.test(js));
check("watch state is fetched on startup",
  /loadWatchState[\s\S]{0,200}loadStats\(\)|loadStats\(\);[\s\S]{0,100}loadWatchState\(\)/.test(js) &&
  js.includes('api("/api/watch")'));
check("toggles keep the dot in step",
  /loadSettings[\s\S]{0,900}acceptWatchState\(watch, revision\)/.test(js) &&
  /syncWatchControls[\s\S]{0,1200}syncWatchDot\(\)/.test(js) &&
  /applyWatch\(previous\)[\s\S]{0,900}syncWatchControls\(\)/.test(js));
check("an idle dot looks idle",
  css.includes(".dot.off") && !/\.dot\.off\s*{[^}]*background:\s*var\(--green\)/.test(css));
check("watch motion remains optional in detailed view",
  css.includes("@keyframes") && css.includes("watch-pulse") &&
  css.split("@media (prefers-reduced-motion").length >= 2);
check("watch dot labels are translated",
  html.includes('data-i18n-aria="minimal.watch.aria"') &&
  html.includes('data-i18n-title="minimal.watch.on"') &&
  js.includes("minimal.watch.off"));
for (const lang of ["en", "ru", "zh"]) {
  const table = i18nSource.split(`I18N_EXTRA_MINIMAL_${lang.toUpperCase()} = {`)[1] || i18nSource;
  check(`${lang} carries the watch labels`,
    ["minimal.watch.aria", "minimal.watch.on", "minimal.watch.off"]
      .every((key) => new RegExp(`"${key.replace(".", "\\.")}":`).test(table)));
}
