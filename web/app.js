/* AutoFind — glass aurora front-end.

   The server (core/api.py) owns the data; this file owns the window. Sections:
   helpers → hotkeys → theme/look → search → cards → idle → drawer panes →
   duplicates → modals → onboarding → boot. Every user-visible string comes
   from i18n.js via t(); nothing is written inline. */

"use strict";

/* ------------------------------------------------------------------ helpers */

// Tuning values that appear in more than one flow. Naming them keeps the search
// box, the job poller and the preview surfaces from drifting apart.
const TOAST_MS = 3200;              // long enough to read a one-line notice
const SEARCH_DEBOUNCE_MS = 150;     // typing settles before a query goes out
const RESULT_PAGE_SIZE = 12;        // search, export and similar hits share one page
const JOB_POLL_MS = 450;            // two pollers watch the same index job
const FRESHNESS_POLL_MS = 30000;    // file timestamps change far slower than this
const HISTORY_LIMIT = 40;           // keeps the local query log from growing forever
const EXPORT_LIMIT = 5000;          // bounds a download to a browser-friendly size
const RECENT_IMAGES_LIMIT = 6;      // request and displayed card count must match
const HOVER_DELAY_MS = 380;         // skip cards the pointer only crosses
const HOVER_PREVIEW_CHARS = 500;    // hover stays cheap; details show the rest
const QUICKLOOK_PREVIEW_CHARS = 1600; // enough context for the details panel

const $ = (id) => document.getElementById(id);

