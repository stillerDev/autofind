/* ------------------------------------------------------------------ search */

const RECENT_KEY = "af.recent-queries";

function recentQueries() {
  try {
    const value = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
    return Array.isArray(value) ? value : [];
  } catch (error) {
    return [];
  }
}

function rememberQuery(query) {
  const clean = String(query || "").trim();
  if (!clean) return;
  const list = recentQueries().filter((item) => item !== clean);
  list.unshift(clean);
  try {
    localStorage.setItem(RECENT_KEY, JSON.stringify(list.slice(0, 8)));
  } catch (error) {
    /* private mode loses the memory, nothing else breaks */
  }
}

function scheduleSearch() {
  clearTimeout(state.timer);
  state.searchSeq += 1;
  state.timer = setTimeout(runSearch, SEARCH_DEBOUNCE_MS);
}

function searchParams(offset) {
  const params = new URLSearchParams({
    q: state.query, limit: String(RESULT_PAGE_SIZE), offset: String(offset),
  });
  if (state.kind) params.set("kind", state.kind);
  if (state.folder) params.set("folder", state.folder);
  if (state.since) params.set("since", state.since);
  if (state.docdate) params.set("docdate", "1");
  if (state.sort && state.sort !== "best") params.set("sort", state.sort);
  return params;
}

function compareErrorText(code) {
  const known = ["start_failed", "start_timeout", "not_running", "search_failed", "cli_not_found", "index_not_found"];
  return t(`compare.error.${known.includes(code) ? code : "search_failed"}`);
}

function renderCompareShell() {
  hideHoverPreview();
  const content = $("content");
  content.innerHTML = `
    <section class="compare-workbench" aria-labelledby="compare-heading">
      <header class="compare-intro">
        <h1 id="compare-heading">${esc(t("compare.title"))}</h1>
        <p>${esc(t("compare.note"))}</p>
      </header>
      <div class="compare-grid">
        <section class="compare-pane" id="compare-kensaku" aria-labelledby="compare-kensaku-title" aria-busy="false">
          <div class="compare-pane-head"><span class="compare-engine-mark" aria-hidden="true">K</span>
            <div><div class="compare-engine-title" id="compare-kensaku-title">${esc(t("compare.kensaku"))}</div><div class="compare-engine-meta">${esc(t("compare.local"))}</div></div>
            <div class="compare-result-count" id="compare-kensaku-count"></div>
          </div><div class="compare-results" id="compare-kensaku-results" aria-live="polite"></div>
        </section>
        <section class="compare-pane" id="compare-autofind" aria-labelledby="compare-autofind-title" aria-busy="false">
          <div class="compare-pane-head"><span class="compare-engine-mark" aria-hidden="true">A</span>
            <div><div class="compare-engine-title" id="compare-autofind-title">${esc(t("compare.autofind"))}</div><div class="compare-engine-meta">${esc(t("compare.local"))}</div></div>
            <div class="compare-result-count" id="compare-autofind-count"></div>
          </div><div class="compare-results" id="compare-autofind-results" aria-live="polite"></div>
        </section>
      </div>
    </section>`;
}

function renderCompareColumn(engine, data, elapsed, error) {
  const pane = $(`compare-${engine}`);
  const results = $(`compare-${engine}-results`);
  const count = $(`compare-${engine}-count`);
  if (!pane || !results || !count) return;
  pane.setAttribute("aria-busy", "false");
  if (error) {
    count.textContent = "";
    results.innerHTML = `<div class="compare-error" role="status">${esc(compareErrorText(error))}</div>`;
    return;
  }
  const rows = engine === "kensaku" ? (data.results || []) : (data.hits || []);
  const total = data.total ?? rows.length;
  count.textContent = t("compare.count", { count: total, ms: Math.round(elapsed) });
  results.innerHTML = rows.length ? rows.map((row) => {
    const path = String(row.path || row.name || "");
    const name = String(row.name || path.split(/[\\/]/).pop() || path);
    const snippet = String(row.snippet || "").trim();
    return `<article class="compare-result">
      <div class="compare-result-name" title="${esc(name)}">${esc(name)}</div>
      <div class="compare-result-path" title="${esc(path)}">${esc(path)}</div>
      <div class="compare-result-snippet">${esc(snippet || t("compare.noSnippet"))}</div>
    </article>`;
  }).join("") : `<div class="compare-empty">${esc(t("compare.noMatches"))}</div>`;
}

