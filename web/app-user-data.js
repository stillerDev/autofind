/* ------------------------------------------------------------------- idle */

function renderIdle() {
  hideHoverPreview();
  paintFacets();
  $("content").innerHTML = `
    <div class="empty">
      <div class="empty-body">
        <div class="empty-card">
          <h2>${esc(t("idle.title"))}</h2>
          <p>${esc(t("idle.body"))}</p>
          <p class="empty-tip">${esc(t("idle.tip"))}</p>
        </div>
        <div class="personal" id="personal" hidden></div>
        <div class="recent" id="recent" hidden></div>
      </div>
    </div>`;
  Promise.all([loadPersonal(), loadMeta()]).then(paintPersonal);
  loadRecent();
}

let recentImages = null;
let recentSeq = 0;

async function loadRecent() {
  const host = $("recent");
  if (!host) return;
  const seq = ++recentSeq;
  try {
    const data = await api(`/api/images?limit=${RECENT_IMAGES_LIMIT}`);
    if (seq !== recentSeq || $("recent") !== host) return;
    recentImages = (data.images || []).slice(0, RECENT_IMAGES_LIMIT);
    paintRecent(host);
  } catch (error) {
    // Keep an already rendered gallery during a transient refresh failure.
  }
}

function shot(item) {
  return `<div class="shot" data-preview="${item.file_id}" title="${esc(item.path)}">
    <img src="${item.thumb}" alt="" loading="lazy">
    <div class="ocr-boxes" data-q="${esc(state.query)}"></div>
  </div>`;
}

function paintRecent(host) {
  if (!recentImages || !recentImages.length) {
    host.innerHTML = "";
    host.hidden = true;
    return;
  }
  host.innerHTML = `<h3>${esc(t("idle.recent"))}</h3>
    <div class="grid">${recentImages.map(shot).join("")}</div>`;
  host.hidden = false;
}

let personalRevision = 0;

function invalidatePersonal() {
  personalRevision += 1;
  state.personal = null;
}

async function loadPersonal(force) {
  if (state.personal && !force) return state.personal;
  const revision = ++personalRevision;
  try {
    const data = await api("/api/personal");
    if (revision === personalRevision) state.personal = data;
  } catch (error) {
    // A transient fetch error must not discard the last confirmed items.
  }
  return state.personal;
}

let metaRevisions = { tags: 0, collections: 0 };

async function loadMeta(force) {
  async function refresh(key, field) {
    if (!force && state[field].length) return;
    const revision = ++metaRevisions[key];
    try {
      const data = await api("/api/" + key);
      if (revision !== metaRevisions[key]) return;
      const items = data[key] || [];
      if (!Array.isArray(items)) return;
      // The tags endpoint returns {tag, count} records. Every classic UI
      // consumer needs the tag name, not a stringified metadata object.
      state[field] = key === "tags"
        ? items.map((item) => typeof item === "string" ? item : item?.tag)
          .filter((name) => typeof name === "string" && name.length > 0)
        : items;
    } catch (error) {
      // A failed collection refresh must not discard a successful tag refresh,
      // and neither failure should wipe the last usable metadata.
    }
  }
  await Promise.all([refresh("tags", "metaTags"), refresh("collections", "metaCollections")]);
  syncFilterMetadata();
  renderCollectionTargets();
}

function paintPersonal() {
  if (!state.personal) return;
  // Smart collections live in settings, outside the replaceable search content.
  renderSmartCollections();
  const host = $("personal");
  if (!host) return;
  const pins = state.personal.pins || [];
  const saved = state.personal.saved || [];
  const aliases = state.personal.aliases || [];
  const sections = [];
  if (pins.length) {
    sections.push(`<section><h3>${esc(t("idle.pinned"))}</h3>${pins.map((pin) => `
      <div class="pin-row" data-open="${pin.file_id}" title="${esc(pin.path)}">
        <span class="p-name">${esc(pin.name)}</span>
        <span class="p-meta">${fmtSize(pin.size)}</span>
        <button class="row-x" data-unpin="${pin.file_id}" aria-label="${esc(t("card.unpin"))}">×</button>
      </div>`).join("")}</section>`);
  }
  if (saved.length) {
    sections.push(`<section><h3>${esc(t("idle.saved"))}</h3>${saved.map((item) => `
      <div class="saved-row" data-saved-run="${esc(item.query)}">
        <span class="s-q">${esc(item.label)}</span>
        <span class="s-used">${item.used || 0}</span>
        <button class="row-x" data-saved-drop="${item.id}" aria-label="${esc(t("saved.forget"))}">×</button>
      </div>`).join("")}</section>`);
  }
  if (aliases.length) {
    sections.push(`<section><h3>${esc(t("alias.title"))}</h3>${aliases.map((item) => `
      <div class="alias-row"><span>${esc(item.alias)}</span><span>→ ${esc(item.expand)}</span></div>`).join("")}</section>`);
  }
  if (!sections.length) { host.hidden = true; return; }
  host.innerHTML = sections.join("");
  host.hidden = false;
}


