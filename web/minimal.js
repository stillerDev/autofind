/* Minimal menu — flat dark launcher over the existing AutoFind API.
   No framework, no inline scripts (the server's CSP allows only this file). */

'use strict';

const $ = (id) => document.getElementById(id);
const esc = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
})[ch]);

// One number per concept keeps the quick panel and the fullscreen screens
// from drifting apart.
const MINIMAL_PAGE_SIZE = 48;       // fills the flat grid without endless scrolling
const EXT_MAX_CHARS = 12;           // a longer suffix would overflow the tile
const SECONDS_PER_MINUTE = 60;      // calendar units behind the relative-time labels
const SECONDS_PER_HOUR = 60 * SECONDS_PER_MINUTE; // derived, never re-typed
const SECONDS_PER_DAY = 24 * SECONDS_PER_HOUR;    // derived from the hour
const SECONDS_PER_WEEK = 7 * SECONDS_PER_DAY;     // older files show a date instead
// Binary units: the UI keeps the old KB label for KiB-sized values.
const BYTES_PER_KB = 1024;          // extraction and display share this unit
const BYTES_PER_MB = BYTES_PER_KB * 1024; // derived from the KB unit
const PREVIEW_CHARS = 1400;         // enough text to find the matched line in details
const HOVER_PREVIEW_CHARS = 500;    // hover stays cheap; details show the rest
const HOVER_OCR_CHARS = 300;        // OCR boxes make text denser than plain files
const HOVER_TEXT_CHARS = 600;       // twice the OCR window for plain text
const HOVER_DELAY_MS = 380;         // skip cards the pointer only crosses
const SEARCH_DEBOUNCE_MS = 140;     // typing settles before a request goes out
const FRESHNESS_POLL_MS = 30000;    // file timestamps change far slower than this
const PURGE_CONFIRM_MS = 4000;      // long enough to notice the destructive confirm
const PURGE_RESET_MS = 2000;        // short enough to restore the normal label
const PREVIEW_PCT = 100;            // OCR boxes come back as percentages
const HOVER_EDGE_PX = 10;           // keep the preview inside the viewport

const state = {
  items: [],
  selected: -1,
  seq: 0,
  timer: 0,
  query: "",
  overSettings: false,
  pending: false,
  hoverTimer: 0,
  hoverId: 0,
  detailsSeq: 0,
  filter: "",   // "" = all, or docs / image / screenshot
  order: "desc", // date direction for the recents feed and search sort
  compareAvailable: false,
  compareActive: false,
};

// Borderless native shell controls. The bridge is injected by shell-app;
// in a plain browser these buttons simply do nothing.
function shellAction(action) {
  try { window.pywebview?.api?.[action]?.(); } catch (error) { /* not in a shell */ }
}
$("win-hide")?.addEventListener("click", () => shellAction("hide"));
$("win-quit")?.addEventListener("click", () => {
  const action = $("win-quit").dataset.closeAction || "hide";
  shellAction(action);
});

// While the settings pane is open (or under the pointer) the result grid must
// stay still: no requests, no repaint, no wheel scrolling through it.
function searchSuspended() {
  return state.overSettings || !$("settings-panel").hidden;
}

// Per-boot CSRF token injected into <head> by the server (see app.js).
function afToken() {
  const meta = document.querySelector('meta[name="af-token"]');
  return meta ? meta.content : "";
}

async function api(path, options) {
  const init = { ...(options || {}) };
  const token = afToken();
  init.headers = { ...(init.headers || {}), Accept: "application/json" };
  if (token) init.headers["X-AutoFind-Token"] = token;
  const response = await fetch(path, init);
  let body = null;
  try { body = await response.json(); } catch (error) { body = null; }
  if (!response.ok) throw new Error((body && body.error) || `HTTP ${response.status}`);
  return body || {};
}

function extension(name) {
  const text = String(name || "");
  const dot = text.lastIndexOf(".");
  return dot > 0 ? text.slice(dot).toLowerCase().slice(0, EXT_MAX_CHARS) : "";
}

const DATE_LOCALE = { ru: "ru-RU", en: "en-US", zh: "zh-CN" };

function dateLocale() {
  return DATE_LOCALE[currentLang()] || "en-US";
}