async function runCompareSearch(seq) {
  renderCompareShell();
  const query = state.query;
  const kensakuPane = $("compare-kensaku");
  const autofindPane = $("compare-autofind");
  kensakuPane.setAttribute("aria-busy", "true");
  autofindPane.setAttribute("aria-busy", "true");
  $("compare-kensaku-results").innerHTML = `<div class="compare-empty" role="status">${esc(t("compare.searching"))}</div>`;
  $("compare-autofind-results").innerHTML = `<div class="compare-empty" role="status">${esc(t("compare.searching"))}</div>`;
  const timed = async (request) => {
    const started = performance.now();
    try { return { data: await request(), elapsed: performance.now() - started, error: null }; }
    catch (error) { return { data: null, elapsed: performance.now() - started, error: error.message }; }
  };
  $("meta").textContent = "";
  const params = new URLSearchParams({ q: query, limit: String(RESULT_PAGE_SIZE) });
  await Promise.all(["kensaku", "autofind"].map(async (engine) => {
    const result = await timed(() => api(`/api/compare/${engine}/search?${params}`));
    if (seq === state.searchSeq && state.compareActive) {
      renderCompareColumn(engine, result.data, result.elapsed, result.error);
    }
  }));
}

async function runSearch(options = {}) {
  clearTimeout(state.timer);
  state.timer = 0;
  const rawQuery = $("q").value.trim();
  state.query = rawQuery;
  // Plain-language dates become the duration tokens the index understands;
  // the query itself is rewritten so the filter is visible and removable.
  const compiled = naturalDateCompile(state.query);
  state.query = compiled.query;
  const pageKey = searchParams(0).toString();
  const append = Boolean(options.append && state.pageKey === pageKey && state.nextOffset != null);
  if (compiled.changes.length && !append) {
    $("q").value = state.query;
    noteNaturalDate(compiled.changes);
  }
  $("save-btn").classList.toggle("show", Boolean(state.query));
  document.querySelectorAll(".suggestion-inline").forEach((el) => el.remove());
  if (state.compareActive) {
    state.pageKey = null;
    state.historyQuery = "";
    state.selected = -1;
    state.selectedId = null;
    const seq = ++state.searchSeq;
    if (!state.query) {
      renderCompareShell();
      $("compare-kensaku-results").innerHTML = `<div class="compare-empty">${esc(t("compare.empty"))}</div>`;
      $("compare-autofind-results").innerHTML = `<div class="compare-empty">${esc(t("compare.empty"))}</div>`;
      return;
    }
    runCompareSearch(seq);
    return;
  }
  if (!state.query) {
    // Clearing an existing query is itself an undoable query transition.
    // Do not add an entry on startup, or while following Undo/Redo.
    if (!options.skipHistory && state.filterPos >= 0) pushFilterHistory("");
    // Invalidate a response already in flight for the previous query.
    state.searchSeq += 1;
    state.hits = [];
    state.total = 0;
    state.approx = false;
    state.facets = {};
    state.chips = [];
    state.nextOffset = null;
    state.pageKey = null;
    state.historyQuery = "";
    state.selected = -1;
    state.selectedId = null;
    clearPicks();
    state.withinText = "";
    renderIdle();
    const chips = $("query-chips");
    if (chips) chips.hidden = true;
    $("meta").textContent = "";
    return;
  }
  const offset = append ? (state.nextOffset ?? 0) : 0;
  const moreBtn = append ? $("more-btn") : null;
  if (moreBtn) moreBtn.remove();
  // A slow response must never overwrite a newer one: every search gets a
  // sequence number and only the latest may paint.
  const seq = ++state.searchSeq;
  try {
    const data = await api(`/api/search?${searchParams(offset)}`);
    if (seq !== state.searchSeq) return;
    if (append) {
      const seen = new Set(state.hits.map((hit) => hit.file_id));
      data.hits = data.hits.filter((hit) => {
        if (seen.has(hit.file_id)) return false;
        seen.add(hit.file_id);
        return true;
      });
      state.hits = state.hits.concat(data.hits);
    } else {
      state.hits = data.hits;
    }
    state.pageKey = pageKey;
    state.total = data.total ?? state.hits.length;
    state.nextOffset = data.next_offset ?? null;
    state.approx = Boolean(data.approx);
    state.chips = data.chips || [];
    state.facets = data.facets || {};
    if (!append) {
      state.selected = -1;
      state.selectedId = null;
      rememberQuery(rawQuery || state.query);
      clearPicks();
      state.withinText = "";
      if (!options.skipHistory) pushFilterHistory(rawQuery || state.query);
    }
    renderResults(data, append);
    recordHistory(rawQuery || state.query, state.total);
    const shown = visibleHits().length;
    $("meta").textContent = shown
      ? t("search.meta", {
        shown, total: state.total, ms: data.ms, sign: state.approx ? "≈" : "",
      })
      : `${data.ms} ${t("unit.ms")}`;
    if (data.suggestion && !append) {
      const hint = document.createElement("button");
      hint.type = "button";
      hint.className = "suggestion-inline";
      hint.textContent = t("hint.did_you_mean", { value: data.suggestion });
      hint.addEventListener("click", () => {
        $("q").value = data.suggestion;
        scheduleSearch();
        hint.remove();
      });
      $("meta").after(hint);
    }
  } catch (error) {
    if (seq !== state.searchSeq) return;
    if (moreBtn) $("content").appendChild(moreBtn);
    toast(t("search.failed", { error: error.message }));
  }
}

