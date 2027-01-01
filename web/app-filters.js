/* ============================================================ convenience UI
   Everything below rides on endpoints that already exist in core/api.py:
   /api/search, /api/preview, /api/ocr-boxes, /api/note, /api/notes,
   /api/similar, /api/audit, /api/self-test, /api/log, /api/health,
   /api/watch, /api/index, /api/collections. No new route is required. */

function noteNaturalDate(changes) {
  const host = $("meta");
  if (!host || !changes.length) return;
  // The notice is inserted after meta, not inside it.
  const previous = host.nextElementSibling;
  if (previous?.matches(".natdate-note")) previous.remove();
  const note = document.createElement("span");
  note.className = "natdate-note";
  note.textContent = ui("natdate.note", { phrase: changes[0].phrase, token: changes[0].token });
  host.after(note);
  setTimeout(() => note.remove(), 6000);
}

/* ------------------------------------------------- 1/2: tokens and chips */

function folderFromQuery() {
  const token = filterTokens(state.query).find((item) => item.kind === "in" || item.kind === "path");
  return token && token.value ? token.value : "";
}

function renderQueryChips() {
  const host = $("query-chips");
  if (!host) return;
  const chips = [...(state.chips || [])];
  const seen = new Set(chips.flatMap((chip) => [chip.raw, chip.source]));
  for (const token of filterTokens(state.query)) {
    if (!seen.has(token.raw)) {
      chips.push({
        kind: token.kind, value: token.value, label: token.raw,
        raw: token.raw, source: token.raw,
      });
    }
  }
  host._chips = chips;
  host.innerHTML = `
    <div class="query-tools">
      <button class="mini-tool" id="undo-btn" type="button" title="${esc(ui("undo"))}" aria-label="${esc(ui("undo"))}">↶</button>
      <button class="mini-tool" id="redo-btn" type="button" title="${esc(ui("redo"))}" aria-label="${esc(ui("redo"))}">↷</button>
      <input class="within-input" id="within-input" type="search" spellcheck="false"
             placeholder="${esc(ui("within.placeholder"))}" value="${esc(state.withinText)}">
      <span class="within-count" id="within-count"></span>
      <button class="mini-tool reindex-folder" id="reindex-folder-btn" type="button"
              title="${esc(ui("reindexFolder"))}" hidden>↻ ${esc(ui("reindexFolder"))}</button>
    </div>
    ${chips.length ? `<div class="chip-row">${chips.map((chip, index) => `
      <span class="filter-chip" data-chip="${index}" title="${esc(ui("chip.title"))}">
        <span class="chip-label" data-chip-edit="${index}">${esc(chip.label || chip.raw || `${chip.kind}:${chip.value}`)}</span>
        <button class="chip-x" type="button" data-chip-remove="${index}" aria-label="remove">×</button>
      </span>`).join("")}</div>` : ""}`;
  host.hidden = false;
  updateUndoButtons();
  updateWithinCount();
  const reindex = $("reindex-folder-btn");
  if (reindex) {
    reindex.hidden = !folderFromQuery();
    reindex.disabled = Boolean($("index-btn")?.disabled);
  }
}

function applyWithin(value) {
  state.withinText = String(value || "");
  // Re-render only the cards. Rebuilding the toolbar would drop focus from the
  // input on every keystroke, which makes "search within results" unusable.
  const grid = $("content")?.querySelector(".results-grid");
  if (grid) {
    hideHoverPreview();
    const view = visibleHits();
    const selectedIndex = view.findIndex((hit) => hit.file_id === state.selectedId);
    grid.innerHTML = view.map((hit, index) => card(hit, index, index)).join("");
    selectCard(selectedIndex, false);
    paintOcrBoxes();
    hydrateDocThumbs();
  }
  updateWithinCount();
}

function updateWithinCount() {
  const el = $("within-count");
  if (el) el.textContent = ui("within.count", { n: visibleHits().length, total: state.hits.length });
}

/* ------------------------------------------------ 19: undo / redo filters */

function pushFilterHistory(query) {
  const stack = state.filterStack;
  if (stack[state.filterPos] === query) return;
  stack.splice(state.filterPos + 1);
  stack.push(query);
  if (stack.length > 60) stack.shift();
  state.filterPos = stack.length - 1;
  updateUndoButtons();
}

function updateUndoButtons() {
  const undo = $("undo-btn");
  const redo = $("redo-btn");
  if (undo) undo.disabled = state.filterPos <= 0;
  if (redo) redo.disabled = state.filterPos >= state.filterStack.length - 1;
}

