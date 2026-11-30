// Browser check: language chips on the setup screen switch all text live.
const path = require("path");
const { chromium } = require("playwright-core");

const msedge = "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe";

(async () => {
  const browser = await chromium.launch({ executablePath: msedge, headless: true });
  const page = await browser.newPage({ viewport: { width: 1180, height: 760 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });

  await page.goto("http://127.0.0.1:9099/minimal.html", { waitUntil: "networkidle" });
  // Fresh visitor: force the setup screen by clearing the onboarding flag.
  await page.evaluate(() => localStorage.removeItem("autofind.minimal.onboarded"));
  await page.reload({ waitUntil: "networkidle" });

  const setupVisible = await page.evaluate(() =>
    !document.getElementById("setup-screen").hidden);
  console.log("setup screen shown on first run:", setupVisible);
  await page.screenshot({ path: "tests/real_setup_lang.png" });

  const chips = await page.evaluate(() =>
    [...document.querySelectorAll("#setup-lang [data-lang]")].map((c) => ({
      lang: c.dataset.lang, label: c.textContent.trim(),
      on: c.classList.contains("on"), checked: c.getAttribute("aria-checked"),
    })));
  console.log("chips:", JSON.stringify(chips));

  const titleBefore = await page.evaluate(() =>
    document.querySelector('#setup-screen [data-i18n="setup.title"]').textContent);
  console.log("title before (ru):", titleBefore);

  await page.click('#setup-lang [data-lang="en"]');
  const titleEn = await page.evaluate(() =>
    document.querySelector('#setup-screen [data-i18n="setup.title"]').textContent);
  const stored = await page.evaluate(() => localStorage.getItem("autofind.lang"));
  const enOn = await page.evaluate(() =>
    document.querySelector('#setup-lang [data-lang="en"]').classList.contains("on"));
  console.log("title after EN:", titleEn, "| stored lang:", stored, "| en chip on:", enOn);

  await page.click('#setup-lang [data-lang="zh"]');
  const titleZh = await page.evaluate(() =>
    document.querySelector('#setup-screen [data-i18n="setup.title"]').textContent);
  const skipZh = await page.evaluate(() =>
    document.getElementById("setup-skip").textContent);
  console.log("title after ZH:", titleZh, "| skip:", skipZh);

  // Persistence: reload keeps the chosen language and the active chip.
  await page.reload({ waitUntil: "networkidle" });
  const titleAfterReload = await page.evaluate(() =>
    document.querySelector('#setup-screen [data-i18n="setup.title"]').textContent);
  const zhStillOn = await page.evaluate(() =>
    document.querySelector('#setup-lang [data-lang="zh"]').classList.contains("on"));
  console.log("title after reload:", titleAfterReload, "| zh chip still on:", zhStillOn);

  // Restore ru and re-set the onboarding flag so the state stays clean.
  await page.evaluate(() => localStorage.removeItem("autofind.lang"));
  await page.reload({ waitUntil: "networkidle" });
  await page.evaluate(() => localStorage.setItem("autofind.minimal.onboarded", "1"));

  console.log("page errors:", errors.length ? errors : "none");
  await browser.close();
})();
