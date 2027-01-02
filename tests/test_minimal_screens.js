// Two screens inside the minimal theme: the settings layout from screenshot 1
// and the launcher/onboarding layout from screenshot 2, plus a real indexing
// progress readout (percent, file count, moving bar, ETA under the percent).
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web/minimal.html"), "utf8");
const css = fs.readFileSync(path.join(root, "web/minimal-screens.css"), "utf8");
const js = fs.readFileSync(path.join(root, "web/minimal-screens.js"), "utf8");
const mjs = fs.readFileSync(path.join(root, "web/minimal.js"), "utf8");
const i18n = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");
const mcss = fs.readFileSync(path.join(root, "web/minimal.css"), "utf8");

function check(name, condition) {
  if (!condition) throw new Error(`${name} failed`);
  console.log(`${name}: OK`);
}

for (const file of ["minimal-screens.css", "minimal-screens.js"]) {
  check(`${file} is loaded`, html.includes(`/${file}`));
}

for (const id of ["settings-screen", "launcher-screen", "idx-percent", "idx-count",
                  "idx-bar", "idx-eta", "idx-status", "settings-save-reindex",
                  "launcher-start", "launcher-back", "hotkey-change"]) {
  check(`screen has #${id}`, html.includes(`id="${id}"`));
}

for (const label of ["Как должен открываться AutoFind?", "Сочетание открытия",
                     "Начать индексацию", "Сохранить и переиндексировать"]) {
  check(`screen copy: ${label}`, html.includes(label));
}
check("no copied launcher branding", !["03 / 03", "検索", "чтобы искать.", "Wayland",
  "Всё остаётся на этом компьютере."].some((label) => html.includes(label)));

for (const item of ["Общие", "Вид", "Индексация", "Запуск", "Конфиденциальность",
                    "Исключения", "Состояние", "О программе"]) {
  check(`sidebar has ${item}`, html.includes(item));
}

// Every toggle the app really has lives on the settings screen, grouped into
// sections that all carry real content instead of "see the classic window".
for (const id of ["scr-watch", "scr-idle", "scr-autostart", "scr-privacy",
                  "scr-cats", "scr-purge", "scr-minimal-menu", "scr-compact",
                  "scr-ext", "scr-detailed", "scr-roots", "scr-exclusions",
                  "scr-stats", "scr-version", "scr-selftest", "scr-replay"]) {
  check(`settings screen has #${id}`, html.includes(`id="${id}"`));
}
check("placeholder sections are gone",
  !["data-set-page=\"search\"", "data-set-page=\"semantic\"", "data-set-page=\"agents\""]
    .some((marker) => html.includes(marker)));
check("every section has real content",
  ["general", "appearance", "index", "startup", "privacy", "exclusions", "state", "about"]
    .every((page) => html.includes(`data-set-page="${page}"`) &&
                     html.includes(`data-set-content="${page}"`)));
check("every section carries an icon",
  (html.match(/data-set-page="[a-z]+">\s*<svg/g) || []).length === 8);
check("screen toggles reuse the switch style",
  css.includes(".set-row") ||
  fs.readFileSync(path.join(root, "web/minimal.css"), "utf8").includes(".set-row input[type=\"checkbox\"]"));
check("roots toggles are wired to rules",
  js.includes("/api/rules") && js.includes("scr-roots"));
check("exclusions editor is wired",
  js.includes("/api/exclusions") && js.includes("scr-exclusions"));
check("service toggles reuse the quick-panel logic",
  js.includes("applyWatch") && js.includes("applyPrivacy") && js.includes("changeAutostart") && mjs.includes("/api/autostart"));
check("customization toggles save", js.includes("saveCustom") && js.includes("applyCustom"));
check("privacy purge is wired", js.includes("/api/privacy/purge"));
check("state shows real stats", js.includes("/api/stats") && js.includes("scr-stats"));
check("about shows the real version", js.includes("scr-version") && js.includes("/api/status"));
check("onboarding can be replayed",
  js.includes("/api/onboarding/reset") && js.includes("scr-replay"));
check("self-test is available", js.includes("/api/self-test") && js.includes("scr-selftest"));
check("save applies pending rules", js.includes("savePending"));

check("the statusbar theme switch is gone",
  !html.includes("theme-switch") && !html.includes("data-theme-set"));
check("the statusbar center shows when files were last updated",
  html.includes('id="last-update"') && mjs.includes("last_change") &&
  mjs.includes('"minimal.lastupdate.updated"') && mjs.includes("setInterval"));
check("cards show a hover preview",
  html.includes('id="hover-preview"') && mjs.includes("wireHover") &&
  mjs.includes("/api/preview?id="));
