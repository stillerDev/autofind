/* Minimal theme — settings and launcher screens, plus live indexing progress.
   Uses the helpers from minimal.js ($, esc, api, postJSON, setTheme). */

'use strict';

let capturingHotkey = false;
let progressTimer = 0;
let screenRevision = 0;

// Progress is sampled often enough to look live without hammering the API,
// and the finished panel stays long enough to read the final count.
const JOB_POLL_MS = 400;      // frequent enough to look live, rare enough to stay cheap
const PROGRESS_HIDE_MS = 3000; // long enough to read the final file count

function anyScreenOpen() {
  return !$("settings-screen").hidden || !$("launcher-screen").hidden ||
    !$("setup-screen").hidden;
}

function hideScreens(resume = true) {
  screenRevision += 1;
  $("settings-screen").hidden = true;
  $("launcher-screen").hidden = true;
  $("setup-screen").hidden = true;
  // Closing a screen is not the same as finishing onboarding. Writing the
  // flag here marked the first-run flow as seen on the way *in*, so any
  // reload or second screen skipped it for good.
  if (resume) resumeSearch();
}

function finishOnboarding() {
  try { remember("autofind.minimal.onboarded", "1"); } catch (error) { /* storage disabled */ }
  onboarded = true;
  onboardingFinishedHere = true;
  postJSON("/api/onboarding/done", {}).catch((error) => {
    // The local dismissal still holds, but the next launch may need setup.
    $("status").textContent = t("minimal.status.error", { error: error.message });
  });
}

function syncThemeControls() {
  const light = document.documentElement.dataset.theme === "light";
  const wanted = light ? "light" : "dark";
  document.querySelectorAll("[data-theme-choice]").forEach((node) => {
    node.classList.toggle("selected", node.dataset.themeChoice === wanted);
  });
  document.querySelectorAll("[data-theme-set]").forEach((node) => {
    node.classList.toggle("on", node.dataset.themeSet === wanted);
  });
}

function syncMenuStyle() {
  const detailed = Boolean(custom.detailed);
  document.querySelectorAll("[data-menu-style]").forEach((node) => {
    node.classList.toggle("on", (node.dataset.menuStyle === "detailed") === detailed);
  });
}

function showScreen(name) {
  hideScreens(false);
  closeHover();
  closeDetails();
  $("settings-screen").hidden = name !== "settings";
  $("launcher-screen").hidden = name !== "launcher";
  $("setup-screen").hidden = name !== "setup";
  // The launcher page and the setup page are both .ln-page; scope the lookup
  // to their own screen so one never unhides the other's page.
  $("launcher-screen").querySelector(".ln-page").hidden = name !== "launcher";
  $("setup-screen").querySelector(".setup-page").hidden = name !== "setup";
  syncThemeControls();
  syncMenuStyle();
  if (name === "settings") { syncScreenSettings(); loadCompareAvailability(); }
  if (name === "settings" || name === "launcher") refreshToggleHotkey();
  if (name === "setup") { refreshAutostart(); syncSetup(); }
}

document.querySelectorAll("[data-menu-style]").forEach((node) => {
  node.addEventListener("click", () => {
    custom.detailed = node.dataset.menuStyle === "detailed";
    saveCustom();
    applyCustom();
    syncMenuStyle();
    remember("autofind.minimal.menuStyle", custom.detailed ? "detailed" : "minimal");
  });
});

/* Keyboard shortcuts of the search view must not fire behind these screens. */
document.addEventListener("keydown", (event) => {
  if (capturingHotkey || !anyScreenOpen()) return;
  if (event.key === "Escape") {
    event.stopImmediatePropagation();
    hideScreens();
    return;
  }
  event.stopImmediatePropagation();
}, true);

/* The gear menu is wired in minimal.js; capture these two actions first. */
$("menu").addEventListener("click", (event) => {
  const button = event.target.closest("[data-action]");
  if (!button) return;
  if (button.dataset.action === "settings-screen" || button.dataset.action === "launcher-screen") {
    openMenu(false);
    showScreen(button.dataset.action === "settings-screen" ? "settings" : "launcher");
    event.stopImmediatePropagation();
  }
}, true);

/* ------------------------------------------------------------- theme / nav */

document.querySelectorAll("[data-theme-choice]").forEach((node) => {
  node.addEventListener("click", () => {
    setTheme(node.dataset.themeChoice === "light");
    syncThemeControls();
  });
});

document.querySelectorAll("[data-theme-set]").forEach((node) => {
  node.addEventListener("click", () => {
    setTheme(node.dataset.themeSet === "light");
    syncThemeControls();
  });
});

$("launcher-theme").addEventListener("click", () => {
  setTheme(document.documentElement.dataset.theme !== "light");
  syncThemeControls();
});

$("settings-screen-close").addEventListener("click", hideScreens);
$("launcher-back").addEventListener("click", hideScreens);

function showSetPage(name, label) {
  let page = document.querySelector(`[data-set-content="${name}"]`);
  if (!page) {
    page = document.createElement("div");
    page.className = "set-page";
    page.dataset.setName = name;
    page.innerHTML = `<h1>${esc(label)}</h1>
      <p class="lead">${esc(t("minimal.placeholderSection"))}</p>`;
    document.querySelector(".set-main").appendChild(page);
  }
  // The launcher page is also a .set-page, but it belongs to the other screen.
  // Hiding it here makes the launcher look empty after a settings visit.
  document.querySelectorAll(".set-main .set-page").forEach((node) => { node.hidden = true; });
  page.hidden = false;
  document.querySelectorAll(".side-item").forEach((node) => {
    node.classList.toggle("active", node.dataset.setPage === name);
  });
}