function chipSourceSpans(value, source, kind) {
  if (!source) return [];
  if (kind === "alias") {
    // Match the dictionary's whole-word behavior, including case, and leave
    // explicit key:value tokens intact even if their values contain the alias.
    const escaped = source.replace(/[.*+?^$()|[\]\\{}]/g, "\\$&");
    const pattern = new RegExp("(?<![\\p{L}\\p{N}_:-])" + escaped + "(?![\\p{L}\\p{N}_-])", "giu");
    const protectedSpans = querySegments(value)
      .filter((segment) => !/^-?"/.test(segment.raw) && segment.raw.includes(":"));
    return Array.from(value.matchAll(pattern), (match) => ({
      start: match.index, end: match.index + match[0].length,
    })).filter((span) => !protectedSpans.some((segment) =>
      segment.start < span.end && span.start < segment.end));
  }
  const token = querySegments(value).find((item) => item.raw === source);
  if (token) return [token];
  if (/^(?:-|")|^[^\s":]+:/.test(source)) return [];
  const start = value.indexOf(source);
  return start < 0 ? [] : [{ start, end: start + source.length }];
}

function clearChip(source, kind) {
  const input = $("q");
  const spans = chipSourceSpans(input.value, source, kind);
  if (!spans.length) return;
  let value = input.value;
  for (const { start, end } of spans.reverse()) {
    value = value.slice(0, start) + (kind === "alias" ? "" : " ") + value.slice(end);
  }
  input.value = value.trim();
  clearTimeout(state.timer);
  runSearch();
  input.focus();
}

/* -------------------------------------------------------------- result card */

function thumbZone(hit) {
  if (hit.is_image && hit.thumb) {
    return `<div class="gthumb">
      <img src="${hit.thumb}" alt="" loading="lazy">
      <div class="ocr-boxes" data-q="${esc(state.query)}"></div>
      ${kindBadges(hit)}
    </div>`;
  }
  // Text-bearing kinds get a live page: the first lines of the real extracted
  // text, hydrated below from the same preview endpoint Quick Look uses.
  const textAttrs = `data-text-id="${hit.file_id}" data-text-version="${esc(JSON.stringify([hit.path, hit.mtime, hit.size]))}"`;
  const inner = {
    pdf: `<div class="sheet page" ${textAttrs} style="--sheet-accent:#c94747"></div>`,
    docs: `<div class="sheet page" ${textAttrs} style="--sheet-accent:#3f6fc4"></div>`,
    docx: `<div class="sheet page" ${textAttrs} style="--sheet-accent:#3f6fc4"></div>`,
    text: `<div class="sheet page" ${textAttrs}></div>`,
    code: `<div class="term page is-code" ${textAttrs}></div>`,
    email: `<div class="sheet page" ${textAttrs} style="--sheet-accent:#8a63b8"></div>`,
    archive: `<div class="pack"></div>`,
  }[hit.kind] || `<div class="sheet"></div>`;
  return `<div class="gthumb">
    <div class="kind-tile" data-snippet="${esc(hit.snippet || "")}">${inner}</div>
    ${kindBadges(hit)}
  </div>`;
}

/* Fill the document tiles with their real text. One request per file, cached
   for the session: a re-render (tag added, language switch) must not refetch. */
const TEXT_CACHE = new Map();
const TEXT_CACHE_LIMIT = 256;

async function hydrateDocThumbs() {
  const hosts = document.querySelectorAll("[data-text-id]:not([data-hydrated])");
  if (!hosts.length) return;
  const query = state.query || "";
  const terms = String(query).toLowerCase().split(/\s+/)
    .filter((word) => word.length >= 2);
  const pattern = terms.length ? new RegExp(
    terms.map((word) => word.replace(/[.*+?^$()|[\]\\{}]/g, "\\$&")).join("|"), "i"
  ) : null;
  const cropLine = (line) => {
    if (line.length <= 60) return line;
    const match = pattern?.exec(line);
    if (!match || match.index + match[0].length <= 60) return line.slice(0, 60) + "…";
    // A long matching line must show its match, not only the unrelated prefix.
    const width = 58;
    const start = Math.min(line.length - width,
      Math.max(0, match.index - Math.max(0, Math.floor((width - match[0].length) / 2))));
    const end = start + width;
    return (start > 0 ? "…" : "") + line.slice(start, end) + (end < line.length ? "…" : "");
  };
  for (const host of hosts) {
    // The grid may have been replaced, or another hydration pass may have
    // taken this card while a prior preview request was in flight.
    if (!host.isConnected || host.dataset.hydrated) continue;
    const id = Number(host.dataset.textId);
    if (!id) continue;
    host.dataset.hydrated = "1";
    try {
      const cacheKey = String(id) + ":" + (host.dataset.textVersion || "");
      let text = TEXT_CACHE.get(cacheKey);
      if (text === undefined) {
        // 520 characters hid matches that live further down a file. Read a
        // real window so the tile can show and mark the matching line.
        const data = await api(`/api/preview?id=${id}&chars=4000`);
        if (!host.isConnected) continue;
        text = String(data.text || "");
        TEXT_CACHE.set(cacheKey, text);
        while (TEXT_CACHE.size > TEXT_CACHE_LIMIT) TEXT_CACHE.delete(TEXT_CACHE.keys().next().value);
      }
      if (!text) continue;
      const matches = (value) => terms.some((word) => value.toLowerCase().includes(word));
      let all = text.split(/\s*\n\s*/).map((line) => line.trim()).filter(Boolean);
      if (!all.some(matches) && host.parentElement?.dataset.snippet) {
        // The server snippet is anchored on the match: use it when a long
        // file's matching line is beyond the preview window.
        all = String(host.parentElement.dataset.snippet).split(/\s*\n\s*/)
          .map((line) => line.trim()).filter(Boolean);
      }
      const first = Math.max(0, all.findIndex(matches));
      const lines = all.slice(first, first + 12)
        .map(cropLine);
      // The code tile is a tiny preview of the real file. Number the lines
      // and mark the query there too — the user is looking at the tile.
      host.innerHTML = host.classList.contains("is-code")
        ? numberedCode(lines.join("\n"), query, 1, 1)
        : highlight(lines.join("\n"), query, 1);
    } catch (error) {
      /* a failed hydration keeps the static tile */
    }
  }
}

function kindBadges(hit) {
  const badges = (hit.channels || [])
    .filter((channel) => channel === "ocr")
    .map((channel) => `<span class="gbadge b-${channel}">${channel}</span>`)
    .join("");
  return badges;
}

function card(hit, index, order = 0) {
  const delay = Math.min(order, 12) * 38;
  const picked = state.picked.has(hit.file_id);
  const snippetText = snippetWindow(hit.snippet, state.query);
  const snippet = snippetText
    ? `<div class="gsnippet">${highlight(snippetText, state.query)}</div>` : "";
  const tags = (hit.tags || []).map((tag) => `
    <button class="tag-chip" type="button" data-tag-run="${esc(tag)}">#${esc(tag)}</button>`
  ).join("");
  const similar = `<button class="gact" data-similar="${hit.file_id}" data-similar-kind="${esc(hit.kind)}">${esc(t("card.similar"))}</button>`;
  const group = hit.group_size > 1
    ? `<button class="badge b-group" aria-expanded="false" data-group="${hit.file_id}"
         title="${esc(t("card.showAll", { n: hit.group_size }))}">${hit.group_size}×</button>`
    : "";
  const channels = (hit.channels || [])
    .filter((channel) => channel !== "ocr")
    .map((channel) => `<span class="badge b-${esc(channel)}">${esc(channel)}</span>`)
    .join("");
  const freq = Number(hit.opens) > 0
    ? `<span class="freq-badge" title="${esc(t("preview.opened", { n: hit.opens }))}">${esc(ui("freq", { n: hit.opens }))}</span>`
    : "";
  const pinBest = index === 0
    ? `<button class="gact pin-best" type="button" data-pin-best="${hit.file_id}"
            title="${esc(ui("pinBest"))}">★ ${esc(ui("pinBest"))}</button>` : "";
  return `
    <div class="gcard${picked ? " picked" : ""}" data-index="${index}" data-file="${hit.file_id}"
         draggable="true" data-drag-file="${hit.file_id}"
         style="--enter-delay:${delay}ms">
      <label class="card-pick-wrap" title="${esc(t("card.select"))}">
        <input type="checkbox" class="card-pick" data-pick="${hit.file_id}"
               aria-label="${esc(t("card.select"))}"${picked ? " checked" : ""}>
      </label>
      ${thumbZone(hit)}
      <div class="gbody">
        <div class="gtitle">
          <a class="gname" data-preview="${hit.file_id}" title="${esc(hit.path)}">${esc(hit.name)}</a>
          <span class="badge">${esc(hit.kind)}</span>
          ${channels}
          ${group}
          ${hit.symbol ? `<span class="badge b-def" title="${esc(t("card.symbol"))}">${esc(hit.symbol)}</span>` : ""}
          <button class="pin-star${hit.pinned ? " on" : ""}" type="button"
                  data-pin="${hit.file_id}" aria-pressed="${hit.pinned ? "true" : "false"}"
                  title="${esc(t(hit.pinned ? "card.unpin" : "card.pin"))}">★</button>
        </div>
        <div class="gpath" title="${esc(hit.path)}">${esc(shortPath(hit.path))} · ${fmtSize(hit.size)} · ${fmtDate(hit.mtime)}${freq}</div>
        ${tags ? `<div class="gtags">${tags}</div>` : ""}
        ${snippet}
        <div class="gactions">
          <button class="gact" data-open="${hit.file_id}">${esc(t("card.open"))}</button>
          <button class="gact" data-reveal="${hit.file_id}">${esc(t("card.folder"))}</button>
          <button class="gact" data-preview="${hit.file_id}">${esc(t("card.preview"))}</button>
          <button class="gact" data-tag-add="${hit.file_id}">${esc(t("card.tag"))}</button>
          <button class="gact" data-tag-menu="${hit.file_id}" aria-expanded="false">${esc(t("card.tag"))} ▾</button>
          <button class="gact" data-collection-add="${hit.file_id}">${esc(t("card.collection"))}</button>
          <button class="gact" data-why="${hit.file_id}">${esc(t("card.why"))}</button>
          ${pinBest}
          ${similar}
        </div>
      </div>
    </div>`;
}

function renderResults(data, append) {
  hideHoverPreview();
  const host = $("content");
  const grid = document.createElement("div");
  grid.className = "results-grid";
  const view = visibleHits();
  // On append, render ONLY the newly fetched hits. Building all hits again and
  // then moving them into the old grid duplicates every existing card.
  const fresh = append ? new Set((data.hits || []).map((hit) => hit.file_id)) : null;
  const rows = append ? view.filter((hit) => fresh.has(hit.file_id)) : view;
  grid.innerHTML = rows.map((hit, index) => {
    const absolute = view.indexOf(hit);
    return card(hit, absolute, append ? index : absolute);
  }).join("");
  if (append) {
    const old = host.querySelector(".results-grid");
    if (old) {
      while (grid.firstChild) old.appendChild(grid.firstChild);
      grid.remove();
    } else {
      host.innerHTML = "";
      host.appendChild(grid);
    }
  } else {
    host.innerHTML = "";
    host.appendChild(grid);
  }
  if (state.nextOffset !== null) {
    const more = document.createElement("button");
    more.type = "button";
    more.id = "more-btn";
    more.className = "more-btn";
    more.textContent = t("results.more");
    more.addEventListener("click", () => runSearch({ append: true }));
    host.appendChild(more);
  }
  // A local within-results filter changes card indices. Preserve the actual
  // selected file, not its former index, and clear it if filtered away.
  const selectedIndex = view.findIndex((hit) => hit.file_id === state.selectedId);
  selectCard(selectedIndex, false);
  paintFacets();
  paintOcrBoxes();
  hydrateDocThumbs();
  renderQueryChips();
}

/* The "search within results" filter is client-side: the server page stays
   untouched, only the cards on screen are narrowed. Index lookup helpers use
   this same view so keyboard actions stay aligned with what is painted. */
function visibleHits() {
  const term = state.withinText.trim().toLowerCase();
  if (!term) return state.hits;
  return state.hits.filter((hit) => [hit.name, hit.path, hit.snippet, ...(hit.tags || [])]
    .some((value) => String(value || "").toLowerCase().includes(term)));
}

function paintFacets() {
  const facets = state.facets || {};
  document.querySelectorAll(".chip[data-kind]").forEach((chip) => {
    const kind = chip.dataset.kind;
    const count = kind === "" ? (facets.all ?? (state.total || null)) : facets[kind];
    // Rebuild the base from the i18n key: a cached textContent from the
    // previous language would survive a RU→EN switch.
    const key = chip.dataset.i18n;
    const base = (key && t(key)) || chip.dataset.base || chip.textContent;
    chip.dataset.base = base;
    // Ranked mode counts only the candidate pool, not the whole index. Mark
    // them as approximate so nobody reads a sample as an exact facet total.
    const prefix = state.approx && count != null ? "≈" : "";
    chip.textContent = count != null ? `${base} · ${prefix}${count}` : base;
    if (prefix && chip.dataset.i18n) chip.title = t("facets.sample");
    else if (chip.hasAttribute("title")) chip.removeAttribute("title");
  });
}

function clearPicks() {
  state.picked.clear();
  updateBulkBar();
}

function updateBulkBar() {
  const bar = $("bulk-bar");
  const count = state.picked.size;
  bar.hidden = count === 0;
  if (count) $("bulk-count").textContent = t("bulk.count", { n: count });
}

/* -------------------------------------------------------- ocr boxes on cards */

async function paintOcrBoxes() {
  const holders = document.querySelectorAll(".ocr-boxes[data-q]");
  if (!holders.length) return;
  for (const holder of holders) {
    if (!holder.isConnected || holder.dataset.ocrState) continue;
    const imageId = Number(holder.closest("[data-file]")?.dataset.file || 0);
    const query = holder.dataset.q;
    if (!imageId || !query) continue;
    // Existing cards keep their overlay on append; a pending pass owns its
    // node, and a completed empty result is also a valid result.
    holder.dataset.ocrState = "pending";
    try {
      const data = await api(`/api/ocr-boxes?id=${imageId}&q=${encodeURIComponent(query)}&mode=search`);
      if (!holder.isConnected) continue;
      if (!data.boxes?.length || !data.width || !data.height) {
        holder.innerHTML = "";
        holder.dataset.ocrState = "ready";
        continue;
      }
      holder.innerHTML = data.boxes.map((box) => {
        const left = (box.x / data.width) * 100;
        const top = (box.y / data.height) * 100;
        const width = (box.w / data.width) * 100;
        const height = (box.h / data.height) * 100;
        return `<span class="ocr-box" style="left:${left}%;top:${top}%;width:${width}%;height:${height}%"></span>`;
      }).join("");
      holder.dataset.ocrState = "ready";
    } catch (error) {
      /* a failed overlay must never break the card */
    } finally {
      if (holder.dataset.ocrState !== "ready") delete holder.dataset.ocrState;
    }
  }
}
