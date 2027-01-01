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
const HOVER_PREVIEW_CHARS = 1600;   // bounded, readable document excerpt
const HOVER_OCR_CHARS = 300;        // OCR boxes make text denser than plain files
const HOVER_TEXT_CHARS = 1500;      // more context without rendering whole files
const HOVER_DELAY_MS = 230;         // skip cards the pointer only crosses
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
  hoverSeq: 0,
  hoverAbort: null,
  detailsSeq: 0,
  filter: "",   // "" = all, or docs / image / screenshot
  order: "desc", // date direction for recents
  searchSort: "best", // relevance by default, date sort only when selected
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
  return state.overSettings || !$("settings-panel").hidden ||
    ["settings-screen", "launcher-screen", "setup-screen"].some(id => $(id)?.hidden === false);
}

function resumeSearch() {
  if (state.pending && !searchSuspended()) load();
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

// A small, original icon family. Never use indexed content as SVG markup.
const TILE_GLYPHS = Object.freeze({
  image: '<rect x="3" y="4" width="18" height="16" rx="3"/><circle cx="8.5" cy="9" r="1.5"/><path d="m3 16 5-5 4 4 3-3 6 6"/>',
  code: '<path d="m8 6-5 6 5 6m8-12 5 6-5 6m-2-15-4 18"/>',
  archive: '<rect x="4" y="5" width="16" height="15" rx="3"/><path d="M4 10h16m-8-5v5m-2 2h4v3h-4z"/>',
  audio: '<path d="M3 11v2m4-6v10m5-15v20m5-16v12m4-7v2"/>',
  video: '<rect x="3" y="5" width="18" height="14" rx="3"/><path d="m10 9 5 3-5 3z"/>',
  document: '<path d="M6 3h8l4 4v14H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM14 3v5h5M8 12h8M8 16h6"/>',
  file: '<path d="M6 3h8l4 4v14H6a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2zM14 3v5h5"/>',
});
function tileKind(item) {
  const ext = String(item.ext || extension(item.name)).toLowerCase().replace(/^\./, "");
  if (item.kind === "image" || /^(jpe?g|png|gif|webp|bmp|tiff?|svg|heic|avif)$/.test(ext)) return "image";
  if (item.kind === "code" || /^(js|ts|jsx|tsx|py|rs|go|c|cpp|h|cs|java|html|css|json|yaml|yml|sh)$/.test(ext)) return "code";
  if (/^(zip|rar|7z|tar|gz|bz2|xz)$/.test(ext)) return "archive";
  if (/^(mp3|wav|flac|ogg|m4a|aac)$/.test(ext)) return "audio";
  if (/^(mp4|mov|avi|mkv|webm|m4v)$/.test(ext)) return "video";
  if (/^(pdf|txt|md|docx?|pptx?|xlsx?|csv|rtf|odt|epub)$/.test(ext)) return "document";
  return "file";
}
function tileGlyph(kind, className) {
  return `<svg class="${className}" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    stroke-width="1.55" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"
    focusable="false">${TILE_GLYPHS[kind]}</svg>`;
}

function cardMarkup(item, index) {
  const id = Number(item.file_id || 0);
  const ext = esc(item.ext || extension(item.name));
  const when = ago(item.seen_at || item.mtime);
  const kind = tileKind(item);
  // Only serve same-origin, authenticated image previews. Native PNG decoding
  // is bounded server-side and preserves transparency where available.
  // Never construct a URL from a raw filesystem path.
  const png = String(item.ext || extension(item.name)).toLowerCase().replace(/^\./, "") === "png";
  const thumb = !document.body.classList.contains("detailed") && kind === "image" && Number.isSafeInteger(id) && id > 0
    ? `/api/thumb?id=${id}&t=${encodeURIComponent(afToken())}${png ? "&native=1" : ""}` : "";
  return `<div class="card tile-kind-${kind}" role="option" tabindex="0" aria-selected="false"
      aria-label="${esc(item.name)}" data-index="${index}" data-id="${id}" title="${esc(item.path)}">
    <div class="thumb${thumb ? " has-image" : ""}">
      <div class="tile-visual" aria-hidden="true">
        ${tileGlyph(kind, "tile-watermark")}
        ${thumb ? `<img class="tile-image" src="${esc(thumb)}" alt="" loading="lazy"
          decoding="async" referrerpolicy="no-referrer" draggable="false">` : ""}
      </div>
      <span class="tile-badge" aria-hidden="true">${tileGlyph(kind, "tile-glyph")}</span>
      <span class="ext">${ext}</span>
      <span class="tile-open" data-open-card aria-hidden="true">
        <svg viewBox="0 0 24 24" width="19" height="19" fill="none" stroke="currentColor" stroke-width="1.7"
          stroke-linecap="round" stroke-linejoin="round"><path d="M7 17 17 7M7 7h10v10"/></svg>
      </span>
    </div>
    <div class="file">
      <div class="name">${esc(item.name)}</div>
      <div class="meta">${esc(when)}<span class="tile-size"> · ${esc(size(item.size))}</span></div>
      <div class="details-line">${esc(item.kind || "")} · ${esc(size(item.size))}<br>${esc(item.path)}</div>
    </div>
  </div>`;
}

function render(preserveSelection = false) {
  const grid = $("grid");
  const selected = preserveSelection ? state.selected : -1;
  grid.innerHTML = state.items.map(cardMarkup).join("");
  state.selected = -1;
  if (selected >= 0 && selected < state.items.length) select(selected);
  if (!preserveSelection) closeDetails();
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
    if (seq !== state.seq || !state.compareActive) return;
    if (searchSuspended()) { state.pending = true; return; }
    renderCompareColumn(engine, result.data, result.elapsed, result.error);
  }));
}