document.querySelectorAll(".side-item").forEach((node) => {
  node.addEventListener("click", () => showSetPage(node.dataset.setPage, node.textContent.trim()));
});

/* -------------------------------------------------------------- preferences */

function remember(key, value) {
  try { localStorage.setItem(key, value); } catch (error) { /* session only */ }
}

let nativeClosePending = null;

function syncNativeCloseMode(mode) {
  const send = () => {
    try {
      return window.pywebview?.api?.set_close_mode?.(mode);
    } catch (error) { return undefined; /* plain browser or older shell */ }
  };
  // The Rust IPC bridge is synchronous, but the Python WebView bridge uses
  // promises. Keep those writes ordered so a slow earlier choice cannot
  // override the last mode (and unexpectedly quit instead of hiding).
  const operation = nativeClosePending ? nativeClosePending.then(send, send) : send();
  if (!operation || typeof operation.then !== "function") return;
  const pending = Promise.resolve(operation);
  nativeClosePending = pending;
  const clear = () => {
    if (nativeClosePending === pending) nativeClosePending = null;
  };
  pending.then(clear, clear);
}

function syncCloseControl(mode) {
  syncNativeCloseMode(mode);
  const button = document.getElementById("win-quit");
  if (!button) return;
  const key = mode === "launcher" ? "win.hide" : "win.quit";
  const label = t(key);
  button.dataset.closeAction = mode === "launcher" ? "hide" : "quit";
  button.title = label;
  button.setAttribute("aria-label", label);
}

function selectOpenMode(mode) {
  openMode = mode === "window" ? "window" : "launcher";
  mode = openMode;
  document.querySelectorAll("[data-mode]").forEach((node) => {
    node.classList.toggle("on", node.dataset.mode === mode);
  });
  document.querySelectorAll("[data-open-mode]").forEach((node) => {
    node.classList.toggle("selected", node.dataset.openMode === mode);
  });
  remember("autofind.minimal.openMode", mode);
  syncCloseControl(mode);
}

document.querySelectorAll("[data-mode], [data-open-mode]").forEach((node) => {
  node.addEventListener("click", () => selectOpenMode(node.dataset.mode || node.dataset.openMode));
});

// The choice is remembered for both surfaces that share it: restore the
// stored mode instead of always showing the markup default.
let openMode = "launcher";
try { openMode = localStorage.getItem("autofind.minimal.openMode") || "launcher"; } catch (error) { /* default */ }
selectOpenMode(openMode);
window.addEventListener("pywebviewready", () => syncNativeCloseMode(openMode));

/* The selector writes both keys: the minimal choice keeps "auto" so the
   launcher can follow the system again, while setLang drives the shared table
   that translates this page and the classic window. */
function applyMinimalLanguage() {
  applyStaticText();
  syncCloseControl(openMode);
  document.title = t("minimal.title");
  refreshMinimalText();
  syncThemeControls();
  syncMenuStyle();
}

function chosenLang() {
  let choice = "auto";
  try { choice = localStorage.getItem("autofind.minimal.lang") || "auto"; } catch (error) { /* default */ }
  return I18N[choice] ? choice : "auto";
}

const langSelect = $("screen-lang");
langSelect.value = chosenLang();
// "auto" keeps the language the page already resolved: detectLang() honours a
// stored explicit choice (setup chips, classic onboarding) before falling back
// to the system language, so an explicit pick survives a reload here.
let activeLang = chosenLang() === "auto" ? currentLang() : chosenLang();
if (I18N[activeLang] && activeLang !== currentLang()) setLang(activeLang);
applyMinimalLanguage();

langSelect.addEventListener("change", () => {
  remember("autofind.minimal.lang", langSelect.value);
  const code = langSelect.value === "auto" ? currentLang() : langSelect.value;
  if (I18N[code] && code !== currentLang()) setLang(code);
  applyMinimalLanguage();
  syncSetupLang();
});

/* Capture a global chord either sequentially (Alt, then Space) or held
   together; only confirmed server settings update the displayed binding. */
function hotkeyLabel(event) {
  const key = String(event.key || "");
  if (key === "Control" || key === "Alt" || key === "Shift") return key;
  if (key === "Meta") return "Win";
  if (key === " ") return "Space";
  return key.length === 1 ? key.toUpperCase() : key;
}

const HOTKEY_MODIFIERS = { ctrl: 0, alt: 1, shift: 2, meta: 3 };
const HOTKEY_LABELS = { ctrl: "Ctrl", alt: "Alt", shift: "Shift", meta: "Win", space: "Space" };

function normalizeChordPart(part) {
  const value = String(part || "").toLowerCase();
  if (value === "control") return "ctrl";
  if (value === "win" || value === "cmd" || value === "command") return "meta";
  return value;
}

