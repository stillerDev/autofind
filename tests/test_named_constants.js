// Hard-coded tuning values are named once, with a why-comment, instead of
// being repeated as bare literals across the front-end and the shell.
const fs = require("fs");
const path = require("path");

const root = path.resolve(__dirname, "..");
const read = (file) => fs.readFileSync(path.join(root, file), "utf8");
const html = read("web/minimal.html");
const minimal = read("web/minimal.js");
const screens = read("web/minimal-screens.js");
const app = read("web/app.js");
const appSettings = read("web/app-settings.js");
const config = read("core/config.py");
const api = read("core/api.py");
const indexingService = read("core/indexing_service.py");
const idle = read("core/idle.py");
const rust = read("shell-app/src/main.rs");

function check(name, condition) {
  if (!condition) throw new Error(`${name} failed`);
  console.log(`${name}: OK`);
}

const minimalNames = [
  "MINIMAL_PAGE_SIZE", "EXT_MAX_CHARS", "PREVIEW_CHARS", "HOVER_PREVIEW_CHARS",
  "HOVER_OCR_CHARS", "HOVER_TEXT_CHARS", "PURGE_CONFIRM_MS", "PURGE_RESET_MS",
  "SEARCH_DEBOUNCE_MS", "HOVER_DELAY_MS", "FRESHNESS_POLL_MS",
  "SECONDS_PER_MINUTE", "SECONDS_PER_HOUR", "SECONDS_PER_DAY", "BYTES_PER_KB",
];
for (const name of minimalNames) check(`minimal.js names ${name}`, new RegExp(`const ${name}\\s*=`).test(minimal));

const shared = ["PURGE_CONFIRM_MS", "PURGE_RESET_MS", "SECONDS_PER_MINUTE", "SECONDS_PER_HOUR"];
for (const name of shared) {
  check(`minimal.js defines shared ${name}`, new RegExp(`const ${name}\\s*=`).test(minimal));
  check(`screens use shared ${name}`, screens.includes(name));
}
check("minimal.js loads before screens",
  html.includes('/minimal.js') && html.indexOf('/minimal.js') < html.indexOf('/minimal-screens.js'));
check("screens name the job cadence", /const JOB_POLL_MS\s*=/.test(screens));
check("screens name the progress hide delay", /const PROGRESS_HIDE_MS\s*=/.test(screens));

const appNames = [
  "TOAST_MS", "SEARCH_DEBOUNCE_MS", "RESULT_PAGE_SIZE", "JOB_POLL_MS",
  "HISTORY_LIMIT", "EXPORT_LIMIT", "RECENT_IMAGES_LIMIT", "HOVER_DELAY_MS",
];
for (const name of appNames) check(`app.js names ${name}`, new RegExp(`const ${name}\\s*=`).test(app));
check("app-settings.js names DEFAULT_HUE", /const DEFAULT_HUE\s*=/.test(appSettings));

check("app no longer inlines the result page size",
  !/limit=12/.test(app) && !/limit:\s*["']12["']/.test(app));
check("minimal no longer inlines the page size", !/limit=48/.test(minimal));
check("minimal no longer inlines the preview length", !/chars=1400/.test(minimal));
check("app no longer inlines the export ceiling", !/limit: "5000"/.test(app));

check("config names the file size ceiling", /MAX_FILE_MB_CEILING\s*=/.test(config));
check("config names the path limit", /MAX_PATH_CHARS\s*=/.test(config));
check("api reuses the shared file cap", /MAX_FILE_BYTES/.test(indexingService) && /MAX_FILE_BYTES\s*=/.test(config));
check("api names the checkpoint interval", /WAL_CHECKPOINT_INTERVAL_S\s*=/.test(api));
check("idle names the away threshold", /IDLE_THRESHOLD_S\s*=/.test(idle));
check("shell names the backend port", /const DEFAULT_PORT: u16 = 8765/.test(rust));

for (const file of ["core/extract/plain.py", "core/extract/pdf.py", "core/extract/msgoutlook.py",
                    "core/extract/delimited.py", "core/extract/__init__.py", "core/scanner.py"]) {
  const src = read(file);
  check(`${file} uses the shared file cap`, src.includes("MAX_FILE_BYTES") &&
    !src.includes("20 * 1024 * 1024"));
}
for (const file of ["core/search.py", "core/api.py", "core/query.py", "core/symbols.py", "core/store.py"]) {
  check(`${file} uses the shared text cap`, read(file).includes("MAX_TEXT_FIELD_CHARS"));
}

// Every newly named constant gets a reason, not a restatement of the assignment.
for (const [source, names] of [
  [minimal, minimalNames],
  [screens, ["JOB_POLL_MS", "PROGRESS_HIDE_MS"]],
  [app, appNames],
]) {
  for (const name of names) {
    const at = source.indexOf(`const ${name} =`);
    const lineEnd = source.indexOf("\n", at);
    const line = source.slice(at, lineEnd < 0 ? source.length : lineEnd);
    check(`${name} has a same-line why-comment`, /\/\/\s*\S.{6,}/.test(line));
  }
}