function ago(seconds) {
  const age = Math.max(0, Date.now() / 1000 - Number(seconds || 0));
  if (!Number.isFinite(age) || age < SECONDS_PER_MINUTE) return t("minimal.time.just");
  if (age < SECONDS_PER_HOUR) return t("minimal.time.min", { n: Math.floor(age / SECONDS_PER_MINUTE) });
  if (age < SECONDS_PER_DAY) return t("minimal.time.hour", { n: Math.floor(age / SECONDS_PER_HOUR) });
  if (age < SECONDS_PER_WEEK) return t("minimal.time.day", { n: Math.floor(age / SECONDS_PER_DAY) });
  return new Date(Number(seconds) * 1000).toLocaleDateString(dateLocale());
}

function size(bytes) {
  const value = Number(bytes || 0);
  if (value < BYTES_PER_KB) return t("minimal.size.b", { n: value });
  if (value < BYTES_PER_MB) return t("minimal.size.kb", { n: (value / BYTES_PER_KB).toFixed(1) });
  return t("minimal.size.mb", { n: (value / BYTES_PER_MB).toFixed(1) });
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

function cardMarkup(item, index) {
  const id = Number(item.file_id || 0);
  const ext = esc(item.ext || extension(item.name));
  const when = ago(item.seen_at || item.mtime);
  // Cards stay flat like the reference: the only colour in the grid is text.
  // Images get their preview in the details panel, not in the tile itself.
  return `<div class="card" role="option" tabindex="0" aria-selected="false"
      data-index="${index}" data-id="${id}" title="${esc(item.path)}">
    <div class="thumb"><span class="ext">${ext}</span></div>
    <div class="file">
      <div class="name">${esc(item.name)}</div>
      <div class="meta">${esc(when)}</div>
      <div class="details-line">${esc(item.kind || "")} · ${esc(size(item.size))}<br>${esc(item.path)}</div>
    </div>
  </div>`;
}

function render() {
  const grid = $("grid");
  grid.innerHTML = state.items.map(cardMarkup).join("");
  state.selected = -1;
  $("empty").hidden = state.items.length > 0;
  $("count").textContent = state.items.length ? `· ${state.items.length}` : "";
  $("section-title").textContent = state.query ? t("minimal.results") : t("minimal.recent");
  closeHover();
}

function renderCompareColumn(engine, data, elapsed, error) {
  const pane = $(`compare-${engine}`);
  const results = $(`compare-${engine}-results`);
  const count = $(`compare-${engine}-count`);
  pane.setAttribute("aria-busy", "false");
  if (error) {
    count.textContent = "";
    const code = ["start_failed", "start_timeout", "not_running", "search_failed", "cli_not_found", "index_not_found"].includes(error)
      ? error : "search_failed";
    results.innerHTML = `<div class="compare-message error" role="status">${esc(t(`compare.error.${code}`))}</div>`;
    return;
  }
  const rows = engine === "kensaku" ? (data.results || []) : (data.hits || []);
  count.textContent = t("compare.count", { count: data.total ?? rows.length, ms: Math.round(elapsed) });
  results.innerHTML = rows.length ? rows.map((row) => {
    const path = String(row.path || row.name || "");
    const name = String(row.name || path.split(/[\\/]/).pop() || path);
    const snippet = String(row.snippet || "").trim();
    return `<article class="compare-result">
      <div class="compare-result-name" title="${esc(name)}">${esc(name)}</div>
      <div class="compare-result-path" title="${esc(path)}">${esc(path)}</div>
      <div class="compare-result-snippet">${esc(snippet || t("compare.noSnippet"))}</div>
    </article>`;
  }).join("") : `<div class="compare-message">${esc(t("compare.noMatches"))}</div>`;
}

async function loadComparison(seq, query) {
  const panel = $("compare-panel");
  panel.hidden = false;
  const kensakuPane = $("compare-kensaku");
  const autofindPane = $("compare-autofind");
  if (!query) {
    for (const [pane, engine] of [[kensakuPane, "kensaku"], [autofindPane, "autofind"]]) {
      pane.setAttribute("aria-busy", "false");
      $(`compare-${engine}-count`).textContent = "";
      $(`compare-${engine}-results`).innerHTML = `<div class="compare-message">${esc(t("compare.empty"))}</div>`;
    }
    return;
  }
  for (const [pane, engine] of [[kensakuPane, "kensaku"], [autofindPane, "autofind"]]) {
    pane.setAttribute("aria-busy", "true");
    $(`compare-${engine}-count`).textContent = "";
    $(`compare-${engine}-results`).innerHTML = `<div class="compare-message" role="status">${esc(t("compare.searching"))}</div>`;
  }
  const timed = async (request) => {
    const start = performance.now();
    try { return { data: await request(), elapsed: performance.now() - start, error: null }; }
    catch (error) { return { data: null, elapsed: performance.now() - start, error: error.message }; }
  };
  const params = new URLSearchParams({ q: query, limit: "12" });
  await Promise.all(["kensaku", "autofind"].map(async (engine) => {
    const result = await timed(() => api(`/api/compare/${engine}/search?${params}`));
    if (seq === state.seq && state.compareActive) {
      renderCompareColumn(engine, result.data, result.elapsed, result.error);
    }
  }));
}

async function loadCompareAvailability() {
  const button = $("compare-toggle");
  const hint = $("compare-hint");
  try {
    const status = await api("/api/compare/kensaku/status");
    state.compareAvailable = Boolean(status.available);
    const reason = status.reason === "cli_not_found" ? "cli" : status.reason === "index_not_found" ? "index" : "failed";
    button.title = state.compareAvailable ? t("compare.toggleTitle") : t(`compare.disabled.${reason}`);
    hint.textContent = state.compareAvailable ? "" : t(`compare.disabled.${reason}`);
  } catch (error) {
    state.compareAvailable = false;
    button.title = t("compare.disabled.failed");
    hint.textContent = t("compare.disabled.failed");
  }
  button.disabled = !state.compareAvailable;
  hint.hidden = state.compareAvailable;
}

$("compare-toggle").addEventListener("click", async () => {
  const button = $("compare-toggle");
  if (button.disabled) return;
  button.disabled = true;
  if (!state.compareActive) {
    $("compare-hint").hidden = false;
    $("compare-hint").textContent = t("compare.starting");
    try {
      await api("/api/compare/kensaku/start", { method: "POST" });
      state.compareActive = true;
      document.querySelector(".app").classList.add("kensaku-compare");
      button.setAttribute("aria-pressed", "true");
      $("compare-hint").hidden = true;
      await load();
    } catch (error) {
      const code = ["start_failed", "start_timeout", "cli_not_found", "index_not_found"].includes(error.message)
        ? error.message : "start_failed";
      $("compare-hint").textContent = t(`compare.error.${code}`);
      $("compare-hint").hidden = false;
    }
  } else {
    state.compareActive = false;
    state.seq += 1;
    document.querySelector(".app").classList.remove("kensaku-compare");
    button.setAttribute("aria-pressed", "false");
    $("compare-panel").hidden = true;
    await api("/api/compare/kensaku/stop", { method: "POST" }).catch(() => {});
    await load();
  }
  button.disabled = !state.compareAvailable;
});

function select(index) {
  if (!state.items.length) return;
  const next = Math.max(0, Math.min(index, state.items.length - 1));
  const cards = $("grid").querySelectorAll(".card");
  if (cards[state.selected]) {
    cards[state.selected].setAttribute("aria-selected", "false");
    cards[state.selected].classList.remove("is-selected");
  }
  state.selected = next;
  const card = cards[next];
  if (card) {
    card.setAttribute("aria-selected", "true");
    card.classList.add("is-selected");
    card.scrollIntoView({ block: "nearest" });
  }
}

function current() {
  return state.selected >= 0 ? state.items[state.selected] : null;
}

function normalise(data) {
  return (data.recent || data.hits || []).map((item) => ({
    file_id: item.file_id,
    name: item.name || (item.path || "").split(/[\\/]/).pop(),
    path: item.path || "",
    kind: item.kind || "",
    size: item.size || 0,
    mtime: item.mtime || 0,
    seen_at: item.seen_at || item.mtime || 0,
    thumb: item.thumb || null,
    ext: item.ext || extension(item.name),
  }));
}

async function load() {
  if (searchSuspended()) { state.pending = true; return; }
  state.pending = false;
  const seq = ++state.seq;
  const query = state.query.trim();
  if (state.compareActive) return loadComparison(seq, query);
  const kind = state.filter ? `&kind=${state.filter}` : "";
  const order = state.order === "asc" ? "&order=asc" : "";
  const sort = state.order === "asc" ? "oldest" : "newest";
  const path = query
    ? `/api/search?q=${encodeURIComponent(query)}&limit=${MINIMAL_PAGE_SIZE}&sort=${sort}${kind}`
    : `/api/recent?limit=${MINIMAL_PAGE_SIZE}${kind}${order}`;
  try {
    const data = await api(path);
    if (seq !== state.seq || searchSuspended()) return;
    state.items = normalise(data);
    render();
  } catch (error) {
    if (seq !== state.seq || searchSuspended()) return;
    state.items = [];
    render();
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }
}

let lastChange = 0;

function renderLastUpdate() {
  const host = $("last-update");
  if (!host) return;
  if (!lastChange) {
    host.textContent = t("minimal.lastupdate.none");
    host.title = "";
    return;
  }
  host.textContent = t("minimal.lastupdate.updated", { when: ago(lastChange) });
  host.title = t("minimal.lastupdate.title", {
    when: new Date(lastChange * 1000).toLocaleString(dateLocale()),
  });
}

/* The status dot is the watch indicator: it breathes while new files are
   picked up automatically and goes dim when watching is off. */
function syncWatchDot() {
  const dot = $("watch-dot");
  if (!dot) return;
  dot.classList.toggle("off", !prefs.watch);
  dot.title = t(prefs.watch ? "minimal.watch.on" : "minimal.watch.off");
}

async function loadWatchState() {
  try {
    const watch = await api("/api/watch");
    prefs.watch = Boolean(watch && watch.running);
    if (watch && watch.roots && watch.roots.length) prefs.roots = watch.roots;
  } catch (error) {
    prefs.watch = false;
  }
  syncWatchDot();
}

async function loadStats() {
  try {
    const data = await api("/api/stats");
    $("status").textContent = t("minimal.status.files", {
      n: Number(data.files || 0).toLocaleString(dateLocale()),
    });
    lastChange = Number(data.last_change) || 0;
    renderLastUpdate();
  } catch (error) {
    $("status").textContent = t("minimal.status.indexUnavailable");
  }
}

setInterval(renderLastUpdate, FRESHNESS_POLL_MS);

async function openFile(id, reveal) {
  if (!id) return;
  try {
    await api(`/api/${reveal ? "reveal" : "open"}`, {
      method: "POST",
      body: JSON.stringify({ id: Number(id) }),
    });
  } catch (error) {
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }
}

function closeDetails() {
  $("details").hidden = true;
  $("details-body").innerHTML = "";
}

async function showDetails() {
  const item = current();
  if (!item) return;
  closeHover();
  const seq = ++state.detailsSeq;
  const panel = $("details");
  panel.hidden = false;
  const body = $("details-body");
  body.innerHTML = `<h2>${esc(item.name)}</h2><p class="path">${esc(item.path)}</p>
    <p>${esc(t("minimal.details.loading"))}</p>`;
  try {
    const data = await api(`/api/preview?id=${item.file_id}&chars=${PREVIEW_CHARS}`);
    if (seq !== state.detailsSeq) return;
    const shot = (data.image?.thumb || item.kind === "image")
      ? ocrShotMarkup(item.file_id, state.query,
          data.image?.thumb
            || `/api/thumb?id=${item.file_id}&t=${encodeURIComponent(afToken())}`)
      : "";
    body.innerHTML = `<h2>${esc(data.name || item.name)}</h2>
      <p class="path">${esc(data.path || item.path)}</p>
      ${shot}
      <dl>
        <dt>${esc(t("minimal.details.type"))}</dt><dd>${esc(data.kind || item.kind || "—")}</dd>
        <dt>${esc(t("minimal.details.size"))}</dt><dd>${esc(size(data.size ?? item.size))}</dd>
        <dt>${esc(t("minimal.details.modified"))}</dt><dd>${esc(new Date(Number(data.mtime || item.mtime) * 1000).toLocaleString(dateLocale()))}</dd>
        <dt>${esc(t("minimal.details.opens"))}</dt><dd>${esc(data.opens ?? 0)}</dd>
      </dl>
      <pre>${esc(String(data.text || data.image?.ocr || "").slice(0, PREVIEW_CHARS) || t("minimal.details.noText"))}</pre>`;
    paintOcrBoxes(body, () => seq === state.detailsSeq);
  } catch (error) {
    body.innerHTML = `<h2>${esc(item.name)}</h2><p class="path">${esc(item.path)}</p>
      <p>${esc(t("minimal.details.unavailable", { error: error.message }))}</p>`;
  }
}

function openMenu(open) {
  $("menu").hidden = !open;
  $("gear").setAttribute("aria-expanded", String(open));
}

/* ------------------------------------------------------------- light theme */

const THEME_KEY = "autofind.minimal.theme";

function applyTheme(light) {
  document.documentElement.dataset.theme = light ? "light" : "dark";
  const button = $("theme-btn");
  button.setAttribute("aria-pressed", String(light));
  const label = light ? t("minimal.theme.dark") : t("minimal.theme.light");
  button.setAttribute("aria-label", label);
  button.title = label;
  // The SVG stays the same in both modes; CSS only drops the rays in light.
}

function storedTheme() {
  try { return localStorage.getItem(THEME_KEY) === "light"; } catch (error) { return false; }
}

function setTheme(light) {
  applyTheme(light);
  const sync = $("set-theme");
  if (sync) sync.checked = light;
  try { localStorage.setItem(THEME_KEY, light ? "light" : "dark"); } catch (error) { /* session only */ }
}

applyTheme(storedTheme());

$("theme-btn").addEventListener("click", () => {
  setTheme(document.documentElement.dataset.theme !== "light");
});

/* ---------------------------------------------------------- customization */

const CUSTOM_KEY = "autofind.minimal.custom";
const custom = { compact: false, showExt: true, detailed: false };

function applyCustom() {
  const grid = $("grid");
  grid.classList.toggle("detailed", custom.detailed);
  grid.classList.toggle("compact", custom.compact && !custom.detailed);
  grid.classList.toggle("no-ext", !custom.showExt);
  // Detailed is more than a grid: the body flag brings in the blurred
  // wallpaper and swaps the gear dropdown for the direct icon row.
  document.body.classList.toggle("detailed", custom.detailed);
}

function loadCustom() {
  try {
    const saved = JSON.parse(localStorage.getItem(CUSTOM_KEY) || "null");
    if (saved && typeof saved === "object") {
      custom.compact = Boolean(saved.compact);
      custom.showExt = saved.showExt !== false;
      custom.detailed = Boolean(saved.detailed);
    }
  } catch (error) { /* a broken save keeps the defaults */ }
  applyCustom();
}

function saveCustom() {
  try { localStorage.setItem(CUSTOM_KEY, JSON.stringify(custom)); } catch (error) { /* session only */ }
}

loadCustom();

$("set-minimal-menu").addEventListener("change", (event) => {
  if (!event.target.checked) location.href = "/";
});

$("set-compact").addEventListener("change", (event) => {
  custom.compact = event.target.checked;
  applyCustom();
  saveCustom();
});

$("set-ext").addEventListener("change", (event) => {
  custom.showExt = event.target.checked;
  applyCustom();
  saveCustom();
});

$("set-detailed").addEventListener("change", (event) => {
  custom.detailed = event.target.checked;
  applyCustom();
  saveCustom();
});

/* --------------------------------------------------------------- settings */

const prefs = {
  watch: false,
  idle: true,
  roots: [],
  privacy: false,
  categories: [],
};

async function postJSON(path, payload) {
  // Every write goes through api(): it attaches the per-boot CSRF token, so
  // this pane works in WebView2/Chrome just like the classic interface.
  return api(path, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

function openSettings(open) {
  $("settings-panel").hidden = !open;
  if (open) loadSettings();
  else if (state.pending) { state.pending = false; load(); }
}

$("settings-panel").addEventListener("mouseenter", () => {
  state.overSettings = true;
  clearTimeout(state.timer);
});

$("settings-panel").addEventListener("mouseleave", () => {
  state.overSettings = false;
  if (state.pending) { state.pending = false; load(); }
});

// Scrolling the settings list must never turn into scrolling the results.
$("settings-panel").addEventListener("wheel", (event) => event.stopPropagation());

async function loadSettings() {
  const [watch, autostart, privacy] = await Promise.all([
    api("/api/watch").catch(() => null),
    api("/api/autostart").catch(() => null),
    api("/api/privacy").catch(() => null),
  ]);
  prefs.watch = Boolean(watch && watch.running);
  prefs.idle = !watch || watch.idle_only !== false;
  if (watch && watch.roots && watch.roots.length) prefs.roots = watch.roots;
  prefs.privacy = Boolean(privacy && privacy.enabled);
  prefs.categories = (privacy && privacy.categories) || [];

  $("set-watch").checked = prefs.watch;
  $("set-idle").checked = prefs.idle;
  syncWatchDot();
  $("set-autostart").checked = Boolean(autostart && autostart.enabled);
  $("set-autostart").disabled = !autostart || !autostart.supported;
  $("set-autostart").title = !autostart || !autostart.supported
    ? t("minimal.note.autostartUnsupported") : "";
  $("set-privacy").checked = prefs.privacy;
  $("set-theme").checked = document.documentElement.dataset.theme === "light";
  $("set-minimal-menu").checked = true;
  $("set-compact").checked = custom.compact;
  $("set-ext").checked = custom.showExt;
  $("set-detailed").checked = custom.detailed;
  $("set-categories").innerHTML = prefs.categories.map((item) =>
    `<label><input type="checkbox" data-cat="${esc(item.id)}"${item.enabled ? " checked" : ""}> ${esc(item.id)}</label>`
  ).join("") || `<span class="empty">${esc(t("minimal.categoryEmpty"))}</span>`;
  $("set-purge").textContent = t("minimal.purge");
  $("set-purge").classList.remove("confirm");
}

async function applyWatch() {
  try {
    const data = await postJSON("/api/watch", {
      enabled: prefs.watch,
      roots: prefs.roots,
      idle_only: prefs.idle,
      allow_remote: false,
    });
    if (data.roots && data.roots.length) prefs.roots = data.roots;
    prefs.watch = Boolean(data.running);
    $("set-watch").checked = prefs.watch;
    syncWatchDot();
  } catch (error) {
    $("set-watch").checked = !prefs.watch;
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }
}

async function applyPrivacy() {
  try {
    const chosen = [...$("set-categories").querySelectorAll("input:checked")]
      .map((box) => box.dataset.cat);
    await postJSON("/api/privacy/categories", {
      enabled: prefs.privacy,
      categories: chosen,
    });
  } catch (error) {
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }
}

$("set-watch").addEventListener("change", (event) => {
  prefs.watch = event.target.checked;
  applyWatch();
});

$("set-idle").addEventListener("change", (event) => {
  prefs.idle = event.target.checked;
  if (prefs.watch) applyWatch();
});

$("set-autostart").addEventListener("change", async (event) => {
  const wanted = event.target.checked;
  try {
    await postJSON("/api/autostart", { enabled: wanted });
  } catch (error) {
    event.target.checked = !wanted;
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }
});

$("set-privacy").addEventListener("change", (event) => {
  prefs.privacy = event.target.checked;
  applyPrivacy();
});

$("set-categories").addEventListener("change", applyPrivacy);
$("set-theme").addEventListener("change", (event) => setTheme(event.target.checked));
$("settings-close").addEventListener("click", () => openSettings(false));

$("set-purge").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  if (!button.classList.contains("confirm")) {
    button.textContent = t("minimal.purge.confirm");
    button.classList.add("confirm");
    setTimeout(() => {
      button.textContent = t("minimal.purge");
      button.classList.remove("confirm");
    }, PURGE_CONFIRM_MS);
    return;
  }
  button.disabled = true;
  try {
    await postJSON("/api/privacy/purge", {});
    button.textContent = t("minimal.purge.done");
    load();
  } catch (error) {
    $("status").textContent = t("minimal.status.error", { error: error.message });
  } finally {
    button.disabled = false;
    button.classList.remove("confirm");
    setTimeout(() => { button.textContent = t("minimal.purge"); }, PURGE_RESET_MS);
  }
});

/* ------------------------------------------------------------------ wiring */

$("q").addEventListener("input", (event) => {
  state.query = event.target.value.trim();
  $("clear").hidden = !state.query;
  clearTimeout(state.timer);
  if (searchSuspended()) { state.pending = true; return; }
  state.timer = setTimeout(load, SEARCH_DEBOUNCE_MS);
});

$("q").addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (state.query) {
      $("q").value = "";
      state.query = "";
      $("clear").hidden = true;
      load();
    }
    event.preventDefault();
  }
});

