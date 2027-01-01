const DEFAULT_HUE = 205;            // fallback when wallpaper hue cannot be measured

/* -------------------------------------------------------------- theme/look */

/* The window is a photo with an interface on top of it, so the interface cannot
   have one fixed palette: everything is derived from a single hue, `--hue`.
   The choice lives in `localStorage`, the picture itself on the server. */
const WALL_KEY = "autofind.wall";
const WALL_MAX_MB = 12;

const WALLS = [
  { id: "forest", wall: 'url("/fon.jpg")', hue: 205, sat: 8 },
  { id: "dusk", wall: "linear-gradient(155deg,#3b2450 0%,#1a1124 48%,#0b0a10 100%)", hue: 272, sat: 10 },
  { id: "slate", wall: "linear-gradient(155deg,#28313a 0%,#141a1f 52%,#0a0d10 100%)", hue: 208, sat: 8 },
  { id: "sand", wall: "linear-gradient(155deg,#3c3024 0%,#1e1813 52%,#0c0b09 100%)", hue: 34, sat: 11 },
  { id: "ocean", wall: "linear-gradient(155deg,#0f3a44 0%,#0a1b20 52%,#050b0d 100%)", hue: 191, sat: 12 },
];

const WALL_ZOOM_MIN = 1;
const WALL_ZOOM_MAX = 2.5;

const clamp01 = (value) => Math.min(1, Math.max(0, Number(value) || 0));

function clampScale(value) {
  const number = Number(value);
  if (!Number.isFinite(number)) return 1;
  return Math.min(WALL_ZOOM_MAX, Math.max(WALL_ZOOM_MIN, Math.round(number * 100) / 100));
}

let theme = WALLS[0];

/* The second half of Appearance: everything the wallpaper does not decide.
   Tint override, blur, translucency, dimming, corner radius — all CSS
   variables, all persisted together. */
const LOOK_KEY = "autofind.look";

const DEFAULT_LOOK = {
  tintAuto: true,   // hue/sat follow the wallpaper's palette
  hue: DEFAULT_HUE, // custom tint hue, degrees
  sat: 9,           // custom tint strength, %
  dim: 0,           // wallpaper darkening, 0..0.7
  blur: 11,         // glass blur, px (0 = sharp)
  panelAlpha: 0.72, // drawer panels' opacity
  cardAlpha: 0.82,  // result cards' opacity
  radius: 12,       // corner radius, px
};

let look = { ...DEFAULT_LOOK };

function clamp(value, min, max, fallback) {
  const number = Number(value);
  if (!Number.isFinite(number)) return fallback;
  return Math.min(max, Math.max(min, number));
}

function loadLook() {
  try {
    const saved = JSON.parse(localStorage.getItem(LOOK_KEY) || "null");
    if (!saved || typeof saved !== "object") return;
    look = {
      tintAuto: !!saved.tintAuto,
      hue: clamp(saved.hue, 0, 360, DEFAULT_LOOK.hue),
      sat: clamp(saved.sat, 0, 20, DEFAULT_LOOK.sat),
      dim: clamp(saved.dim, 0, 0.7, DEFAULT_LOOK.dim),
      blur: clamp(saved.blur, 0, 24, DEFAULT_LOOK.blur),
      panelAlpha: clamp(saved.panelAlpha, 0.3, 0.98, DEFAULT_LOOK.panelAlpha),
      cardAlpha: clamp(saved.cardAlpha, 0.4, 1, DEFAULT_LOOK.cardAlpha),
      radius: clamp(saved.radius, 0, 24, DEFAULT_LOOK.radius),
    };
  } catch (error) {
    // A broken save keeps the defaults; nothing here is worth a crash.
  }
}

function saveLook() {
  try {
    localStorage.setItem(LOOK_KEY, JSON.stringify(look));
  } catch (error) {
    // Storage blocked: the look lives for this session only.
  }
}

function applyLook() {
  const root = document.documentElement;
  root.style.setProperty("--hue", look.tintAuto
    ? String(Math.round(theme.hue))
    : String(Math.round(look.hue)));
  root.style.setProperty("--sat", look.tintAuto
    ? `${theme.sat}%`
    : `${look.sat}%`);
  root.style.setProperty("--wall-dim", String(look.dim));
  root.style.setProperty("--blur", `${look.blur}px`);
  root.style.setProperty("--panel-alpha", String(look.panelAlpha));
  root.style.setProperty("--card-alpha", String(look.cardAlpha));
  root.style.setProperty("--radius", `${look.radius}px`);
}

