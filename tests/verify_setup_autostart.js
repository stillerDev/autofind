// Browser check: the setup screen autostart toggle reads and writes /api/autostart.
const { chromium } = require("playwright-core");
const { BASE_URL, browserOptions } = require("./browser_env");

(async () => {
  const browser = await chromium.launch(browserOptions());
  const page = await browser.newPage({ viewport: { width: 1180, height: 760 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });

  await page.goto(`${BASE_URL}/minimal.html`, { waitUntil: "networkidle" });
  await page.evaluate(() => {
    localStorage.removeItem("autofind.minimal.onboarded");
    localStorage.removeItem("autofind.lang");
  });
  await page.reload({ waitUntil: "networkidle" });

  const state = await page.evaluate(() => {
    const box = document.getElementById("setup-autostart");
    const row = box.closest(".set-row").getBoundingClientRect();
    const page_ = document.querySelector("#setup-screen .setup-page").getBoundingClientRect();
    return {
      checked: box.checked, disabled: box.disabled, title: box.title,
      rowFillsPage: Math.abs(row.left - page_.left) < 2 && Math.abs(row.right - page_.right) < 2,
      labelText: box.closest(".set-row").querySelector("span span").textContent,
      noteText: box.closest(".set-row").querySelector("small").textContent,
    };
  });
  console.log("initial:", JSON.stringify(state));
  const original = await page.evaluate(() => window.api("/api/autostart"));
  if (state.checked !== Boolean(original.enabled)) {
    throw new Error("setup autostart control did not reflect /api/autostart");
  }

  try {
    const wanted = !state.checked;
    await page.evaluate((w) => {
      const box = document.getElementById("setup-autostart");
      box.checked = w;
      box.dispatchEvent(new Event("change", { bubbles: true }));
    }, wanted);
    await page.waitForTimeout(400);
    const afterSet = await page.evaluate(async () => {
      const api = await window.api("/api/autostart");
      return { apiEnabled: api.enabled, box: document.getElementById("setup-autostart").checked };
    });
    console.log("after toggle:", JSON.stringify(afterSet));
    if (afterSet.apiEnabled !== wanted || afterSet.box !== wanted) {
      throw new Error("autostart UI and /api/autostart did not agree after toggle");
    }
  } finally {
    // Restore the original state even when the check throws.
    await page.evaluate((w) => {
      const box = document.getElementById("setup-autostart");
      box.checked = w;
      box.dispatchEvent(new Event("change", { bubbles: true }));
    }, state.checked);
    await page.waitForTimeout(400);
    const restored = await page.evaluate(async () =>
      (await window.api("/api/autostart")).enabled);
    console.log("restored to:", restored);
    if (restored !== Boolean(original.enabled)) {
      throw new Error("autostart setting was not restored after browser check");
    }
  }

  await page.screenshot({ path: "tests/real_setup_autostart.png" });
  console.log("page errors:", errors.length ? errors : "none");
  await browser.close();
  if (errors.length) throw new Error(errors.join("\n"));
})();