function esc(value) {
  return String(value ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

// The server writes a fresh token into <head> on every boot; only a document
// from this origin can read it, and only same-origin script can send it as a
// header. Without it every /api call from a browser is refused.
function afToken() {
  const meta = document.querySelector('meta[name="af-token"]');
  return meta ? meta.content : "";
}

// <img>, CSS backgrounds, EventSource and downloads cannot set a header, so
// their /api URLs carry the same per-boot token in the query string.
function tokenUrl(url) {
  const token = afToken();
  if (!token || !String(url).startsWith("/api/")) return url;
  return url + (url.includes("?") ? "&" : "?") + "t=" + encodeURIComponent(token);
}

async function api(path, options) {
  const init = { ...(options || {}) };
  const token = afToken();
  if (token) init.headers = { ...(init.headers || {}), "X-AutoFind-Token": token };
  const response = await fetch(path, init);
  if (!response.ok) {
    let detail = response.statusText;
    try { detail = (await response.json()).error || detail; } catch (e) { /* keep */ }
    throw new Error(detail);
  }
  return response.json();
}

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

function toast(message) {
  const el = $("toast");
  el.textContent = message;
  el.classList.add("show");
  clearTimeout(el._timer);
  el._timer = setTimeout(() => el.classList.remove("show"), TOAST_MS);
}

function downloadUrl(url, name) {
  // A navigation cannot carry a header, so the export URL carries the token.
  url = tokenUrl(url);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function basename(path) {
  return String(path).split("\\").pop().split("/").pop();
}

function shortPath(path) {
  const parts = String(path).split(/[\\/]/);
  return parts.length > 3 ? `${parts[0]}\\…\\${parts.slice(-2).join("\\")}` : path;
}

function fmtSize(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1073741824) return `${(value / 1073741824).toFixed(1)} ${t("unit.gb")}`;
  if (value >= 1048576) return `${(value / 1048576).toFixed(1)} ${t("unit.mb")}`;
  if (value >= 1024) return `${Math.round(value / 1024)} ${t("unit.kb")}`;
  return `${value} ${t("unit.b")}`;
}

/* The index size in the stat grid: two tiers are all a person reads — GB when
   the index is heavy, MB when it is not. */
function sizeLabel(bytes) {
  const value = Number(bytes) || 0;
  if (value >= 1073741824) return `${(value / 1073741824).toFixed(1)} ${t("unit.gb")}`;
  return `${(value / 1048576).toFixed(1)} ${t("unit.mb")}`;
}

function fmtDate(timestamp) {
  if (timestamp == null || timestamp === "") return "";
  return new Date(Number(timestamp) * 1000).toLocaleDateString(undefined, {
    day: "numeric", month: "short", year: "numeric",
  });
}

const KIND_LABEL = {
  docs: "DOC", docx: "DOC", pdf: "PDF", image: "IMG",
  code: "PY", email: "EML", archive: "ZIP",
};

function ui(key, vars) {
  return t(key, vars);
}

/* The snippet the server returns is already anchored on the first matched
   term; this trims it to about ten words around that word so the card shows
   the match in context instead of a paragraph. */
function snippetWindow(text, query) {
  const words = String(text || "").split(/\s+/).filter(Boolean);
  if (words.length <= 11) return words.join(" ");
  const terms = String(query || "").toLowerCase().split(/\s+/)
    .filter((word) => word.length >= 3);
  let index = -1;
  for (let i = 0; i < words.length; i += 1) {
    const word = words[i].toLowerCase();
    if (terms.some((term) => word.includes(term))) { index = i; break; }
  }
  if (index === -1) index = 0;
  let start = Math.max(0, index - 4);
  const end = Math.min(words.length, start + 11);
  start = Math.max(0, end - 11);
  const prefix = start > 0 ? "… " : "";
  const suffix = end < words.length ? " …" : "";
  return prefix + words.slice(start, end).join(" ") + suffix;
}

function highlight(text, query, minLength = 3) {
  // Escape here, not in the caller: every call site feeds raw indexed file
  // content into this function, and its output goes straight into innerHTML.
  const safe = esc(text);
  const terms = [...new Set(String(query || "").toLowerCase().split(/\s+/).filter(Boolean))]
    .filter((word) => word.length >= minLength);
  if (!terms.length) return safe;
  const pattern = new RegExp(
    `(${terms.map((word) => word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`,
    "gi",
  );
  // Highlight only outside the entities esc() just created. A one-letter
  // query must not turn `&amp;` into `&<mark>a</mark>mp;`.
  return safe.split(/(&(?:amp|lt|gt|quot|nbsp|#39);)/).map((part) =>
    /^&(?:amp|lt|gt|quot|nbsp|#39);$/.test(part)
      ? part
      : part.replace(pattern, "<mark>$1</mark>")
  ).join("");
}

/* ------------------------------------------------- convenience: pure helpers */

function fmtAge(seconds) {
  const value = Number(seconds);
  if (!Number.isFinite(value) || value < 0) return "";
  if (value < 60) return `${Math.round(value)}s`;
  if (value < 3600) return `${Math.round(value / 60)}m`;
  if (value < 86400) return `${Math.round(value / 3600)}h`;
  return `${Math.round(value / 86400)}d`;
}

function storageGet(key, fallback) {
  try {
    const raw = localStorage.getItem(key);
    return raw === null ? fallback : JSON.parse(raw);
  } catch (error) {
    return fallback;
  }
}

function storageSet(key, value) {
  try { localStorage.setItem(key, JSON.stringify(value)); } catch (error) { /* session only */ }
}

function escapeRe(text) {
  return String(text).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

const FILTER_TOKEN_RE = /^((?:type|ext|in|path|name|content|modified|size|re|tag|collection|sym|from|subject|lang):)(.+)$/si;

function quoteFilterValue(value) {
  // The query grammar recognizes \" and \\ inside quoted values. In
  // particular a trailing Windows directory separator must not eat the quote.
  return '"' + String(value).replace(/\\/g, "\\\\").replace(/"/g, '\\"') + '"';
}

function querySegments(raw) {
  const tokens = [];
  let i = 0;
  while (i < raw.length) {
    while (i < raw.length && /\s/.test(raw[i])) i += 1;
    if (i === raw.length) break;
    const start = i;
    let quoted = false;
    while (i < raw.length) {
      if (quoted && raw[i] === "\\" && (raw[i + 1] === "\\" || raw[i + 1] === '"')) {
        i += 2;
        continue;
      }
      if (raw[i] === '"') quoted = !quoted;
      if (!quoted && /\s/.test(raw[i])) break;
      i += 1;
    }
    tokens.push({ raw: raw.slice(start, i), start, end: i });
  }
  return tokens;
}

/* Every actual filter token, preserving its exact source span. Quoted phrases
   may contain text that looks like a filter but is not part of the grammar. */
function filterTokens(raw) {
  const tokens = [];
  for (const segment of querySegments(String(raw || ""))) {
    const match = FILTER_TOKEN_RE.exec(segment.raw);
    if (!match) continue;
    let value = match[2];
    if (value.startsWith('"') && value.endsWith('"')) {
      value = value.slice(1, -1).replace(/\\(["\\])/g, "$1");
    } else if (value.startsWith("'") && value.endsWith("'")) {
      value = value.slice(1, -1);
    }
    tokens.push({ kind: match[1].slice(0, -1).toLowerCase(), value, ...segment });
  }
  return tokens;
}

/* Token autocomplete values. Folder/tag/collection values come from live
   state so the suggestions match this machine, not a canned example. */
const TOKEN_VALUES = {
  type: ["docs", "code", "pdf", "image", "email", "archive"],
  ext: ["py", "txt", "pdf", "docx", "png", "jpg", "md", "rs"],
  name: ["report", "invoice", "photo", "notes"],
  content: ["meeting", "budget", "TODO", "error"],
  modified: ["<7d", "<30d", "7d..30d", ">30d"],
  size: [">10mb", "<1mb", "1mb..10mb"],
  re: ["error\\d+", "^TODO", "[A-Z]{2,}"],
  sym: ["parse_query", "main", "index"],
  from: ["@", "@company.com"],
  subject: ["report", "invoice"],
  // lang: filters by source-file extension family, not spoken language.
  lang: ["rust", "python", "javascript", "typescript", "go", "java", "kotlin",
    "c", "cpp", "csharp", "ruby", "php", "shell", "sql", "html", "css", "swift",
    "lua", "vue", "svelte", "json", "yaml", "toml", "markdown"],
};

const TOKEN_KINDS = Object.keys(TOKEN_VALUES).concat([
  "in", "path", "tag", "collection",
]);

function tokenValues(kind) {
  if (kind === "in" || kind === "path") {
    const folders = [state.folder, ...recentQueries().flatMap((item) =>
      filterTokens(item).filter((token) => token.kind === kind).map((token) => token.value))]
      .filter(Boolean);
    return [...new Set(folders)].slice(0, 6);
  }
  if (kind === "tag") return (state.metaTags || []).slice(0, 8);
  if (kind === "collection") return (state.metaCollections || []).map((item) => item.name || item.id).slice(0, 8);
  return TOKEN_VALUES[kind] || [];
}

/* Given the whole input value, return completion rows for the word under the
   caret. Both `type:` (values) and a half-typed `ty` (key names) are covered. */
function tokenCompletions(value, caret = null) {
  const text = String(value || "");
  const cursor = caret == null ? text.length : Math.max(0, Math.min(caret, text.length));
  const segment = querySegments(text).find((token) => token.start < cursor && cursor <= token.end);
  if (!segment) return [];
  const { start, end } = segment;
  const word = text.slice(start, cursor);
  const keyMatch = word.match(/^([a-z]+):([\s\S]*)$/i);
  const wrap = (insert) => ({ value: insert, label: insert, kind: ui("token.hint"), start, end });
  if (keyMatch) {
    const kind = keyMatch[1].toLowerCase();
    if (!TOKEN_KINDS.includes(kind)) return [];
    let tail = keyMatch[2];
    if (tail.startsWith('"')) {
      tail = tail.slice(1);
      if (tail.endsWith('"')) tail = tail.slice(0, -1);
      tail = tail.replace(/\\(["\\])/g, "$1");
    }
    const quoted = ["in", "path", "tag", "collection"].includes(kind);
    return tokenValues(kind)
      .filter((item) => String(item).toLowerCase().startsWith(tail.toLowerCase()))
      .map((item) => wrap(kind + ":" + (quoted ? quoteFilterValue(item) : item)));
  }
  return TOKEN_KINDS
    .filter((kind) => kind.startsWith(word.toLowerCase()))
    .map((kind) => wrap(kind + ":"));
}

const MONTH_NUMBERS = {
  january: 1, jan: 1, february: 2, feb: 2, march: 3, mar: 3, april: 4, apr: 4,
  may: 5, june: 6, jun: 6, july: 7, jul: 7, august: 8, aug: 8,
  september: 9, sep: 9, sept: 9, october: 10, oct: 10, november: 11, nov: 11,
  december: 12, dec: 12,
  \u044f\u043d\u0432\u0430\u0440\u044f: 1, \u0444\u0435\u0432\u0440\u0430\u043b\u044f: 2, \u043c\u0430\u0440\u0442\u0430: 3, \u0430\u043f\u0440\u0435\u043b\u044f: 4, \u043c\u0430\u044f: 5, \u0438\u044e\u043d\u044f: 6, \u0438\u044e\u043b\u044f: 7,
  \u0430\u0432\u0433\u0443\u0441\u0442\u0430: 8, \u0441\u0435\u043d\u0442\u044f\u0431\u0440\u044f: 9, \u043e\u043a\u0442\u044f\u0431\u0440\u044f: 10, \u043d\u043e\u044f\u0431\u0440\u044f: 11, \u0434\u0435\u043a\u0430\u0431\u0440\u044f: 12,
};
const MONTH_PATTERN = Object.keys(MONTH_NUMBERS).join("|");

/* Turn plain phrases into the duration tokens the index understands. The
   server already compiles relative phrases, but doing it here makes the
   conversion visible in the query, including fixed calendar dates ("after 1 march", "\u043f\u043e\u0441\u043b\u0435 1 \u043c\u0430\u0440\u0442\u0430", "\u0434\u043e 2024-01-01"). */
function naturalDateCompile(raw) {
  const text = String(raw || "");
  const segments = querySegments(text);
  // Respect the actual explicit time/location key, not lookalike text inside
  // a phrase. Like the backend, key spelling is case-insensitive.
  if (segments.some((part) => /^(?:modified|since|in|path):/i.test(part.raw))) {
    return { query: text, changes: [] };
  }
  const protectedSpans = segments.filter((part) =>
    part.raw.startsWith('"') || part.raw.startsWith("-") || part.raw.includes(":"));
  const changes = [];
  const apply = (start, end, phrase, token) => {
    // Literal phrases, explicit filter values and exclusions are not intent.
    if (protectedSpans.some((part) => start < part.end && end > part.start)) return;
    // A date-like fragment inside a filename or longer word is literal text.
    if (/[\p{L}\p{N}_./\\-]$/u.test(text.slice(0, start))
      || /^[\p{L}\p{N}_./\\-]/u.test(text.slice(end))) return;
    // A phrase like «\u043f\u043e\u0437\u0430\u0432\u0447\u0435\u0440\u0430» also contains «\u0432\u0447\u0435\u0440\u0430»: keep the first, longest
    // match rather than writing two overlapping tokens into the query.
    if (changes.some((item) => start < item.end && end > item.start)) return;
    changes.push({ start, end, phrase, token });
  };
  const calendarToken = (year, month, day, direction) => {
    const date = new Date(year, month - 1, day);
    // JavaScript normalizes Feb 31 to March instead of rejecting it.
    if (date.getFullYear() !== year || date.getMonth() + 1 !== month || date.getDate() !== day) return "";
    const iso = [String(year).padStart(4, "0"), String(month).padStart(2, "0"),
      String(day).padStart(2, "0")].join("-");
    // Keep an absolute calendar selection absolute across saved searches.
    const comparison = direction === "before" || direction === "\u0434\u043e" ? "<" : direction ? ">=" : "";
    return "modified:" + comparison + iso;
  };
  // Day + month [+ year], optionally preceded by a direction word.
  const absRe = new RegExp(
    `(?:(after|before|since|\u043f\u043e\u0441\u043b\u0435|\u0434\u043e|\u0441)\\s+)?(\\d{1,2})\\s+(${MONTH_PATTERN})(?:\\s+(\\d{4}))?`,
    "gi",
  );
  let match;
  while ((match = absRe.exec(text))) {
    const day = Number(match[2]);
    const month = MONTH_NUMBERS[match[3].toLowerCase()];
    const year = match[4] ? Number(match[4]) : new Date().getFullYear();
    const token = calendarToken(year, month, day, (match[1] || "").toLowerCase());
    if (!token) continue;
    apply(match.index, match.index + match[0].length, match[0], token);
  }
  // ISO date with or without a direction word.
  const isoRe = /(?:(after|before|since|\u043f\u043e\u0441\u043b\u0435|\u0434\u043e|\u0441)\s+)?(\d{4}-\d{2}-\d{2})/gi;
  while ((match = isoRe.exec(text))) {
    const [year, month, day] = match[2].split("-").map(Number);
    const token = calendarToken(year, month, day, (match[1] || "").toLowerCase());
    if (!token) continue;
    apply(match.index, match.index + match[0].length, match[0], token);
  }
  // Relative phrases: explicit tokens, so the query itself explains the filter.
  // JS \w is ASCII-only, so Russian suffixes use an explicit Cyrillic class.
  const RU = "[\u0430-\u044f\u0451\u0410-\u042f\u0401]";
  const RELATIVE = [
    [new RegExp(`(?:\u043f\u043e\u0437\u0430\u0432\u0447\u0435\u0440\u0430|day before yesterday)`, "gi"), "modified:2d..3d"],
    [new RegExp(`(?:\u0432\u0447\u0435\u0440\u0430\u0448\u043d${RU}*|\u0432\u0447\u0435\u0440\u0430|yesterday)`, "gi"), "modified:1d..2d"],
    [new RegExp(`(?:\u0441\u0435\u0433\u043e\u0434\u043d\u044f\u0448\u043d${RU}*|\u0441\u0435\u0433\u043e\u0434\u043d\u044f|today)`, "gi"), "modified:<1d"],
    [new RegExp(`(?:\u0437\u0430|\u043d\u0430|\u0432)\\s+(?:\u043f\u043e\u0441\u043b\u0435\u0434\u043d${RU}*|\u043f\u0440\u043e\u0448\u043b${RU}*|\u044d\u0442${RU}*)?\\s*\u043d\u0435\u0434\u0435\u043b${RU}*|(?:last|this|past)\\s+week`, "gi"), "modified:<7d"],
    [new RegExp(`(?:\u0437\u0430|\u043d\u0430|\u0432)\\s+(?:\u043f\u043e\u0441\u043b\u0435\u0434\u043d${RU}*|\u043f\u0440\u043e\u0448\u043b${RU}*|\u044d\u0442${RU}*)?\\s*\u043c\u0435\u0441\u044f\u0446${RU}*|(?:last|this|past)\\s+month`, "gi"), "modified:<30d"],
    [new RegExp(`(?:\u0437\u0430|\u043d\u0430|\u0432)\\s+(?:\u043f\u043e\u0441\u043b\u0435\u0434\u043d${RU}*|\u043f\u0440\u043e\u0448\u043b${RU}*|\u044d\u0442${RU}*)?\\s*\u0433\u043e\u0434${RU}*|(?:last|this|past)\\s+year`, "gi"), "modified:<365d"],
    [new RegExp(`(\\d{1,3})\\s*(?:\u0434\u043d${RU}*|\u0434\u043d\u0435\u0439|days?)\\s+\u043d\u0430\u0437\u0430\u0434|(\\d{1,3})\\s+days?\\s+ago`, "gi"), null],
  ];
  for (const [pattern, fixed] of RELATIVE) {
    pattern.lastIndex = 0;
    while ((match = pattern.exec(text))) {
      const token = fixed || `modified:${Number(match[1] || match[2])}d..${Number(match[1] || match[2]) + 1}d`;
      apply(match.index, match.index + match[0].length, match[0], token);
    }
  }
  if (!changes.length) return { query: text, changes: [] };
  // Longest phrases first so an overlapping match cannot eat a shorter one.
  const ordered = changes.sort((a, b) => b.start - a.start || b.end - a.end);
  let query = text;
  for (const change of ordered) {
    query = query.slice(0, change.start) + change.token + query.slice(change.end);
  }
  return { query: querySegments(query).map((part) => part.raw).join(" "), changes: changes.reverse() };
}

/* Code tiles and the code preview share one renderer: escape, highlight, then
   pad the numbers into a fixed gutter so the lines stay aligned. */
function numberedCode(text, query, startLine = 1, minLength = 1) {
  const lines = String(text || "").split(/\r?\n/);
  return lines.map((line, index) => `
    <div class="code-line"><span class="ln">${startLine + index}</span><span class="lc">${highlight(line, query, minLength) || "&nbsp;"}</span></div>`
  ).join("");
}

/* ------------------------------------------------------------------ state */

const state = {
  query: "",
  hits: [],
  total: 0,
  nextOffset: null,
  pageKey: null,
  approx: false,
  chips: [],
  facets: {},
  timer: 0,
  searchSeq: 0,
  selected: -1,
  selectedId: null,
  picked: new Set(),
  kind: "",
  folder: "",
  since: "",
  docdate: false,
  sort: "best",
  types: [],
  personal: null,
  metaTags: [],
  metaCollections: [],
  hotkeys: {},
  hotkeyDefaults: {},
  hotkeyConflicts: [],
  hotkeyNativeStatus: {},
  dupMode: "images",
  dupCache: {},
  watchTimer: 0,
  watchAdded: -1,
  watchSnapshot: null,
  seal: null,
  // Convenience features (see FEATURE_ROADMAP.md). All local to the window.
  withinText: "",
  viewHits: [],
  filterStack: [],
  filterPos: -1,
  queryLog: [],
  historyQuery: "",
  hoverTimer: 0,
  hoverId: 0,
  hoverSeq: 0,
  freshness: null,
  exclusions: [],
  noteText: "",
  previewId: 0,
  compareAvailable: false,
  compareActive: false,
};

/* ----------------------------------------------------------------- hotkeys */

/* The defaults mirror `core/hotkeys.py`; the file on disk wins once it is
   loaded. A shortcut is a chord in canonical order (`ctrl+shift+d`). */
const FALLBACK_HOTKEYS = {
  focus: ["/"], search: ["ctrl+k"], settings: ["ctrl+,"], panel: ["ctrl+shift+i"],
  duplicates: ["ctrl+shift+d"], preview: ["space"], open: ["enter"],
  reveal: ["shift+enter"], next: ["down"], prev: ["up"], select: ["x"],
  export: ["ctrl+shift+e"],
  // Native shell actions: registered globally by the Rust shell.
  toggle: ["ctrl+alt+space"], palette: ["ctrl+alt+p"],
  screenshot: ["ctrl+alt+s"], always_on_top: ["ctrl+alt+t"],
};
const HOTKEY_ACTIONS = Object.keys(FALLBACK_HOTKEYS);
const MODIFIER_KEYS = new Set(["control", "alt", "shift", "meta"]);
const KEY_NAMES = {
  " ": "space", escape: "escape", esc: "escape", arrowup: "up", arrowdown: "down",
  arrowleft: "left", arrowright: "right", return: "enter", delete: "delete",
  backspace: "backspace", insert: "insert", "+": "plus",
};

function chordOfEvent(event) {
  const raw = String(event.key || "").toLowerCase();
  if (!raw || MODIFIER_KEYS.has(raw)) return "";
  const key = KEY_NAMES[raw] || raw;
  const mods = [];
  if (event.ctrlKey) mods.push("ctrl");
  if (event.altKey) mods.push("alt");
  if (event.shiftKey) mods.push("shift");
  if (event.metaKey) mods.push("meta");
  mods.push(key);
  return mods.join("+");
}

function chordLabel(chord) {
  return String(chord || "")
    .split("+")
    .map((part) => (part.length === 1 ? part.toUpperCase() : part))
    .join("+");
}

async function loadHotkeys() {
  try {
    const data = await api("/api/hotkeys");
    state.hotkeys = data.hotkeys || {};
    state.hotkeyDefaults = data.defaults || {};
    state.hotkeyConflicts = data.conflicts || [];
    state.hotkeyNativeStatus = data.native_status || {};
    renderHotkeys();
  } catch (error) {
    state.hotkeys = { ...FALLBACK_HOTKEYS };
    state.hotkeyNativeStatus = {};
    renderHotkeys();
  }
}

function actionForChord(chord, event) {
  if (!chord) return "";
  for (const action of HOTKEY_ACTIONS) {
    if ((state.hotkeys[action] || []).includes(chord)) return action;
  }
  // Existing Latin shortcuts should also work on a Cyrillic keyboard
  // layout. An explicitly configured key always wins.
  // Never reinterpret ordinary typing, Latin layout differences or AltGraph.
  const key = String(event?.key || "");
  if (event && (event.ctrlKey || event.altKey || event.metaKey)
      && !event.getModifierState?.("AltGraph")
      && /^\p{Script=Cyrillic}$/u.test(key) && /^Key[A-Z]$/.test(event.code || "")) {
    const parts = chord.split("+");
    parts[parts.length - 1] = event.code.slice(3).toLowerCase();
    return actionForChord(parts.join("+"));
  }
  return "";
}

function runHotkey(action) {
  switch (action) {
    case "focus": $("q").focus(); return true;
    case "search": $("q").focus(); $("q").select(); return true;
    case "settings": setSettings(true); return true;
    case "panel": setPanel(!$("panel").classList.contains("open")); return true;
    case "duplicates": setDups(!$("dups-drawer").classList.contains("open")); return true;
    case "export": openExport(true); return true;
    default: return false;
  }
}

function renderHotkeys(updateInputs = true) {
  const host = $("hotkeys-list");
  if (!host) return;
  if (updateInputs) host.innerHTML = HOTKEY_ACTIONS.map((action) => `
    <div class="hotkey-row">
      <span class="hk-name">${esc(t(`hotkeys.action.${action}`))}</span>
      <input data-hotkey="${action}" value="${esc((state.hotkeys[action] || []).join(", "))}"
             spellcheck="false" aria-label="${esc(t(`hotkeys.action.${action}`))}">
    </div>`).join("");
  const status = $("hotkeys-status");
  if (status) {
    const messages = [];
    let conflict = Boolean(state.hotkeyConflicts.length);
    if (conflict) messages.push(t("hotkeys.conflict"));
    const native = state.hotkeyNativeStatus || {};
    const busy = Object.entries(native)
      .filter(([, info]) => info && info.status === "busy")
      .map(([action, info]) => `${t(`hotkeys.action.${action}`)}: ${chordLabel(info.chord || "")}`);
    const fallback = Object.entries(native)
      .filter(([, info]) => info && info.status === "fallback")
      .map(([action, info]) => `${t(`hotkeys.action.${action}`)}: ${chordLabel(info.effective || "")}`);
    const invalid = Object.entries(native)
      .filter(([, info]) => info && (info.status === "invalid" || (info.status === "disabled" && info.chord)))
      .map(([action, info]) => chordLabel(info.chord || "") + " (" + t(`hotkeys.action.${action}`) + ")");
    if (invalid.length) {
      messages.push(t("hotkeys.invalid", { list: invalid.join(", ") }));
      conflict = true;
    }
    if (busy.length) {
      messages.push(t("hotkeys.busy", { list: busy.join(", ") }));
      conflict = true;
    }
    if (fallback.length) messages.push(t("hotkeys.fallback", { list: fallback.join(", ") }));
    status.textContent = messages.join(" ");
    status.classList.toggle("conflict", conflict);
  }
}

let hotkeySaveChain = Promise.resolve();
let resettingHotkeys = false;

function queueHotkeySave(parsed, reset = false) {
  const submitted = {};
  for (const input of document.querySelectorAll("[data-hotkey]")) {
    submitted[input.dataset.hotkey] = input.value;
  }
  // Serialize full-map writes so a slow previous response or write cannot
  // undo the latest edit (or a reset).
  const operation = hotkeySaveChain.then(async () => {
    try {
      const data = await api("/api/hotkeys", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ hotkeys: parsed }),
      });
      state.hotkeys = data.hotkeys || parsed;
      state.hotkeyDefaults = data.defaults || state.hotkeyDefaults;
      state.hotkeyConflicts = data.conflicts || [];
      state.hotkeyNativeStatus = data.native_status || {};
      if (reset) {
        renderHotkeys();
      } else {
        // Keep the existing fields and their focus. Apply canonical replies
        // only to fields that have not changed since this request was queued.
        for (const input of document.querySelectorAll("[data-hotkey]")) {
          const action = input.dataset.hotkey;
          if (input.value === submitted[action] && input !== document.activeElement) {
            input.value = (state.hotkeys[action] || []).join(", ");
          }
        }
        renderHotkeys(false);
      }
    } catch (error) {
      toast(t("toast.failed", { error: error.message }));
    }
  });
  hotkeySaveChain = operation;
  return operation;
}

async function saveHotkeys() {
  if (resettingHotkeys) return;
  const parsed = {};
  for (const input of document.querySelectorAll("[data-hotkey]")) {
    // Lists are displayed with comma + space. A bare comma is a key
    // (including the default Ctrl+, settings shortcut), not a separator.
    const chords = input.value.split(/,\s+/).map((c) => c.trim().toLowerCase()).filter(Boolean);
    parsed[input.dataset.hotkey] = chords;
  }
  await queueHotkeySave(parsed);
}

/* ---------------------------------------------------------------- drawer */

const DRAWER_TITLES = {
  index: "rail.indexShort", privacy: "rail.privacyShort", encryption: "rail.encryptionShort",
  search: "rail.searchShort", keys: "rail.keysShort", appearance: "rail.appearanceShort",
};

function setPanel(open, tab) {
  const drawer = $("panel");
  const wasOpen = drawer.classList.contains("open");
  const restore = !open && drawer.contains?.(document.activeElement);
  if (open && !wasOpen) drawer._returnFocus = document.activeElement;
  drawer.inert = !open;
  drawer.classList.toggle("open", Boolean(open));
  drawer.setAttribute("aria-hidden", String(!open));
  if (open && !wasOpen) $("panel-close")?.focus?.();
  if (!open) {
    const previous = drawer._returnFocus;
    drawer._returnFocus = null;
    if (restore && previous?.isConnected) previous.focus();
  }
  $("scrim").classList.toggle("show", Boolean(open) || $("dups-drawer").classList.contains("open"));
  $("panel-btn").classList.toggle("on", Boolean(open));
  if (open && tab) setDrawerTab(tab);
  updateActionButtons();
}

function setDrawerTab(tab) {
  state.drawerTab = tab;
  document.querySelectorAll(".drawer-tab").forEach((node) => {
    node.classList.toggle("active", node.dataset.drawerTab === tab);
  });
  document.querySelectorAll(".drawer-pane").forEach((node) => {
    node.classList.toggle("active", node.dataset.drawerPane === tab);
  });
  $("drawer-title").textContent = t(DRAWER_TITLES[tab] || "rail.indexShort");
  if (tab === "search") {
    loadServerHistory();
    renderSmartCollections();
    renderCollectionTargets();
    loadPersonal().then(renderAliases);
  } else if (tab === "privacy") {
    refreshPrivacy();
  } else if (tab === "seal") {
    api("/api/seal").then(renderSeal).catch(() => {});
  }
  paintDynamicLabels();
}

// A few elements carry state, not static text: applyStaticText() must not
// clobber them on a language switch or on drawer navigation.
function paintDynamicLabels() {
  const sort = $("sort-value");
  if (sort) sort.textContent = t(`sort.${state.sort}`);
  const title = $("drawer-title");
  if (title) title.textContent = t(DRAWER_TITLES[state.drawerTab] || "rail.indexShort");
  populateFilterMenus();
}

function updateActionButtons() {
  $("dups-btn").classList.toggle("on", $("dups-drawer").classList.contains("open"));
  $("panel-btn").classList.toggle("on", $("panel").classList.contains("open"));
  const trash = $("dups-delete");
  if (trash) trash.disabled = selectedDups().length === 0;
}

/* ------------------------------------------------------------------ stats */

function setStatusPill(stats) {
  const dot = $("status-dot");
  const text = $("status-text");
  if (stats && stats.files) {
    text.textContent = plural(stats.files, "status.files");
    dot.style.background = "var(--teal)";
    dot.classList.add("live");
  } else {
    text.textContent = t("status.empty");
    dot.style.background = "var(--acc)";
    dot.classList.remove("live");
  }
}

let statsRevision = 0;

async function loadStats() {
  const revision = ++statsRevision;
  try {
    const [stats, status] = await Promise.all([api("/api/stats"), api("/api/status")]);
    if (revision !== statsRevision) return { stats, status };
    setStatusPill(stats);
    const put = (id, value) => { const node = $(id); if (node) node.textContent = value; };
    put("s-files", stats.files ?? 0);
    put("s-chunks", stats.chunks ?? 0);
    put("s-images", stats.images ?? 0);
    put("s-ocr", stats.ocr_images ?? 0);
    put("s-size", sizeLabel(stats.db_bytes));
    put("s-symbols", stats.symbols ?? 0);
    put("s-symbols2", stats.symbols ?? 0);
    put("s-texts", stats.texts ?? 0);
    put("s-sealed", stats.texts_sealed ?? 0);
    return { stats, status };
  } catch (error) {
    if (revision === statsRevision) $("status-text").textContent = t("status.down");
    return null;
  }
}

/* --------------------------------------------------------- index + watch */

function pollJob() {
  api("/api/progress").then((job) => {
    paintJob(job);
    // A failed run paints the bar red, never the success color.
    if (job.error) $("bar").style.background = "var(--red)";
    if (job.running) setTimeout(pollJob, JOB_POLL_MS);
    else {
      setClassicIndexBusy(false);
      loadStats();
      loadRecent();
      // A completed index can change both existing search results and
      // pinned files. Do not leave the old snapshot until another keystroke.
      if (job.result && !job.error) {
        loadPersonal(true).then(paintPersonal);
        if (state.query) runSearch({ append: false, skipHistory: true });
      }
    }
  }).catch(() => {
    // A disconnected progress endpoint is not a stopped index job.
    $("progress-label").textContent = t("status.down");
    $("job-stage").textContent = t("status.down");
    setTimeout(pollJob, JOB_POLL_MS * 3);
  });
}

function setClassicIndexBusy(busy) {
  $("index-btn").disabled = busy;
  const folder = $("reindex-folder-btn");
  if (folder) folder.disabled = busy;
}

function paintJob(job) {
  const done = job.total ? Math.round((job.position / job.total) * 100) : 0;
  const bar = $("bar");
  const stopped = !job.running && !job.result && job.status === "cancelled";
  if (job.error) {
    bar.style.width = "0";
    bar.style.background = "var(--red)";
  } else {
    bar.style.background = "";
    bar.style.width = `${job.running ? Math.min(done, 99) : (job.result ? 100 : 0)}%`;
  }
  $("progress-label").textContent = job.running
    ? `${job.position}/${job.total} · ${shortPath(job.path)}`
    : (job.result
      ? t("panel.ready")
      : (job.error || t(stopped ? "minimal.progress.stopped" : "panel.jobIdle")));
  $("job-stage").textContent = job.running
    ? `${job.status || ""} ${job.position}/${job.total}`
    : (job.error ? job.error : t(stopped ? "minimal.progress.stopped" : "panel.jobIdle"));
  const jobBar = $("job-bar");
  if (jobBar) jobBar.style.width = `${job.running ? Math.min(done, 99) : (job.result ? 100 : 0)}%`;
}

function indexNow() {
  if ($("index-btn").disabled) return;
  const roots = $("roots").value.split("\n").map((line) => line.trim()).filter(Boolean);
  setClassicIndexBusy(true);
  api("/api/index", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ roots, prune: $("prune").checked }),
  }).then(() => {
    pollJob();
  }).catch((error) => {
    toast(error.message);
    // A failed start response can still mean the server accepted the job.
    // Keep the button disabled until the progress endpoint confirms its state.
    pollJob();
  });
}

async function toggleWatch() {
  if (!state.watchKnown || state.watchMutationPending) return;
  const on = Boolean(state.watchRunning);
  state.watchMutationPending = true;
  state.watchRevision = (state.watchRevision || 0) + 1;
  $("watch-btn").disabled = true;
  try {
    const watch = await api("/api/watch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: !on, roots: $("roots").value.split("\n").map((l) => l.trim()).filter(Boolean) }),
    });
    renderWatch(watch);
    if (Boolean(watch.running) !== on) {
      state.watchAdded = -1;
      state.watchSnapshot = null;
    }
    toast(watch.running ? t("toast.watchOn") : t("toast.watchOff"));
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  } finally {
    state.watchMutationPending = false;
    $("watch-btn").disabled = false;
  }
}

function renderWatch(watch) {
  state.watchRunning = Boolean(watch && watch.running);
  const on = state.watchRunning;
  $("watch-btn").classList.toggle("primary", on);
  $("watch-label").textContent = on
    ? t("panel.watchOn", {
      added: watch.added, removed: watch.removed, batch: watch.last_batch,
    })
    : (watch && watch.last_error
      ? t("panel.watchError", { error: watch.last_error })
      : t("panel.watchingOff"));
}

function startWatchPoll() {
  clearInterval(state.watchTimer);
  state.watchRevision = (state.watchRevision || 0) + 1;
  if (!state.watchKnown) {
    $("watch-btn").disabled = true;
    $("watch-label").textContent = t("status.checking");
  }
  const poll = async () => {
    if (state.watchMutationPending || state.watchPollPending) return;
    state.watchPollPending = true;
    const revision = state.watchRevision;
    try {
      const watch = await api("/api/watch");
      if (revision !== state.watchRevision || state.watchMutationPending) return;
      state.watchKnown = true;
      $("watch-btn").disabled = false;
      renderWatch(watch);
      if (!watch.running) { state.watchAdded = -1; state.watchSnapshot = null; return; }
      const snapshot = JSON.stringify([watch.added, watch.removed, watch.last_batch]);
      if (state.watchSnapshot !== null && snapshot !== state.watchSnapshot) loadRecent();
      state.watchSnapshot = snapshot;
      if (state.watchAdded >= 0 && watch.added > state.watchAdded) {
        toast(t("toast.newFiles", { n: watch.added - state.watchAdded }));
      }
      state.watchAdded = watch.added;
    } catch (error) {
      /* a dropped poll is not a notification */
      if (!state.watchKnown) $("watch-label").textContent = t("status.down");
    } finally {
      state.watchPollPending = false;
    }
  };
  state.watchTimer = setInterval(poll, 6000);
  // A pre-existing watcher may already be running. Do not spend one whole
  // polling interval guessing its state or let the toggle submit that guess.
  if (!state.watchKnown) poll();
}

/* ----------------------------------------------------------------- export */

function openExport(open) {
  const menu = $("export-menu");
  menu.hidden = !open;
  $("export-btn").setAttribute("aria-expanded", String(open));
}

function exportCurrent(format) {
  if (!state.query) { toast(t("export.empty")); return; }
  const url = `/api/export?${new URLSearchParams({
    format, ...Object.fromEntries(searchParams(0).entries()), limit: String(EXPORT_LIMIT),
  })}`;
  downloadUrl(url, `autofind-export.${format}`);
  toast(t("export.started"));
}

function exportSelectionCsv() {
  const ids = [...state.picked];
  const rows = state.hits.filter((hit) => ids.includes(hit.file_id));
  if (!rows.length) { toast(t("bulk.nothing")); return; }
  const header = ["name", "path", "kind", "size", "modified", "score", "tags"];
  // A file name is user-typed data; a cell that opens with = + - @ would
  // run as a formula the moment Excel opens the export.
  const safe = (cell) => {
    let text = String(cell ?? "").replace(/"/g, '""');
    if (/^[=+\-@]/.test(text)) text = `'${text}`;
    return `"${text}"`;
  };
  const body = [header, ...rows.map((hit) => [
    hit.name, hit.path, hit.kind, hit.size,
    new Date(hit.mtime * 1000).toISOString(),
    Number(hit.score || 0).toFixed(6),
    (hit.tags || []).join("; "),
  ])].map((row) => row.map(safe).join(",")).join("\r\n");
  const blob = new Blob(["\uFEFF", body], { type: "text/csv;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  downloadUrl(url, "autofind-selection.csv");
  setTimeout(() => URL.revokeObjectURL(url), 4000);
}

/* ----------------------------------------------------------- window chrome */

function wireWindowControls() {
  const closeMode = () => {
    try { return localStorage.getItem("autofind.minimal.openMode") === "window" ? "window" : "launcher"; }
    catch (error) { return "launcher"; }
  };
  const markApp = () => {
    document.body.classList.add("in-app");
    try {
      Promise.resolve(window.pywebview?.api?.set_close_mode?.(closeMode())).catch(() => {});
    } catch (error) { /* older shell */ }
  };
  window.addEventListener("pywebviewready", markApp);
  document.addEventListener("pywebviewready", markApp);
  if (window.pywebview && window.pywebview.api) markApp();

  const wireDataWin = (box) => {
    if (!box) return;
    if (box.id === "win-controls") {
      const close = box.querySelector('[data-win="hide"]');
      const mode = closeMode();
      if (close) {
        const key = mode === "window" ? "win.quit" : "win.hide";
        close.dataset.win = mode === "window" ? "quit" : "hide";
        close.dataset.i18nTitle = key;
        close.dataset.i18nAria = key;
        close.title = t(key);
        close.setAttribute("aria-label", t(key));
      }
    }
    box.addEventListener("click", (event) => {
      const button = event.target.closest("[data-win]");
      if (!button) return;
      const bridge = window.pywebview && window.pywebview.api;
      if (!bridge) return;
      event.preventDefault();
      if (button.dataset.win === "quit") bridge.quit();
      else bridge.hide();
    });
  };
  const topButton = $("ontop-btn");
  if (topButton) {
    topButton.addEventListener("click", () => {
      const bridge = window.pywebview && window.pywebview.api;
      if (bridge && bridge.always_on_top) {
        bridge.always_on_top();
        topButton.classList.toggle("on");
      }
    });
  }
  wireDataWin($("win-controls"));
  wireDataWin($("onboard-controls"));
}

function greetingBridge(name) {
  const bridge = window.pywebview && window.pywebview.api;
  return bridge && typeof bridge[name] === "function" ? bridge[name] : null;
}

/* ------------------------------------------------------------ boot screen */

const BOOT_MIN_MS = 900;
const BOOT_POLL_MS = 120;
const BOOT_MAX_POLLS = 70;

const BOOT_GREETINGS = [
  { hello: "Hello", name: "English" },
  { hello: "\u041f\u0440\u0438\u0432\u0435\u0442", name: "\u0420\u0443\u0441\u0441\u043a\u0438\u0439" },
  { hello: "Hola", name: "Español" },
  { hello: "Bonjour", name: "Français" },
  { hello: "Hallo", name: "Deutsch" },
  { hello: "こんにちは", name: "日本語" },
  { hello: "你好", name: "中文" },
  { hello: "Ciao", name: "Italiano" },
  { hello: "Olá", name: "Português" },
  { hello: "Merhaba", name: "Türkçe" },
];

function skipBoot() {
  const box = $("boot");
  if (!box || box.classList.contains("done")) return;
  box.classList.add("done");
  setTimeout(() => box.remove(), 620);
}

/* /api/ocr answers with {tag, name, hello} objects; the static table above
   only covers the first frame, so every entry is normalized to one shape. */
function greetingPool(languages) {
  return (languages || []).map((item) => {
    if (item && typeof item === "object") {
      const name = String(item.name || item.tag || "?");
      return { hello: String(item.hello || name), name };
    }
    return { hello: String(item), name: String(item) };
  });
}

async function boot() {
  const box = $("boot");
  if (!box) return;
  const hello = $("boot-hello");
  const lang = $("boot-lang");
  const bar = $("boot-bar");
  const stage = $("boot-stage");
  const started = performance.now();
  let pool = BOOT_GREETINGS;
  let index = Math.floor(Math.random() * pool.length);

  const show = () => {
    const item = pool[index % pool.length];
    index += 1;
    hello.classList.add("fade");
    lang.classList.add("fade");
    setTimeout(() => {
      hello.textContent = item.hello;
      lang.textContent = item.name;
      hello.classList.remove("fade");
      lang.classList.remove("fade");
    }, 110);
  };
  show();
  const timer = setInterval(show, 700);

  // The server knows exactly which languages this machine can read.
  api("/api/ocr")
    .then((data) => {
      const list = (data.coverage && data.coverage.languages) || [];
      if (!list.length) return;
      pool = greetingPool(list);
      index = Math.floor(Math.random() * pool.length);
    })
    .catch(() => {});

  const onboard = await fetchOnboarding();
  if (onboard && onboard.first_run) {
    const enough = 3 * 700 + 250;
    const wait = enough - (performance.now() - started);
    if (wait > 0) await sleep(wait);
    clearInterval(timer);
    openOnboarding(onboard, { hello: hello.textContent, name: lang.textContent });
    box.classList.add("done");
    setTimeout(() => box.remove(), 460);
    return;
  }

  for (let attempt = 0; attempt < BOOT_MAX_POLLS; attempt += 1) {
    try {
      const ready = await api("/api/ready");
      if (ready.ready) {
        bar.style.width = "100%";
        stage.textContent = t("boot.ready", {
          ms: Math.round(ready.warm_ms ?? ready.uptime_ms),
        });
        break;
      }
      const warm = ready.stage === "vectors";
      bar.style.width = warm ? "74%" : "26%";
      stage.textContent = warm ? t("boot.warm") : t("boot.index");
    } catch (error) {
      stage.textContent = t("boot.wait");
    }
    await sleep(BOOT_POLL_MS);
  }

  const spent = performance.now() - started;
  if (spent < BOOT_MIN_MS) await sleep(BOOT_MIN_MS - spent);
  clearInterval(timer);
  box.classList.add("done");
  setTimeout(() => box.remove(), 620);
  $("q")?.focus();
}

/* -------------------------------------------------------------- first run */

const ONBOARD = {
  active: false,
  data: null,
  timer: null,
  index: 0,
  pool: BOOT_GREETINGS,
  scan: null,
  imported: null,
  importBusy: false,
  importError: null,
  autostartError: null,
  job: null,
};

async function fetchOnboarding() {
  try {
    // The welcome must never hold the window hostage: if the server is slow to
    // answer, the ready loop below takes over from here.
    return await Promise.race([
      api("/api/onboarding"),
      sleep(5000).then(() => null),
    ]);
  } catch (error) {
    return null;
  }
}

function openOnboarding(data, greeting) {
  ONBOARD.active = true;
  ONBOARD.data = data;
  const box = $("onboard");
  box.hidden = false;
  box.classList.remove("done");
  box.classList.add("pywebview-drag-region");
  const hello = $("onboard-hello");
  const helloLang = $("onboard-hello-lang");
  if (greeting) { hello.textContent = greeting.hello; helloLang.textContent = greeting.name; }
  const rotate = () => {
    const item = ONBOARD.pool[ONBOARD.index % ONBOARD.pool.length];
    ONBOARD.index += 1;
    hello.classList.add("fade");
    setTimeout(() => {
      hello.textContent = item.hello;
      helloLang.textContent = item.name;
      hello.classList.remove("fade");
    }, 110);
  };
  clearInterval(ONBOARD.timer);
  ONBOARD.timer = setInterval(rotate, 900);
  paintOnboarding();
  api("/api/ocr").then((ocr) => {
    const list = (ocr.coverage && ocr.coverage.languages) || [];
    if (list.length) {
      ONBOARD.pool = greetingPool(list);
    }
  }).catch(() => {});
}

function paintOnboarding() {
  const data = ONBOARD.data;
  if (!data) return;
  document.querySelectorAll("#onboard-lang [data-lang]").forEach((button) => {
    const active = button.dataset.lang === LANG;
    button.classList.toggle("on", active);
    button.setAttribute("aria-checked", String(active));
  });
  const toggle = $("ob-autostart");
  const auto = data.autostart || {};
  if (toggle) {
    toggle.checked = Boolean(auto.enabled);
    toggle.disabled = !auto.supported;
  }
  const autoState = $("ob-autostart-state");
  if (autoState) {
    if (ONBOARD.autostartError) {
      autoState.textContent = ONBOARD.autostartError;
      autoState.className = "ob-state bad";
    } else {
      autoState.textContent = auto.enabled ? t("panel.on") : "";
      autoState.className = "ob-state";
    }
  }
  paintImportState();
  const roots = $("ob-roots");
  if (roots) {
    roots.innerHTML = (data.roots || []).map((root) => `<li>${esc(root)}</li>`).join("");
  }
  paintIndexState();
}

function paintImportState() {
  const badge = $("ob-import-badge");
  const state2 = $("ob-import-state");
  if (!state2) return;
  if (ONBOARD.importBusy) {
    state2.textContent = t("dups.scanning", { percent: 0 });
    state2.className = "ob-state";
  } else if (ONBOARD.importError) {
    state2.textContent = ONBOARD.importError;
    state2.className = "ob-state bad";
  } else if (ONBOARD.imported) {
    const found = ONBOARD.imported.found;
    badge.hidden = !found;
    if (found) badge.textContent = `+${ONBOARD.imported.pins || 0} / ${ONBOARD.imported.saved || 0} / ${ONBOARD.imported.aliases || 0}`;
    state2.textContent = found
      ? t("onboard.importDone", {
        pins: ONBOARD.imported.pins || 0,
        saved: ONBOARD.imported.saved || 0,
        aliases: ONBOARD.imported.aliases || 0,
      })
      : t("onboard.importMissing", { n: ONBOARD.imported.pins || 0 });
    state2.className = "ob-state good";
  } else if (ONBOARD.scan) {
    badge.hidden = !ONBOARD.scan.found;
    if (ONBOARD.scan.found) {
      badge.textContent = `+${ONBOARD.scan.pins} / ${ONBOARD.scan.saved} / ${ONBOARD.scan.aliases}`;
    }
    state2.textContent = ONBOARD.scan.found
      ? t("onboard.importFound", {
        pins: ONBOARD.scan.pins, saved: ONBOARD.scan.saved, aliases: ONBOARD.scan.aliases,
      })
      : t("onboard.importMissing", { n: ONBOARD.scan.pins || 0 });
    state2.className = "ob-state";
  } else {
    state2.textContent = "";
  }
}

async function scanKensaku() {
  if (ONBOARD.importBusy || ONBOARD.imported) return;
  ONBOARD.importBusy = true;
  ONBOARD.importError = null;
  paintImportState();
  try {
    ONBOARD.scan = await api("/api/import/kensaku");
  } catch (error) {
    ONBOARD.importError = error.message;
  } finally {
    ONBOARD.importBusy = false;
    paintImportState();
  }
}

async function importKensaku() {
  if (ONBOARD.importBusy) return;
  ONBOARD.importBusy = true;
  ONBOARD.importError = null;
  paintImportState();
  try {
    ONBOARD.imported = await api("/api/import/kensaku", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: "{}",
    });
    if (!ONBOARD.imported.found) ONBOARD.scan = { found: false, pins: 0, saved: 0, aliases: 0 };
    loadStats();
    if (state.query) runSearch(); else renderIdle();
  } catch (error) {
    ONBOARD.importError = error.message;
  } finally {
    ONBOARD.importBusy = false;
    paintImportState();
  }
}

async function toggleAutostart() {
  const toggle = $("ob-autostart");
  if (!toggle || !ONBOARD.data) return;
  const wanted = toggle.checked;
  toggle.disabled = true;
  ONBOARD.autostartError = null;
  try {
    ONBOARD.data.autostart = await api("/api/autostart", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled: wanted }),
    });
  } catch (error) {
    toggle.checked = !wanted;
    ONBOARD.autostartError = error.message;
  } finally {
    toggle.disabled = !ONBOARD.data.autostart.supported;
    paintOnboarding();
  }
}

function paintIndexState() {
  const state2 = $("ob-index-state");
  const bar = $("ob-bar");
  if (!state2 || !bar) return;
  const job = ONBOARD.job;
  let percent = 0;
  state2.className = "ob-state";
  if (job && job.running) {
    percent = job.total ? Math.round((job.position / job.total) * 100) : 4;
    state2.textContent = `${job.position}/${job.total} · ${shortPath(job.path || "")}`;
  } else if (job && job.errorKind === "empty") {
    state2.textContent = t("onboard.indexEmpty");
    state2.classList.add("bad");
  } else if (job && job.error) {
    state2.textContent = t("onboard.indexFailed", { error: job.error });
    state2.classList.add("bad");
  } else if (job && job.result) {
    percent = 100;
    state2.textContent = t("onboard.indexDone", {
      files: plural(job.result.indexed || 0, "unit.files"),
      seconds: job.result.seconds || 0,
    });
    state2.classList.add("good");
  } else {
    state2.textContent = "";
  }
  if (bar) bar.style.width = `${percent}%`;
}

async function startOnboardingIndex() {
  const roots = (ONBOARD.data && ONBOARD.data.roots) || [];
  if (!roots.length) {
    ONBOARD.job = { running: false, errorKind: "empty" };
    paintIndexState();
    return;
  }
  const button = $("ob-index");
  if (button) button.disabled = true;
  ONBOARD.job = { running: true, position: 0, total: 0 };
  paintIndexState();
  try {
    await api("/api/index", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ roots, prune: false }),
    });
    pollOnboardingJob();
  } catch (error) {
    ONBOARD.job = { running: false, error: error.message };
    paintIndexState();
    if (button) button.disabled = false;
  }
}

function pollOnboardingJob() {
  api("/api/progress").then((job) => {
    ONBOARD.job = job;
    paintIndexState();
    if (job.running) {
      setTimeout(pollOnboardingJob, JOB_POLL_MS);
    } else {
      const button = $("ob-index");
      if (button) button.disabled = false;
      loadStats();
    }
  }).catch(() => {
    const button = $("ob-index");
    if (button) button.disabled = true;
    const label = $("ob-index-state");
    if (label) label.textContent = t("status.down");
    setTimeout(pollOnboardingJob, JOB_POLL_MS * 3);
  });
}

async function finishOnboarding() {
  if (!ONBOARD.active) return;
  ONBOARD.active = false;
  clearInterval(ONBOARD.timer);
  api("/api/onboarding/done", { method: "POST", body: "{}" }).catch((error) => {
    toast(t("toast.failed", { error: error.message }));
  });
  const grow = greetingBridge("onboarding_finish");
  if (grow) Promise.resolve(grow()).catch(() => {});

  const box = $("onboard");
  if (box) {
    box.classList.add("done");
    setTimeout(() => box.remove(), 300);
  }
  setTimeout(() => {
    $("q")?.focus();
    loadStats();
    if (!state.query) renderIdle();
  }, 320);
  toast(t("onboard.ready"));
}

async function replayOnboarding() {
  setSettings(false);
  try {
    await api("/api/onboarding/reset", { method: "POST", body: "{}" });
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
    return;
  }
  const reopen = greetingBridge("onboarding_reopen");
  if (reopen) {
    try { await reopen(); } catch (error) { /* reload still replays it */ }
  }
  location.reload();
}

/* -------------------------------------------------------------- selection */

function togglePick(id, checked) {
  if (checked) state.picked.add(Number(id));
  else state.picked.delete(Number(id));
  document.querySelectorAll(`.gcard[data-file="${id}"]`).forEach((node) => {
    const picked = state.picked.has(Number(id));
    node.classList.toggle("picked", picked);
    const checkbox = node.querySelector(".card-pick");
    if (checkbox) checkbox.checked = picked;
  });
  updateBulkBar();
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast(t("copied"));
  } catch (error) {
    toast(t("toast.failed", { error: "clipboard" }));
  }
}

/* ---------------------------------------------------------- event wiring */

async function loadCompareAvailability() {
  const compareSwitch = $("compare-switch");
  const section = $("compare-settings");
  if (state.compareChanging) return;
  section.hidden = true;
  compareSwitch.disabled = true;
  state.compareAvailable = false;
  try {
    const status = await api("/api/compare/kensaku/status");
    if (state.compareChanging) return;
    state.compareAvailable = status.installed === true && status.available === true;
    section.hidden = status.installed !== true;
    compareSwitch.title = state.compareAvailable ? t("compare.toggleTitle") : t("compare.disabled.index");
    $("compare-status").textContent = state.compareAvailable ? "" : t("compare.disabled.index");
  } catch (error) {
    // Fail closed: hide an absent or unverifiable installation.
  }
  compareSwitch.disabled = !state.compareAvailable;
  if (!state.compareAvailable && state.compareActive) {
    state.compareActive = false;
    state.searchSeq += 1;
    document.querySelector(".app").classList.remove("compare-mode");
    compareSwitch.setAttribute("aria-pressed", "false");
    await api("/api/compare/kensaku/stop", { method: "POST" }).catch(() => {});
    await runSearch();
  }
}

function wire() {
  const compareSwitch = $("compare-switch");
  compareSwitch.addEventListener("click", async () => {
    if (compareSwitch.disabled || !state.compareAvailable || state.compareChanging) return;
    state.compareChanging = true;
    compareSwitch.disabled = true;
    if (!state.compareActive) {
      $("compare-status").textContent = t("compare.starting");
      try {
        const status = await api("/api/compare/kensaku/start", { method: "POST" });
        if (!status.available || !status.running) throw new Error(status.reason || "start_failed");
        $("compare-status").textContent = "";
        state.compareActive = true;
        document.querySelector(".app").classList.add("compare-mode");
        compareSwitch.setAttribute("aria-pressed", "true");
        closeSuggest();
        await runSearch();
      } catch (error) {
        $("compare-status").textContent = "";
        toast(compareErrorText(error.message));
        if (["cli_not_found", "index_not_found"].includes(error.message)) {
          state.compareAvailable = false;
          $("compare-settings").hidden = error.message === "cli_not_found";
          $("compare-status").textContent = t("compare.disabled.index");
        }
      }
    } else {
      state.compareActive = false;
      state.searchSeq += 1;
      document.querySelector(".app").classList.remove("compare-mode");
      compareSwitch.setAttribute("aria-pressed", "false");
      await api("/api/compare/kensaku/stop", { method: "POST" }).catch(() => {});
      await runSearch();
    }
    state.compareChanging = false;
    compareSwitch.disabled = !state.compareAvailable;
  });

  // The Rust shell saves Ctrl+Alt+S screenshots and dispatches this event.
  document.addEventListener("autofind:screenshot", async (event) => {
    const info = event.detail || window.__autofindLastScreenshot || {};
    const path = typeof info === "string" ? info : info.path;
    if (!path) return;
    toast(t("screenshot.saved", { name: String(path).split(/[\\/]/).pop() }));
    if (typeof info === "object" && info.indexed) return;
    try {
      await api("/api/screenshot", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ path }),
      });
      toast(t("screenshot.indexed"));
    } catch (error) {
      /* the file is still saved and visible in the screenshots folder */
    }
  });

  // Ctrl+Shift+1..9 — saved searches, in the order shown in the drawer.
  document.addEventListener("keydown", async (event) => {
    if (event.ctrlKey && event.shiftKey && event.key.toLowerCase() === "c") {
      const hit = selectedHit && selectedHit();
      if (hit) {
        event.preventDefault();
        await copyText(hit.path);
      }
      return;
    }
    // Shift transforms number-row event.key into punctuation on many layouts
    // (e.g. "!" rather than "1"). Use the physical digit, with a key fallback.
    const digit = /^Digit([1-9])$/.exec(event.code || "")?.[1]
      || (/^[1-9]$/.test(event.key) ? event.key : "");
    if (!(event.ctrlKey && event.shiftKey && digit)) return;
    event.preventDefault();
    const index = Number(digit) - 1;
    const revision = state.savedShortcutRevision = (state.savedShortcutRevision || 0) + 1;
    const input = $("q");
    const visible = $("smart-list")?.querySelectorAll("[data-saved-run]") || [];
    if (visible.length || state.personal) {
      const query = visible[index]?.dataset.savedRun;
      if (query) {
        input.value = query;
        runSearch();
      }
      return;
    }
    // Before the first metadata response, there may be no rendered rows yet.
    // A fallback fetch must not overwrite a newer shortcut or typed query.
    const original = input.value;
    try {
      const data = await api("/api/saved");
      if (revision !== state.savedShortcutRevision || input.value !== original) return;
      const item = (data.saved || [])[index];
      if (!item) return;
      input.value = item.query;
      runSearch();
    } catch (error) {
      /* a missing saved search is not an error worth a toast */
    }
  });

  // search box
  const q = $("q");
  q.addEventListener("input", () => { if (!state.compareActive) paintSuggest(); scheduleSearch(); });
  q.addEventListener("focus", () => { if (q.value && !state.compareActive) paintSuggest(); });
  q.addEventListener("keydown", (event) => {
    if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
    if (event.key === "ArrowDown") { if (!state.compareActive && moveSuggest(1)) event.preventDefault(); }
    else if (event.key === "ArrowUp") { if (!state.compareActive && moveSuggest(-1)) event.preventDefault(); }
    else if (event.key === "Enter") {
      // Revalidate the input/caret, but activate the actual highlighted item.
      // Background saved/history metadata can reorder a recomputed list
      // without changing what the user sees in the open dropdown.
      if (!state.compareActive) currentSuggestionItems();
      const items = state.compareActive ? [] : ($("suggest")._items || []);
      if (!$("suggest").hidden && suggestIndex >= 0 && items[suggestIndex]) {
        event.preventDefault();
        applySuggestion(items[suggestIndex]);
        return;
      }
      closeSuggest();
      runSearch();
    } else if (event.key === "Escape") {
      closeSuggest();
    }
  });
  q.addEventListener("click", () => { if (!state.compareActive) paintSuggest(); });
  q.addEventListener("keyup", (event) => {
    if (!state.compareActive && ["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) paintSuggest();
  });
  q.addEventListener("blur", () => setTimeout(() => {
    if (document.activeElement !== q) closeSuggest();
  }, 160));
  $("suggest").addEventListener("mousedown", (event) => {
    const button = event.target.closest("[data-suggest]");
    if (!button) return;
    event.preventDefault();
    const items = $("suggest")._items || [];
    applySuggestion(items[Number(button.dataset.suggest)]);
  });
  $("clear").addEventListener("click", () => {
    q.value = "";
    state.kind = "";
    state.folder = "";
    $("folder").value = "";
    state.since = "";
    paintSince();
    paintKindChips();
    closeSuggest();
    runSearch();
    q.focus();
  });
  $("save-btn").addEventListener("click", () => saveSearch(q.value.trim()));

  // kind chips
  document.querySelectorAll(".chip[data-kind]").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.kind = chip.dataset.kind;
      paintKindChips();
      runSearch();
    });
  });

  // tools
  $("folder").addEventListener("input", () => {
    state.folder = $("folder").value.trim();
    scheduleSearch();
  });
  $("since-btn").addEventListener("click", (event) => {
    event.stopPropagation();
    openCalendar($("calendar").hidden);
  });
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".date-field")) openCalendar(false);
    if (!event.target.closest(".sort-field") && !$("sort-menu").hidden) openSort(false);
    if (!event.target.closest("#filters-btn") && !event.target.closest("#filter-builder")) openFilters(false);
    if (!event.target.closest(".menu-anchor") && !$("export-menu").hidden) openExport(false);
    // The click that OPENS the popover also reaches document: without the
    // opener guard it closes the popover in the same event, so "+ \u0442\u0435\u0433" and
    // "+ \u043a\u043e\u043b\u043b\u0435\u043a\u0446\u0438\u044f" looked dead.
    // [data-tag-new] fires from the per-card tag dropdown, outside #annotate.
    // Without the exemption closeAnnotate() clears annotateIds during the
    // submitAnnotate() await and the success toast reports zero files.
    if (!event.target.closest("#annotate, [data-tag-add], [data-tag-new], [data-collection-add], #bulk-tag")
        && !$("annotate").hidden) closeAnnotate();
  });
  $("calendar").addEventListener("click", (event) => {
    const day = event.target.closest("[data-day]");
    if (day) { setSince(day.dataset.day); return; }
    const action = event.target.closest("[data-cal]");
    if (!action) return;
    const what = action.dataset.cal;
    if (what === "prev") { CAL.month -= 1; if (CAL.month < 0) { CAL.month = 11; CAL.year -= 1; } paintCalendar(); }
    else if (what === "next") { CAL.month += 1; if (CAL.month > 11) { CAL.month = 0; CAL.year += 1; } paintCalendar(); }
    else if (what === "clear") setSince("");
    else if (what === "today") setSince(isoDate(new Date()));
    else if (what === "docdate") {
      state.docdate = !state.docdate;
      action.classList.toggle("on", state.docdate);
      if (state.query) runSearch();
    }
  });
  $("sort-btn").addEventListener("click", (event) => {
    event.stopPropagation();
    // hidden=true means the menu is closed, so closed → open. The inverted
    // form here is why every click read as "close" and the menu never opened.
    openSort($("sort-menu").hidden);
  });
  $("sort-menu").addEventListener("click", (event) => {
    const option = event.target.closest("[data-sort]");
    if (!option) return;
    state.sort = option.dataset.sort;
    $("sort-value").textContent = t(`sort.${state.sort}`);
    openSort(false);
    runSearch();
  });
  $("filters-btn").addEventListener("click", (event) => {
    event.stopPropagation();
    openFilters($("filter-builder").hidden);
  });
  populateFilterMenus();
  $("filter-builder").addEventListener("input", paintFilterPreview);
  $("filter-builder").addEventListener("click", (event) => {
    const option = event.target.closest(".filter-menu button, .unit-menu button");
    if (!option) return;
    const menu = option.parentElement;
    const field = menu.closest("[data-picker], .unit-picker");
    menu.hidden = true;
    if (option.dataset.unit) {
      const holder = menu.parentElement;
      holder.querySelector("input[type=hidden]").value = option.dataset.unit;
      holder.querySelector(".unit-value").textContent = option.textContent;
    } else if (field) {
      const select = field.querySelector("select");
      select.value = option.dataset.value ?? "";
      field.querySelector(".filter-picker-value").textContent = option.textContent;
    }
    for (const choice of menu.querySelectorAll("button")) {
      choice.setAttribute("aria-selected", String(choice === option));
    }
    const trigger = field?.querySelector(".filter-picker-btn, .unit-trigger");
    trigger?.setAttribute("aria-expanded", "false");
    trigger?.focus();
    paintFilterPreview();
  });
  $("filter-builder").addEventListener("click", (event) => {
    const trigger = event.target.closest(".filter-picker-btn, .unit-trigger");
    if (trigger) {
      const menu = trigger.parentElement.querySelector(".filter-menu, .unit-menu");
      if (menu) {
        menu.hidden = !menu.hidden;
        trigger.setAttribute("aria-expanded", String(!menu.hidden));
      }
    }
  });
  $("filter-apply").addEventListener("click", applyFilters);
  $("filter-clear").addEventListener("click", () => {
    $("filter-builder").querySelectorAll("input").forEach((input) => {
      if (input.type === "hidden") input.value = "mb";
      else input.value = "";
    });
    $("filter-builder").querySelectorAll("select").forEach((select) => { select.value = ""; });
    populateFilterMenus();
    paintFilterPreview();
  });
  $("export-btn").addEventListener("click", (event) => {
    event.stopPropagation();
    openExport($("export-menu").hidden);
  });
  $("export-menu").addEventListener("click", (event) => {
    const option = event.target.closest("[data-export]");
    if (!option) return;
    openExport(false);
    exportCurrent(option.dataset.export);
  });

  // header actions
  $("panel-btn").addEventListener("click", () => setPanel(!$("panel").classList.contains("open")));
  $("dups-btn").addEventListener("click", () => setDups(!$("dups-drawer").classList.contains("open")));
  $("panel-close").addEventListener("click", () => setPanel(false));
  $("dups-close").addEventListener("click", () => setDups(false));
  $("scrim").addEventListener("click", () => { setPanel(false); setDups(false); });

  // drawer tabs
  $("drawer-tabs").addEventListener("click", (event) => {
    const tab = event.target.closest("[data-drawer-tab]");
    if (tab) setDrawerTab(tab.dataset.drawerTab);
  });

  // Screen memory: sealed captures, search, guaranteed erase.
  // Errors stay inside the pane — a failed capture must not wipe the query.
  const screenHits = $("screen-hits");
  const renderScreenHits = (hits) => {
    screenHits.replaceChildren();
    for (const hit of hits || []) {
      const item = document.createElement("li");
      const stamp = document.createElement("time");
      stamp.dateTime = new Date(hit.created * 1000).toISOString();
      stamp.textContent = hit.day;
      const body = document.createElement("span");
      body.textContent = hit.snippet;
      item.append(stamp, body);
      screenHits.append(item);
    }
  };
  const refreshScreen = async () => {
    try {
      const state = await api("/api/screen");
      $("screen-frames").textContent = state.frames ?? "—";
    } catch (error) {
      $("screen-frames").textContent = "unavailable";
    }
  };
  $("screen-capture").addEventListener("click", async () => {
    try {
      const frame = await api("/api/screen", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "capture" }),
      });
      $("screen-frames").textContent = Number($("screen-frames").textContent || 0) + 1;
      renderScreenHits([{ day: "captured", created: Date.now() / 1000,
                          snippet: frame.text || "(no readable text)" }]);
    } catch (error) {
      renderScreenHits([{ day: "error", created: Date.now() / 1000, snippet: error.message }]);
    }
  });
  $("screen-search").addEventListener("click", async () => {
    const needle = $("screen-query-input").value.trim();
    if (!needle) return;
    try {
      const found = await api(`/api/screen?action=search&q=${encodeURIComponent(needle)}`);
      renderScreenHits(found.hits);
    } catch (error) {
      renderScreenHits([{ day: "error", created: Date.now() / 1000, snippet: error.message }]);
    }
  });
  const eraseConfirm = $("screen-erase-confirm");
  $("screen-erase-ask").addEventListener("click", () => {
    const open = eraseConfirm.hidden;
    eraseConfirm.hidden = !open;
    $("screen-erase-ask").setAttribute("aria-expanded", String(open));
    if (open) $("screen-erase-do").focus();
  });
  $("screen-erase-cancel").addEventListener("click", () => {
    eraseConfirm.hidden = true;
    $("screen-erase-ask").setAttribute("aria-expanded", "false");
    $("screen-erase-ask").focus();
  });
  $("screen-erase-do").addEventListener("click", async () => {
    try {
      await api("/api/screen", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "erase" }),
      });
      eraseConfirm.hidden = true;
      $("screen-erase-ask").setAttribute("aria-expanded", "false");
      $("screen-frames").textContent = "0";
      renderScreenHits([]);
    } catch (error) {
      renderScreenHits([{ day: "error", created: Date.now() / 1000, snippet: error.message }]);
    }
  });
  refreshScreen();

  // index pane
  $("index-btn").addEventListener("click", indexNow);
  $("watch-btn").addEventListener("click", toggleWatch);
  $("dups-open").addEventListener("click", () => setDups(true));

  // privacy pane
  $("privacy-enabled").addEventListener("change", () => {
    savePrivacy({ enabled: $("privacy-enabled").checked });
  });
  $("privacy-toggle").addEventListener("click", () => {
    const box = $("privacy-filters");
    const open = !box.classList.contains("open");
    box.classList.toggle("open", open);
    $("privacy-filters").setAttribute("aria-hidden", String(!open));
    $("privacy-toggle").setAttribute("aria-expanded", String(open));
  });
  $("privacy-filters-list").addEventListener("change", (event) => {
    const box = event.target.closest("[data-privacy]");
    if (!box) return;
    const checked = [...document.querySelectorAll("[data-privacy]:checked")]
      .map((node) => node.dataset.privacy);
    savePrivacy({ categories: checked });
  });
  $("purge-btn").addEventListener("click", async () => {
    try {
      const purged = await api("/api/privacy/purge", { method: "POST", body: "{}" });
      toast(t("toast.purged", { n: purged?.count ?? 0 }));
      refreshPrivacy();
    } catch (error) {
      toast(t("toast.failed", { error: error.message }));
    }
  });

  // seal pane
  $("seal-btn").addEventListener("click", async () => {
    const button = $("seal-btn");
    if (button.disabled) return;
    button.disabled = true;
    const action = state.seal && state.seal.sealed ? "off" : "on";
    try {
      await api("/api/seal", { method: "POST", body: JSON.stringify({ action }) });
    } catch (error) {
      button.disabled = false;
      toast(t("toast.failed", { error: error.message }));
      return;
    }
    pollSeal();
  });

  // search pane (aliases + types)
  $("alias-add").addEventListener("click", () => {
    const alias = $("alias-word").value.trim();
    const expand = $("alias-means").value.trim();
    if (!alias || !expand) { toast(t("alias.need")); return; }
    addAlias(alias, expand);
  });
  $("alias-list").addEventListener("click", (event) => {
    const drop = event.target.closest("[data-alias-drop]");
    if (drop) dropAlias(drop.dataset.aliasDrop);
  });
  $("types-add").addEventListener("click", addTypeDraft);
  $("types-list").addEventListener("click", (event) => {
    const remove = event.target.closest("[data-type-remove]");
    if (remove) removeTypeDraft(remove.closest(".type-card"));
  });
  $("types-list").addEventListener("change", () => {/* edits commit on blur */});
  $("types-list").addEventListener("focusout", saveTypes);

  // keys pane
  $("hotkeys-list").addEventListener("keydown", (event) => {
    const input = event.target.closest("[data-hotkey]");
    if (!input) return;
    if (event.key === "Backspace") {
      // Documented behaviour: Backspace clears the hotkey, not types a word.
      event.preventDefault();
      input.value = "";
      return;
    }
    const chord = chordOfEvent(event);
    if (chord && !MODIFIER_KEYS.has(chord)) {
      event.preventDefault();
      input.value = chordLabel(chord);
    }
  });
  $("hotkeys-list").addEventListener("focusout", () => {
    const dirty = [...document.querySelectorAll("[data-hotkey]")]
      .some((input) => input.value.trim().toLowerCase() !==
        (state.hotkeys[input.dataset.hotkey] || []).join(", "));
    if (dirty) saveHotkeys();
  });
  $("hotkeys-reset").addEventListener("click", async () => {
    if (resettingHotkeys) return;
    resettingHotkeys = true;
    const button = $("hotkeys-reset");
    button.disabled = true;
    for (const input of document.querySelectorAll("[data-hotkey]")) input.disabled = true;
    try {
      await queueHotkeySave(FALLBACK_HOTKEYS, true);
    } finally {
      resettingHotkeys = false;
      button.disabled = false;
      for (const input of document.querySelectorAll("[data-hotkey]")) input.disabled = false;
    }
  });

  // appearance pane
  $("wall-row").addEventListener("click", (event) => {
    const tile = event.target.closest("[data-wall]");
    if (tile) chooseWall(tile.dataset.wall);
  });
  $("wall-pick").addEventListener("click", () => $("wall-file").click());
  $("wall-file").addEventListener("change", () => {
    useWallFile($("wall-file").files[0]);
    $("wall-file").value = "";
  });
  $("wall-edit").addEventListener("click", openWallEditor);
  const bindLook = (id, patch) => {
    $(id).addEventListener("input", () => setLook(patch($(id).value)));
  };
  bindLook("look-dim", (v) => ({ dim: clamp(Number(v) / 100, 0, 0.7, 0) }));
  bindLook("look-blur", (v) => ({ blur: clamp(Number(v), 0, 24, 11) }));
  bindLook("look-panel", (v) => ({ panelAlpha: clamp(Number(v) / 100, 0.3, 0.98, 0.72) }));
  bindLook("look-card", (v) => ({ cardAlpha: clamp(Number(v) / 100, 0.4, 1, 0.82) }));
  bindLook("look-radius", (v) => ({ radius: clamp(Number(v), 0, 24, 12) }));
  bindLook("tint-hue", (v) => ({ hue: clamp(Number(v), 0, 360, DEFAULT_HUE), tintAuto: false }));
  bindLook("tint-sat", (v) => ({ sat: clamp(Number(v), 0, 20, 9), tintAuto: false }));
  $("tint-auto").addEventListener("change", () => {
    setLook({ tintAuto: $("tint-auto").checked });
  });
  $("look-reset").addEventListener("click", () => setLook({ ...DEFAULT_LOOK }));

  // wall editor
  $("wall-editor-close").addEventListener("click", closeWallEditor);
  $("wall-editor-reset").addEventListener("click", resetWallFrame);
  $("wall-zoom").addEventListener("input", () => editWall({ scale: clampScale($("wall-zoom").value) }));
  const stage = $("wall-stage");
  stage.addEventListener("pointerdown", (event) => {
    if (!editor.image) return;
    stage.setPointerCapture(event.pointerId);
    const move = (moveEvent) => {
      const rect = stage.getBoundingClientRect();
      const cover = stageCover(stage, editor.image);
      const slackX = Math.max(cover.width - rect.width, 0);
      const slackY = Math.max(cover.height - rect.height, 0);
      const dx = -((moveEvent.clientX - rect.left) / rect.width - clamp01(theme.fx)) * slackX / (cover.width || 1);
      const dy = -((moveEvent.clientY - rect.top) / rect.height - clamp01(theme.fy)) * slackY / (cover.height || 1);
      setWallFocus(clamp01(theme.fx + dx), clamp01(theme.fy + dy));
    };
    const up = () => {
      stage.removeEventListener("pointermove", move);
      stage.removeEventListener("pointerup", up);
    };
    stage.addEventListener("pointermove", move);
    stage.addEventListener("pointerup", up);
  });

  // dups drawer
  $("dups-mode").addEventListener("click", (event) => {
    const mode = event.target.closest("[data-dup-mode]");
    if (!mode) return;
    state.dupMode = mode.dataset.dupMode;
    loadDuplicates(state.dupMode);
  });
  $("dups-smart").addEventListener("click", () => {
    document.querySelectorAll("#dups-body .dup-group").forEach((group) => {
      const keep = Number(group.dataset.keep) || 0;
      group.querySelectorAll(".dup-pick").forEach((box) => {
        box.checked = Number(box.value) !== keep;
      });
    });
    updateActionButtons();
    toast(t("dups.smartDone", { n: selectedDups().length }));
  });
  $("dups-select-all").addEventListener("click", () => {
    document.querySelectorAll("#dups-body .dup-pick").forEach((box) => { box.checked = true; });
    updateActionButtons();
    toast(t("bulk.count", { n: selectedDups().length }));
  });
  $("dups-clear").addEventListener("click", () => {
    document.querySelectorAll("#dups-body .dup-pick").forEach((box) => { box.checked = false; });
    updateActionButtons();
    toast(t("bulk.nothing"));
  });
  $("dups-delete").addEventListener("click", () => deleteIds(selectedDups()));
  $("dups-body").addEventListener("click", (event) => {
    const reveal = event.target.closest("[data-reveal]");
    if (reveal) openFile(reveal.dataset.reveal, true);
  });

  // results interactions (delegated)
  $("content").addEventListener("click", (event) => {
    const pick = event.target.closest("[data-pick]");
    if (pick) { togglePick(pick.dataset.pick, pick.checked); return; }
    // The drop buttons live INSIDE clickable rows: they must be matched before
    // the row's own data-open / data-saved-run, or the × runs the search
    // instead of removing the entry.
    const unpin = event.target.closest("[data-unpin]");
    if (unpin) { togglePin(Number(unpin.dataset.unpin), false); return; }
    const savedDrop = event.target.closest("[data-saved-drop]");
    if (savedDrop) { dropSaved(savedDrop.dataset.savedDrop); return; }
    const open = event.target.closest("[data-open]");
    if (open) { openFile(open.dataset.open, false); return; }
    const reveal = event.target.closest("[data-reveal]");
    if (reveal) { openFile(reveal.dataset.reveal, true); return; }
    const preview = event.target.closest("[data-preview]");
    if (preview) { openPreview(Number(preview.dataset.preview)); return; }
    const similar = event.target.closest("[data-similar]");
    if (similar) { openSimilar(Number(similar.dataset.similar), similar.dataset.similarKind); return; }
    const pin = event.target.closest("[data-pin]");
    if (pin) { togglePin(Number(pin.dataset.pin)); return; }
    const tagAdd = event.target.closest("[data-tag-add]");
    if (tagAdd) { openAnnotate("tag", [Number(tagAdd.dataset.tagAdd)]); return; }
    const collAdd = event.target.closest("[data-collection-add]");
    if (collAdd) { openAnnotate("collection", [Number(collAdd.dataset.collectionAdd)]); return; }
    const why = event.target.closest("[data-why]");
    if (why) { openWhy(Number(why.dataset.why)); return; }
    const group = event.target.closest("[data-group]");
    if (group) { toggleGroup(group); return; }
    const tagRun = event.target.closest("[data-tag-run]");
    if (tagRun) { runToken("tag:" + quoteFilterValue(tagRun.dataset.tagRun)); return; }
    const savedRun = event.target.closest("[data-saved-run]");
    if (savedRun) {
      $("q").value = savedRun.dataset.savedRun;
      runSearch();
      return;
    }
    const annotateRun = event.target.closest("[data-annotate-run]");
    if (annotateRun) { submitAnnotate("tag", annotateRun.dataset.annotateRun); return; }
    const annotateColl = event.target.closest("[data-annotate-collection]");
    if (annotateColl) { submitAnnotate("collection-id", annotateColl.dataset.annotateCollection); return; }
    const card2 = event.target.closest(".gcard");
    if (card2) selectCard(Number(card2.dataset.index));
    if (!event.target.closest("#annotate, [data-tag-new]")) closeAnnotate();
  });

  // preview modal
  $("preview-close").addEventListener("click", closePreview);
  $("preview").addEventListener("click", (event) => {
    if (event.target === $("preview")) closePreview();
  });
  $("preview-body").addEventListener("click", (event) => {
    const open = event.target.closest("[data-open]");
    if (open) { openFile(open.dataset.open, false); return; }
    const reveal = event.target.closest("[data-reveal]");
    if (reveal) { openFile(reveal.dataset.reveal, true); return; }
    const similar = event.target.closest("[data-similar]");
    if (similar) { openSimilar(Number(similar.dataset.similar), similar.dataset.similarKind); return; }
    const copy = event.target.closest("[data-copy-path]");
    if (copy) { copyText(copy.dataset.copyPath); return; }
    const pin = event.target.closest("[data-pin]");
    if (pin) togglePin(Number(pin.dataset.pin));
  });

  // similar modal
  $("modal-close").addEventListener("click", closeSimilar);
  $("modal").addEventListener("click", (event) => {
    if (event.target === $("modal")) closeSimilar();
    const similarOpen = event.target.closest(".similar-row[data-open]");
    if (similarOpen) {
      closeSimilar();
      openFile(similarOpen.dataset.open, false);
      return;
    }
    const shotEl = event.target.closest("[data-preview]");
    if (shotEl) {
      closeSimilar();
      openPreview(Number(shotEl.dataset.preview));
    }
  });

  // settings modal: the gear opens About/language; the sliders icon opens the drawer
  $("settings-gear").addEventListener("click", () => setSettings(true));
  $("settings-close").addEventListener("click", () => setSettings(false));
  $("settings").addEventListener("click", (event) => {
    if (event.target === $("settings")) setSettings(false);
  });
  $("settings-tabs").addEventListener("click", (event) => {
    const tab = event.target.closest("[data-tab]");
    if (!tab) return;
    document.querySelectorAll(".settings-tab").forEach((node) => {
      node.classList.toggle("active", node.dataset.tab === tab.dataset.tab);
    });
    document.querySelectorAll(".settings-pane").forEach((node) => {
      node.classList.toggle("active", node.dataset.pane === tab.dataset.tab);
    });
  });
  document.body.addEventListener("click", (event) => {
    // The annotate popover lives outside #content, so its chips need a
    // document-level listener — the one on #content never sees them.
    const tagRun = event.target.closest("[data-annotate-run]");
    if (tagRun) { submitAnnotate("tag", tagRun.dataset.annotateRun); return; }
    const collRun = event.target.closest("[data-annotate-collection]");
    if (collRun) { submitAnnotate("collection-id", collRun.dataset.annotateCollection); return; }
    const lang = event.target.closest("[data-lang]");
    if (!lang) return;
    if (setLang(lang.dataset.lang)) {
      paintLang();
      paintSince();
      paintDynamicLabels();
      if (state.compareActive) runSearch({ skipHistory: true });
      else if (state.query) renderResults({ hits: state.hits }, false);
      else renderIdle();
    }
  });
  $("replay-onboarding").addEventListener("click", replayOnboarding);
  // Customization → minimal menu. The choice lives in this browser so the
  // minimal page can offer the way back without a server setting.
  const minimalMode = $("minimal-mode");
  if (minimalMode) {
    try { minimalMode.checked = localStorage.getItem("autofind.minimal.enabled") === "1"; }
    catch (error) { /* storage blocked: the button below still works */ }
    minimalMode.addEventListener("change", () => {
      try { localStorage.setItem("autofind.minimal.enabled", minimalMode.checked ? "1" : "0"); }
      catch (error) { /* session only */ }
      if (minimalMode.checked) location.href = "/minimal.html";
    });
  }
  $("minimal-open")?.addEventListener("click", () => { location.href = "/minimal.html"; });

  // bulk bar
  $("bulk-pin").addEventListener("click", async () => {
    const ids = [...state.picked];
    if (!ids.length) return;
    const submitted = new Set(ids);
    await queuePinWrite(ids, async () => {
      try {
        await api("/api/pin", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ ids, pinned: true }),
        });
        for (const id of ids) {
          const hit = state.hits.find((item) => item.file_id === id);
          if (hit) hit.pinned = true;
        }
        document.querySelectorAll("[data-pin]").forEach((star) => {
          if (submitted.has(Number(star.dataset.pin))) {
            star.classList.add("on");
            star.setAttribute("aria-pressed", "true");
          }
        });
        toast(t("bulk.pinned", { n: ids.length }));
        // The user can change selection while the request is in flight.
        // Clear only the items that were actually submitted.
        for (const id of ids) state.picked.delete(id);
        invalidatePersonal();
        if ($("personal")) loadPersonal(true).then(paintPersonal);
        updateBulkBar();
        if (state.query) renderResults({ hits: state.hits }, false);
      } catch (error) {
        toast(t("toast.failed", { error: error.message }));
      }
    });
  });
  $("bulk-tag").addEventListener("click", () => openAnnotate("tag", [...state.picked]));
  $("bulk-collection").addEventListener("click", () => openAnnotate("collection", [...state.picked]));
  $("bulk-copy").addEventListener("click", () => {
    const rows = state.hits.filter((hit) => state.picked.has(hit.file_id));
    if (!rows.length) { toast(t("bulk.nothing")); return; }
    copyText(rows.map((hit) => hit.path).join("\n"));
  });
  $("bulk-export").addEventListener("click", exportSelectionCsv);
  $("bulk-clear").addEventListener("click", () => {
    state.picked.clear();
    document.querySelectorAll(".card-pick").forEach((box) => { box.checked = false; });
    document.querySelectorAll(".gcard.picked").forEach((node) => node.classList.remove("picked"));
    updateBulkBar();
  });

  // annotate popover: it lives outside #content, so it wires its own clicks
  $("annotate-close").addEventListener("click", closeAnnotate);
  $("annotate-body").addEventListener("click", (event) => {
    const run = event.target.closest("[data-annotate-run]");
    if (run) { submitAnnotate("tag", run.dataset.annotateRun); return; }
    const collection = event.target.closest("[data-annotate-collection]");
    if (collection) submitAnnotate("collection-id", collection.dataset.annotateCollection);
  });

  // welcome screen (the boot screen hands off to it on a first run)
  $("onboard-skip").addEventListener("click", finishOnboarding);
  $("onboard-done").addEventListener("click", finishOnboarding);
  $("ob-import").addEventListener("click", importKensaku);
  $("ob-import-scan").addEventListener("click", scanKensaku);
  $("ob-autostart").addEventListener("change", toggleAutostart);
  $("ob-index").addEventListener("click", startOnboardingIndex);

  // help overlay
  document.addEventListener("keydown", (event) => {
    if (event.key === "?" && event.target instanceof Element
        && !event.target.closest("input, textarea")) {
      const help = $("help-overlay");
      help.hidden = !help.hidden;
    }
  });
  document.querySelector(".help-close").addEventListener("click", () => {
    $("help-overlay").hidden = true;
  });
}