// Custom wallpapers are stored as a plain /api/background URL. The token is
// per-boot, so it is added when the theme is applied, never persisted.
function wallWithToken(wall) {
  const match = /^url\("(.*)"\)$/.exec(String(wall || ""));
  return match ? `url("${tokenUrl(match[1])}")` : wall;
}

function applyTheme(next) {
  theme = next;
  const fx = clamp01(next.fx ?? 0.5);
  const fy = clamp01(next.fy ?? 0.5);
  const root = document.documentElement;
  root.style.setProperty("--wall", wallWithToken(next.wall));
  root.style.setProperty("--hue", String(Math.round(next.hue)));
  root.style.setProperty("--sat", `${next.sat}%`);
  root.style.setProperty("--wall-pos", `${fx * 100}% ${fy * 100}%`);
  root.style.setProperty("--wall-scale", String(clampScale(next.scale)));
  // The look sits on top of the wallpaper: without this call a wallpaper
  // switch would repaint the palette over a custom tint.
  applyLook();
}

function renderLook() {
  const set = (id, value) => {
    const node = $(id);
    if (node) node.value = String(value);
  };
  set("look-dim", Math.round(look.dim * 100));
  set("look-blur", look.blur);
  set("look-panel", Math.round(look.panelAlpha * 100));
  set("look-card", Math.round(look.cardAlpha * 100));
  set("look-radius", look.radius);
  set("tint-hue", look.hue);
  set("tint-sat", look.sat);
  const auto = $("tint-auto");
  if (auto) auto.checked = look.tintAuto;
  const locked = look.tintAuto;
  ["tint-hue", "tint-sat"].forEach((id) => {
    const node = $(id);
    if (node) node.disabled = locked;
  });
  const put = (id, text) => {
    const node = $(id);
    if (node) node.textContent = text;
  };
  put("look-dim-val", `${Math.round(look.dim * 100)}%`);
  put("look-blur-val", `${look.blur}px`);
  put("look-panel-val", `${Math.round(look.panelAlpha * 100)}%`);
  put("look-card-val", `${Math.round(look.cardAlpha * 100)}%`);
  put("look-radius-val", `${look.radius}px`);
  put("tint-hue-val", `${Math.round(look.hue)}°`);
  put("tint-sat-val", `${Math.round(look.sat)}%`);
}

function setLook(patch) {
  look = { ...look, ...patch };
  saveLook();
  applyLook();
  renderLook();
}

function saveTheme(next) {
  try {
    localStorage.setItem(WALL_KEY, JSON.stringify(next));
  } catch (error) {
    // Storage can be full or blocked; the theme still applies for this session.
  }
}

function loadTheme() {
  let saved = null;
  try {
    saved = JSON.parse(localStorage.getItem(WALL_KEY) || "null");
  } catch (error) {
    saved = null;
  }
  if (saved && typeof saved.wall === "string" && Number.isFinite(saved.hue)) {
    const legacyY = { top: 0, center: 0.5, bottom: 1 }[saved.pos];
    applyTheme({
      id: saved.id || "custom",
      wall: saved.wall,
      hue: saved.hue,
      sat: Number.isFinite(saved.sat) ? saved.sat : 9,
      fx: saved.fx ?? 0.5,
      fy: saved.fy ?? legacyY ?? 0.5,
      scale: clampScale(saved.scale),
    });
    return;
  }
  applyTheme(WALLS[0]);
}

function renderWallEdit() {
  const edit = $("wall-edit");
  // The controls only make sense for a picture the user chose, not a gradient.
  if (edit) edit.hidden = theme.id !== "custom";
}

function renderWalls() {
  const row = $("wall-row");
  if (!row) return;
  row.querySelectorAll("[data-wall]").forEach((tile) => {
    const preset = WALLS.find((item) => item.id === tile.dataset.wall);
    // Only the image, never the `background` shorthand: the shorthand would
    // reset `cover` and the tile would show the top-left corner of the photo.
    if (preset) tile.style.backgroundImage = preset.wall;
    const active = theme.id === tile.dataset.wall;
    tile.classList.toggle("on", active);
    tile.setAttribute("aria-checked", String(active));
  });
  const custom = $("wall-pick");
  if (!custom) return;
  const active = theme.id === "custom";
  custom.classList.toggle("on", active);
  custom.style.backgroundImage = active ? wallWithToken(theme.wall) : "";
  renderWallEdit();
}

