// First run in the minimal theme: Kensaku import, folder choice, launch, then
// the existing "How should AutoFind open?" launcher screen.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web/minimal.html"), "utf8");
const js = fs.readFileSync(path.join(root, "web/minimal-screens.js"), "utf8");
const mjs = fs.readFileSync(path.join(root, "web/minimal.js"), "utf8");
const css = fs.readFileSync(path.join(root, "web/welcome.css"), "utf8");
const i18n = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");

function check(name, condition) {
  if (!condition) throw new Error(`${name} failed`);
  console.log(`${name}: OK`);
}

check("setup screen exists", html.includes('id="setup-screen"'));
for (const id of ["setup-scan", "setup-import", "setup-state", "setup-roots",
                  "setup-add", "setup-path", "setup-start", "setup-next", "setup-skip"]) {
  check(`setup has #${id}`, html.includes(`id="${id}"`));
}
check("setup copy is translated",
  ["setup.title", "setup.import", "setup.folders", "setup.launch"]
    .every((key) => html.includes(`data-i18n="${key}"`)));
check("first run opens setup, not the launcher",
  /if \(!onboarded\) showScreen\("setup"\)/.test(js));
check("setup scans kensaku read-only",
  js.includes('api("/api/import/kensaku")') && js.includes("setup-scan"));
check("setup imports kensaku",
  /postJSON\("\/api\/import\/kensaku"/.test(js));
check("setup reads real roots and rules",
  js.includes('api("/api/status")') && js.includes('api("/api/rules")'));
check("setup writes selected roots",
  js.includes('postJSON("/api/rules"') && js.includes("setup-roots"));
check("setup starts indexing with selected roots",
  js.includes('postJSON("/api/index"') && js.includes("startIndex"));
check("setup leads into the launcher",
  js.includes('showScreen("launcher")') && js.includes("setup-next"));
check("setup can be skipped", js.includes("setup-skip"));
check("welcome replay reopens the setup screen",
  js.includes("autofind.minimal.onboarded") &&
  /scr-replay[\s\S]{0,600}showScreen\("setup"\)/.test(js));
check("indexing from setup continues to the launcher when the job is done",
  js.includes("startIndex(true, selectedRoots)") &&
  /advance[\s\S]{0,600}showScreen\("launcher"\)/.test(js));

check("setup has a language switcher like the classic onboarding",
  /id="setup-lang" role="radiogroup"/.test(html) &&
  html.includes('data-lang="en"') && html.includes('data-lang="ru"') &&
  html.includes('data-lang="zh"'));
check("language chips sit in the setup head",
  /ln-head[\s\S]{0,900}id="setup-lang"/.test(html));
check("language chips use the fixed native labels",
  />English<\/button>/.test(html) && />Русский<\/button>/.test(html) &&
  />中文<\/button>/.test(html));
check("language chips route through setLang",
  js.includes("setup-lang") && /setLang\(\w+\.dataset\.lang\)/.test(js));
check("language chips reflect the current language",
  /currentLang\(\)[\s\S]{0,300}aria-checked/.test(js) &&
  js.includes("syncSetupLang()"));

check("setup offers the Windows autostart choice",
  html.includes('id="setup-autostart"') &&
  /setup\.launch[\s\S]{0,700}setup-autostart/.test(html));
check("setup autostart uses the settings wording",
  /data-i18n="minimal\.autostart"[\s\S]{0,300}setup-autostart/.test(html) &&
  /data-i18n="minimal\.autostart\.note"[\s\S]{0,300}setup-autostart/.test(html));
check("setup autostart syncs with the real state",
  js.includes('if (name === "setup") { refreshAutostart(); syncSetup(); }') &&
  mjs.includes('["set-autostart", "scr-autostart", "setup-autostart"]') &&
  mjs.includes('api("/api/autostart")'));
check("setup autostart writes the choice",
  js.includes('$("setup-autostart").addEventListener("change"') &&
  js.includes('changeAutostart(event.target.checked') &&
  mjs.includes('postJSON("/api/autostart"'));

check("the scoped welcome stylesheet is linked", html.includes('href="/welcome.css"') &&
  css.includes("#setup-screen .wc-grid") && css.includes("#setup-screen .wc-actions"));
check("setup keeps scrollable content separate from its actions",
  /#setup-screen \.ln-shell\s*\{[^}]*grid-template-rows:[^;]*minmax\(0,1fr\) auto/.test(css) &&
  /#setup-screen \.setup-page\s*\{[^}]*overflow:\s*auto/.test(css));
check("setup carries the brand icon", html.includes("ln-brand") &&
  /ln-brand[\s\S]{0,200}brand-icon/.test(html));
check("setup entry motion is gated", css.includes("prefers-reduced-motion") &&
  /animation:\s*none/.test(css));

for (const lang of ["en", "ru", "zh"]) {
  for (const key of ["setup.title", "setup.import", "setup.folders", "setup.launch"]) {
    check(`${lang} has ${key}`, new RegExp(`^\\s*"${key.replace(".", "\\.")}":`, "m").test(i18n));
  }
}