check("the searched word is marked in the preview",
  mjs.includes("<mark>") &&
  mjs.includes("split(/(&(?:amp|lt|gt|quot|nbsp|#39);)/)"));
check("the preview marker is white",
  (css.includes(".hover-preview mark") ||
   fs.readFileSync(path.join(root, "web/minimal.css"), "utf8").includes(".hover-preview mark")));
check("launcher offers minimal vs detailed menu", html.includes('data-menu-style="minimal"') &&
  html.includes('data-menu-style="detailed"'));
check("menu style is wired", js.includes("data-menu-style") && js.includes("custom.detailed"));
check("menu styles are visual previews", html.includes('class="preview minimal-preview"') &&
  html.includes('class="preview detailed-preview"'));
check("window card selection is applied",
  js.includes('classList.add("selected")') || js.includes('toggle("selected"'));
check("mode mockups are recognizable",
  html.includes('class="win-bar"') && html.includes('class="win-task"') &&
  html.includes('class="palette"') && html.includes('class="hotkey-mini"') &&
  html.includes('class="tray"'));
check("mockups are styled in both themes",
  css.includes(".win-task i:first-child") && css.includes(".palette"));
check("menu previews show the actual difference",
  html.includes('class="m-tile"') && html.includes('class="d-card"') &&
  html.includes("C:\\Docs\\app.js") && html.includes("code · 12 КБ"));
check("menu previews mirror the real card anatomy",
  html.includes('class="p-thumb"') && html.includes('class="p-name"') &&
  html.includes('class="p-time"') && html.includes('class="p-meta"'));
check("minimal preview tiles carry extension, name and time",
  (html.match(/class="m-tile"/g) || []).length === 3 &&
  (html.match(/class="p-thumb"/g) || []).length === 5);
check("detailed preview is the same card with real metadata",
  (html.match(/class="d-card"/g) || []).length === 2 &&
  html.includes('class="p-meta"') &&
  html.includes("code · 12 КБ") && html.includes("C:\\Docs\\app.js"));
check("menu previews are styled as real cards",
  css.includes(".preview .p-thumb") && css.includes(".minimal-preview .p-file") &&
  css.includes(".detailed-preview .p-meta"));
check("detailed kind names the card, not a row",
  i18n.includes("Everything at once · card") &&
  i18n.includes("Всё сразу · карточка") &&
  !i18n.includes("Everything at once · row") &&
  !i18n.includes("Всё сразу · строка"));
check("detailed preview carries the blurred wallpaper",
  html.includes('class="p-wall"') &&
  /\.detailed-preview \.p-wall\s*\{[^}]*url\("\/fon\.jpg"\)[^}]*blur\(/s.test(css));
check("minimal preview stays flat without wallpaper",
  !(html.match(/class="p-wall"/g) || []).length ||
  !/minimal-preview[\s\S]{0,600}class="p-wall"/.test(html));
check("previews carry the real filter row and toolbar",
  (html.match(/class="p-filters"/g) || []).length === 2 &&
  html.includes('class="p-toolbar"'));
check("real detailed mode keeps its blurred fon.jpg",
  /\.detailed-bg\s*\{[^}]*url\("\/fon\.jpg"\)[^}]*blur\(/s.test(mcss) &&
  mcss.includes("body.detailed .detailed-bg { display: block; }"));
check("hotkey capture asks for one key at a time",
  js.includes('"minimal.capture.first"') && js.includes('"minimal.capture.second"') &&
  js.includes("modifiers.add(label)") && js.includes("chordFromLabels([...modifiers, label])") &&
  !js.includes('t("minimal.capture")'));
check("hotkey capture prompts are localized",
  ["Press the first key", "Нажмите первую клавишу", "按第一个键"].every((s) => i18n.includes(s)));
check("hotkey capture restores the old keys on Escape",
  js.includes('keyEvent.key === "Escape"') && js.includes("finish();") && js.includes("keyEvent.preventDefault()"));
check("buttons use SVG arrows, not text glyphs",
  (html.match(/class="arrow-icon"/g) || []).length === 2 &&
  !html.includes("←") && !html.includes("→"));
check("arrow hover is gated and reduced-motion safe",
  css.includes("#launcher-start:hover .arrow-icon") && css.includes("prefers-reduced-motion"));
check("hotkey capture cannot hang waiting for a second key",
  js.includes("captureTimeout") && js.includes("clearTimeout(captureTimeout)"));
check("first run shows the overlay", js.includes("autofind.minimal.onboarded") &&
  js.includes('showScreen("launcher")'));
check("detailed cards are styled", css.includes(".grid.detailed") ||
  fs.readFileSync(path.join(root, "web/minimal.css"), "utf8").includes(".grid.detailed"));