$("clear").addEventListener("click", () => {
  $("q").value = "";
  state.query = "";
  $("clear").hidden = true;
  load();
  $("q").focus();
});

$("grid").addEventListener("click", (event) => {
  const card = event.target.closest(".card");
  if (!card) return;
  select(Number(card.dataset.index));
  openFile(Number(card.dataset.id), false);
});

$("grid").addEventListener("dblclick", (event) => {
  const card = event.target.closest(".card");
  if (!card) return;
  openFile(Number(card.dataset.id), true);
});

$("refresh").addEventListener("click", () => { load(); loadStats(); });
$("details-close").addEventListener("click", closeDetails);

/* --------------------------------------------------- hover preview */

/* A debounced Quick Look beside the hovered card. It never blocks the
   pointer (the panel is pointer-events: none) and disappears the moment
   the card is left, replaced, or the details panel opens. */

function closeHover() {
  clearTimeout(state.hoverTimer);
  state.hoverId = 0;
  const host = $("hover-preview");
  if (host) host.hidden = true;
}

function ocrShotMarkup(id, query, thumbUrl) {
  // The searched word is framed on the screenshot itself: the boxes come
  // from /api/ocr-boxes and are painted after the image reaches the DOM.
  return `<div class="hv-shot" data-shot-id="${Number(id) || 0}"
      data-shot-q="${esc(String(query || ""))}">
    <img class="hv-thumb" src="${esc(thumbUrl)}" alt="">
  </div>`;
}