/* keyboard navigation over the results */

function selectCard(index, scroll = true) {
  const view = visibleHits();
  const hit = view[index];
  state.selected = hit ? index : -1;
  state.selectedId = hit ? hit.file_id : null;
  document.querySelectorAll(".gcard.selected").forEach((node) => node.classList.remove("selected"));
  if (!hit) return;
  const node = document.querySelector('.gcard[data-index="' + index + '"]');
  if (node) {
    node.classList.add("selected");
    if (scroll) node.scrollIntoView({ block: "nearest" });
  }
}

function selectedHit() {
  if (state.compareActive) return null;
  return visibleHits()[state.selected] || null;
}

function paintKindChips() {
  document.querySelectorAll(".chip[data-kind]").forEach((chip) => {
    chip.classList.toggle("active", chip.dataset.kind === state.kind);
  });
}

function openSort(open) {
  $("sort-menu").hidden = !open;
  $("sort-btn").setAttribute("aria-expanded", String(open));
}

function runToken(token) {
  const input = $("q");
  input.value = `${input.value} ${token}`.trim();
  runSearch();
  input.focus();
}

async function toggleGroup(button) {
  const cardNode = button.closest(".gcard");
  const existing = cardNode.querySelector(`.group-list[data-for="${button.dataset.group}"]`);
  if (existing) {
    existing.remove();
    button.classList.remove("open");
    button.setAttribute("aria-expanded", "false");
    return;
  }
  const hit = visibleHits()[Number(cardNode.dataset.index)];
  if (!hit || !hit.group_members || !hit.group_members.length) return;
  button.classList.add("open");
  button.setAttribute("aria-expanded", "true");
  const list = document.createElement("div");
  list.className = "group-list";
  list.dataset.for = button.dataset.group;
  list.innerHTML = `<p class="settings-note">${esc(t("status.checking"))}</p>`;
  (cardNode.querySelector(".gbody") || cardNode).appendChild(list);
  const results = await Promise.allSettled(
    hit.group_members.slice(0, 24).map((id) =>
      api(`/api/preview?id=${id}&chars=0`)),
  );
  if (cardNode.querySelector(".group-list") !== list) return;
  const rows = results.filter((result) => result.status === "fulfilled").map((result) => result.value);
  const failure = results.find((result) => result.status === "rejected");
  list.innerHTML = rows.filter(Boolean).map((row) => `
    <div class="group-row">
      <button class="g-name" data-open="${row.file_id}">${esc(row.name)}</button>
      <span class="g-meta">${fmtSize(row.size)} · ${fmtDate(row.mtime)}</span>
      <button class="gact" data-reveal="${row.file_id}">${esc(t("card.folder"))}</button>
    </div>`).join("") + (failure
      ? `<p class="settings-note">${esc(t("preview.failed", { error: failure.reason?.message || String(failure.reason) }))}</p>`
      : "");
}