let wallRevision = 0;
let wallWrites = Promise.resolve();

function chooseWall(id) {
  const preset = WALLS.find((item) => item.id === id);
  if (!preset) return;
  wallRevision += 1;
  applyTheme(preset);
  saveTheme(preset);
  renderWalls();
}

function loadImage(url) {
  return new Promise((resolve, reject) => {
    const image = new Image();
    image.onload = () => resolve(image);
    image.onerror = () => reject(new Error("could not load the image"));
    image.src = url;
  });
}

function rgbToHsl(red, green, blue) {
  const r = red / 255;
  const g = green / 255;
  const b = blue / 255;
  const max = Math.max(r, g, b);
  const min = Math.min(r, g, b);
  const lightness = (max + min) / 2;
  const delta = max - min;
  if (delta === 0) return [0, 0, lightness];
  const saturation = delta / (1 - Math.abs(2 * lightness - 1));
  let hue;
  if (max === r) hue = ((g - b) / delta) % 6;
  else if (max === g) hue = (b - r) / delta + 2;
  else hue = (r - g) / delta + 4;
  return [(hue * 60 + 360) % 360, saturation, lightness];
}

/* One hue for the whole window, taken from the picture itself: each pixel
   votes weighted by saturation and midness, votes averaged as angles. */
function hueOfImage(image) {
  const canvas = document.createElement("canvas");
  canvas.width = 32;
  canvas.height = 32;
  const context = canvas.getContext("2d", { willReadFrequently: true });
  if (!context) return null;
  context.drawImage(image, 0, 0, 32, 32);
  let data;
  try {
    data = context.getImageData(0, 0, 32, 32).data;
  } catch (error) {
    return null; // a tainted canvas; the default palette is fine
  }
  let x = 0;
  let y = 0;
  let weight = 0;
  for (let index = 0; index < data.length; index += 4) {
    const [hue, saturation, lightness] = rgbToHsl(data[index], data[index + 1], data[index + 2]);
    const vote = saturation * (1 - Math.abs(2 * lightness - 1));
    if (vote <= 0.02) continue;
    const angle = (hue * Math.PI) / 180;
    x += Math.cos(angle) * vote;
    y += Math.sin(angle) * vote;
    weight += vote;
  }
  if (weight < 0.6) return null;
  const degrees = ((Math.atan2(y, x) * 180) / Math.PI + 360) % 360;
  return Math.round(degrees * 10) / 10;
}

function readAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error || new Error("read failed"));
    reader.readAsDataURL(file);
  });
}

async function useWallFile(file) {
  if (!file) return;
  if (file.size > WALL_MAX_MB * 1048576) {
    toast(t("settings.wallTooBig", { mb: WALL_MAX_MB }));
    return;
  }
  const revision = ++wallRevision;
  try {
    const data = await readAsDataUrl(file);
    if (revision !== wallRevision) return;
    // The backend stores one custom image. Serialize writes so that a slower
    // earlier POST cannot overwrite a newer selection on disk.
    const queued = wallWrites.catch(() => {}).then(() => {
      if (revision !== wallRevision) return null;
      return api("/api/background", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ data }),
      });
    });
    wallWrites = queued;
    const saved = await queued;
    if (!saved || revision !== wallRevision) return;
    let hue = DEFAULT_HUE;
    try {
      hue = hueOfImage(await loadImage(tokenUrl(saved.url))) ?? DEFAULT_HUE;
    } catch (error) {
      hue = DEFAULT_HUE; // the picture is fine, only the measuring failed
    }
    if (revision !== wallRevision) return;
    const next = { id: "custom", wall: `url("${saved.url}")`, hue, sat: 9, fx: 0.5, fy: 0.5, scale: 1 };
    applyTheme(next);
    saveTheme(next);
    renderWalls();
    toast(t("settings.wallSaved"));
  } catch (error) {
    if (revision === wallRevision) toast(t("settings.wallFailed", { error: error.message }));
  }
}

/* ------------------------------------------------------------ wall editor */

const editor = {
  open: false,
  image: null,
  url: null,
  revision: 0,
};

function wallImageUrl() {
  const match = theme.wall.match(/^url\("(.*)"\)$/);
  return match ? tokenUrl(match[1]) : null;
}