async function paintOcrBoxes(root, isCurrent) {
  for (const shot of root.querySelectorAll(".hv-shot[data-shot-id]")) {
    const id = Number(shot.dataset.shotId || 0);
    const query = shot.dataset.shotQ || "";
    if (!id || !query) continue;
    try {
      const data = await api(`/api/ocr-boxes?id=${id}&q=${encodeURIComponent(query)}`);
      if (!isCurrent()) return;
      if (!data.boxes?.length || !data.width || !data.height) continue;
      shot.insertAdjacentHTML("beforeend", data.boxes.map((box) => {
        const left = (Number(box.x) / data.width) * PREVIEW_PCT;
        const top = (Number(box.y) / data.height) * PREVIEW_PCT;
        const width = (Number(box.w) / data.width) * PREVIEW_PCT;
        const height = (Number(box.h) / data.height) * PREVIEW_PCT;
        return `<span class="hv-box" style="left:${left}%;top:${top}%;width:${width}%;height:${height}%"></span>`;
      }).join(""));
    } catch (error) {
      /* a failed overlay must never break the preview */
    }
  }
}

function wireHover() {
  const host = $("hover-preview");
  if (!host) return;
  $("grid").addEventListener("mouseover", (event) => {
    const cardNode = event.target.closest(".card");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    const id = Number(cardNode.dataset.id || 0);
    if (!id) return;
    clearTimeout(state.hoverTimer);
    state.hoverId = id;
    state.hoverTimer = setTimeout(() => showHover(id, cardNode), HOVER_DELAY_MS);
  });
  $("grid").addEventListener("mouseout", (event) => {
    const cardNode = event.target.closest(".card");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    closeHover();
  });
}