function applyFilterAt(position) {
  const query = state.filterStack[position] || "";
  // Move the cursor before searching. Without this, pushFilterHistory sees the
  // query already on the stack, returns early, and undo keeps appending the
  // same entry instead of walking back through the stack.
  state.filterPos = position;
  $("q").value = query;
  updateUndoButtons();
  runSearch({ skipHistory: true });
}

function undoFilter() {
  if (state.filterPos > 0) applyFilterAt(state.filterPos - 1);
}

function redoFilter() {
  if (state.filterPos < state.filterStack.length - 1) applyFilterAt(state.filterPos + 1);
}

/* ---------------------------------------------- 4: history with context */

const HISTORY_KEY = "af.query-history";

function loadHistory() {
  if (!state.queryLog.length) state.queryLog = storageGet(HISTORY_KEY, []) || [];
  return state.queryLog;
}

function recordHistory(query, count) {
  if (!query) return;
  state.historyQuery = query;
  const list = loadHistory();
  const last = list[0];
  if (last && last.query === query) {
    last.time = Date.now();
    last.count = count || 0;
  } else {
    list.unshift({ query, time: Date.now(), count: count || 0, opened: "" });
  }
  state.queryLog = list.slice(0, HISTORY_LIMIT);
  storageSet(HISTORY_KEY, state.queryLog);
  renderHistory();
}

function openedInHistory(name, query) {
  const list = loadHistory();
  const entry = query && list.find((item) => item.query === query);
  if (!entry || !name || entry.opened === name) return;
  entry.opened = name;
  storageSet(HISTORY_KEY, list);
  renderHistory();
}

function renderHistory() {
  const host = $("history-list");
  if (!host) return;
  const list = loadHistory();
  host.innerHTML = list.length
    ? list.map((item, index) => `
      <div class="history-row" data-history-run="${esc(item.query)}">
        <span class="h-query">${esc(item.query)}</span>
        <span class="h-meta">${esc(new Date(item.time).toLocaleString())} · ${esc(ui("history.count", { n: item.count }))}${
          item.uses ? ` · ×${item.uses}` : ""
        }${
          item.opened ? ` · ${esc(ui("history.opened", { name: item.opened }))}` : ""
        }</span>
        <button class="row-x" type="button" data-history-drop="${index}" aria-label="remove">×</button>
      </div>`).join("")
    : `<p class="settings-note">${esc(ui("history.empty"))}</p>`;
}

function clearHistory() {
  state.queryLog = [];
  storageSet(HISTORY_KEY, []);
  renderHistory();
}

/* Context the server cannot know (result count, what was opened) lives in
   localStorage; the query list itself comes from /api/history. */
async function loadServerHistory() {
  try {
    const data = await api("/api/history?limit=20");
    const local = loadHistory();
    // Local history is newest first; retain the latest occurrence of a query.
    const byQuery = new Map(local.slice().reverse().map((item) => [item.query, item]));
    const merged = (data.history || []).map((item) => {
      const own = byQuery.get(item.query) || {};
      return {
        query: item.query,
        time: Math.max((item.at || 0) * 1000, own.time || 0) || Date.now(),
        count: own.count || 0,
        opened: own.opened || "",
        uses: item.uses || 0,
      };
    });
    for (const item of local) {
      if (!merged.some((entry) => entry.query === item.query)) merged.push(item);
    }
    // A search recorded while this request was pending belongs above older
    // server entries, not at the tail where truncation could discard it.
    merged.sort((a, b) => b.time - a.time);
    state.queryLog = merged.slice(0, HISTORY_LIMIT);
    renderHistory();
  } catch (error) {
    /* the local log is still a complete history */
  }
}

/* ------------------------------------------- 14: reindex current folder */

async function reindexFolder() {
  if ($("index-btn").disabled) return;
  const folder = folderFromQuery();
  if (!folder) { toast(ui("reindex.noFolder")); return; }
  setClassicIndexBusy(true);
  try {
    await api("/api/index", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ roots: [folder], prune: false }),
    });
    toast(ui("reindex.started"));
  } catch (error) {
    toast(error.message);
  } finally {
    // The start response can be lost after the server accepted the job.
    pollJob();
  }
}


/* -------------------------------------------------------------- filter UI */

const SIZE_UNITS = { b: 1, kb: 1024, mb: 1048576, gb: 1073741824 };

let builderOwnedTokens = [];

