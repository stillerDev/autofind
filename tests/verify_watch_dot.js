// Browser check: the status dot mirrors the real watch mode.
const { chromium } = require("playwright-core");

(async () => {
  const browser = await chromium.launch({
    executablePath: "C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe",
    headless: true,
  });
  const page = await browser.newPage({ viewport: { width: 1180, height: 760 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push("pageerror: " + e.message));
  page.on("console", (m) => { if (m.type() === "error") errors.push("console: " + m.text()); });

  // Remember the original watch state so the user's app is untouched.
  const original = await page.request.get("http://127.0.0.1:9099/api/watch").then((r) => r.json());
  console.log("original watch:", JSON.stringify({ running: original.running, idle_only: original.idle_only }));

  await page.goto("http://127.0.0.1:9099/minimal.html", { waitUntil: "networkidle" });
  await page.evaluate(() => localStorage.setItem("autofind.minimal.onboarded", "1"));
  await page.reload({ waitUntil: "networkidle" });

  const on = await page.evaluate(() => {
    const dot = document.getElementById("watch-dot");
    return { off: dot.classList.contains("off"), title: dot.title,
             animation: getComputedStyle(dot).animationName };
  });
  console.log("dot with watch on:", JSON.stringify(on));

  // Turn watching off, reload, the dot must go dim.
  await page.request.post("http://127.0.0.1:9099/api/watch", {
    data: { enabled: false, roots: original.roots || [], idle_only: original.idle_only !== false, allow_remote: false },
  });
  await page.reload({ waitUntil: "networkidle" });
  const off = await page.evaluate(() => {
    const dot = document.getElementById("watch-dot");
    return { off: dot.classList.contains("off"), title: dot.title,
             animation: getComputedStyle(dot).animationName };
  });
  console.log("dot with watch off:", JSON.stringify(off));
  await page.screenshot({ path: "tests/real_watch_dot_off.png" });

  // Restore the original state.
  await page.request.post("http://127.0.0.1:9099/api/watch", {
    data: { enabled: Boolean(original.running), roots: original.roots || [],
            idle_only: original.idle_only !== false, allow_remote: false },
  });
  await page.reload({ waitUntil: "networkidle" });
  const restored = await page.evaluate(() => document.getElementById("watch-dot").classList.contains("off"));
  console.log("restored, dot dim again:", restored === !original.running);
  await page.screenshot({ path: "tests/real_watch_dot.png" });

  console.log("page errors:", errors.length ? errors : "none");
  await browser.close();
})();