async function showHover(id, cardNode) {
  const host = $("hover-preview");
  if (!host || id !== state.hoverId || !cardNode.isConnected) return;
  try {
    const data = await api(`/api/preview?id=${id}&chars=${HOVER_PREVIEW_CHARS}`);
    if (id !== state.hoverId || !cardNode.isConnected) return;
    const body = data.image
      ? `${data.image.thumb ? ocrShotMarkup(id, state.query, data.image.thumb) : ""}
         ${data.image.ocr ? `<div class="hv-text">${highlight(String(data.image.ocr).slice(0, HOVER_OCR_CHARS), state.query, 2)}</div>` : ""}`
      : `<div class="hv-text">${highlight(String(data.text || "").slice(0, HOVER_TEXT_CHARS), state.query, 2)}</div>`;
    host.innerHTML = `<div class="hv-head">${highlight(String(data.name || ""), state.query, 2)}</div>
      <div class="hv-path">${esc(data.path || "")}</div>${body}`;
    paintOcrBoxes(host, () => id === state.hoverId && cardNode.isConnected);
    const rect = cardNode.getBoundingClientRect();
    host.hidden = false;
    const left = Math.min(rect.right + HOVER_EDGE_PX, window.innerWidth - host.offsetWidth - HOVER_EDGE_PX);
    const top = Math.min(Math.max(rect.top, HOVER_EDGE_PX), window.innerHeight - host.offsetHeight - HOVER_EDGE_PX);
    host.style.left = `${Math.max(HOVER_EDGE_PX, left)}px`;
    host.style.top = `${Math.max(HOVER_EDGE_PX, top)}px`;
  } catch (error) {
    /* A hover preview is best-effort: a failed request must never flash. */
  }
}