document.addEventListener("keydown", (event) => {
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  const interactive = Boolean(event.target instanceof Element
    && event.target.closest("button, input, textarea, select, a[href], [contenteditable]:not([contenteditable=false])"));
  // Escape closes the topmost layer: boot, onboard, modals, drawers, popovers.
  if (event.key === "Escape") {
    if ($("boot")) { skipBoot(); return; }
    if ($("confirm")?.classList.contains("open")) { closeConfirm(); return; }
    if (!$("annotate").hidden) { closeAnnotate(); return; }
    if ($("modal").classList.contains("open")) { closeSimilar(); return; }
    if ($("preview").classList.contains("open")) { closePreview(); return; }
    if ($("wall-editor").classList.contains("open")) { closeWallEditor(); return; }
    if ($("settings").classList.contains("open")) { setSettings(false); return; }
    if ($("dups-drawer").classList.contains("open")) { setDups(false); return; }
    if ($("panel").classList.contains("open")) { setPanel(false); return; }
    if (!$("help-overlay").hidden) { $("help-overlay").hidden = true; return; }
    return;
  }
  if (interactive) return;
  if (["boot", "onboard", "annotate", "help-overlay"].some((id) => $(id)?.hidden === false)
    || ["confirm", "preview", "modal", "settings", "wall-editor", "dups-drawer"].some((id) => $(id)?.classList.contains("open"))) return;
  const chord = chordOfEvent(event);
  const action = actionForChord(chord, event);
  if (["next", "prev", "open", "reveal", "preview", "select"].includes(action)) {
    if (state.compareActive) return;
    const delta = action === "next" ? 1 : action === "prev" ? -1 : 0;
    if (delta) {
      const last = visibleHits().length - 1;
      if (last >= 0) selectCard(state.selected < 0 ? 0 : Math.max(0, Math.min(state.selected + delta, last)));
      else selectCard(-1);
    }
    if (action === "open" && selectedHit()) openFile(selectedHit().file_id, false);
    if (action === "reveal" && selectedHit()) openFile(selectedHit().file_id, true);
    if (action === "preview" && selectedHit()) openPreview(selectedHit().file_id);
    if (action === "select" && selectedHit()) togglePick(selectedHit().file_id, !state.picked.has(selectedHit().file_id));
    event.preventDefault();
    return;
  }
  if (runHotkey(action)) event.preventDefault();
});