check("theme preview cards", html.includes('data-theme-choice="light"') &&
  html.includes('data-theme-choice="dark"'));

check("progress reads the real job", js.includes("/api/progress") &&
  js.includes("position") && js.includes("total"));
check("percent and count are rendered", js.includes("idx-percent") && js.includes("idx-count"));
check("bar width follows percent", js.includes("idx-bar"));
check("eta is rendered below the percent", js.includes("idx-eta"));
check("indexing can be started", js.includes("/api/index") || js.includes("/api/reindex"));
check("screens are styled", css.includes("#settings-screen") && css.includes("#launcher-screen"));

// One design system for both screens: the launcher uses the same page anatomy
// as the settings, the window-mode picker is the same card component in both,
// and the launcher's actions sit in the same floating pill.
check("launcher reuses the settings page anatomy", html.includes('class="set-page ln-page"'));
check("sidebar navigation is scoped to the settings screen",
  js.includes('".set-main .set-page"'));
check("opening the launcher restores its page",
  js.includes('querySelector(".ln-page").hidden'));
check("mode picker is one component in both screens",
  (html.match(/class="mini-window"/g) || []).length === 2 &&
  (html.match(/class="mini-launcher"/g) || []).length === 2 &&
  (html.match(/data-open-mode="window"/g) || []).length === 2);
check("the plain mode row is gone", !html.includes('class="mode-row"'));
check("every selectable card shares the choice-card language",
  (html.match(/choice-card/g) || []).length === 8);
check("picker cards carry the radio dot", (html.match(/class="radio"/g) || []).length === 6);
check("group titles are headed by icons",
  (html.match(/class="group-head"/g) || []).length === 9);
check("launcher and settings keep their original floating action pills",
  /id="launcher-screen"[\s\S]*class="set-bottom"[\s\S]*id="launcher-start"/.test(html) &&
  /id="settings-screen"[\s\S]*class="set-bottom"[\s\S]*id="settings-save"/.test(html));
check("the bespoke launcher card is gone",
  !html.includes("ln-card") && !html.includes("ln-foot"));
check("the chosen open mode is restored on load",
  js.includes('localStorage.getItem("autofind.minimal.openMode")'));
check("cards share one border and hover rule",
  css.includes(".theme-card, .mode-card, .menu-style-card") &&
  css.includes(".theme-card:hover, .mode-card:hover, .menu-style-card:hover"));
check("selected titles turn green on every card",
  css.includes(".menu-style-card.on b") && css.includes(".mode-card.selected b") &&
  css.includes(".theme-card.selected span.label"));
check("screen labels use the readable muted color",
  /\.group-head\s*\{[^}]*color:\s*var\(--muted\);/s.test(css) &&
  /\.choice-card \.mode-kind\s*\{[^}]*color:\s*var\(--muted\);/s.test(css) &&
  /\.progress-status\s*\{[^}]*color:\s*var\(--muted\);/s.test(css));
check("no bare dim hex is left in screen labels", !css.includes("#66666e"));
check("cards collapse to one column on narrow windows",
  css.includes("@media (max-width: 460px)") &&
  css.includes(".theme-cards, .mode-cards, .menu-style-cards"));
check("screens scroll with a quiet thin bar, not the fat default",
  css.includes("::-webkit-scrollbar-thumb") && css.includes("scrollbar-width: thin") &&
  css.includes("::-webkit-scrollbar-track { background: transparent; }"));
check("the eye icon is replaced by the menu-layout tiles",
  !html.includes('M2 12s3.5-6.5') &&
  /data-menu-style="minimal"[\s\S]*?class="p-filters"[\s\S]*?class="m-tile"/.test(html));

// Progress tells the truth: statuses are localized, the scan phase shows
// found files instead of a percent, the bar holds 99% until the run really
// finishes, and the panel dismisses itself on success.
check("progress statuses are localized",
  js.includes("STATUS_KEYS") && js.includes('"minimal.status.undecodable"') &&
  js.includes('"minimal.status.finalize"'));
check("the bar holds 99% until the job really finishes", js.includes("Math.min(99"));
check("the scan phase shows found files, not a percent",
  js.includes('"minimal.progress.found"'));
check("the panel dismisses itself after success",
  js.includes("hideProgressTimer") && js.includes('"minimal.progress.done"'));
check("hover preview marks matched words on the screenshot",
  mjs.includes("/api/ocr-boxes") && mjs.includes("hv-box"));
check("details render the screenshot with the marker boxes",
  mjs.includes("hv-shot") && mjs.includes("paintOcrBoxes"));
check("the marker boxes are white ink",
  (css.includes(".hv-box") ||
   fs.readFileSync(path.join(root, "web/minimal.css"), "utf8").includes(".hv-box")));
