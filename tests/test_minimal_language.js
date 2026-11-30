// The minimal theme's language switch must actually translate the interface.
// Regression: #screen-lang only wrote localStorage, so picking English/Russian
// changed nothing on screen.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const html = fs.readFileSync(path.join(root, "web/minimal.html"), "utf8");
const mjs = fs.readFileSync(path.join(root, "web/minimal.js"), "utf8");
const sjs = fs.readFileSync(path.join(root, "web/minimal-screens.js"), "utf8");
const i18nSource = fs.readFileSync(path.join(root, "web/i18n.js"), "utf8");

function check(name, condition) {
  if (!condition) throw new Error(`${name} failed`);
  console.log(`${name}: OK`);
}

// The page loads the same translation table as the classic window.
check("minimal loads i18n.js", html.includes('<script src="/i18n.js"></script>'));
check("i18n loads before the theme scripts",
  html.indexOf("/i18n.js") < html.indexOf("/minimal.js") &&
  html.indexOf("/minimal.js") < html.indexOf("/minimal-screens.js"));

// Static markup is translated through data-i18n attributes, the same mechanism
// applyStaticText() already uses in the classic window.
const translated = (html.match(/data-i18n(?:-placeholder|-aria|-title)?="/g) || []).length;
check("static minimal copy carries data-i18n", translated >= 30);
check("search placeholder is translated", html.includes('data-i18n-placeholder="minimal.search.placeholder"'));
check("section title is translated", html.includes('id="section-title" data-i18n="minimal.recent"'));
check("language options are translated",
  ["minimal.lang.auto", "minimal.lang.ru", "minimal.lang.en", "minimal.lang.zh"]
    .every((key) => html.includes(`data-i18n="${key}"`)));

// The select drives the shared language state instead of only remembering it.
check("language change applies the language",
  sjs.includes("setLang(") && sjs.includes("applyStaticText()"));
check("auto keeps the resolved language, not a system override",
  /chosenLang\(\) === "auto" \? currentLang\(\) : chosenLang\(\)/.test(sjs));
check("language choice is still remembered", sjs.includes('autofind.minimal.lang'));
check("language choice is mirrored into the shared key", i18nSource.includes('autofind.lang'));

// Dynamic strings follow the switch too — otherwise half the page stays Russian.
check("render titles come from the table",
  mjs.includes('t("minimal.results")') && mjs.includes('t("minimal.recent")'));
check("relative times come from the table", mjs.includes('t("minimal.time.just")'));
check("sizes come from the table", mjs.includes('"minimal.size.mb"'));
check("progress statuses come from the table", sjs.includes('"minimal.status.scan"'));

// Real translations, exercised through the module's own API.
const i18n = require(path.join(root, "web/i18n.js"));
i18n.setLang("en");
check("English recent title", i18n.t("minimal.recent") === "Recent");
check("English search placeholder", i18n.t("minimal.search.placeholder") === "Search everywhere");
i18n.setLang("ru");
check("Russian recent title", i18n.t("minimal.recent") === "Недавние");
check("Russian search placeholder", i18n.t("minimal.search.placeholder") === "Искать везде");
check("every language has the same keys", i18n.checkTranslations().length === 0);

// Regression: the selector offered 中文 but zh was assigned the English table,
// so choosing Chinese left the whole interface in English.
i18n.setLang("zh");
check("Chinese recent title", i18n.t("minimal.recent") === "最近");
check("Chinese language label", i18n.t("minimal.lang") === "语言");
check("Chinese settings navigation", i18n.t("minimal.side.general") === "常规" &&
  i18n.t("minimal.side.appearance") === "外观" && i18n.t("minimal.side.about") === "关于");
check("Chinese save button", i18n.t("minimal.save") === "保存");
const enTable = Object.fromEntries(Object.keys(i18n.I18N.en)
  .filter((key) => key.startsWith("minimal."))
  .map((key) => [key, i18n.I18N.en[key]]));
const unchanged = Object.keys(enTable).filter((key) => i18n.I18N.zh[key] === enTable[key]);
check("Chinese minimal table is not an English fallback",
  unchanged.length <= 6);  // brand names and bare units stay identical