/* ------------------------------------------------- 5: hover preview */

function wireHover() {
  const host = $("hover-preview");
  const content = $("content");
  if (!host || !content) return;
  const hide = hideHoverPreview;
  content.addEventListener("mouseover", (event) => {
    const cardNode = event.target.closest(".gcard");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    const id = Number(cardNode.dataset.file || 0);
    if (!id) return;
    hideHoverPreview();
    state.hoverId = id;
    const ticket = state.hoverSeq;
    state.hoverTimer = setTimeout(() => showHover(id, cardNode, ticket), HOVER_DELAY_MS);
  });
  content.addEventListener("mouseout", (event) => {
    const cardNode = event.target.closest(".gcard");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    hide();
  });
  host.addEventListener("mouseenter", () => clearTimeout(state.hoverTimer));
  host.addEventListener("mouseleave", hide);
}

function hideHoverPreview() {
  clearTimeout(state.hoverTimer);
  state.hoverId = 0;
  state.hoverSeq += 1;
  state.hoverTimer = 0;
  const host = $("hover-preview");
  if (host) host.hidden = true;
}

async function showHover(id, cardNode, ticket) {
  const host = $("hover-preview");
  const query = state.query || "";
  const currentHover = () => id === state.hoverId && ticket === state.hoverSeq
    && cardNode.isConnected && query === (state.query || "");
  if (!host || !currentHover()) return;
  try {
    const data = await api(`/api/preview?id=${id}&chars=${HOVER_PREVIEW_CHARS}&q=${encodeURIComponent(state.query || "")}`);
    if (!currentHover()) return;
    const body = data.image
      ? `${data.image.thumb ? `<img class="hv-thumb" src="${data.image.thumb}" alt="">` : ""}
         ${data.image.ocr ? `<div class="hv-text">${highlight(String(data.image.ocr), state.query, 2)}</div>` : ""}`
      : `<div class="hv-text">${highlight(String(data.text || ""), state.query, 2)}</div>`;
    host.innerHTML = `<div class="hv-head">${esc(data.name || "")}</div>${body}`;
    const rect = cardNode.getBoundingClientRect();
    host.hidden = false;
    const left = Math.min(rect.right + 12, window.innerWidth - host.offsetWidth - 12);
    const top = Math.min(Math.max(rect.top, 12), window.innerHeight - host.offsetHeight - 12);
    host.style.left = `${Math.max(12, left)}px`;
    host.style.top = `${Math.max(12, top)}px`;
  } catch (error) {
    /* A hover preview is best-effort: a failed request must never flash. */
  }
}