function chordFromLabels(labels) {
  const parts = [...new Set(labels.map(normalizeChordPart).filter(Boolean))];
  const mods = parts.filter((part) => Object.prototype.hasOwnProperty.call(HOTKEY_MODIFIERS, part));
  const keys = parts.filter((part) => !Object.prototype.hasOwnProperty.call(HOTKEY_MODIFIERS, part));
  if (!mods.length || keys.length !== 1 || !/^(?:[a-z]|space|enter|tab)$/.test(keys[0])) return "";
  mods.sort((a, b) => HOTKEY_MODIFIERS[a] - HOTKEY_MODIFIERS[b]);
  return [...mods, keys[0]].join("+");
}

function labelsFromChord(chord) {
  return String(chord || "").split("+").filter(Boolean).map((part) => {
    const name = normalizeChordPart(part);
    return HOTKEY_LABELS[name] || (name.length === 1 ? name.toUpperCase() : name);
  });
}

let captureTimeout = 0;
let hotkeyRevision = 0;
let savingHotkey = false;

function renderToggleHotkey(data) {
  const chord = data?.hotkeys?.toggle?.[0] || "";
  const markup = labelsFromChord(chord).map((part) => "<kbd>" + esc(part) + "</kbd>").join("");
  for (const id of ["scr-hotkey", "launcher-hotkey"]) {
    const host = $(id);
    if (host) host.innerHTML = markup || "—";
  }
  return chord;
}

function hotkeyNote(message) {
  const host = $("launcher-hotkey-note");
  if (host) {
    host.textContent = message;
    host.hidden = !message;
  }
}

async function refreshToggleHotkey() {
  if (capturingHotkey || savingHotkey) return;
  const revision = ++hotkeyRevision;
  try {
    const data = await api("/api/hotkeys");
    if (revision !== hotkeyRevision || capturingHotkey || savingHotkey) return;
    renderToggleHotkey(data);
  } catch (error) {
    if (revision !== hotkeyRevision || capturingHotkey || savingHotkey) return;
    hotkeyNote(t("minimal.note.error", { error: error.message }));
  }
}

async function saveToggleHotkey(chord) {
  // A partial map is interpreted as defaults for missing actions by the API.
  // Read the full configured map before updating just the launcher toggle.
  const data = await api("/api/hotkeys");
  const saved = await postJSON("/api/hotkeys", {
    hotkeys: { ...data.hotkeys, toggle: [chord] },
  });
  const actual = renderToggleHotkey(saved);
  if (actual !== chord) throw new Error(t("minimal.hotkey.invalid"));
  hotkeyNote(t("minimal.hotkey.restart"));
}

$("hotkey-change").addEventListener("click", (event) => {
  event.stopImmediatePropagation();
  if (capturingHotkey || savingHotkey) return;
  capturingHotkey = true;
  hotkeyRevision += 1;
  hotkeyNote("");
  const button = event.currentTarget;
  const modifiers = new Set();
  button.textContent = t("minimal.capture.first");

  function finish() {
    button.textContent = t("minimal.change");
    capturingHotkey = false;
    clearTimeout(captureTimeout);
    document.removeEventListener("keydown", capture, true);
  }

  const capture = async (keyEvent) => {
    keyEvent.preventDefault();
    keyEvent.stopImmediatePropagation();
    if (keyEvent.key === "Escape") {
      finish();
      return;
    }
    if (keyEvent.repeat) return;
    const label = normalizeChordPart(hotkeyLabel(keyEvent));
    for (const [pressed, mod] of [
      [keyEvent.ctrlKey, "ctrl"], [keyEvent.altKey, "alt"],
      [keyEvent.shiftKey, "shift"], [keyEvent.metaKey, "meta"],
    ]) {
      if (pressed) modifiers.add(mod);
    }
    if (Object.prototype.hasOwnProperty.call(HOTKEY_MODIFIERS, label)) {
      modifiers.add(label);
      button.textContent = t("minimal.capture.second");
      return;
    }
    const chord = chordFromLabels([...modifiers, label]);
    finish();
    if (!chord) {
      hotkeyNote(t("minimal.hotkey.invalid"));
      return;
    }
    savingHotkey = true;
    button.disabled = true;
    try {
      await saveToggleHotkey(chord);
    } catch (error) {
      hotkeyNote(t("minimal.note.error", { error: error.message }));
    } finally {
      savingHotkey = false;
      button.disabled = false;
    }
  };
  document.addEventListener("keydown", capture, true);
  captureTimeout = setTimeout(finish, 5000);
});

/* ------------------------------------------------------- settings content */

/* The fullscreen screen mirrors the quick settings panel: service toggles read
   the same APIs and reuse applyWatch/applyPrivacy plus the custom.* state from
   minimal.js, so both surfaces write the same underlying settings. */

const screenState = {
  rules: {}, defaultRoots: [], revision: 0,
  rootsReady: false, exclusionsReady: false,
  rootsDirty: false, exclusionsDirty: false, saving: false,
};

function syncToggle(id, checked) {
  const box = $(id);
  if (box) box.checked = checked;
}

function screenNote(message) {
  const note = $("scr-note");
  if (!note) return;
  note.textContent = message;
  note.hidden = !message;
}

function rootPathKey(path) {
  const text = String(path).trim();
  // Windows drive/UNC aliases vary in case and separator; do not lower-case
  // normal POSIX names, which can represent different folders.
  if (/^[a-z]:[\\/]|^\\\\|^\/\/[^/]/i.test(text)) {
    return "win:" + text.replace(/\\/g, "/").replace(/\/+$/, "").toLowerCase();
  }
  return "path:" + text.replace(/\/+$/, "");
}