wireHover();

$("gear").addEventListener("click", (event) => {
  event.stopPropagation();
  openMenu($("menu").hidden);
});

$("menu").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  openMenu(false);
  if (action === "refresh") { load(); loadStats(); }
  else if (action === "folder") {
    $("status").textContent = t("minimal.status.indexFolder");
  } else if (action === "settings") {
    openSettings(true);
  } else if (action === "classic") {
    location.href = "/";
  }
});

/* The detailed menu repeats the dropdown's actions as direct icons; the
   settings-screen and launcher-screen routes live in minimal-screens.js and
   resolve at click time. */
$("detailed-actions").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  if (action === "theme") {
    setTheme(document.documentElement.dataset.theme !== "light");
  } else if (action === "refresh") {
    load();
    loadStats();
  } else if (action === "classic") {
    location.href = "/";
  } else if (action === "settings-screen" || action === "launcher-screen") {
    showScreen(action === "settings-screen" ? "settings" : "launcher");
  }
});

document.addEventListener("click", (event) => {
  if (!event.target.closest(".menu-anchor")) openMenu(false);
});

document.addEventListener("keydown", (event) => {
  const inField = event.target instanceof HTMLInputElement || event.target instanceof HTMLTextAreaElement;
  if (event.key === "Escape") {
    if (!$("settings-panel").hidden) { openSettings(false); return; }
    if (!$("details").hidden) { closeDetails(); return; }
    if (!$("menu").hidden) { openMenu(false); return; }
    return;
  }
  if (inField) return;
  const item = current();
  const id = item ? Number(item.file_id) : 0;
  switch (event.key) {
    case "ArrowRight":
    case "ArrowDown": select(state.selected + 1); break;
    case "ArrowLeft":
    case "ArrowUp": select(state.selected - 1); break;
    case "Home": select(0); break;
    case "End": select(state.items.length - 1); break;
    case "Enter":
    case " ": openFile(id, false); break;
    case "p": case "P": showDetails(); break;
    case "f": case "F": openFile(id, true); break;
    case "i": case "I": showDetails(); break;
    default: return;
  }
  event.preventDefault();
});

