// Browser check: the status dot mirrors the real watch mode.
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { chromium } = require("playwright-core");
const { BASE_URL, browserOptions } = require("./browser_env");

(async () => {
  const watchRoot = fs.mkdtempSync(path.join(os.tmpdir(), "autofind-watch-dot-"));
  const browser = await chromium.launch(browserOptions());
  const page = await browser.newPage({ viewport: { width: 1180, height: 760 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });
  let original = null;

  const setWatch = (data) => page.evaluate((payload) => window.api("/api/watch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  }), data);

  try {
    // Keep onboarding and watch checks independent. This endpoint is read-only
    // and avoids changing the backend's first-run settings.
    await page.addInitScript(() => localStorage.setItem("autofind.minimal.onboarded", "1"));
    await page.route("**/api/onboarding", (route) => route.fulfill({
      status: 200,
      contentType: "application/json",
      body: JSON.stringify({ first_run: false }),
    }));
    await page.goto(`${BASE_URL}/minimal.html`, { waitUntil: "networkidle" });
    original = await page.evaluate(() => window.api("/api/watch"));
    console.log("original watch:", JSON.stringify({ running: original.running, idle_only: original.idle_only }));

    const watchPayload = {
      enabled: true,
      roots: [watchRoot],
      idle_only: original.idle_only !== false,
      allow_remote: Boolean(original.allow_remote),
    };
    const started = await setWatch(watchPayload);
    if (!started.running) throw new Error("temporary watch root did not start");
    await page.reload({ waitUntil: "networkidle" });
    const on = await page.evaluate(() => {
      const dot = document.getElementById("watch-dot");
      return { off: dot.classList.contains("off"), title: dot.title,
               animation: getComputedStyle(dot).animationName };
    });
    console.log("dot with watch on:", JSON.stringify(on));
    if (on.off) throw new Error("watch status dot stayed off while watcher was running");

    await setWatch({ ...watchPayload, enabled: false });
    await page.reload({ waitUntil: "networkidle" });
    const off = await page.evaluate(() => {
      const dot = document.getElementById("watch-dot");
      return { off: dot.classList.contains("off"), title: dot.title,
               animation: getComputedStyle(dot).animationName };
    });
    console.log("dot with watch off:", JSON.stringify(off));
    if (!off.off) throw new Error("watch status dot stayed on after watcher stopped");
    await page.screenshot({ path: "tests/real_watch_dot_off.png" });
  } finally {
    try {
      if (original) {
        const restoredState = await setWatch({
          enabled: Boolean(original.running),
          roots: original.roots || [],
          idle_only: original.idle_only !== false,
          allow_remote: Boolean(original.allow_remote),
        });
        if (Boolean(restoredState.running) !== Boolean(original.running)) {
          throw new Error("original watch state was not restored");
        }
        await page.reload({ waitUntil: "networkidle" });
        const restored = await page.evaluate(() => document.getElementById("watch-dot").classList.contains("off"));
        console.log("restored, dot dim again:", restored === !original.running);
        await page.screenshot({ path: "tests/real_watch_dot.png" });
        if (restored !== !original.running) throw new Error("watch dot did not reflect the restored state");
      }
      console.log("page errors:", errors.length ? errors : "none");
      if (errors.length) throw new Error(errors.join("\n"));
    } finally {
      await browser.close();
      fs.rmSync(watchRoot, { recursive: true, force: true });
    }
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