function mergedRootPaths(rules, defaults) {
  // Retain every explicitly stored rule and its spelling. Only suppress
  // equivalent defaults, so the disabled flag and other policy stay attached.
  const paths = Object.keys(rules);
  const known = new Set(paths.map(rootPathKey));
  for (const path of defaults) {
    const key = rootPathKey(path);
    if (!known.has(key)) {
      paths.push(path);
      known.add(key);
    }
  }
  return paths;
}

function renderRoots() {
  const paths = mergedRootPaths(screenState.rules, screenState.defaultRoots);
  $("scr-roots").innerHTML = paths.map((path) => {
    const rule = screenState.rules[path] || {};
    const extras = [];
    if (rule.exclusions && rule.exclusions.length) {
      extras.push(t("minimal.rule.exclusions", { n: rule.exclusions.length }));
    }
    if (rule.max_file_mb) extras.push(t("minimal.rule.maxSize", { n: rule.max_file_mb }));
    return `<label class="set-row">
      <span class="root-path">${esc(path)}${extras.length ? `<small>${esc(extras.join(" · "))}</small>` : ""}</span>
      <input type="checkbox" data-root="${esc(path)}"${rule.enabled !== false ? " checked" : ""}>
    </label>`;
  }).join("") || `<p class="settings-note">${esc(t("minimal.emptyRoots"))}</p>`;
}

