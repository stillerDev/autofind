/* ---------------------------------------------------------------- preview */

function paintBoxesInto(holder, data, hotWord) {
  if (!holder) return;
  if (!data.boxes?.length || !data.width || !data.height) { holder.innerHTML = ""; return; }
  holder.innerHTML = data.boxes.map((box) => {
    const left = (box.x / data.width) * 100;
    const top = (box.y / data.height) * 100;
    const width = (box.w / data.width) * 100;
    const height = (box.h / data.height) * 100;
    const hot = hotWord && String(box.text || "").toLowerCase().includes(String(hotWord).toLowerCase());
    return `<span class="ocr-box${hot ? " hot" : ""}" title="${esc(box.text || "")}"
      style="left:${left}%;top:${top}%;width:${width}%;height:${height}%"></span>`;
  }).join("");
}

async function openPreview(fileId) {
  hideHoverPreview();
  const query = state.query || "";
  const seq = state.previewSeq = (state.previewSeq || 0) + 1;
  state.previewId = Number(fileId) || 0;
  state.noteText = "";
  const dialog = $("preview");
  if (dialog.hidden) dialog._returnFocus = document.activeElement;
  dialog.hidden = false;
  dialog.classList.add("open");
  $("preview-close")?.focus?.();
  const body = $("preview-body");
  body.innerHTML = `<p class="settings-note">${esc(t("status.checking"))}</p>`;
  try {
    const data = await api(`/api/preview?id=${fileId}&chars=${QUICKLOOK_PREVIEW_CHARS}&q=${encodeURIComponent(query)}`);
    if (seq !== state.previewSeq) return;  // a newer preview already won
    const meta = `<p class="pv-meta"><b>${esc(data.name)}</b><br>${esc(data.path)}<br>
      ${fmtSize(data.size)} · ${fmtDate(data.mtime)} · ${esc(t("preview.opened", { n: data.opens }))}</p>`;
    const missing = data.exists ? "" : `<p class="pv-missing">${esc(t("preview.missing"))}</p>`;
    if (data.image) {
      const ocrText = String(data.image.ocr || "");
      body.innerHTML = `${meta}
        <div class="pv-image">
          <img src="${data.image.thumb}" alt="">
          <div class="ocr-boxes" data-pv-id="${fileId}"></div>
        </div>
        ${ocrText ? `<div class="pv-text ocr-text">${ocrWords(ocrText, query)}</div>` : ""}
        ${missing}
        <div class="pv-actions">
          <button class="btn primary" data-open="${fileId}">${esc(t("card.open"))}</button>
          <button class="btn" data-reveal="${fileId}">${esc(t("card.folder"))}</button>
          <button class="btn" data-similar="${fileId}" data-similar-kind="image">${esc(t("card.similar"))}</button>
          <button class="btn" data-copy-path="${esc(data.path)}">${esc(t("ctx.copy"))}</button>
        </div>
        ${notesEditor(fileId)}`;
      const boxesSeq = state.ocrBoxesSeq = (state.ocrBoxesSeq || 0) + 1;
      api(`/api/ocr-boxes?id=${fileId}&q=${encodeURIComponent(query)}&mode=search`)
        .then((boxes) => {
          if (seq === state.previewSeq && boxesSeq === state.ocrBoxesSeq) {
            paintBoxesInto(body.querySelector(".ocr-boxes"), boxes);
          }
        })
        .catch(() => {});
    } else {
      const isCode = data.kind === "code";
      // Search snippets can start mid-file (and trim leading lines), so
      // absolute line numbers are only known for an unqueried prefix.
      const numbered = isCode && !query;
      body.innerHTML = `${meta}
        <div class="pv-text${isCode ? " is-code" : ""}">${numbered
          ? numberedCode(data.text || "", query, 1, 1)
          : highlight(data.text || "", query, 1)}</div>
        ${missing}
        <div class="pv-actions">
          <button class="btn primary" data-open="${fileId}">${esc(t("card.open"))}</button>
          <button class="btn" data-reveal="${fileId}">${esc(t("card.folder"))}</button>
          <button class="btn" data-pin="${fileId}">${esc(t("card.pin"))}</button>
          <button class="btn" data-copy-path="${esc(data.path)}">${esc(t("ctx.copy"))}</button>
        </div>
        ${notesEditor(fileId)}`;
    }
    if (data.truncated) {
      body.querySelector(".pv-actions").insertAdjacentHTML("beforebegin",
        `<p class="settings-note">…</p>`);
    }
    loadNoteInto(fileId);
  } catch (error) {
    if (seq === state.previewSeq) {
      body.innerHTML = `<p class="pv-missing">${esc(t("preview.failed", { error: error.message }))}</p>`;
    }
  }
}

function closePreview() {
  state.previewSeq = (state.previewSeq || 0) + 1;
  state.previewId = 0;
  const dialog = $("preview");
  const restore = dialog.contains?.(document.activeElement);
  dialog.classList.remove("open");
  dialog.hidden = true;
  const previous = dialog._returnFocus;
  dialog._returnFocus = null;
  if (restore && previous?.isConnected) previous.focus();
}