/* The chips above the grid narrow the feed (docs / images / screenshots) and
   flip the date direction. Both endpoints understand the filter, so the chips
   survive a switch between recents and search. */
function syncFilterChips() {
  document.querySelectorAll("#grid-filters [data-filter]").forEach((chip) => {
    chip.classList.toggle("on", chip.dataset.filter === state.filter);
  });
}

function syncSortChip() {
  const chip = $("sort-order");
  if (chip) chip.textContent = t(state.order === "asc" ? "minimal.sort.old" : "minimal.sort.new");
}

$("grid-filters").addEventListener("click", (event) => {
  const filterChip = event.target.closest("[data-filter]");
  if (filterChip) {
    state.filter = filterChip.dataset.filter;
    syncFilterChips();
    load();
    return;
  }
  if (event.target.closest("#sort-order")) {
    state.order = state.order === "asc" ? "desc" : "asc";
    syncSortChip();
    load();
  }
});

/* A language switch changes relative times, sizes and status text as well as
   the static markup. Called from minimal-screens.js after applyStaticText(). */
function refreshMinimalText() {
  applyTheme(document.documentElement.dataset.theme === "light");
  if (!$("settings-panel").hidden) loadSettings();
  render();
  renderLastUpdate();
  loadStats();
  syncSortChip();
  if (!$("details").hidden) showDetails();
}

loadCompareAvailability();
load();
loadStats();
loadWatchState();