/* ------------------------------------------------------- aliases + types */

function renderAliases() {
  const host = $("alias-list");
  if (!host) return;
  const aliases = (state.personal && state.personal.aliases) || [];
  host.innerHTML = aliases.length
    ? aliases.map((item) => `
      <div class="alias-row">
        <span>${esc(item.alias)}</span><span class="alias-arrow">→</span>
        <span>${esc(item.expand)}</span>
        <button class="row-x a-x" data-alias-drop="${esc(item.alias)}"
                aria-label="${esc(t("alias.removed", { alias: item.alias }))}">×</button>
      </div>`).join("")
    : `<p class="settings-note" id="alias-empty">${esc(t("alias.empty"))}</p>`;
}

let typesReady = false;
let typesLoading = false;
let typeSaveChain = Promise.resolve();

function typeCardMarkup(type) {
  return `
      <div class="type-card" data-type="${esc(type.id || "")}">
        <input class="type-name" data-type-name value="${esc(type.name || "")}"
               placeholder="${esc(t("types.name"))}" spellcheck="false">
        <textarea class="type-masks" data-type-masks rows="2"
                  placeholder="${esc(t("types.mask"))}" spellcheck="false">${esc((type.masks || []).join("\n"))}</textarea>
        <div style="display:flex;justify-content:flex-end">
          <button class="row-x" data-type-remove aria-label="${esc(t("types.remove"))}">×</button>
        </div>
      </div>`;
}

function renderTypes(drafts = state.types) {
  const host = $("types-list");
  if (!host) return;
  host.innerHTML = drafts.length
    ? drafts.map(typeCardMarkup).join("")
    : `<p class="settings-note" id="types-empty">${esc(t("types.empty"))}</p>`;
}

async function loadTypes() {
  if (typesLoading) return false;
  typesLoading = true;
  const button = $("types-add");
  if (button) button.disabled = true;
  try {
    const data = await api("/api/types");
    state.types = data.types || [];
    typesReady = true;
    renderTypes();
    paintCustomChips();
    return true;
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
    return false;
  } finally {
    typesLoading = false;
    if (button) button.disabled = false;
  }
}

async function addTypeDraft() {
  // A failed initial load must not turn a partial draft into the entire
  // persisted catalog. Retry the load before accepting the first edit.
  if (!typesReady && !(await loadTypes())) return;
  const host = $("types-list");
  host.querySelector("#types-empty")?.remove();
  host.insertAdjacentHTML("beforeend", typeCardMarkup({ name: "", masks: [] }));
}

function typeDrafts() {
  return [...document.querySelectorAll("#types-list .type-card")].map((cardNode) => {
    const nameInput = cardNode.querySelector("[data-type-name]");
    const maskInput = cardNode.querySelector("[data-type-masks]");
    return {
      cardNode, id: cardNode.dataset.type || "",
      name: nameInput?.value.trim() || "",
      masks: (maskInput?.value || "").split("\n").map((line) => line.trim()).filter(Boolean),
      nameValue: nameInput?.value, maskValue: maskInput?.value,
    };
  });
}