/* ---------------------------------------------------------------- similar */

async function openSimilar(fileId, kind = "") {
  const imageOnly = kind === "image";
  const seq = state.similarSeq = (state.similarSeq || 0) + 1;
  hideHoverPreview();
  setSimilarTitle(imageOnly ? "results.similarImages" : "results.similarFiles");
  $("modal-grid").innerHTML = '<p class="settings-note" role="status">' + esc(t("status.checking")) + '</p>';
  const dialog = $("modal");
  if (dialog.hidden) dialog._returnFocus = document.activeElement;
  dialog.hidden = false;
  dialog.classList.add("open");
  $("modal-close")?.focus?.();
  try {
    // Document neighbours come from file vectors (/api/similar-files);
    // screenshots use the visual route (/api/similar). Both are read-only.
    let files = [];
    if (!imageOnly) {
      try {
        const data = await api(`/api/similar-files?id=${fileId}&limit=${RESULT_PAGE_SIZE}`);
        files = data.files || [];
      } catch (error) {
        if (kind) throw error;
        /* Older callers with an unknown kind may still use the visual fallback. */
      }
    }
    if (seq !== state.similarSeq) return;
    if (!imageOnly && (files.length || kind)) {
      $("modal-grid").innerHTML = files.length ? files.map((item) => `
        <div class="similar-row" data-open="${item.file_id}" title="${esc(item.path)}">
          <span class="s-name">${esc(item.name || basename(item.path))}</span>
          <span class="s-score">${Number(item.score || 0).toFixed(3)}</span>
        </div>`).join("")
        : `<div class="empty" style="min-height:120px"><p>${esc(t("results.nothing"))}</p></div>`;
    } else {
      const data = await api(`/api/similar?id=${fileId}`);
      if (seq !== state.similarSeq) return;
      setSimilarTitle("results.similarImages");
      $("modal-grid").innerHTML = (data.images || []).length
        ? data.images.map(shot).join("")
        : `<div class="empty" style="min-height:120px"><p>${esc(t("results.nothing"))}</p></div>`;
    }
  } catch (error) {
    if (seq === state.similarSeq) {
      $("modal-grid").innerHTML = '<p class="settings-note" role="status">'
        + esc(t("preview.failed", { error: error.message })) + '</p>';
    }
  }
}

function setSimilarTitle(key) {
  const title = $("modal-title");
  const modal = $("modal");
  title.dataset.i18n = key;
  title.textContent = t(key);
  modal.dataset.i18nAria = key;
  modal.setAttribute("aria-label", t(key));
}

function closeSimilar() {
  state.similarSeq = (state.similarSeq || 0) + 1;
  const dialog = $("modal");
  const restore = dialog.contains?.(document.activeElement);
  dialog.classList.remove("open");
  dialog.hidden = true;
  $("modal-grid").innerHTML = "";
  const previous = dialog._returnFocus;
  dialog._returnFocus = null;
  if (restore && previous?.isConnected) previous.focus();
}

/* ---------------------------------------------------------------- why box */

function openWhy(id) {
  const hit = state.hits.find((item) => item.file_id === id);
  if (!hit) return;
  closeAnnotate();
  $("annotate-title").textContent = `${hit.name} — ${ui("why.title")}`;
  // Every channel gets a row. Translated ones use the interface wording; the
  // rest fall back to a readable name from the local table, never a raw key.
  const extraNames = {
    bm25: "BM25", fuzzy: "fuzzy", vector: "vector", ocr: "OCR",
    semantic: "semantic", text: "text", name: "name", image: "image",
  };
  const chips = (hit.channels || []).map((channel) => {
    const translated = t(`why.${channel}`);
    const label = translated !== `why.${channel}`
      ? translated
      : (extraNames[channel] || channel);
    return `<button class="tag-chip" style="cursor:default">${esc(label)}</button>`;
  }).join("");
  const terms = String(state.query || "").split(/\s+/)
    .filter((word) => word && !word.includes(":")).slice(0, 8);
  $("annotate-body").innerHTML = `
    <div class="why-head">${esc(ui("why.channels"))}</div>
    <div class="annotate-chips">${chips || `<p class="settings-note">${esc(t("annotate.empty"))}</p>`}</div>
    <div class="why-meta">
      <span>${esc(ui("why.score"))}: ${Number(hit.score || 0).toFixed(4)}</span>
      ${terms.length ? `<span>${esc(ui("why.terms"))}: ${terms.map((word) => esc(word)).join(", ")}</span>` : ""}
    </div>`;
  const popover = $("annotate");
  popover.hidden = false;
  const rect = document.querySelector(`[data-why="${id}"]`)?.getBoundingClientRect();
  if (rect) {
    popover.style.left = `${Math.min(rect.left, window.innerWidth - 320)}px`;
    popover.style.top = `${Math.min(rect.bottom + 8, window.innerHeight - 200)}px`;
  }
}