function builtFilterTokens() {
  const tokens = [];
  const type = $("f-type")?.value || "";
  if (type && !type.startsWith("custom:")) tokens.push(`type:${type}`);
  const folder = $("f-folder")?.value.trim();
  if (folder) tokens.push(`in:${quoteFilterValue(folder)}`);
  const min = Number($("f-size-min")?.value);
  const maxRaw = $("f-size-max")?.value.trim() || "";
  const max = Number(maxRaw);
  const minUnit = $("f-size-min-unit")?.value || "mb";
  const maxUnit = $("f-size-max-unit")?.value || "mb";
  if (min > 0) tokens.push(`size:>=${min}${minUnit}`);
  // Zero is a valid explicit upper bound (empty files). Blank is not.
  if (maxRaw && Number.isFinite(max) && max >= 0) tokens.push(`size:<${max}${maxUnit}`);
  const period = $("f-period")?.value;
  if (period) tokens.push(`modified:${period}`);
  const tag = $("f-tag")?.value.trim();
  if (tag) tokens.push(`tag:${quoteFilterValue(tag)}`);
  const collection = $("f-collection")?.value;
  if (collection) tokens.push(`collection:${quoteFilterValue(collection)}`);
  return tokens;
}

function paintFilterPreview() {
  const preview = $("filter-preview");
  if (preview) preview.textContent = builtFilterTokens().join(" ");
}

// The picker menus are empty spans in the markup: build their options from
// the hidden selects once, otherwise type/period/collection cannot be chosen.
function populateFilterMenus() {
  const builder = $("filter-builder");
  if (!builder) return;
  builder.querySelectorAll("[data-picker]").forEach((field) => {
    const select = field.querySelector("select");
    const menu = field.querySelector(".filter-menu");
    if (!select || !menu) return;
    const options = [...select.options];
    const markup = options.map((option) =>
      '<button type="button" role="option" data-value="' + esc(option.value)
        + '" aria-selected="' + String(option.value === select.value) + '">'
        + esc(option.textContent) + '</button>').join("");
    if (menu.innerHTML !== markup) menu.innerHTML = markup;
    const label = field.querySelector(".filter-picker-value");
    const selected = options.find((option) => option.value === select.value);
    if (label && selected) label.textContent = selected.textContent;
  });
  // Static translation resets data-i18n labels to their default units.
  // Read the actual hidden picker value rather than displaying a false MB.
  builder.querySelectorAll(".unit-picker").forEach((field) => {
    const input = field.querySelector("input[type=hidden]");
    const label = field.querySelector(".unit-value");
    if (input && label) {
      label.textContent = t("unit." + input.value);
      for (const option of field.querySelector(".unit-menu")?.querySelectorAll("[data-unit]") || []) {
        option.setAttribute("aria-selected", String(option.dataset.unit === input.value));
      }
    }
  });
}

function syncFilterMetadata() {
  const datalist = $("filter-tag-list");
  if (datalist) {
    datalist.innerHTML = state.metaTags.map((tag) => '<option value="' + esc(tag) + '"></option>').join("");
  }
  const select = $("f-collection");
  if (select) {
    const previous = select.value;
    const names = state.metaCollections.map((collection) => String(collection.name || collection.id));
    select.innerHTML = '<option value="">' + esc(t("filters.any")) + '</option>'
      + names.map((name) => '<option value="' + esc(name) + '">' + esc(name) + '</option>').join("");
    select.value = names.includes(previous) ? previous : "";
  }
  populateFilterMenus();
  paintFilterPreview();
}

function applyFilters() {
  const tokens = builtFilterTokens();
  const input = $("q");
  // Only remove tokens this builder previously appended. Never regex-strip
  // manual predicates or words inside a quoted phrase.
  const segments = querySegments(input.value).map((token) => token.raw);
  for (const token of builderOwnedTokens) {
    const index = segments.lastIndexOf(token);
    if (index >= 0) segments.splice(index, 1);
  }
  builderOwnedTokens = tokens;
  input.value = [...segments, ...tokens].join(" ");
  openFilters(false);
  runSearch();
}

function openFilters(open) {
  const box = $("filter-builder");
  if (!box) return;
  box.hidden = !open;
  $("filters-btn").setAttribute("aria-expanded", String(open));
  if (open) { populateFilterMenus(); paintFilterPreview(); }
}

/* --------------------------------------------------------------- calendar */

const CAL = { month: new Date().getMonth(), year: new Date().getFullYear() };