function saveTypes() {
  if (!typesReady) return Promise.resolve();
  const drafts = typeDrafts();
  // The endpoint replaces the full catalog. Serial writes keep removals and
  // later edits in order, and canonical responses must not replace the DOM.
  const operation = typeSaveChain.then(async () => {
    const existing = new Map(state.types.map((type) => [type.id, type]));
    const pairs = [];
    for (const draft of drafts) {
      // A prior queued save may have assigned the id of this new draft.
      const id = draft.cardNode.dataset.type || draft.id;
      const complete = draft.name && draft.masks.length;
      const row = complete ? { id: id || undefined, name: draft.name, masks: draft.masks } : existing.get(id);
      // A half-filled new draft stays in the editor. An existing row that
      // is temporarily incomplete remains saved until the user removes it.
      if (row) pairs.push({ draft, row, complete });
    }
    const rows = pairs.map(({ row }) => row);
    if (JSON.stringify(rows) === JSON.stringify(state.types)) return;
    try {
      const data = await api("/api/types", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ types: rows }),
      });
      state.types = data.types || rows;
      state.types.forEach((type, i) => {
        const pair = pairs[i];
        if (!pair?.complete || !pair.draft.cardNode.isConnected) return;
        const { cardNode, nameValue, maskValue } = pair.draft;
        cardNode.dataset.type = type.id || "";
        const name = cardNode.querySelector("[data-type-name]");
        const masks = cardNode.querySelector("[data-type-masks]");
        if (name && name !== document.activeElement && name.value === nameValue) name.value = type.name;
        if (masks && masks !== document.activeElement && masks.value === maskValue) masks.value = type.masks.join("\n");
      });
      paintCustomChips();
    } catch (error) {
      toast(t("toast.failed", { error: error.message }));
    }
  });
  typeSaveChain = operation;
  return operation;
}

function removeTypeDraft(cardNode) {
  if (!typesReady || !cardNode) return;
  cardNode.remove();
  if (!document.querySelectorAll("#types-list .type-card").length) renderTypes([]);
  saveTypes();
}

function paintCustomChips() {
  const menu = document.querySelector(".menu");
  if (!menu) return;
  menu.querySelectorAll("[data-kind^='custom:']").forEach((node) => node.remove());
  for (const type of state.types) {
    if (!type.id || !type.name) continue;
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chip";
    chip.dataset.kind = `custom:${type.id}`;
    chip.textContent = type.name;
    chip.addEventListener("click", () => {
      state.kind = chip.dataset.kind;
      paintKindChips();
      runSearch();
    });
    menu.appendChild(chip);
  }
  if (state.kind.startsWith("custom:") && !state.types.some((type) => state.kind === "custom:" + type.id)) {
    state.kind = "";
    paintKindChips();
    runSearch();
  } else {
    paintKindChips();
  }
}

/* ------------------------------------------------------------ dups drawer */

function setDups(open) {
  const drawer = $("dups-drawer");
  const wasOpen = drawer.classList.contains("open");
  const restore = !open && drawer.contains?.(document.activeElement);
  if (open && !wasOpen) drawer._returnFocus = document.activeElement;
  drawer.inert = !open;
  drawer.classList.toggle("open", Boolean(open));
  drawer.setAttribute("aria-hidden", String(!open));
  if (open && !wasOpen) $("dups-close")?.focus?.();
  if (!open) {
    const previous = drawer._returnFocus;
    drawer._returnFocus = null;
    if (restore && previous?.isConnected) previous.focus();
  }
  $("scrim").classList.toggle("show", Boolean(open) && !$("panel").classList.contains("open"));
  updateActionButtons();
  if (!open) {
    state.dupStream?.abort();
    state.dupStream = null;
    $("dups-progress").hidden = true;
  }
  if (open) {
    // The backend owns the fingerprinted cache. Do not retain old groups from
    // a previous drawer visit after files may have been indexed or changed.
    if (!wasOpen) state.dupCache = {};
    loadDuplicates(state.dupMode);
  }
}

function paintDupMode() {
  document.querySelectorAll(".dup-mode").forEach((button) => {
    button.classList.toggle("active", button.dataset.dupMode === state.dupMode);
  });
}