function syncCompareMenu() {
  const menuButton = $("menu-compare");
  menuButton.hidden = $("compare-settings").hidden;
  menuButton.disabled = $("compare-toggle").disabled;
  menuButton.setAttribute("aria-checked", String(state.compareActive));
  menuButton.title = $("compare-toggle").title;
  // The actual menu state is announced by menuitemcheckbox. A visible check
  // mark also lets mouse users distinguish enabled comparison on reopening.
  menuButton.textContent = `${state.compareActive ? "✓ " : ""}${t("compare.toggle")}`;
}

async function loadCompareAvailability() {
  const button = $("compare-toggle");
  const hint = $("compare-hint");
  const section = $("compare-settings");
  if (state.compareChanging) return;
  const check = state.compareCheckSeq = (state.compareCheckSeq || 0) + 1;
  section.hidden = true;
  button.disabled = true;
  state.compareAvailable = false;
  syncCompareMenu();
  try {
    const status = await api("/api/compare/kensaku/status");
    if (state.compareChanging || check !== state.compareCheckSeq) return;
    state.compareAvailable = status.installed === true && status.available === true;
    section.hidden = status.installed !== true;
    hint.textContent = state.compareAvailable ? "" : t("compare.disabled.index");
    hint.hidden = state.compareAvailable || section.hidden;
    button.title = state.compareAvailable ? t("compare.toggleTitle") : t("compare.disabled.index");
  } catch (error) {
    if (check !== state.compareCheckSeq) return;
    // Fail closed; absence or unverifiable installation never appears in settings.
  }
  button.disabled = !state.compareAvailable;
  if (!state.compareAvailable && state.compareActive) {
    state.compareActive = false;
    state.seq += 1;
    document.querySelector(".app").classList.remove("kensaku-compare");
    button.setAttribute("aria-pressed", "false");
    $("compare-panel").hidden = true;
    await api("/api/compare/kensaku/stop", { method: "POST" }).catch(() => {});
    await load();
  }
  syncCompareMenu();
}