async function openWallEditor() {
  if (theme.id !== "custom") return;
  const url = wallImageUrl();
  if (!url) return;
  const revision = ++editor.revision;
  editor.open = true;
  const dialog = $("wall-editor");
  const wasHidden = dialog.hidden;
  if (wasHidden) dialog._returnFocus = document.activeElement;
  dialog.hidden = false;
  dialog.classList.add("open");
  if (wasHidden) $("wall-editor-close")?.focus?.();
  syncWallZoom();
  if (editor.url === url && editor.image) return;
  editor.url = url;
  editor.image = null;
  try {
    const image = await loadImage(url);
    if (editor.open && revision === editor.revision && editor.url === url) editor.image = image;
  } catch (error) {
    if (revision === editor.revision) editor.image = null;
  }
}

function closeWallEditor() {
  editor.revision += 1;
  editor.open = false;
  const dialog = $("wall-editor");
  const restore = dialog.contains?.(document.activeElement);
  dialog.classList.remove("open");
  dialog.hidden = true;
  const previous = dialog._returnFocus;
  dialog._returnFocus = null;
  if (restore && previous?.isConnected) previous.focus();
}

function syncWallZoom() {
  $("wall-zoom").value = String(clampScale(theme.scale));
}

function editWall(next) {
  applyTheme({ ...theme, ...next });
  saveTheme(theme);
  renderWalls();
}

function stageCover(stage, image) {
  const factor = Math.max(stage.clientWidth / image.naturalWidth,
                          stage.clientHeight / image.naturalHeight);
  return {
    width: image.naturalWidth * factor,
    height: image.naturalHeight * factor,
  };
}

function setWallFocus(fx, fy) {
  editWall({ fx: clamp01(fx), fy: clamp01(fy) });
}

function resetWallFrame() {
  editWall({ fx: 0.5, fy: 0.5, scale: 1 });
  syncWallZoom();
}


/* --------------------------------------------------------------- settings */

let auditRevision = 0;

function setSettings(open) {
  const dialog = $("settings");
  const wasHidden = dialog.hidden;
  const restore = !open && dialog.contains?.(document.activeElement);
  if (open && wasHidden) dialog._returnFocus = document.activeElement;
  dialog.hidden = !open;
  dialog.classList.toggle("open", Boolean(open));
  if (open) {
    if (wasHidden) $("settings-close")?.focus?.();
    loadStats();
    loadAbout();
    loadCompareAvailability();
    renderTelemetryBadge();
    renderPortableBadge();
    loadExclusions();
  } else {
    auditRevision += 1;
    const previous = dialog._returnFocus;
    dialog._returnFocus = null;
    if (restore && previous?.isConnected) previous.focus();
  }
}

async function loadAbout() {
  const revision = ++auditRevision;
  try {
    // Both panels describe the same index snapshot; do not query audit twice.
    const audit = await api("/api/audit");
    if (revision !== auditRevision) return;
    renderAuditBreakdown(audit);
    const dl = $("about");
    const label = (key) => t(key);
    dl.innerHTML = `
      <dt>${esc(label("audit.path"))}</dt><dd>${esc(audit.db)}</dd>
      <dt>${esc(label("audit.size"))}</dt><dd>${fmtSize(audit.total_bytes)}</dd>
      <dt>${esc(label("audit.files"))}</dt><dd>${audit.files}</dd>
      <dt>${esc(label("audit.chunks"))}</dt><dd>${audit.chunks}</dd>
      <dt>${esc(label("audit.images"))}</dt><dd>${audit.images}</dd>
      <dt>${esc(label("audit.vectors"))}</dt><dd>${audit.vectors}</dd>
      <dt>${esc(label("audit.pins"))}</dt><dd>${audit.personal.pins}</dd>
      <dt>${esc(label("audit.saved"))}</dt><dd>${audit.personal.saved}</dd>
      <dt>${esc(label("audit.aliases"))}</dt><dd>${audit.personal.aliases}</dd>
      <dt>${esc(label("audit.tags"))}</dt><dd>${audit.personal.tags}</dd>
      <dt>${esc(label("audit.collections"))}</dt><dd>${audit.personal.collections}</dd>
      <dt>${esc(label("audit.privacy"))}</dt><dd>${audit.sensitive.enabled
        ? t("audit.privacyOn", { n: audit.sensitive.count })
        : t("panel.off")}</dd>
      <dt>${esc(label("audit.encrypted"))}</dt><dd>${audit.encrypted ? t("audit.yes") : t("audit.no")}</dd>`;
  } catch (error) {
    if (revision !== auditRevision) return;
    // Keep the last confirmed About values, and report a current audit failure.
    const host = $("audit-breakdown");
    if (host) host.innerHTML = `<p class="settings-note">${esc(error.message)}</p>`;
  }
}