async function loadDuplicates(mode, force) {
  // Abort is only a request to stop I/O: already buffered chunks can still
  // resolve. The controller identity is also checked after every await.
  state.dupStream?.abort();
  state.dupStream = null;
  $("dups-progress").hidden = true;
  paintDupMode();
  if (!force && state.dupCache[mode]) {
    renderDuplicates(state.dupCache[mode]);
    return;
  }
  $("dups-body").innerHTML = "";
  updateActionButtons();
  const fill = $("dups-progress-fill");
  const label = $("dups-progress-label");
  $("dups-progress").hidden = false;
  fill.style.width = "0";
  label.textContent = t("dups.scanning", { percent: 0 });
  const controller = new AbortController();
  state.dupStream = controller;
  const current = () => state.dupStream === controller && !controller.signal.aborted;
  let terminal = false;
  const consume = (line) => {
    if (!current() || terminal || !line.trim()) return;
    const event = JSON.parse(line);
    if (event.type === "progress" && event.total) {
      fill.style.width = Math.round((event.done / event.total) * 100) + "%";
      label.textContent = event.done + "/" + event.total;
    } else if (event.type === "done") {
      terminal = true;
      state.dupCache[mode] = event.groups || [];
      renderDuplicates(event.groups || []);
      $("dups-progress").hidden = true;
    } else if (event.type === "error") {
      terminal = true;
      label.textContent = event.error || t("dups.incomplete");
    }
  };
  try {
    const response = await fetch(tokenUrl("/api/duplicates/stream?mode=" + encodeURIComponent(mode)), {
      headers: { Accept: "application/x-ndjson" },
      signal: controller.signal,
    });
    if (!current()) return;
    if (!response.ok) throw new Error("HTTP " + response.status);
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const { done, value } = await reader.read();
      if (!current()) return;
      if (done) {
        consume(buffer + decoder.decode());
        break;
      }
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split("\\n");
      buffer = lines.pop() || "";
      for (const line of lines) consume(line);
      if (terminal) {
        try { await reader.cancel(); } catch (error) { /* closed stream */ }
        break;
      }
    }
    if (current() && !terminal) label.textContent = t("dups.incomplete");
  } catch (error) {
    if (current()) label.textContent = error.message;
  } finally {
    if (state.dupStream === controller) state.dupStream = null;
  }
}

function renderDuplicates(groups) {
  $("dups-body").innerHTML = groups.length
    ? groups.map((group) => {
      const keep = Number(group.keep) || 0;
      const oldest = Math.min(...group.items.map((item) => Number(item.mtime) || 0));
      const largest = Math.max(...group.items.map((item) => Number(item.size) || 0));
      return `<div class="dup-group" data-keep="${keep}">
          <b class="dup-count">${t("panel.copies", { n: group.items.length })}${
            group.kind === "doc" ? ` <span class="dup-kind">${esc(t("dups.documents"))}</span>` : ""
          }</b>
          ${group.items.map((item) => {
            const isKeep = item.file_id === keep;
            // Hints are advisory only: the server's `keep` still decides what
            // "Keep the best" selects, and nothing is deleted without confirm.
            const hints = [];
            if ((Number(item.mtime) || 0) === oldest) hints.push(ui("dup.older"));
            if ((Number(item.size) || 0) === largest) hints.push(ui("dup.larger"));
            if (isKeep) hints.push(ui("dup.keep"));
            return `<div class="dup-item${isKeep ? " keep" : ""}">
              <button type="button" class="dup-reveal" data-reveal="${item.file_id}"
                      title="${esc(item.path)}">
                <span class="dup-name">${esc(basename(item.path))}${
                  isKeep ? ` <span class="dup-keep">${esc(t("dups.keep"))}</span>` : ""
                }</span>
                <span class="dup-hints">${hints.map((hint) => `<span class="dup-hint">${esc(hint)}</span>`).join("")}</span>
                <span class="dup-full">${esc(item.path)}</span>
              </button>
              <input type="checkbox" class="dup-pick" value="${item.file_id}"
                     aria-label="${esc(t("dups.select", { name: basename(item.path) }))}">
            </div>`;
          }).join("")}
        </div>`;
    }).join("")
    : `<p class="panel-note">${esc(t("panel.noDuplicates"))}</p>`;
  paintDupMode();
  updateActionButtons();
}

function selectedDups() {
  return [...document.querySelectorAll("#dups-body .dup-pick:checked")]
    .map((box) => Number(box.value));
}

/* ------------------------------------------------------------ open + delete */

async function openFile(id, reveal) {
  hideHoverPreview();
  // Capture the rendered query and filename before the OS-open request.
  // DOM dataset IDs are strings, but search-result IDs are numbers.
  const historyQuery = !reveal && !state.compareActive ? state.historyQuery : "";
  const historyHit = historyQuery && state.hits.find((item) => Number(item.file_id) === Number(id));
  try {
    // POST, not GET: a GET would be reachable as <img src="/api/open?id=1">
    // from any page the user visits, and the response is an executable file.
    await api(`/api/${reveal ? "reveal" : "open"}`, {
      method: "POST",
      body: JSON.stringify({ id: Number(id) }),
    });
    if (historyHit) openedInHistory(historyHit.name, historyQuery);
  } catch (error) {
    toast(error.message);
  }
}