/* ------------------------------------- 7/16: OCR words and notes in preview */

function ocrWords(text, query) {
  return String(text || "").split(/(\s+)/).map((part) => {
    if (/^\s+$/.test(part)) return esc(part);
    const word = part.replace(/[^\w\u0430-\u044f\u0451\u0410-\u042f\u04010-9_-]/g, "");
    return `<button class="ocr-word" type="button" data-ocr-word="${esc(word)}">${highlight(part, query, 2)}</button>`;
  }).join("");
}

function notesEditor(fileId) {
  return `<div class="note-editor" data-note-id="${fileId}">
    <div class="note-head"><b>${esc(ui("notes.label"))}</b>
      <button class="btn mini primary" type="button" data-note-save="${fileId}">${esc(ui("notes.save"))}</button></div>
    <textarea class="note-input" id="note-input" rows="3" spellcheck="false"
              placeholder="${esc(ui("notes.placeholder"))}">${esc(state.noteText || "")}</textarea>
  </div>`;
}

async function loadNoteInto(fileId) {
  const seq = state.previewSeq;
  const area = $("note-input");
  const initial = area?.value;
  try {
    // Reopening a preview can overlap a note Save from its previous view.
    // Wait for that file's queued writes before reading back persisted text.
    const writes = state.noteWrites;
    let pending = writes?.get(Number(fileId));
    while (pending) {
      await pending.catch(() => {});
      if (seq !== state.previewSeq || Number(fileId) !== state.previewId) return;
      const next = writes.get(Number(fileId));
      if (next === pending) break;
      pending = next;
    }
    const data = await api(`/api/notes?ids=${fileId}`);
    if (seq !== state.previewSeq || Number(fileId) !== state.previewId) return;
    const map = data.notes || {};
    const raw = map[String(fileId)] ?? map[fileId] ?? "";
    state.noteText = typeof raw === "string" ? raw : (raw.text || "");
    const editor = $("preview-body")?.querySelector(`[data-note-id="${fileId}"]`);
    if (area && editor && area === $("note-input") && area.value === initial) area.value = state.noteText;
  } catch (error) {
    if (seq === state.previewSeq && Number(fileId) === state.previewId) state.noteText = "";
  }
}