function paintLang() {
  document.querySelectorAll("[data-lang]").forEach((button) => {
    const active = button.dataset.lang === LANG;
    button.classList.toggle("on", active);
    // These buttons carry role=radio, so the checked state must be exposed too.
    button.setAttribute("aria-checked", String(active));
  });
}


/* --------------------------------------------------------------- privacy */

const PRIVACY_KEY = "privacy.";

function renderPrivacy(privacy) {
  const catalog = privacy.categories || [];
  const host = $("privacy-filters-list");
  const signature = catalog.map((item) => item.id).join(",");
  if (host.dataset.signature !== signature) {
    host.innerHTML = catalog.map((item) => `
      <label class="stat-row">
        <span>${esc(t(PRIVACY_KEY + item.id))}</span>
        <input type="checkbox" data-privacy="${esc(item.id)}">
      </label>`).join("");
    host.dataset.signature = signature;
  }
  for (const box of host.querySelectorAll("[data-privacy]")) {
    const item = catalog.find((entry) => entry.id === box.dataset.privacy);
    box.checked = Boolean(item && item.enabled);
    box.disabled = !privacy.enabled;
  }
  $("privacy-enabled").checked = Boolean(privacy.enabled);
  $("p-enabled").textContent = privacy.enabled ? t("panel.on") : t("panel.off");
  $("p-count").textContent = privacy.count ?? 0;
  $("purge-btn").disabled = !privacy.count;
  const chosen = catalog.filter((item) => item.enabled).length;
  $("privacy-summary").textContent = !privacy.enabled
    ? t("panel.privacyOff")
    : chosen === catalog.length
      ? t("panel.privacyAll")
      : t("panel.privacySome", { n: chosen, total: catalog.length });
}

async function refreshPrivacy() {
  const privacy = await api("/api/privacy").catch(() => null);
  if (privacy) renderPrivacy(privacy);
  return privacy;
}

async function savePrivacy(patch) {
  try {
    const privacy = await api("/api/privacy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    renderPrivacy(privacy);
    toast(t("toast.privacySaved"));
  } catch (error) {
    toast(t("toast.failed", { error: error.message }));
  }
}

/* ------------------------------------------------------------------ seal */

function renderSeal(seal) {
  state.seal = seal;
  $("seal-state").textContent = seal.sealed ? t("panel.sealed") : t("panel.notSealed");
  const button = $("seal-btn");
  button.textContent = seal.sealed ? t("panel.unsealBtn") : t("panel.sealBtn");
  button.disabled = Boolean(seal.working);
  const progress = $("seal-progress");
  if (seal.working) {
    progress.hidden = false;
    const total = seal.total || 1;
    const percent = Math.min(99, Math.round(((seal.done || 0) / total) * 100));
    $("seal-progress-fill").style.width = `${percent}%`;
    const rawStage = String(seal.stage || "");
    // The server sends lowercase "seal"/"unseal"; only the first letter needs
    // capitalising to reach panel.sealStageSeal / panel.sealStageUnseal.
    const stageKey = "panel.sealStage" + rawStage.charAt(0).toUpperCase() + rawStage.slice(1);
    const stage = t(stageKey) !== stageKey ? t(stageKey) : seal.stage || "";
    $("seal-progress-label").textContent = `${stage} · ${percent}%`;
    $("seal-warn").hidden = true;
  } else {
    progress.hidden = true;
    $("seal-progress-fill").style.width = "0";
    if (seal.error) {
      $("seal-warn").hidden = false;
      $("seal-warn").textContent = seal.error;
    } else {
      $("seal-warn").hidden = !seal.sealed;
      if (seal.sealed) $("seal-warn").textContent = t("panel.sealWarn");
    }
  }
}

async function pollSeal() {
  for (;;) {
    try {
      const seal = await api("/api/seal");
      renderSeal(seal);
      $("seal-btn").disabled = false;
      if (!seal.working) break;
    } catch (error) {
      $("seal-btn").disabled = false;
      return;
    }
    await sleep(400);
  }
  loadStats();
}