$("compare-toggle").addEventListener("click", async () => {
  const button = $("compare-toggle");
  if (button.disabled || !state.compareAvailable || state.compareChanging) return;
  state.compareChanging = true;
  button.disabled = true;
  syncCompareMenu();
  if (!state.compareActive) {
    $("compare-hint").hidden = false;
    $("compare-hint").textContent = t("compare.starting");
    try {
      const status = await api("/api/compare/kensaku/start", { method: "POST" });
      if (!status.available || !status.running) throw new Error(status.reason || "start_failed");
      state.compareActive = true;
      state.selected = -1;
      closeHover();
      closeDetails();
      document.querySelector(".app").classList.add("kensaku-compare");
      button.setAttribute("aria-pressed", "true");
      $("compare-hint").hidden = true;
      await load();
    } catch (error) {
      const code = ["start_failed", "start_timeout", "cli_not_found", "index_not_found"].includes(error.message)
        ? error.message : "start_failed";
      $("compare-hint").textContent = t(`compare.error.${code}`);
      $("status").textContent = t(`compare.error.${code}`);
      $("compare-hint").hidden = false;
      if (code === "cli_not_found" || code === "index_not_found") {
        state.compareAvailable = false;
        $("compare-settings").hidden = code === "cli_not_found";
      }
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
  state.compareChanging = false;
  button.disabled = !state.compareAvailable;
  syncCompareMenu();
});

function select(index, focusCard = false) {
  if (!state.items.length) return;
  const next = Math.max(0, Math.min(index, state.items.length - 1));
  const previous = state.selected;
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
    if (focusCard && document.activeElement !== card) card.focus({ preventScroll: true });
  }
  // An open details pane belongs to the selected card, not the previous
  // keyboard position. showDetails advances its request generation.
  if (previous >= 0 && previous !== next && $("details")?.hidden === false) showDetails();
}

function current() {
  return !state.compareActive && state.selected >= 0 ? state.items[state.selected] : null;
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
  clearTimeout(state.timer);
  state.timer = 0;
  if (searchSuspended()) { state.pending = true; return; }
  state.pending = false;
  const seq = ++state.seq;
  const query = state.query.trim();
  if (state.compareActive) return loadComparison(seq, query);
  const kind = state.filter ? `&kind=${state.filter}` : "";
  const order = state.order === "asc" ? "&order=asc" : "";
  const sort = state.searchSort;
  syncSortChip();
  const path = query
    ? `/api/search?q=${encodeURIComponent(query)}&limit=${MINIMAL_PAGE_SIZE}&sort=${sort}${kind}`
    : `/api/recent?limit=${MINIMAL_PAGE_SIZE}${kind}${order}`;
  try {
    const data = await api(path);
    if (seq !== state.seq) return;
    if (searchSuspended()) { state.pending = true; return; }
    state.items = normalise(data);
    render();
  } catch (error) {
    if (seq !== state.seq) return;
    if (searchSuspended()) { state.pending = true; return; }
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
  const revision = beginWatchRead();
  if (revision === null) return;
  try {
    const watch = await api("/api/watch");
    acceptWatchState(watch, revision);
  } catch (error) { /* keep the known state during a failed refresh */ }
}

let statsRevision = 0;

async function loadStats() {
  const revision = ++statsRevision;
  try {
    const data = await api("/api/stats");
    if (revision !== statsRevision) return;
    $("status").textContent = t("minimal.status.files", {
      n: Number(data.files || 0).toLocaleString(dateLocale()),
    });
    lastChange = Number(data.last_change) || 0;
    renderLastUpdate();
  } catch (error) {
    if (revision === statsRevision) $("status").textContent = t("minimal.status.indexUnavailable");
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
  state.detailsSeq += 1;
  $("details").hidden = true;
  $("details-body").innerHTML = "";
}

async function showDetails() {
  const item = current();
  if (!item) return;
  closeHover();
  const seq = ++state.detailsSeq;
  const query = state.query;
  const panel = $("details");
  panel.hidden = false;
  const body = $("details-body");
  body.innerHTML = `<h2>${esc(item.name)}</h2><p class="path">${esc(item.path)}</p>
    <p>${esc(t("minimal.details.loading"))}</p>`;
  try {
    const terms = query ? `&q=${encodeURIComponent(query)}` : "";
    const data = await api(`/api/preview?id=${item.file_id}&chars=${PREVIEW_CHARS}${terms}`);
    if (seq !== state.detailsSeq || panel.hidden) return;
    const shot = (data.image?.thumb || item.kind === "image")
      ? ocrShotMarkup(item.file_id, query,
          data.image?.thumb
            || `/api/thumb?id=${item.file_id}&t=${encodeURIComponent(afToken())}`)
      : "";
    body.innerHTML = `<h2>${esc(data.name || item.name)}</h2>
      <p class="path">${esc(data.path || item.path)}</p>
      ${data.exists === false ? '<p class="details-missing" role="status">' + esc(t("preview.missing")) + '</p>' : ""}
      ${shot}
      <dl>
        <dt>${esc(t("minimal.details.type"))}</dt><dd>${esc(data.kind || item.kind || "—")}</dd>
        <dt>${esc(t("minimal.details.size"))}</dt><dd>${esc(size(data.size ?? item.size))}</dd>
        <dt>${esc(t("minimal.details.modified"))}</dt><dd>${esc(new Date(Number(data.mtime || item.mtime) * 1000).toLocaleString(dateLocale()))}</dd>
        <dt>${esc(t("minimal.details.opens"))}</dt><dd>${esc(data.opens ?? 0)}</dd>
      </dl>
      <pre>${esc(String(data.text || data.image?.ocr || "").slice(0, PREVIEW_CHARS) || t("minimal.details.noText"))}</pre>`;
    paintOcrBoxes(body, () => seq === state.detailsSeq && !panel.hidden);
  } catch (error) {
    if (seq !== state.detailsSeq || panel.hidden) return;
    body.innerHTML = `<h2>${esc(item.name)}</h2><p class="path">${esc(item.path)}</p>
      <p>${esc(t("minimal.details.unavailable", { error: error.message }))}</p>`;
  }
}

function openMenu(open) {
  $("menu").hidden = !open;
  $("gear").setAttribute("aria-expanded", String(open));
  if (open) loadCompareAvailability();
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
  const changedMode = document.body.classList.contains("detailed") !== custom.detailed;
  document.body.classList.toggle("detailed", custom.detailed);
  if (changedMode && state.items.length) {
    if (searchSuspended()) state.pending = true;
    else render(true);
  }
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
  if (open) {
    closeHover();
    closeDetails();
    loadSettings();
  } else {
    state.overSettings = false;
    resumeSearch();
  }
}

$("settings-panel").addEventListener("mouseenter", () => {
  state.overSettings = true;
  if (state.timer) state.pending = true;
  clearTimeout(state.timer);
  state.timer = 0;
});

$("settings-panel").addEventListener("mouseleave", () => {
  state.overSettings = false;
  resumeSearch();
});

// Scrolling the settings list must never turn into scrolling the results.
$("settings-panel").addEventListener("wheel", (event) => event.stopPropagation());

let autostartRevision = 0;
let autostartBusy = false;
let autostartKnown = false;
let autostartSupported = false;
let autostartEnabled = false;

function syncAutostartControls() {
  for (const id of ["set-autostart", "scr-autostart", "setup-autostart"]) {
    const box = $(id);
    if (!box) continue;
    box.checked = autostartEnabled;
    box.disabled = autostartBusy || !autostartKnown || !autostartSupported;
    box.title = autostartKnown && !autostartSupported ? t("minimal.note.autostartUnsupported") : "";
  }
}

async function refreshAutostart() {
  if (autostartBusy) return;
  const revision = ++autostartRevision;
  try {
    const data = await api("/api/autostart");
    if (revision !== autostartRevision || autostartBusy) return;
    autostartKnown = true;
    autostartSupported = Boolean(data.supported);
    autostartEnabled = Boolean(data.enabled);
  } catch (error) {
    // A failed refresh must not replace the last confirmed state.
    if (revision !== autostartRevision) return;
  }
  syncAutostartControls();
}

async function changeAutostart(wanted, onError) {
  if (autostartBusy || !autostartKnown || !autostartSupported) {
    syncAutostartControls();
    return;
  }
  const previous = autostartEnabled;
  autostartBusy = true;
  autostartRevision++;
  autostartEnabled = wanted;
  syncAutostartControls();
  try {
    const data = await postJSON("/api/autostart", { enabled: wanted });
    // The OS may return a different actual state than the requested one.
    autostartSupported = Boolean(data.supported);
    autostartEnabled = Boolean(data.enabled);
  } catch (error) {
    autostartEnabled = previous;
    onError(error);
  } finally {
    autostartBusy = false;
    syncAutostartControls();
  }
}

syncAutostartControls();

async function loadSettings() {
  const revision = beginWatchRead();
  const [watch, , privacy] = await Promise.all([
    revision === null ? null : api("/api/watch").catch(() => null),
    refreshAutostart(),
    api("/api/privacy").catch(() => null),
  ]);
  acceptWatchState(watch, revision);
  prefs.privacy = Boolean(privacy && privacy.enabled);
  prefs.categories = (privacy && privacy.categories) || [];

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

let watchBusy = false;
let watchKnown = false;
let watchRevision = 0;

function beginWatchRead() {
  return watchBusy ? null : ++watchRevision;
}

function acceptWatchState(watch, revision) {
  if (!watch || watchBusy || revision !== watchRevision) return;
  watchKnown = true;
  prefs.watch = Boolean(watch.running);
  if (typeof watch.idle_only === "boolean" && watch.running) prefs.idle = watch.idle_only;
  if (watch.roots && watch.roots.length) prefs.roots = watch.roots;
  syncWatchControls();
}

function syncWatchControls() {
  for (const [id, value] of [
    ["set-watch", prefs.watch], ["scr-watch", prefs.watch],
    ["set-idle", prefs.idle], ["scr-idle", prefs.idle],
  ]) {
    const node = $(id);
    if (node) {
      node.checked = value;
      node.disabled = watchBusy || !watchKnown;
    }
  }
  syncWatchDot();
}

function changeWatchSetting(field, wanted) {
  if (watchBusy || !watchKnown) {
    syncWatchControls();
    return;
  }
  const previous = { watch: prefs.watch, idle: prefs.idle };
  prefs[field] = wanted;
  if (field === "idle" && !prefs.watch) {
    watchRevision += 1;
    syncWatchControls();
    return;
  }
  return applyWatch(previous);
}

async function applyWatch(previous) {
  watchRevision += 1;
  watchBusy = true;
  syncWatchControls();
  try {
    const data = await postJSON("/api/watch", {
      enabled: prefs.watch,
      roots: prefs.roots,
      idle_only: prefs.idle,
      allow_remote: false,
    });
    if (data.roots && data.roots.length) prefs.roots = data.roots;
    prefs.watch = Boolean(data.running);
    if (typeof data.idle_only === "boolean") prefs.idle = data.idle_only;
  } catch (error) {
    prefs.watch = previous.watch;
    prefs.idle = previous.idle;
    $("status").textContent = t("minimal.status.error", { error: error.message });
  } finally {
    watchBusy = false;
    syncWatchControls();
  }
}

syncWatchControls();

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
  changeWatchSetting("watch", event.target.checked);
});

$("set-idle").addEventListener("change", (event) => {
  changeWatchSetting("idle", event.target.checked);
});

$("set-autostart").addEventListener("change", (event) =>
  changeAutostart(event.target.checked, (error) => {
    $("status").textContent = t("minimal.status.error", { error: error.message });
  }));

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
  // The old response is stale as soon as the text changes, not 140 ms later.
  state.seq += 1;
  closeHover();
  closeDetails();
  state.query = event.target.value.trim();
  $("clear").hidden = !state.query;
  syncSortChip();
  clearTimeout(state.timer);
  if (searchSuspended()) { state.pending = true; return; }
  state.timer = setTimeout(() => { state.timer = 0; load(); }, SEARCH_DEBOUNCE_MS);
});