async function saveNote(fileId) {
  const seq = state.previewSeq;
  const area = $("note-input");
  const text = area ? area.value : "";
  // Serialize writes per file: network processing order cannot undo a later
  // Save. Capture each draft before waiting, and let unrelated files proceed.
  const key = Number(fileId);
  const writes = state.noteWrites ??= new Map();
  const previous = writes.get(key);
  const write = () => api("/api/note", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ id: fileId, text }),
  });
  const pending = previous ? previous.catch(() => {}).then(write) : write();
  writes.set(key, pending);
  try {
    const result = await pending;
    if (seq === state.previewSeq && key === state.previewId) {
      const confirmed = typeof result?.text === "string" ? result.text : text;
      state.noteText = confirmed;
      if (writes.get(key) === pending && area && area === $("note-input") && area.value === text) {
        area.value = confirmed;
      }
    }
    toast(ui("notes.saved"));
  } catch (error) {
    toast(error.message);
  } finally {
    if (writes.get(key) === pending) writes.delete(key);
  }
}

/* ------------------------------------------------ 11: tag chip dropdown */

function closeTagMenus() {
  document.querySelectorAll(".tag-dropdown").forEach((node) => node.remove());
  document.querySelectorAll("[data-tag-menu][aria-expanded='true']")
    .forEach((node) => node.setAttribute("aria-expanded", "false"));
}