function isoDate(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function paintSince() {
  const label = $("since-label");
  if (label) label.textContent = state.since || t("tools.any");
}

function paintCalendar() {
  // i18n keeps both lists as comma-separated strings, not arrays.
  const months = String(t("cal.months")).split(",");
  const weekdays = String(t("cal.weekdays")).split(",");
  $("cal-title").textContent = t("cal.monthYear", {
    month: months[CAL.month], year: CAL.year,
  });
  $("cal-week").innerHTML = weekdays
    .map((name) => `<span>${esc(name)}</span>`).join("");
  // Monday first, which is what the rest of the interface assumes.
  const start = (new Date(CAL.year, CAL.month, 1).getDay() + 6) % 7;
  const days = new Date(CAL.year, CAL.month + 1, 0).getDate();
  const today = isoDate(new Date());
  const cells = [];
  for (let blank = 0; blank < start; blank += 1) cells.push("<span></span>");
  for (let day = 1; day <= days; day += 1) {
    const value = isoDate(new Date(CAL.year, CAL.month, day));
    const classes = ["cal-day"];
    if (value === state.since) classes.push("sel");
    if (value === today) classes.push("today");
    cells.push(`<button type="button" class="${classes.join(" ")}" data-day="${value}">${day}</button>`);
  }
  $("cal-grid").innerHTML = cells.join("");
}

function openCalendar(open) {
  const box = $("calendar");
  box.hidden = !open;
  $("since-btn").setAttribute("aria-expanded", String(open));
  if (open) paintCalendar();
}

function setSince(value) {
  state.since = value;
  paintSince();
  openCalendar(false);
  $("since-btn").focus();
  if (state.query) runSearch();
}

/* ---------------------------------------------------------------- suggest */

let suggestIndex = -1;
let suggestKey = null;

function suggestItems(text, caret) {
  // Token completions win over saved queries: a half-typed `ext:` is an
  // unfinished filter, not the beginning of a remembered search.
  const tokens = tokenCompletions(text, caret);
  if (tokens.length) return tokens.slice(0, 8);
  const needle = text.trim().toLowerCase();
  const saved = ((state.personal && state.personal.saved) || [])
    .map((item) => ({ value: item.query, kind: t("suggest.saved") }));
  const recent = recentQueries()
    .map((value) => ({ value, kind: t("suggest.recent") }));
  const pool = [...saved, ...recent];
  const seen = new Set();
  return pool.filter((item) => {
    if (!needle || !item.value.toLowerCase().includes(needle)) return false;
    if (seen.has(item.value)) return false;
    seen.add(item.value);
    return true;
  }).slice(0, 7);
}

/* Applying a suggestion replaces only the word under the caret for tokens;
   saved and recent queries still replace the whole input. */
function applySuggestion(item) {
  if (!item) return;
  const input = $("q");
  let caret = null;
  if (item.start != null && item.end != null) {
    const value = input.value;
    input.value = value.slice(0, item.start) + item.value + value.slice(item.end);
    caret = item.start + item.value.length;
  } else {
    input.value = item.value;
  }
  closeSuggest();
  runSearch();
  input.focus();
  if (caret !== null) input.setSelectionRange?.(caret, caret);
}

function currentSuggestionItems() {
  const input = $("q");
  const caret = input.selectionStart ?? input.value.length;
  const key = JSON.stringify([input.value, caret]);
  if (key !== suggestKey) {
    suggestIndex = -1;
    suggestKey = key;
  }
  return suggestItems(input.value, caret);
}

function paintSuggest(items = currentSuggestionItems()) {
  const box = $("suggest");
  box._items = items;
  if (!items.length) { box.hidden = true; suggestIndex = -1; return; }
  if (suggestIndex >= items.length) suggestIndex = -1;
  box.innerHTML = items.map((item, index) =>
    '<button type="button" class="suggestion' + (index === suggestIndex ? " sel" : "") + '" data-suggest="' + index + '">'
      + '<span>' + esc(item.value) + '</span><span class="s-kind">' + esc(item.kind) + '</span></button>').join("");
  box.hidden = false;
}

function moveSuggest(delta) {
  const items = currentSuggestionItems();
  if (!items.length) return false;
  suggestIndex = suggestIndex < 0
    ? (delta < 0 ? items.length - 1 : 0)
    : (suggestIndex + delta + items.length) % items.length;
  paintSuggest(items);
  return true;
}

function closeSuggest() {
  $("suggest").hidden = true;
  suggestIndex = -1;
  suggestKey = null;
}
