// First run in the minimal theme: Kensaku import, folder choice, launch, then
// the existing "How should AutoFind open?" launcher screen.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web/minimal.html"), "utf8");
const js = fs.readFileSync(path.join(root, "web/minimal-screens.js"), "utf8");
const css = fs.readFileSync(path.join(root, "web/minimal-screens.css"), "utf8");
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
  js.includes("startIndex(true)") &&
  /advance[\s\S]{0,600}showScreen\("launcher"\)/.test(js));

check("setup uses the shared tokens", css.includes("#setup-screen") &&
  css.includes("var(--surface)") && css.includes("var(--muted)"));
check("setup fills the screen like the launcher",
  css.includes("#setup-screen { display: block; padding: 26px 30px 84px") &&
  /#setup-screen \.setup-page\s*\{[^}]*margin:\s*0 auto/.test(css));
check("setup carries the brand icon", html.includes("ln-brand") &&
  /ln-brand[\s\S]{0,200}brand-icon/.test(html));
check("setup entry motion is gated", css.includes("prefers-reduced-motion") &&
  css.includes("opacity") && css.includes("translateY"));

for (const lang of ["en", "ru", "zh"]) {
  for (const key of ["setup.title", "setup.import", "setup.folders", "setup.launch"]) {
    check(`${lang} has ${key}`, new RegExp(`^\\s*"${key.replace(".", "\\.")}":`, "m").test(i18n));
  }
}