function toggleTagMenu(cardNode, id) {
  const existing = cardNode.querySelector(".tag-dropdown");
  if (existing) { closeTagMenus(); return; }
  closeTagMenus();
  const menu = document.createElement("div");
  menu.className = "tag-dropdown";
  menu.innerHTML = `
    <div class="tag-dd-head">${esc(ui("tag.recent"))}</div>
    <div class="tag-dd-chips">${(state.metaTags || []).slice(0, 12).map((tag) =>
      `<button class="tag-chip" type="button" data-tag-run="${esc(tag)}">#${esc(tag)}</button>`).join("")
      || `<p class="settings-note">—</p>`}</div>
    <div class="tag-dd-add"><input class="tag-dd-input" spellcheck="false"
      placeholder="${esc(ui("tag.new"))}" aria-label="${esc(ui("tag.new"))}">
      <button class="btn mini primary" type="button" data-tag-new="${id}">+</button></div>`;
  cardNode.appendChild(menu);
  const trigger = cardNode.querySelector(`[data-tag-menu="${id}"]`);
  if (trigger) trigger.setAttribute("aria-expanded", "true");
  menu.querySelector("input")?.focus();
}

/* --------------------------------------- 21: regex builder + live preview */

let regexTimer = 0;
let regexRevision = 0;

function regexFlags() {
  return [...document.querySelectorAll("#regex-flags input:checked")].map((box) => box.value).join("");
}

function liveRegexSearch(pattern) {
  const host = $("regex-live");
  if (!host) return;
  clearTimeout(regexTimer);
  const revision = ++regexRevision;
  if (!pattern) { host.textContent = ""; return; }
  host.textContent = ui("logs.running");
  regexTimer = setTimeout(async () => {
    if (revision !== regexRevision) return;
    try {
      const q = "re:" + quoteFilterValue(pattern);
      const data = await api(`/api/search?q=${encodeURIComponent(q)}&limit=5`);
      if (revision !== regexRevision) return;
      const count = Number(data.total || 0);
      host.innerHTML = `<b>${esc(ui("regex.matchCount", { n: count }))}</b>` +
        (data.hits || []).slice(0, 5).map((hit) =>
          `<div class="regex-hit" data-open="${hit.file_id}">${esc(hit.name)}</div>`).join("");
    } catch (error) {
      if (revision === regexRevision) host.textContent = ui("regex.noMatches");
    }
  }, 320);
}

function paintRegexSample() {
  const pattern = $("regex-pattern")?.value || "";
  const sample = $("regex-sample")?.value || "";
  const view = $("regex-sample-view");
  if (!view) return;
  if (!pattern) { view.textContent = ""; liveRegexSearch(""); return; }
  let re;
  try { re = new RegExp(pattern, `${regexFlags()}g`); }
  catch (error) {
    view.innerHTML = `<span class="regex-error">${esc(error.message)}</span>`;
    liveRegexSearch("");
    return;
  }
  let html = "";
  let last = 0;
  let count = 0;
  let match;
  while ((match = re.exec(sample))) {
    if (match[0] === "") { re.lastIndex += 1; continue; }
    html += esc(sample.slice(last, match.index)) + `<mark>${esc(match[0])}</mark>`;
    last = match.index + match[0].length;
    if (++count > 200) break;
  }
  html += esc(sample.slice(last));
  view.innerHTML = html || "<span class='regex-dim'>—</span>";
  liveRegexSearch(pattern);
}

function openRegexBuilder(open) {
  const box = $("regex-builder");
  if (!box) return;
  box.hidden = !open;
  $("regex-open").setAttribute("aria-expanded", String(open));
  if (open) paintRegexSample();
  else liveRegexSearch("");
}

/* --------------------------------- 13: watcher status / index freshness */

let freshnessRevision = 0;
async function refreshFreshness() {
  const badge = $("fresh-badge");
  if (!badge) return;
  const revision = ++freshnessRevision;
  try {
    const [watch, health] = await Promise.all([api("/api/watch"), api("/api/health")]);
    if (revision !== freshnessRevision) return;
    const watching = watch && watch.running ? ui("fresh.watching") : ui("fresh.off");
    const age = health && health.last_index_age_s != null
      ? ui("fresh.age", { age: fmtAge(health.last_index_age_s) })
      : ui("fresh.unknown");
    badge.textContent = `${watching} · ${age}`;
    badge.classList.toggle("on", Boolean(watch && watch.running));
    badge.hidden = false;
  } catch (error) {
    if (revision === freshnessRevision) badge.hidden = true;
  }
}

/* -------------------------- 22/23: smart collections and drop targets */

function renderSmartCollections() {
  const host = $("smart-list");
  if (!host) return;
  const saved = (state.personal && state.personal.saved) || [];
  host.innerHTML = saved.length
    ? saved.map((item) => `
      <button class="smart-row" type="button" data-saved-run="${esc(item.query)}" title="${esc(item.query)}">
        <span class="s-mark">★</span>
        <span class="s-q">${esc(item.label || item.query)}</span>
        <span class="s-used">${item.used || 0}</span>
      </button>`).join("")
    : `<p class="settings-note">${esc(ui("history.empty"))}</p>`;
}

function renderCollectionTargets() {
  const host = $("collection-targets");
  if (!host) return;
  host.innerHTML = (state.metaCollections || []).map((item) => `
    <div class="collection-target" data-drop-collection="${item.id}">
      <span>${esc(item.name || item.id)}</span><small>${item.count ?? ""}</small>
    </div>`).join("") || `<p class="settings-note">${esc(t("annotate.empty"))}</p>`;
}

function wireDnD() {
  document.addEventListener("dragstart", (event) => {
    const cardNode = event.target.closest(".gcard[data-drag-file]");
    if (!cardNode || !event.dataTransfer) return;
    event.dataTransfer.setData("text/plain", cardNode.dataset.dragFile);
    event.dataTransfer.effectAllowed = "copy";
    cardNode.classList.add("dragging");
  });
  document.addEventListener("dragend", () => {
    document.querySelectorAll(".gcard.dragging").forEach((node) => node.classList.remove("dragging"));
    document.querySelectorAll(".collection-target.over").forEach((node) => node.classList.remove("over"));
  });
  const targets = $("collection-targets");
  if (!targets) return;
  targets.addEventListener("dragover", (event) => {
    const target = event.target.closest("[data-drop-collection]");
    if (!target) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
    target.classList.add("over");
  });
  targets.addEventListener("dragleave", (event) => {
    event.target.closest("[data-drop-collection]")?.classList.remove("over");
  });
  targets.addEventListener("drop", async (event) => {
    const target = event.target.closest("[data-drop-collection]");
    if (!target) return;
    event.preventDefault();
    target.classList.remove("over");
    const fileId = Number(event.dataTransfer.getData("text/plain"));
    if (!fileId) return;
    try {
      await api("/api/collections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "add", id: Number(target.dataset.dropCollection), ids: [fileId] }),
      });
      await loadMeta(true);
      renderCollectionTargets();
      toast(t("annotate.added", { n: 1 }));
    } catch (error) {
      toast(error.message);
    }
  });
}

/* ---------------- 12/18/24/25: exclusions, audit, logs, telemetry badge */

/* The server owns index exclusions: GET/POST /api/exclusions are already in
   core/api.py, so the editor writes real rules instead of a local imitation. */
let exclusionsRevision = 0;
let exclusionsReady = false;
let exclusionsSaving = false;

function syncExclusionsEditor() {
  const disabled = !exclusionsReady || exclusionsSaving;
  for (const id of ["exclusions-editor", "exclusions-save"]) {
    const node = $(id);
    if (node) node.disabled = disabled;
  }
}

async function loadExclusions() {
  if (exclusionsSaving) return;
  const revision = ++exclusionsRevision;
  exclusionsReady = false;
  syncExclusionsEditor();
  try {
    const data = await api("/api/exclusions");
    if (revision !== exclusionsRevision) return;
    if (!Array.isArray(data.exclusions)) throw new Error(t("minimal.note.settingsUnavailable"));
    state.exclusions = data.exclusions;
    const area = $("exclusions-editor");
    if (area) area.value = state.exclusions.join("\n");
    exclusionsReady = true;
  } catch (error) {
    if (revision === exclusionsRevision) toast(error.message);
  } finally {
    if (revision === exclusionsRevision) syncExclusionsEditor();
  }
}

async function saveExclusions() {
  if (!exclusionsReady || exclusionsSaving) return;
  const area = $("exclusions-editor");
  const patterns = (area?.value || "")
    .split("\n").map((line) => line.trim()).filter(Boolean);
  exclusionsSaving = true;
  syncExclusionsEditor();
  try {
    const data = await api("/api/exclusions", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ exclusions: patterns }),
    });
    state.exclusions = Array.isArray(data.exclusions) ? data.exclusions : patterns;
    if (area) area.value = state.exclusions.join("\n");
    toast(ui("exclusions.saved"));
  } catch (error) {
    toast(error.message);
  } finally {
    exclusionsSaving = false;
    syncExclusionsEditor();
  }
}

/* 26: portable-mode indicator, from /api/portable. */
async function renderPortableBadge() {
  const badge = $("portable-badge");
  if (!badge) return;
  try {
    const data = await api("/api/portable");
    badge.textContent = ui(data.portable ? "portable.on" : "portable.off");
    badge.classList.toggle("on", Boolean(data.portable));
    badge.hidden = false;
  } catch (error) {
    badge.hidden = true;
  }
}

function renderAuditBreakdown(data) {
  const host = $("audit-breakdown");
  if (!host) return;
  const rows = [
    [t("audit.files"), data.files, data.total_bytes],
    [t("audit.chunks"), data.chunks, 0],
    [t("audit.images"), data.images, 0],
    [t("audit.vectors"), data.vectors, 0],
    [t("audit.pins"), data.personal?.pins || 0, 0],
  ];
  const max = Math.max(...rows.map((row) => Number(row[1]) || 0), 1);
  host.innerHTML = rows.map(([label, value, bytes]) => `
    <div class="breakdown-row">
      <span>${esc(label)}</span>
      <span class="breakdown-bar"><i style="width:${Math.max(2, Math.round((Number(value) || 0) / max * 100))}%"></i></span>
      <b>${Number(value) || 0}${bytes ? ` · ${fmtSize(bytes)}` : ""}</b>
    </div>`).join("");
}

let diagnosticsRevision = 0;

async function showSelfTest() {
  const out = $("diag-output");
  if (!out) return;
  const revision = ++diagnosticsRevision;
  out.hidden = false;
  out.textContent = ui("logs.running");
  try {
    const data = await api("/api/self-test");
    if (revision === diagnosticsRevision) out.textContent = JSON.stringify(data, null, 2);
  } catch (error) {
    if (revision === diagnosticsRevision) out.textContent = error.message;
  }
}

async function showLog() {
  const out = $("diag-output");
  if (!out) return;
  const revision = ++diagnosticsRevision;
  out.hidden = false;
  out.textContent = ui("logs.running");
  try {
    const data = await api("/api/log?lines=200");
    if (revision === diagnosticsRevision) out.textContent = (data.lines || []).join("\n") || "(empty)";
  } catch (error) {
    if (revision === diagnosticsRevision) out.textContent = error.message;
  }
}

function renderTelemetryBadge() {
  const badge = $("telemetry-badge");
  if (badge) badge.textContent = ui("telemetry");
}

/* ------------------------------------------------------- event wiring */

function wireFeatures() {
  // Static labels for elements we cannot translate through i18n.js.
  const labels = {
    "regex-open": "regex.open", "regex-title": "regex.title",
    "regex-pattern-label": "regex.pattern", "regex-sample-label": "regex.sample",
    "history-title": "history.title", "history-clear": "history.clear",
    "smart-title": "smart.title", "collections-title": "collections.title",
    "exclusions-title": "exclusions.title", "exclusions-note": "exclusions.note",
    "exclusions-editor": "exclusions.placeholder",
    "audit-breakdown-title": "audit.title", "diagnostics-title": "logs.title",
    "selftest-btn": "logs.selfTest", "logs-btn": "logs.viewLog",
    "telemetry-badge": "telemetry",
  };
  for (const [id, key] of Object.entries(labels)) {
    const node = $(id);
    if (node) node.textContent = ui(key);
  }

  // Regex builder.
  $("regex-open")?.addEventListener("click", (event) => {
    event.stopPropagation();
    openRegexBuilder($("regex-builder").hidden);
  });
  $("regex-close")?.addEventListener("click", () => openRegexBuilder(false));
  $("regex-insert")?.addEventListener("click", (event) => {
    const button = event.target.closest("[data-insert]");
    if (!button) return;
    const input = $("regex-pattern");
    const start = input.selectionStart ?? input.value.length;
    const end = input.selectionEnd ?? start;
    const text = button.dataset.insert.replace("…", "");
    input.value = input.value.slice(0, start) + text + input.value.slice(end);
    input.focus();
    input.setSelectionRange(start + text.length, start + text.length);
    paintRegexSample();
  });
  $("regex-pattern")?.addEventListener("input", paintRegexSample);
  $("regex-sample")?.addEventListener("input", paintRegexSample);
  $("regex-flags")?.addEventListener("change", paintRegexSample);
  $("regex-live")?.addEventListener("click", (event) => {
    const hit = event.target.closest("[data-open]");
    if (hit) openFile(hit.dataset.open, false);
  });

  // Query toolbar: chips, undo/redo, within-results, folder reindex.
  const bar = $("query-chips");
  bar?.addEventListener("click", (event) => {
    const chips = bar._chips || [];
    const remove = event.target.closest("[data-chip-remove]");
    if (remove) {
      const chip = chips[Number(remove.dataset.chipRemove)];
      if (chip) clearChip(chip.source || chip.raw, chip.kind);
      return;
    }
    const edit = event.target.closest("[data-chip-edit]");
    if (edit) {
      const chip = chips[Number(edit.dataset.chipEdit)];
      if (chip) {
        const input = $("q");
        input.focus();
        const [span] = chipSourceSpans(input.value, chip.source || chip.raw, chip.kind);
        if (span) input.setSelectionRange(span.start, span.end);
      }
      return;
    }
    if (event.target.closest("#undo-btn")) { undoFilter(); return; }
    if (event.target.closest("#redo-btn")) { redoFilter(); return; }
    if (event.target.closest("#reindex-folder-btn")) { reindexFolder(); return; }
  });
  bar?.addEventListener("input", (event) => {
    if (event.target.id === "within-input") applyWithin(event.target.value);
  });

  // First-card pin and per-card tag dropdown.
  $("content")?.addEventListener("click", (event) => {
    const best = event.target.closest("[data-pin-best]");
    if (best) { togglePin(Number(best.dataset.pinBest), true); return; }
    const menu = event.target.closest("[data-tag-menu]");
    if (menu) {
      toggleTagMenu(menu.closest(".gcard"), Number(menu.dataset.tagMenu));
      return;
    }
    const input = event.target.closest(".tag-dd-input");
    if (input) return;
    const newTag = event.target.closest("[data-tag-new]");
    if (newTag) {
      const value = newTag.parentElement.querySelector(".tag-dd-input")?.value.trim();
      if (value) {
        // A per-card action must not replace the target of an open bulk popover.
        submitAnnotate("tag", value, [Number(newTag.dataset.tagNew)]);
      }
    }
  });

  // OCR word click, note save.
  $("preview-body")?.addEventListener("click", async (event) => {
    const word = event.target.closest("[data-ocr-word]");
    if (word) {
      const term = word.dataset.ocrWord;
      if (!term) return;
      const holder = $("preview-body").querySelector(".ocr-boxes");
      const previewSeq = state.previewSeq;
      const boxesSeq = state.ocrBoxesSeq = (state.ocrBoxesSeq || 0) + 1;
      try {
        const data = await api(`/api/ocr-boxes?id=${state.previewId || currentPreviewId()}&q=${encodeURIComponent(term)}`);
        if (previewSeq === state.previewSeq && boxesSeq === state.ocrBoxesSeq) {
          paintBoxesInto(holder, data, term);
        }
      } catch (error) { /* keep the existing overlay */ }
      return;
    }
    const save = event.target.closest("[data-note-save]");
    if (save) saveNote(Number(save.dataset.noteSave));
  });

  // History rows in the drawer.
  $("history-list")?.addEventListener("click", (event) => {
    const drop = event.target.closest("[data-history-drop]");
    if (drop) {
      const list = loadHistory();
      list.splice(Number(drop.dataset.historyDrop), 1);
      state.queryLog = list;
      storageSet(HISTORY_KEY, list);
      renderHistory();
      return;
    }
    const run = event.target.closest("[data-history-run]");
    if (run) {
      $("q").value = run.dataset.historyRun;
      runSearch();
    }
  });
  $("history-clear")?.addEventListener("click", clearHistory);
  $("smart-list")?.addEventListener("click", (event) => {
    const row = event.target.closest("[data-saved-run]");
    if (!row?.dataset.savedRun) return;
    $("q").value = row.dataset.savedRun;
    setSettings(false);
    runSearch();
  });

  // Settings: exclusions, diagnostics.
  $("exclusions-save")?.addEventListener("click", saveExclusions);
  $("selftest-btn")?.addEventListener("click", showSelfTest);
  $("logs-btn")?.addEventListener("click", showLog);

  // Dismiss layers on an outside click.
  document.addEventListener("click", (event) => {
    if (!event.target.closest(".tag-dropdown, [data-tag-menu]")) closeTagMenus();
    if (!event.target.closest("#regex-builder, #regex-open")) openRegexBuilder(false);
  });

  wireHover();
  wireDnD();
}

/* The preview modal does not currently store its id, so fall back to the
   clicked file id carried by its action buttons. */
function currentPreviewId() {
  const node = $("preview-body")?.querySelector("[data-open], [data-pin], [data-note-save]");
  return Number(node?.dataset.open || node?.dataset.pin || node?.dataset.noteSave || 0);
}

/* --------------------------------------------------------------- init */

applyStaticText();
paintDynamicLabels();
loadLook();
loadTheme();
renderWalls();
renderLook();
paintLang();
paintSince();
renderIdle();
wireWindowControls();
loadStats();
loadTypes();
loadHotkeys();
startWatchPoll();
loadExclusions();
renderHistory();
loadServerHistory();
renderSmartCollections();
renderCollectionTargets();
refreshFreshness();
setInterval(refreshFreshness, FRESHNESS_POLL_MS);
wireFeatures();
api("/api/progress").then((job) => {
  // A run that died on this boot must not greet the user with a green bar.
  if (job.error) $("bar").style.background = "var(--red)";
  if (job.running && !$("index-btn").disabled) { setClassicIndexBusy(true); pollJob(); }
});

wire();

const params = new URLSearchParams(location.search);
const initial = params.get("q");
if (initial) {
  $("q").value = initial;
  runSearch();
}
// Deep link to a file: `?preview=<id>` opens Quick Look straight away, which is
// what a link pasted into a chat should do.
const initialPreview = params.get("preview");
if (Number.isInteger(Number(initialPreview)) && Number(initialPreview) > 0) openPreview(Number(initialPreview));

if (initial || initialPreview) skipBoot();
else boot();