function renderStats(stats) {
  if (!stats) { $("scr-stats").innerHTML = ""; return; }
  const fmt = (value) => Number(value || 0).toLocaleString(dateLocale());
  const rows = [
    [t("minimal.stats.files"), fmt(stats.files)], [t("minimal.stats.chunks"), fmt(stats.chunks)],
    [t("minimal.stats.images"), fmt(stats.images)], [t("minimal.stats.ocrImages"), fmt(stats.ocr_images)],
    [t("minimal.stats.vectors"), fmt(stats.vectors)], [t("minimal.stats.db"), size(stats.db_bytes)],
  ];
  $("scr-stats").innerHTML = rows.map(([label, value]) =>
    `<div class="stat"><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join("");
}

async function syncScreenSettings() {
  // Reopening during a save must not reload the old server values or
  // discard a draft whose write has not yet been confirmed.
  if (screenState.saving) return;
  const screenRevision = ++screenState.revision;
  screenState.rootsReady = screenState.exclusionsReady = false;
  screenState.rootsDirty = screenState.exclusionsDirty = false;
  $("scr-roots").querySelectorAll("input[data-root]").forEach((box) => { box.disabled = true; });
  $("scr-exclusions").disabled = true;
  const revision = beginWatchRead();
  const [watch, , privacy] = await Promise.all([
    revision === null ? null : api("/api/watch").catch(() => null),
    refreshAutostart(),
    api("/api/privacy").catch(() => null),
  ]);
  if (screenRevision !== screenState.revision) return;
  // Keep the shared prefs from minimal.js current, so applyWatch and
  // applyPrivacy post what this screen actually shows.
  acceptWatchState(watch, revision);
  prefs.privacy = Boolean(privacy && privacy.enabled);
  syncToggle("scr-privacy", prefs.privacy);
  syncToggle("set-privacy", prefs.privacy);
  $("scr-cats").innerHTML = ((privacy && privacy.categories) || []).map((item) =>
    `<label><input type="checkbox" data-cat="${esc(item.id)}"${item.enabled ? " checked" : ""}> ${esc(item.id)}</label>`
  ).join("") || `<span class="empty">${esc(t("minimal.categoryEmpty"))}</span>`;
  syncToggle("scr-minimal-menu", true);
  syncToggle("scr-compact", custom.compact);
  syncToggle("scr-ext", custom.showExt);
  syncToggle("scr-detailed", custom.detailed);
  syncToggle("set-compact", custom.compact);
  syncToggle("set-ext", custom.showExt);
  syncToggle("set-detailed", custom.detailed);
  try {
    const [rules, status, stats] = await Promise.all([
      api("/api/rules"), api("/api/status"), api("/api/stats"),
    ]);
    if (screenRevision !== screenState.revision) return;
    screenState.rules = (rules && rules.roots) || {};
    screenState.defaultRoots = (status && status.default_roots) || [];
    screenState.rootsReady = true;
    renderRoots();
    $("scr-version").textContent = (status && status.version) || "—";
    renderStats(stats);
    screenNote("");
  } catch (error) {
    if (screenRevision !== screenState.revision) return;
    screenNote(t("minimal.note.stateUnavailable", { error: error.message }));
  }
  try {
    const data = await api("/api/exclusions");
    if (screenRevision !== screenState.revision) return;
    $("scr-exclusions").value = (data.exclusions || []).join("\n");
    screenState.exclusionsReady = true;
    $("scr-exclusions").disabled = false;
  } catch (error) {
    if (screenRevision === screenState.revision) screenNote(t("minimal.note.stateUnavailable", { error: error.message }));
  }
}

async function applyScreenPrivacy() {
  try {
    const chosen = [...$("scr-cats").querySelectorAll("input:checked")]
      .map((box) => box.dataset.cat);
    await postJSON("/api/privacy/categories", {
      enabled: prefs.privacy,
      categories: chosen,
    });
  } catch (error) {
    screenNote(t("minimal.note.error", { error: error.message }));
  }
}

/* Roots and exclusions wait for the floating Save buttons; everything else
   applies immediately, like on the quick panel. */
async function savePending() {
  if (screenState.saving
      || (screenState.rootsDirty && !screenState.rootsReady)
      || (screenState.exclusionsDirty && !screenState.exclusionsReady)) {
    throw new Error(t("minimal.note.settingsUnavailable"));
  }
  if (!screenState.rootsDirty && !screenState.exclusionsDirty) return;
  const revision = screenState.revision;
  const boxes = [...$("scr-roots").querySelectorAll("input[data-root]")];
  const editor = $("scr-exclusions");
  const saveRoots = screenState.rootsDirty;
  const saveExclusions = screenState.exclusionsDirty;
  const roots = {};
  if (saveRoots) {
    for (const box of boxes) {
      const rule = screenState.rules[box.dataset.root] || {};
      roots[box.dataset.root] = {
        enabled: box.checked,
        exclusions: rule.exclusions || [],
        excluded_dirs: rule.excluded_dirs || [],
        max_file_mb: rule.max_file_mb || 0,
      };
    }
  }
  const patterns = editor.value.split("\n").map((line) => line.trim()).filter(Boolean);
  screenState.saving = true;
  boxes.forEach((box) => { box.disabled = true; });
  editor.disabled = true;
  try {
    if (saveRoots) {
      await postJSON("/api/rules", { roots });
      if (revision === screenState.revision) screenState.rootsDirty = false;
    }
    if (saveExclusions) {
      await postJSON("/api/exclusions", { exclusions: patterns });
      if (revision === screenState.revision) screenState.exclusionsDirty = false;
    }
  } finally {
    screenState.saving = false;
    if (revision === screenState.revision) {
      boxes.forEach((box) => { box.disabled = !screenState.rootsReady; });
      editor.disabled = !screenState.exclusionsReady;
    }
  }
}

$("scr-roots").addEventListener("change", () => {
  if (screenState.rootsReady) screenState.rootsDirty = true;
});

$("scr-exclusions").addEventListener("input", () => {
  if (screenState.exclusionsReady) screenState.exclusionsDirty = true;
});

$("scr-watch").addEventListener("change", (event) => {
  changeWatchSetting("watch", event.target.checked);
});

$("scr-idle").addEventListener("change", (event) => {
  changeWatchSetting("idle", event.target.checked);
});

$("scr-autostart").addEventListener("change", (event) =>
  changeAutostart(event.target.checked, (error) => {
    screenNote(t("minimal.note.error", { error: error.message }));
  }));

$("setup-autostart").addEventListener("change", (event) =>
  changeAutostart(event.target.checked, (error) => {
    setupNote(t("minimal.note.error", { error: error.message }));
  }));

$("scr-privacy").addEventListener("change", (event) => {
  prefs.privacy = event.target.checked;
  syncToggle("set-privacy", event.target.checked);
  applyScreenPrivacy();
});

$("scr-cats").addEventListener("change", applyScreenPrivacy);

$("scr-minimal-menu").addEventListener("change", (event) => {
  if (!event.target.checked) location.href = "/";
});

$("scr-compact").addEventListener("change", (event) => {
  custom.compact = event.target.checked;
  syncToggle("set-compact", event.target.checked);
  applyCustom();
  saveCustom();
});

$("scr-ext").addEventListener("change", (event) => {
  custom.showExt = event.target.checked;
  syncToggle("set-ext", event.target.checked);
  applyCustom();
  saveCustom();
});

$("scr-detailed").addEventListener("change", (event) => {
  custom.detailed = event.target.checked;
  syncToggle("set-detailed", event.target.checked);
  applyCustom();
  saveCustom();
  syncMenuStyle();
});

$("scr-purge").addEventListener("click", async (event) => {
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
    screenNote(t("minimal.note.error", { error: error.message }));
  } finally {
    button.disabled = false;
    button.classList.remove("confirm");
    setTimeout(() => { button.textContent = t("minimal.purge"); }, PURGE_RESET_MS);
  }
});

$("scr-selftest").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  const out = $("scr-selftest-out");
  try {
    const report = await api("/api/self-test");
    out.hidden = false;
    out.textContent = report.ok
      ? t("minimal.selftest.ok", {
          files: report.files, chunks: report.chunks,
          texts: report.texts, images: report.images,
        }) + (report.issues && report.issues.length
          ? t("minimal.selftest.issues", { issues: report.issues.join("; ") }) : "")
      : t("minimal.selftest.problems", {
          issues: (report.issues || []).join("; ") || t("minimal.selftest.unknown"),
        });
  } catch (error) {
    out.hidden = false;
    out.textContent = t("minimal.note.error", { error: error.message });
  } finally {
    button.disabled = false;
  }
});

$("scr-replay").addEventListener("click", async () => {
  try { await postJSON("/api/onboarding/reset", {}); } catch (error) { /* show it anyway */ }
  try { localStorage.removeItem("autofind.minimal.onboarded"); } catch (error) { /* keep going */ }
  onboarded = false;
  showScreen("setup");
});

/* ---------------------------------------------------------------- indexing */

function fmtEta(seconds) {
  if (!Number.isFinite(seconds) || seconds <= 1) return t("minimal.eta.now");
  if (seconds < SECONDS_PER_MINUTE) return t("minimal.eta.seconds", { n: Math.ceil(seconds) });
  if (seconds < SECONDS_PER_HOUR) return t("minimal.eta.minutes", { n: Math.ceil(seconds / SECONDS_PER_MINUTE) });
  return t("minimal.eta.hours", { n: (seconds / SECONDS_PER_HOUR).toFixed(1) });
}

/* Server status tokens stay stable; only their labels follow the language. */
const STATUS_KEYS = {
  scan: "minimal.status.scan",
  unchanged: "minimal.status.unchanged",
  duplicate: "minimal.status.duplicate",
  "same-content": "minimal.status.duplicate",
  "seen-image": "minimal.status.duplicate",
  "name-only": "minimal.status.nameOnly",
  "no-text": "minimal.status.noText",
  undecodable: "minimal.status.undecodable",
  error: "minimal.status.errorRead",
  finalize: "minimal.status.finalize",
};

function statusLabel(status) {
  const key = STATUS_KEYS[status];
  return key ? t(key) : (status || "");
}

let hideProgressTimer = 0;

// The card is repainted every poll; writing the same string again still costs a
// layout pass on a window that is already sharing the CPU with the index run.
// Keep the last rendered value per node and touch the DOM only on a real change.
const lastProgress = new Map();

function paint(id, value) {
  if (lastProgress.get(id) === value) return;
  lastProgress.set(id, value);
  const node = $(id);
  if (node) node.textContent = value;
}

function paintWidth(id, value) {
  const key = `${id}:width`;
  if (lastProgress.get(key) === value) return;
  lastProgress.set(key, value);
  const node = $(id);
  if (node) node.style.width = value;
}

function hideProgressSoon() {
  clearTimeout(hideProgressTimer);
  hideProgressTimer = setTimeout(() => { $("idx-progress").hidden = true; }, PROGRESS_HIDE_MS);
}

function setProgress(position, total, elapsed, status, running) {
  const done = Number(position) || 0;
  const all = Number(total) || 0;
  const label = statusLabel(status);
  if (!all) {
    // The filesystem walk runs before any percent can be honest: show found
    // files instead of a bar racing to 100%.
    paint("idx-percent", "…");
    paintWidth("idx-bar", "24%");
    paint("idx-count", t("minimal.progress.found", { n: done.toLocaleString(dateLocale()) }));
    paint("idx-eta", "~ —");
    paint("idx-status", label);
    return;
  }
  // 100% means the job is really done; the finalize tail (commit, backfills,
  // sealed sidecar) holds the bar at 99% instead of claiming completion.
  const pct = running ? Math.min(99, Math.round((done / all) * 100)) : 100;
  paint("idx-percent", `${pct}%`);
  // The template names its placeholders {done} and {total}; passing `all` left
  // the literal "{total}" on screen, which is what "55 499 / (total) файлов"
  // was.
  paint("idx-count", t("minimal.progress.count", {
    done: done.toLocaleString(dateLocale()), total: all.toLocaleString(dateLocale()),
  }));
  paintWidth("idx-bar", `${pct}%`);
  const rate = done > 0 ? (Number(elapsed) || 0) / done : 0;
  paint("idx-eta", fmtEta(all > done ? rate * (all - done) : 0));
  paint("idx-status", label);
}

let indexBusy = false;
let activeIndexId = null;
let cancelPending = false;

function indexCancelControl(id, pending = false, finalizing = false) {
  activeIndexId = id || null;
  cancelPending = pending;
  const button = $("idx-cancel");
  button.hidden = !activeIndexId || finalizing;
  button.disabled = button.hidden || pending;
}

async function stopActiveIndex() {
  const id = activeIndexId;
  if (!id || $("idx-cancel").disabled) return;
  indexCancelControl(id, true);
  paint("idx-status", t("minimal.progress.cancelling"));
  try {
    await postJSON("/api/index/cancel", {job_id: id});
    // The worker still owns its transaction. A terminal poll, not this
    // acknowledgement, unlocks Start and refreshes the committed results.
  } catch (error) {
    if (activeIndexId === id) {
      indexCancelControl(id);
      paint("idx-status", t("minimal.progress.error", {error: error.message}));
    }
  }
}

function setIndexBusy(busy) {
  indexBusy = busy;
  if (!busy) indexCancelControl(null);
  $("launcher-start").disabled = busy;
  $("setup-start").disabled = busy || !setupState.ready || setupState.saving;
  $("settings-save-reindex").disabled = busy;
}

async function startIndex(advance = false, selectedRoots = null) {
  if (indexBusy) return;
  setIndexBusy(true);
  clearTimeout(hideProgressTimer);
  $("idx-progress").hidden = false;
  setProgress(0, 0, 0, "scan", true);
  try {
    let roots = selectedRoots;
    if (roots === null) {
      // The status endpoint recommends built-in folders only. User-added
      // folders are in the saved indexing rules, including disabled defaults.
      const [status, saved] = await Promise.all([api("/api/status"), api("/api/rules")]);
      const rules = saved?.roots || {};
      roots = mergedRootPaths(rules, status?.default_roots || [])
        .filter((path) => rules[path]?.enabled !== false);
    }
    if (!roots.length) throw new Error(t("minimal.emptyRoots"));
    try {
      const started = await postJSON("/api/index", { roots, prune: false });
      indexCancelControl(started?.job_id);
    } catch (error) {
      // The response can be lost after the backend accepted the job, or
      // another client can already be indexing. Observe a confirmed running
      // job rather than enabling a duplicate submission. A previous terminal
      // result is not proof this request succeeded.
      const current = await api("/api/progress").catch(() => null);
      if (!current?.running) throw error;
      indexCancelControl(current.job_id, Boolean(current.cancel_requested), current.status === "finalize");
      setProgress(current.position || 0, current.total || 0, current.elapsed || 0, current.status || "", true);
      // Without a confirmed submission we cannot assume this was setup's job.
      advance = false;
    }
  } catch (error) {
    paint("idx-status", t("minimal.progress.error", { error: error.message }));
    setIndexBusy(false);
    return;
  }

  // Schedule the next poll only after its predecessor has finished. A slow
  // request must not paint an old running state after the terminal state.
  const poll = async () => {
    let job;
    try {
      job = await api("/api/progress");
    } catch (error) {
      // Losing the progress response does not mean the index stopped.
      // Keep submission locked and retry without hammering the backend.
      paint("idx-status", t("minimal.progress.error", { error: error.message }));
      progressTimer = setTimeout(poll, JOB_POLL_MS * 3);
      return;
    }
    if (activeIndexId && job.job_id !== activeIndexId) {
      // Another client already started the next run. Do not let an old card
      // cancel it or let its result complete our onboarding.
      setIndexBusy(false);
      $("idx-progress").hidden = true;
      loadStats();
      load();
      return;
    }
    if (job.running) {
      indexCancelControl(job.job_id, cancelPending || Boolean(job.cancel_requested), job.status === "finalize");
      setProgress(job.position || 0, job.total || 0, job.elapsed || 0, job.status || "", true);
      if (cancelPending) paint("idx-status", t("minimal.progress.cancelling"));
      progressTimer = setTimeout(poll, JOB_POLL_MS);
      return;
    }

    setIndexBusy(false);
    if (job.error || !job.result) {
      setProgress(job.position || 0, job.total || 0, job.elapsed || 0, job.status || "", true);
      paint("idx-status", job.error
        ? t("minimal.progress.error", { error: job.error })
        : t("minimal.progress.stopped"));
      if (!job.error && job.status === "cancelled") {
        hideProgressSoon();
        if (advance && !$("setup-screen").hidden) setupNote(t("minimal.progress.stopped"));
        loadStats();
        load();
      }
      return;
    }

    setProgress(job.position || 0, job.total || 0, job.elapsed || 0, job.status || "", false);
    paintWidth("idx-bar", "100%");
    paint("idx-percent", "100%");
    paint("idx-status", t("minimal.progress.done"));
    hideProgressSoon();
    if (advance && !$("setup-screen").hidden) {
      finishOnboarding();
      showScreen("launcher");
    }
    // The newly indexed files and counts should be visible without a manual
    // refresh. load() itself defers the repaint if a settings screen is open.
    loadStats();
    load();
  };
  progressTimer = setTimeout(poll, JOB_POLL_MS);
}

$("launcher-start").addEventListener("click", () => startIndex());
$("idx-cancel").addEventListener("click", stopActiveIndex);

$("settings-save-reindex").addEventListener("click", async () => {
  const revision = screenRevision;
  try {
    await savePending();
  } catch (error) {
    screenNote(t("minimal.note.notSaved", { error: error.message }));
    return;
  }
  // Another screen may have opened while the save was in flight.
  if (revision === screenRevision) hideScreens();
  startIndex();
});

$("settings-save").addEventListener("click", async () => {
  const revision = screenRevision;
  try {
    await savePending();
  } catch (error) {
    screenNote(t("minimal.note.notSaved", { error: error.message }));
    return;
  }
  // Another screen may have opened while the save was in flight.
  if (revision === screenRevision) hideScreens();
});

syncThemeControls();
syncMenuStyle();

/* ------------------------------------------------------------ first run */

/* The setup screen walks a fresh install through three steps: bring the
   searches over from Kensaku, pick the folders to index, then the existing
   launcher asks how the window should open. */

const setupState = { rules: {}, defaultRoots: [], ready: false, revision: 0, saving: false };

function setupNote(message) {
  $("setup-state").textContent = message;
}

function renderSetupRoots() {
  const paths = mergedRootPaths(setupState.rules, setupState.defaultRoots);
  $("setup-roots").innerHTML = paths.map((path) => {
    const rule = setupState.rules[path] || {};
    return `<label class="set-row">
      <span class="root-path">${esc(path)}</span>
      <input type="checkbox" data-root="${esc(path)}"${rule.enabled !== false ? " checked" : ""}>
    </label>`;
  }).join("") || `<p class="settings-note">${esc(t("setup.rootsEmpty"))}</p>`;
}

function setSetupRootsReady(ready) {
  setupState.ready = ready;
  $("setup-add").disabled = !ready;
  $("setup-start").disabled = !ready || indexBusy || setupState.saving;
  for (const box of $("setup-roots").querySelectorAll("input[data-root]")) box.disabled = !ready;
}

async function syncSetup() {
  if (setupState.saving) return;
  const revision = ++setupState.revision;
  // Do not accept changes that a pending rules load would overwrite, or
  // submit old root choices when the server could not load its rules.
  setSetupRootsReady(false);
  try {
    const [rules, status] = await Promise.all([api("/api/rules"), api("/api/status")]);
    if (revision !== setupState.revision) return;
    setupState.rules = (rules && rules.roots) || {};
    setupState.defaultRoots = (status && status.default_roots) || [];
    renderSetupRoots();
    setSetupRootsReady(true);
    setupNote("");
  } catch (error) {
    if (revision === setupState.revision) setupNote(t("setup.error", { error: error.message }));
  }
}

/* The same rule shape the settings screen saves: keep the stored rule and
   only flip `enabled`, so exclusions and size limits survive the first run. */
function setupRootsFromBoxes() {
  const roots = {};
  for (const box of $("setup-roots").querySelectorAll("input[data-root]")) {
    const rule = setupState.rules[box.dataset.root] || {};
    roots[box.dataset.root] = {
      enabled: box.checked,
      exclusions: rule.exclusions || [],
      excluded_dirs: rule.excluded_dirs || [],
      max_file_mb: rule.max_file_mb || 0,
    };
  }
  return roots;
}

$("setup-scan").addEventListener("click", async () => {
  setupNote("…");
  try {
    const found = await api("/api/import/kensaku");
    setupNote(found.found
      ? t("setup.scanResult", { saved: found.saved, pins: found.pins, aliases: found.aliases })
      : t("setup.nothingFound"));
  } catch (error) {
    setupNote(t("setup.error", { error: error.message }));
  }
});

$("setup-import").addEventListener("click", async () => {
  setupNote("…");
  try {
    const report = await postJSON("/api/import/kensaku", {});
    setupNote(report.found
      ? t("setup.imported", { pins: report.pins, saved: report.saved, aliases: report.aliases })
      : t("setup.nothingFound"));
  } catch (error) {
    setupNote(t("setup.error", { error: error.message }));
  }
});

function addSetupFolder() {
  if (!setupState.ready) return;
  const input = $("setup-path");
  const path = input.value.trim();
  if (!path) return;
  // Rerendering must preserve choices made before the user adds a folder.
  setupState.rules = { ...setupState.rules, ...setupRootsFromBoxes() };
  const key = rootPathKey(path);
  const existing = mergedRootPaths(setupState.rules, setupState.defaultRoots)
    .some((known) => rootPathKey(known) === key);
  if (!existing) setupState.defaultRoots.push(path);
  input.value = "";
  renderSetupRoots();
  setupNote(t("setup.rootAdded"));
}

$("setup-add").addEventListener("click", addSetupFolder);
// Enter must add the folder while the setup screen holds the keyboard: the
// global screen keyguard stops everything below document capture, so this
// listener rides one level above it.
window.addEventListener("keydown", (event) => {
  if (event.key !== "Enter" || event.target !== $("setup-path")) return;
  event.preventDefault();
  addSetupFolder();
}, true);

$("setup-start").addEventListener("click", async () => {
  if (!setupState.ready || setupState.saving || indexBusy) return;
  const rules = setupRootsFromBoxes();
  const selectedRoots = Object.keys(rules).filter((path) => rules[path].enabled !== false);
  if (!selectedRoots.length) {
    setupNote(t("setup.rootsEmpty"));
    return;
  }
  setupState.saving = true;
  setSetupRootsReady(false);
  try {
    await postJSON("/api/rules", { roots: rules });
  } catch (error) {
    setupNote(t("setup.error", { error: error.message }));
    return;
  } finally {
    setupState.saving = false;
    setSetupRootsReady(true);
  }
  setupNote(t("setup.progress"));
  startIndex(true, selectedRoots);
});

$("setup-next").addEventListener("click", () => {
  finishOnboarding();
  showScreen("launcher");
});
$("setup-skip").addEventListener("click", () => {
  hideScreens();
  finishOnboarding();
});

// The setup head carries the same language switcher as the classic onboarding:
// three fixed-label chips so the choice is readable before any translation.
function syncSetupLang() {
  document.querySelectorAll("#setup-lang [data-lang]").forEach((chip) => {
    const active = chip.dataset.lang === currentLang();
    chip.classList.toggle("on", active);
    chip.setAttribute("aria-checked", String(active));
  });
}
document.querySelectorAll("#setup-lang [data-lang]").forEach((chip) => {
  chip.addEventListener("click", () => {
    setLang(chip.dataset.lang);
    // Setup and full settings share the same explicit preference.
    remember("autofind.minimal.lang", chip.dataset.lang);
    langSelect.value = chip.dataset.lang;
    applyMinimalLanguage();
    syncSetupLang();
  });
});
syncSetupLang();

// On the very first launch the setup screen sits on top of the search view:
// Kensaku import, folder choice and the launch step, then the launcher.
let onboarded = false;
let onboardingFinishedHere = false;
try { onboarded = localStorage.getItem("autofind.minimal.onboarded") === "1"; } catch (error) { /* show it */ }
if (!onboarded) showScreen("setup");

// WebView2 keeps localStorage for the origin across upgrades, so a flag left
// by an older build can hide the setup on a fresh installation. The server's
// onboarding file is authoritative; a mismatch replays the flow once.
api("/api/onboarding").then((state) => {
  if (state && state.first_run && onboarded && !onboardingFinishedHere) {
    onboarded = false;
    try { localStorage.removeItem("autofind.minimal.onboarded"); } catch (error) { /* keep going */ }
    showScreen("setup");
  }
}).catch(() => { /* offline: the local flag is all we have */ });
