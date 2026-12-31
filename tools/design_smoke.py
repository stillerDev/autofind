"""Native loopback UI visual smoke using a disposable synthetic index.
Never indexes user files or opens a real program on the test PC.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import pathlib
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from PIL import Image, ImageDraw
from playwright.sync_api import expect, sync_playwright


def prepare(root, repo):
    root.mkdir()
    # Existing app art and three original geometric QA fixtures; none are user images.
    photo = Image.open(repo / "web" / "fon.jpg").convert("RGB")
    photo.thumbnail((660, 440))
    photo.save(root / "Forest-study.jpg", quality=90)
    for _i, (name, palette) in enumerate(
        (
            ("Coastal geometry.png", ("#1e2d3e", "#8ba6ba", "#a9a69b")),
            ("Earth tones.png", ("#382724", "#a66e44", "#dbb992")),
            ("Night streets.png", ("#151923", "#4c6a9c", "#a9c2de")),
            ("Screenshot 2026-12-30.png", ("#20222b", "#586e95", "#9aa9bc")),
        )
    ):
        w, h = 620, 420
        im = Image.new("RGB", (w, h), palette[0])
        draw = ImageDraw.Draw(im)
        for j in range(5):
            x = 25 + j * 126
            draw.polygon(
                [(x, h), (x + 80, h), (x + 160, 90 + j * 25), (x + 75, 110 + j * 18)],
                fill=palette[1 if j % 2 else 2],
            )
        draw.ellipse((w - 170, 35, w - 65, 140), fill=palette[1])
        im.save(root / name)
    alpha = Image.new("RGBA", (480, 300), (0, 0, 0, 0))
    draw = ImageDraw.Draw(alpha)
    draw.rounded_rectangle((24, 30, 456, 270), 45, fill=(62, 207, 142, 180))
    draw.ellipse((145, 55, 335, 245), fill=(168, 201, 248, 255))
    alpha.save(root / "Transparent-tile.png")
    files = {
        "invoice-december.txt": "invoice data for synthetic project " * 24,
        "Roadmap-2027.md": "# Planning\nMilestone for AutoFind local search\n" * 20,
        "search_engine.py": "def search(query):\n    return query.strip()\n" * 8,
        "profile-config.json": '{"theme":"dark","mode":"minimal"}',
        "архитектура-проекта.txt": "Архитектура поиска и документация. " * 20,
        "release-notes.md": "Version notes and architecture changes " * 20,
        "working-results.csv": "name,score\ninvoice,40\nreport,30\n",
        "library-readme.txt": "Local image collection and file catalogue. " * 10,
        "very-long-document-filename-to-check-truncation-and-focus.txt": "Long name test " * 30,
        "archive.zip": "synthetic name-only artifact",
        "chapter-brief.md": "Project summary and notes. " * 40,
    }
    for name, value in files.items():
        (root / name).write_text(value, encoding="utf-8")
    # Give fixtures distinct mtimes, with a varied current-view first row.
    preferred = [
        "Forest-study.jpg",
        "invoice-december.txt",
        "Coastal geometry.png",
        "search_engine.py",
        "Earth tones.png",
        "Roadmap-2027.md",
        "Night streets.png",
        "profile-config.json",
        "Screenshot 2026-12-30.png",
        "архитектура-проекта.txt",
        "release-notes.md",
        "working-results.csv",
    ]
    order = preferred + [p.name for p in root.iterdir() if p.name not in preferred]
    now = time.time()
    for pos, name in enumerate(order):
        os.utime(root / name, (now - pos * 120, now - pos * 120))


@contextlib.contextmanager
def serve(repo, corpus, profile):
    profile.mkdir()
    (profile / "onboarding.json").write_text('{"done":true}', encoding="utf8")
    env = dict(
        os.environ,
        AUTOFIND_HOME=str(profile),
        PYTHONPATH=str(repo),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
        AUTOFIND_NATIVE_HASHING="1",
    )
    index = subprocess.run(
        [
            sys.executable,
            "run.py",
            "index",
            "--workers",
            "1",
            "--no-ocr",
            "--embedder",
            "hashing",
            str(corpus),
        ],
        cwd=repo,
        env=env,
        capture_output=True,
        encoding="utf8",
        timeout=120,
    )
    if index.returncode:
        raise RuntimeError(index.stdout + index.stderr)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    with (profile / "smoke.log").open("wb") as log:
        proc = subprocess.Popen(
            [sys.executable, "run.py", "--no-browser", "--port", str(port)],
            cwd=repo,
            env=env,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        try:
            for _ in range(160):
                try:
                    with urllib.request.urlopen(url + "/api/ready", timeout=1) as resp:
                        if json.load(resp).get("ready"):
                            break
                except (OSError, ValueError):
                    pass
                time.sleep(0.15)
            else:
                raise RuntimeError("server not ready")
            yield url
        finally:
            proc.terminate()
            proc.wait(timeout=20)


def browser_check(browser, url, out, label, verify):
    context = browser.new_context(
        viewport={"width": 900, "height": 710}, locale="ru-RU", reduced_motion="reduce"
    )
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    context.add_init_script("""localStorage.setItem('autofind.minimal.onboarded','1');
    localStorage.setItem('autofind.minimal.lang','ru');
    localStorage.setItem('autofind.minimal.theme','dark');
    localStorage.setItem('autofind.minimal.menuStyle','minimal');""")
    # Only action endpoints that would launch a desktop program are intercepted.
    opened = []

    def intercept(route):
        opened.append(route.request.url.rsplit("/", 1)[-1])
        route.fulfill(status=200, content_type="application/json", body='{"ok":true}')

    for action in ("open", "reveal"):
        page.route("**/api/" + action, intercept)
    page.goto(url + "/minimal.html", wait_until="domcontentloaded")
    page.locator("#grid .card").first.wait_for()
    page.wait_for_timeout(600)
    page.screenshot(path=str(out / f"{label}-900.png"))
    metrics = page.evaluate("""() => ({
      cards:document.querySelectorAll('#grid .card').length,
      photos:[...document.querySelectorAll('.tile-image')].filter(e=>e.complete&&e.naturalWidth>0).length,
      theme:document.documentElement.dataset.theme,
      bodyWidth:document.body.scrollWidth, viewport:innerWidth,
      horizontalOverflow:document.querySelector('.content').scrollWidth>document.querySelector('.content').clientWidth,
      gridCols:getComputedStyle(document.querySelector('.grid')).gridTemplateColumns
    })""")
    if verify:
        assert metrics["cards"] >= 12 and metrics["photos"] >= 3, metrics
        assert not metrics["horizontalOverflow"], metrics
        page.locator("#grid .card").first.click()
        page.wait_for_timeout(100)
        assert opened and opened[-1] == "open", opened
        assert page.locator("#grid .card[aria-selected=true]").count() == 1
        page.locator('#grid-filters [data-filter="image"]').click()
        expect(page.locator("#grid .card")).to_have_count(6)
        page.screenshot(path=str(out / f"{label}-images.png"))
        page.locator("#grid .card", has_text="Transparent-tile.png").hover()
        expect(page.locator("#hover-preview")).to_be_visible(timeout=5000)
        expect(page.locator("#hover-preview .hv-thumb")).to_be_visible(timeout=5000)
        page.locator("#hover-preview .hv-thumb").evaluate(
            "(img) => img.complete && img.naturalWidth > 0"
        )
        page.wait_for_timeout(350)
        assert page.locator("#hover-preview .hv-thumb").evaluate(
            "(img) => img.complete && img.naturalWidth > 0"
        )
        page.screenshot(path=str(out / f"{label}-hover-image.png"))
        page.locator("#q").hover()
        expect(page.locator("#hover-preview")).to_be_hidden()
        page.locator('#grid-filters [data-filter="docs"]').click()
        expect(page.locator("#grid .card.tile-kind-image")).to_have_count(0)
        page.locator("#grid .card", has_text="invoice-december.txt").hover()
        expect(page.locator("#hover-preview .hv-text")).to_contain_text(
            "invoice data", timeout=5000
        )
        page.screenshot(path=str(out / f"{label}-hover-text.png"))
        page.locator("#q").hover()
        expect(page.locator("#hover-preview")).to_be_hidden()
        page.locator('#grid-filters [data-filter=""]').click()
        page.locator("#q").fill("invoice")
        page.locator("#q").press("Enter")
        expect(page.locator("#grid .name").first).to_contain_text("invoice")
        page.screenshot(path=str(out / f"{label}-search.png"))
        page.locator("#clear").click()
        expect(page.locator("#grid .card").nth(11)).to_be_visible()
        page.set_viewport_size({"width": 390, "height": 740})
        page.wait_for_timeout(220)
        narrow = page.evaluate("""() => ({client:document.querySelector('.content').clientWidth,
           width:document.querySelector('.content').scrollWidth, cards:document.querySelectorAll('.card').length})""")
        assert narrow["width"] <= narrow["client"] + 1, narrow
        page.screenshot(path=str(out / f"{label}-390.png"))
        page.set_viewport_size({"width": 1180, "height": 760})
        page.screenshot(path=str(out / f"{label}-1180.png"))
        metrics["narrow"] = narrow
    metrics["pageerrors"] = errors
    assert not errors, errors
    context.close()
    return metrics


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", type=pathlib.Path, required=True)
    parser.add_argument("--candidate", type=pathlib.Path, required=True)
    parser.add_argument("--out", type=pathlib.Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="af-design-smoke-") as temp, sync_playwright() as pw:
        temp = pathlib.Path(temp)
        corpus = temp / "fixture"
        prepare(corpus, args.base)
        browser = pw.chromium.launch(headless=True)
        try:
            result = {}
            for label, repo, verify in (
                ("before", args.base, False),
                ("after", args.candidate, True),
            ):
                with serve(repo, corpus, temp / label) as url:
                    result[label] = browser_check(browser, url, args.out, label, verify)
            (args.out / "design-smoke.json").write_text(
                json.dumps(result, ensure_ascii=False, indent=2), encoding="utf8"
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
        finally:
            browser.close()


if __name__ == "__main__":
    main()