function openConfirm(text, onYes) {
  const dialog = $("confirm"), yes = $("confirm-yes"), no = $("confirm-no");
  if (dialog.hidden) dialog._returnFocus = document.activeElement;
  $("confirm-text").textContent = text;
  dialog.hidden = false;
  dialog.classList.add("open");
  const approve = async () => {
    // A canceled, replaced, or already-consumed callback cannot act again.
    if (dialog.hidden || yes.onclick !== approve) return;
    closeConfirm();
    await onYes();
  };
  yes.onclick = approve;
  no.onclick = closeConfirm;
  no.focus();
}

function closeConfirm() {
  const dialog = $("confirm");
  $("confirm-yes").onclick = null;
  $("confirm-no").onclick = null;
  dialog.classList.remove("open");
  dialog.hidden = true;
  const previous = dialog._returnFocus;
  dialog._returnFocus = null;
  if (previous?.isConnected) previous.focus();
}

async function deleteIds(ids) {
  if (!ids.length) return;
  openConfirm(t("confirm.deleteTitle"), async () => {
    try {
      const result = await api("/api/delete", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ ids }),
      });
      toast(t("toast.deleted", { n: result.deleted }));
      state.dupCache = {};
      for (const id of ids) state.picked.delete(id);
      updateBulkBar();
      await loadDuplicates(state.dupMode, true);
      if (state.query) runSearch({ append: false });
    } catch (error) {
      toast(t("toast.failed", { error: error.message }));
    }
  });
}

/* ------------------------------------------------------------- pin + saved */

function queuePinWrite(ids, run) {
  const keys = [...new Set(ids.map(Number))];
  const writes = state.pinWrites ??= new Map();
  const previous = [...new Set(keys.map((key) => writes.get(key)).filter(Boolean))];
  // Bulk and single operations reserve the same per-file queues. Disjoint
  // operations can still proceed independently.
  const pending = !previous.length ? run()
    : previous.length === 1 ? previous[0].then(run, run)
    : Promise.allSettled(previous).then(run);
  for (const key of keys) writes.set(key, pending);
  const release = () => {
    for (const key of keys) {
      if (writes.get(key) === pending) writes.delete(key);
    }
  };
  pending.then(release, release);
  return pending;
}

async function togglePin(id, wanted) {
  await queuePinWrite([id], async () => {
    try {
      const data = await api("/api/pin", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(wanted === undefined ? { id } : { id, pinned: wanted }),
      });
      const hit = state.hits.find((item) => item.file_id === id);
      if (hit) hit.pinned = data.pinned;
      document.querySelectorAll(`[data-pin="${id}"]`).forEach((star) => {
        star.classList.toggle("on", data.pinned);
        star.setAttribute("aria-pressed", String(data.pinned));
        // The hop-and-flash: a click on the star must never read as nothing.
        star.classList.remove("pop");
        void star.offsetWidth;
        star.classList.add("pop");
      });
      // The idle screen caches the pinned rows. Dropping the cache alone leaves
      // the old row on screen until a full reload, so repaint it from the server.
      if ($("personal")) {
        await loadPersonal(true);
        paintPersonal();
      } else {
        invalidatePersonal();
      }
      toast(data.pinned ? t("pin.added") : t("pin.removed"));
    } catch (error) {
      toast(t("toast.failed", { error: error.message }));
    }
  });
}

async function saveSearch(query) {
  try {
    await api("/api/saved", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ query }),
    });
    await loadPersonal(true);
    paintPersonal();
    // The bookmark hop: save must be felt, not only toasted.
    const btn = $("save-btn");
    btn.classList.remove("pop");
    void btn.offsetWidth;
    btn.classList.add("pop");
    setTimeout(() => btn.classList.remove("pop"), 550);
    toast(t("saved.done", { query }));
  } catch (error) {
    toast(t("saved.failed", { error: error.message }));
  }
}

async function dropSaved(id) {
  try {
    await api("/api/saved/drop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ id: Number(id) }),
    });
    await loadPersonal(true);
    paintPersonal();
    toast(t("saved.forgotten"));
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  }
}

