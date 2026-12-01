// Browser check: quick filter chips over the minimal grid.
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

  await page.goto("http://127.0.0.1:9099/minimal.html", { waitUntil: "networkidle" });
  await page.evaluate(() => localStorage.setItem("autofind.minimal.onboarded", "1"));
  await page.reload({ waitUntil: "networkidle" });

  const chips = await page.evaluate(() =>
    [...document.querySelectorAll("#grid-filters .chip")].map((c) => ({
      label: c.textContent.trim(), on: c.classList.contains("on"),
      filter: c.dataset.filter || "(all)", sort: c.id === "sort-order",
    })));
  console.log("chips:", JSON.stringify(chips));

  // Grid without filter: everything shows.
  const kindsAll = await page.evaluate(() =>
    [...document.querySelectorAll("#grid > *")].length);
  console.log("all cards:", kindsAll);

  await page.click('[data-filter="docs"]');
  await page.waitForTimeout(300);
  const docsState = await page.evaluate(() => ({
    cards: document.querySelectorAll("#grid > *").length,
    kinds: [...new Set([...document.querySelectorAll("#grid > *")].map((c) => c.dataset.kind || "?"))],
    lastUrl: null,
  }));
  console.log("docs filter:", JSON.stringify(docsState));

  await page.click('[data-filter="image"]');
  await page.waitForTimeout(300);
  const imgState = await page.evaluate(() => ({
    cards: document.querySelectorAll("#grid > *").length,
  }));
  console.log("image filter:", JSON.stringify(imgState));

  await page.click('[data-filter="screenshot"]');
  await page.waitForTimeout(300);
  const shotState = await page.evaluate(() => ({
    cards: document.querySelectorAll("#grid > *").length,
    names: [...document.querySelectorAll("#grid > *")].slice(0, 4).map((c) => c.textContent.slice(0, 40)),
  }));
  console.log("screenshot filter:", JSON.stringify(shotState));

  await page.click('[data-filter=""]');
  await page.waitForTimeout(300);
  await page.click("#sort-order");
  await page.waitForTimeout(300);
  const sortState = await page.evaluate(() => ({
    label: document.getElementById("sort-order").textContent,
    firstCardTime: document.querySelector("#grid > *") ? document.querySelector("#grid > *").textContent.slice(0, 50) : null,
  }));
  console.log("after sort flip:", JSON.stringify(sortState));
  await page.screenshot({ path: "tests/real_grid_filters.png" });

  // Language switch keeps the chips translated (RU default here).
  console.log("page errors:", errors.length ? errors : "none");
  await browser.close();
})();