$("q").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.isComposing && event.keyCode !== 229) {
    // Enter explicitly commits a query; keep normal typing debounced to avoid
    // running the engine on every intermediate keystroke.
    event.preventDefault();
    clearTimeout(state.timer);
    state.timer = 0;
    state.query = event.target.value.trim();
    $("clear").hidden = !state.query;
    load();
    return;
  }
  if (event.key === "Escape") {
    // Let the document handler dismiss a visible side panel/menu first.
    if (!$("settings-panel").hidden || !$("details").hidden || !$("menu").hidden) return;
    if (state.query) {
      closeHover();
      closeDetails();
      $("q").value = "";
      state.query = "";
      $("clear").hidden = true;
      clearTimeout(state.timer);
      state.timer = 0;
      load();
    }
    event.preventDefault();
  }
});

$("clear").addEventListener("click", () => {
  closeHover();
  closeDetails();
  $("q").value = "";
  state.query = "";
  $("clear").hidden = true;
  clearTimeout(state.timer);
  state.timer = 0;
  load();
  $("q").focus();
});

// Image errors are captured (img errors do not bubble). A missing cached
// thumbnail leaves a clean, correctly typed file card instead of a broken icon.
$("grid").addEventListener("error", (event) => {
  const image = event.target;
  if (!image || !image.classList?.contains("tile-image")) return;
  image.closest(".thumb")?.classList.remove("has-image");
  image.remove();
}, true);
$("grid").addEventListener("focusin", (event) => {
  const card = event.target.closest?.(".card");
  if (card && Number(card.dataset.index) !== state.selected) select(Number(card.dataset.index));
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
  state.hoverSeq += 1;
  state.hoverAbort?.abort();
  state.hoverAbort = null;
  const host = $("hover-preview");
  if (host) {
    host.hidden = true;
    host.replaceChildren();
  }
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
      const data = await api(`/api/ocr-boxes?id=${id}&q=${encodeURIComponent(query)}&mode=search`);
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

function placeHover(host, cardNode) {
  const box = cardNode.getBoundingClientRect();
  const gap = HOVER_EDGE_PX;
  const width = host.offsetWidth;
  const height = host.offsetHeight;
  let left = box.right + gap;
  let top = box.top;
  if (left + width + gap > window.innerWidth) {
    if (box.left - width - gap >= gap) left = box.left - width - gap;
    else {
      left = Math.max(gap, Math.min(box.left, window.innerWidth - width - gap));
      top = box.bottom + gap;
      if (top + height + gap > window.innerHeight) top = box.top - height - gap;
    }
  }
  host.style.left = `${Math.max(gap, Math.min(left, window.innerWidth - width - gap))}px`;
  host.style.top = `${Math.max(gap, Math.min(top, window.innerHeight - height - gap))}px`;
}

function wireHover() {
  const host = $("hover-preview");
  if (!host) return;
  const grid = $("grid");
  function schedule(cardNode) {
    if (!cardNode || searchSuspended() || !Number(cardNode.dataset.id)) return;
    if (state.hoverId === Number(cardNode.dataset.id) && state.hoverTimer) return;
    closeHover();
    state.hoverId = Number(cardNode.dataset.id);
    const ticket = state.hoverSeq;
    state.hoverTimer = setTimeout(() => showHover(state.hoverId, cardNode, ticket), HOVER_DELAY_MS);
  }
  grid.addEventListener("mouseover", (event) => {
    const cardNode = event.target.closest?.(".card");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    schedule(cardNode);
  });
  grid.addEventListener("mouseout", (event) => {
    const cardNode = event.target.closest?.(".card");
    if (!cardNode || cardNode.contains(event.relatedTarget)) return;
    closeHover();
  });
  grid.addEventListener("focusin", (event) => schedule(event.target.closest?.(".card")));
  grid.addEventListener("focusout", () => closeHover());
  $("content").addEventListener("scroll", closeHover, { passive: true });
  window.addEventListener("resize", closeHover, { passive: true });
}

async function showHover(id, cardNode, ticket) {
  const host = $("hover-preview");
  const item = state.items[Number(cardNode.dataset.index)];
  const currentHover = () => id === state.hoverId && ticket === state.hoverSeq &&
    cardNode.isConnected && !searchSuspended();
  if (!host || !item || !currentHover() || searchSuspended()) return;
  state.hoverTimer = 0;
  const controller = new AbortController();
  state.hoverAbort = controller;
  const heading = (data) => `<div class="hv-head">${tileGlyph(tileKind(item), "hv-type-icon")}
      <div class="hv-title"><strong>${esc(data.name || item.name)}</strong>
      <span>${esc(String(item.ext || extension(item.name)).replace(/^\./, "").toUpperCase())} · ${esc(size(data.size || item.size))}</span></div></div>`;
  const message = (key) => `<div class="hv-empty">${esc(t(key))}</div>`;
  host.innerHTML = heading(item) + message("minimal.hover.loading");
  host.hidden = false;
  placeHover(host, cardNode);
  try {
    const terms = state.query ? `&q=${encodeURIComponent(state.query)}` : "";
    const data = await api(`/api/preview?id=${id}&chars=${HOVER_PREVIEW_CHARS}${terms}`, { signal: controller.signal });
    if (!currentHover()) return;
    const reason = data.preview_reason;
    const restricted = reason === "locked" || reason === "privacy";
    const imageLike = tileKind(item) === "image" && data.exists !== false;
    const localThumb = `/api/thumb?id=${id}&t=${encodeURIComponent(afToken())}&preview=1`;
    const imageMarkup = !restricted && (data.image || imageLike)
      ? ocrShotMarkup(id, state.query, localThumb) : "";
    const text = restricted ? "" : (data.image?.ocr || data.text || "");
    const limited = String(text).slice(0, data.image ? HOVER_OCR_CHARS : HOVER_TEXT_CHARS);
    const excerpt = limited.trim()
      ? `<div class="hv-text">${highlight(limited, state.query, 2)}</div>`
      : "";
    const fallbackKey = reason === "locked" ? "minimal.hover.locked"
      : reason === "privacy" ? "minimal.hover.privacy"
      : data.exists === false ? "preview.missing" : "minimal.hover.unavailable";
    const fallback = !imageMarkup && !excerpt ? message(fallbackKey)
      : (!restricted && data.exists === false ? message("preview.missing") : "");
    const dimensions = data.image?.width && data.image?.height
      ? `<div class="hv-dimensions">${Number(data.image.width)} × ${Number(data.image.height)} px</div>` : "";
    host.innerHTML = heading(data) + `<div class="hv-body">${imageMarkup}${dimensions}${excerpt}${fallback}</div>
      <div class="hv-footer"><span>${esc(data.path || item.path)}</span>
      ${(data.truncated || String(text).length > limited.length) ? `<span>${esc(t("minimal.hover.truncated"))}</span>` : ""}</div>`;
    const previewImage = host.querySelector(".hv-thumb");
    if (previewImage) {
      previewImage.addEventListener("load", () => {
        if (currentHover()) placeHover(host, cardNode);
      }, { once: true });
      previewImage.addEventListener("error", () => {
        if (!currentHover()) return;
        const shot = previewImage.closest(".hv-shot");
        shot?.remove();
        if (!excerpt) host.querySelector(".hv-body")?.insertAdjacentHTML("beforeend", message("minimal.hover.unavailable"));
        placeHover(host, cardNode);
      }, { once: true });
    }
    placeHover(host, cardNode);
    paintOcrBoxes(host, currentHover);
  } catch (error) {
    if (!currentHover() || controller.signal.aborted) return;
    host.innerHTML = heading(item) + message("minimal.hover.unavailable");
    placeHover(host, cardNode);
  }
}

wireHover();

$("gear").addEventListener("click", (event) => {
  event.stopPropagation();
  openMenu($("menu").hidden);
});

async function showIndexFolder() {
  const host = $("status");
  try {
    const data = await api("/api/status");
    const db = typeof data.db === "string" ? data.db : "";
    const split = Math.max(db.lastIndexOf("/"), db.lastIndexOf("\\"));
    if (split < 0) throw new Error("Missing index directory");
    const root = split === 0 || (split === 2 && db[1] === ":");
    const path = db.slice(0, split + (root ? 1 : 0));
    host.textContent = t("minimal.status.indexFolder", { path });
  } catch (error) {
    host.textContent = t("minimal.status.indexUnavailable");
  }
}

$("menu").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  const action = button.dataset.action;
  openMenu(false);
  if (action === "refresh") { load(); loadStats(); }
  else if (action === "compare") {
    if (!button.disabled && !button.hidden) $("compare-toggle").click();
  }
  else if (action === "folder") {
    showIndexFolder();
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
  if (event.defaultPrevented || event.isComposing || event.keyCode === 229) return;
  if (event.key === "Escape") {
    if (!$("settings-panel").hidden) { openSettings(false); return; }
    if (!$("details").hidden) { closeDetails(); return; }
    if (!$("menu").hidden) { openMenu(false); return; }
    return;
  }
  // Do not steal native activation/typing from settings, menu or toolbar
  // controls. In particular Enter and Space on a button must click it, not
  // open the previously selected file behind it.
  if (state.compareActive || searchSuspended() || event.target?.closest?.(
    "button, input, textarea, select, a[href], [contenteditable]:not([contenteditable=false])"
  )) return;
  const item = current();
  const id = item ? Number(item.file_id) : 0;
  switch (event.key) {
    case "ArrowRight":
    case "ArrowDown": select(state.selected + 1, true); break;
    case "ArrowLeft":
    case "ArrowUp": select(state.selected - 1, true); break;
    case "Home": select(0, true); break;
    case "End": select(state.items.length - 1, true); break;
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
  if (!chip) return;
  const key = state.query ? ({ best: "sort.best", newest: "minimal.sort.new", oldest: "minimal.sort.old" })[state.searchSort]
    : (state.order === "asc" ? "minimal.sort.old" : "minimal.sort.new");
  chip.textContent = t(key || "sort.best");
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
    if (state.query) {
      const modes = ["best", "newest", "oldest"];
      state.searchSort = modes[(modes.indexOf(state.searchSort) + 1) % modes.length];
    } else {
      state.order = state.order === "asc" ? "desc" : "asc";
    }
    clearTimeout(state.timer);
    state.timer = 0;
    syncSortChip();
    load();
  }
});

/* A language switch changes relative times, sizes and status text as well as
   the static markup. Called from minimal-screens.js after applyStaticText(). */
function refreshMinimalText() {
  applyTheme(document.documentElement.dataset.theme === "light");
  if (!$("settings-panel").hidden) loadSettings();
  if (state.compareActive) load();
  else render(true);
  renderLastUpdate();
  loadStats();
  syncSortChip();
  if (!$("details").hidden) showDetails();
}

load();
loadStats();
loadWatchState();