async function addAlias(alias, expand) {
  const button = $("alias-add");
  if (button.disabled) return;
  const word = $("alias-word"), means = $("alias-means");
  const originalWord = word.value, originalMeans = means.value;
  button.disabled = true;
  try {
    await api("/api/alias", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ alias, expand }),
    });
    // Only clear the submitted draft, not a second alias already being typed.
    if (word.value === originalWord && means.value === originalMeans) {
      word.value = "";
      means.value = "";
    }
    await loadPersonal(true);
    renderAliases();
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  } finally {
    button.disabled = false;
  }
}

async function dropAlias(alias) {
  try {
    await api("/api/alias/drop", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ alias }),
    });
    await loadPersonal(true);
    renderAliases();
    toast(t("alias.removed", { alias }));
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  }
}

/* ------------------------------------------------------- annotate popover */

let annotateIds = [];
let annotateRevision = 0;

function openAnnotate(mode, ids) {
  annotateRevision += 1;
  annotateIds = [...ids];
  const isTag = mode === "tag";
  $("annotate-title").textContent = isTag ? t("bulk.tag") : t("bulk.collection");
  const chips = isTag
    ? state.metaTags.map((tag) => `<button class="tag-chip" data-annotate-run="${esc(tag)}">#${esc(tag)}</button>`).join("")
    : state.metaCollections.map((collection) => `
      <button class="tag-chip" data-annotate-collection="${collection.id}">${esc(collection.name || collection.id)}</button>`).join("");
  $("annotate-body").innerHTML = `
    <input class="annotate-input" id="annotate-value" spellcheck="false"
           placeholder="${esc(isTag ? t("card.tag") : t("bulk.collection"))}">
    <div class="annotate-chips">${chips || `<p class="settings-note">${esc(t("annotate.empty"))}</p>`}</div>
    <p class="annotate-note">${esc(t(isTag ? "annotate.tagNote" : "annotate.collectionNote"))}</p>`;
  const input = $("annotate-value");
  input.addEventListener("keydown", (event) => {
    if (event.key === "Enter") submitAnnotate(mode, input.value);
  });
  const popover = $("annotate");
  popover.hidden = false;
  const rect = document.querySelector("[data-tag-add], [data-collection-add], #bulk-tag")?.getBoundingClientRect();
  if (rect) {
    popover.style.left = `${Math.min(rect.left, window.innerWidth - 320)}px`;
    popover.style.top = `${Math.min(rect.bottom + 8, window.innerHeight - 260)}px`;
  }
  input.focus();
}

async function submitAnnotate(mode, raw, targets = null) {
  // Annotation names are literal JSON values, not query syntax.
  const clean = String(raw || "").trim();
  const ids = [...(targets ?? annotateIds)];
  const revision = annotateRevision;
  if (!clean || !ids.length) return;
  try {
    if (mode === "tag") {
      const saved = await api("/api/tag", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ tag: clean, ids, on: true }),
      });
      const tag = saved?.tag ?? clean;
      for (const id of ids) {
        const hit = state.hits.find((item) => item.file_id === id);
        // Keep the accepted spelling/spacing and existing case-insensitive
        // membership in sync with the index instead of inventing new chips.
        if (hit && !(hit.tags || []).some((current) => current.toLowerCase() === tag.toLowerCase())) {
          hit.tags = [...(hit.tags || []), tag].sort();
        }
      }
      await loadMeta(true);
      toast(t("annotate.tagged", { tag, n: ids.length }));
    } else {
      // Text entry is a collection name, even when it happens to contain
      // digits matching another collection's internal ID. Only a selected
      // chip supplies an ID directly.
      let id = mode === "collection-id" ? Number(clean) : 0;
      if (mode !== "collection-id") {
        const created = await api("/api/collections", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ action: "create", name: clean }),
        });
        id = Number(created.id) || 0;
      }
      if (!Number.isSafeInteger(id) || id <= 0) return;
      await api("/api/collections", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ action: "add", id, ids }),
      });
      await loadMeta(true);
      toast(t("annotate.added", { n: ids.length }));
    }
    if (targets === null && revision === annotateRevision) closeAnnotate();
    if (state.query) renderResults({ hits: state.hits }, false);
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  }
}

function closeAnnotate() {
  annotateRevision += 1;
  $("annotate").hidden = true;
  annotateIds = [];
}
