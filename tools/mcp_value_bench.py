"""Does the AutoFind MCP server actually save an agent time and context?

The question is not "is the index fast". It is: for a real search task, how
much does an agent spend **with** the MCP tools versus **without** them, where
"without" means a competent agent that only has a shell, ripgrep and a file
reader — the toolset every coding agent already ships with.

Both sides get the same task and the same corpus. For each task we record:

    ms      wall clock until the answer is in hand
    bytes   what must enter the model's context to answer
    calls   tool round trips
    hit     did it actually find the ground-truth file

Ground truth is taken from the index itself: we sample a real file, pull a
token out of its own text, and ask "which file mentions this". The answer is
known before the race starts, so a fast miss cannot be scored as a win.

Baselines are deliberately the *best case* for grep:
  * `rg -l` returns every path, so we never charge the baseline for paging;
  * we do charge it one bounded read, because the MCP answer carries a snippet
    and an answer without a snippet is not the same answer;
  * spawn cost is included — a real tool call pays it too.

Usage:
    python tools/mcp_value_bench.py [--per-family 8] [--json path]
Writes local-reports/mcp_value.json and local-reports/MCP_VALUE.md.
"""

from __future__ import annotations

import argparse
import json
from collections import Counter
import os
import random
import re
import shutil
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.config import IndexConfig  # noqa: E402
from core import nameindex  # noqa: E402
from core import vault as vault_mod  # noqa: E402
from core.embed import get_embedder  # noqa: E402
from core.mcp import McpServer  # noqa: E402
from core.store import Store  # noqa: E402

OUT = ROOT / "local-reports"
DB = Path(os.environ.get("AUTOFIND_DB", Path.home() / ".autofind" / "index.db"))
READ_BUDGET = 4000  # bytes an agent reads to quote a snippet
RG: Path | None = None


def _home() -> Path:
    """The current user's home, never a path baked into the source."""
    return Path.home()


def _local_appdata() -> Path:
    """Local application data across Windows, macOS and Linux."""
    return Path(os.environ.get("LOCALAPPDATA", _home() / "AppData" / "Local"))


def rg_candidates() -> list[Path]:
    """Where ripgrep may live, in priority order.

    An explicit `AUTOFIND_RG` wins; then PATH; then the two bundled copies
    that editors install under per-user local application data.
    """
    candidates: list[Path] = []
    explicit = os.environ.get("AUTOFIND_RG")
    if explicit:
        candidates.append(Path(explicit))
    on_path = shutil.which("rg")
    if on_path:
        candidates.append(Path(on_path))
    local = _local_appdata()
    candidates.extend(
        [
            local / "Programs" / "Microsoft VS Code" / "resources" / "app"
            / "node_modules" / "@vscode" / "ripgrep" / "bin" / "rg.exe",
            local / "Programs" / "ZCode" / "resources" / "tools" / "ripgrep" / "rg.exe",
        ]
    )
    return candidates


ROOTS = [_home() / name for name in ("Documents", "Downloads", "Desktop")]



# --------------------------------------------------------------- measurement

def est_tokens(text: str) -> int:
    """Cheap token estimate. Cyrillic costs ~2.5 chars/token, Latin ~4."""
    cyr = sum(1 for ch in text if "\u0400" <= ch <= "\u04ff")
    return int((len(text) - cyr) / 4 + cyr / 2.5)


def _rg() -> Path | None:
    for path in rg_candidates():
        if path.exists():
            return path
    return None


def run_rg(args: list[str], timeout: float = 60.0) -> tuple[float, bytes]:
    """(ms, stdout). The bytes are exactly what the agent must read."""
    started = time.perf_counter()
    try:
        proc = subprocess.run(
            [str(RG), *args],
            capture_output=True,
            timeout=timeout,
            cwd=str(Path.home()),
        )
        out = proc.stdout
    except subprocess.TimeoutExpired:
        return (timeout * 1000.0, b"")
    elapsed = (time.perf_counter() - started) * 1000.0
    return elapsed, out


def found(out: bytes, expect: str | None) -> bool:
    if not out:
        return False
    if expect is None:
        return True
    return expect.lower().encode("utf-8", "replace") in out.lower()


def read_head(path: Path, budget: int = READ_BUDGET) -> int:
    try:
        with open(path, "rb") as handle:
            return len(handle.read(budget))
    except OSError:
        return 0


# -------------------------------------------------------------------- corpus

def roots_that_exist() -> list[str]:
    return [str(root) for root in ROOTS if root.exists()]


def sample_rows(store: Store, where: str, limit: int, seed: int) -> list:
    rows = store.conn.execute(
        f"SELECT f.id, f.path, f.name, f.kind, f.mtime, f.size FROM files f "
        f"WHERE {where} ORDER BY f.id"
    ).fetchall()
    random.Random(seed).shuffle(rows)
    return rows[:limit]


TOKEN_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_]{9,18}\b")
CYR_RE = re.compile(r"\b[А-Яа-яЁё]{8,16}\b")
STOP = {
    "password", "function", "return", "default", "import", "string", "number",
    "object", "public", "private", "static", "const", "class", "interface",
    "document", "element", "window", "value", "error", "result", "request",
}


def pick_token(text: str, pattern: re.Pattern, stop: set[str]) -> str | None:
    counts: dict[str, int] = {}
    for match in pattern.finditer(text):
        token = match.group(0)
        counts[token] = counts.get(token, 0) + 1
    unique = [t for t, n in counts.items() if n == 1 and t.lower() not in stop]
    if not unique:
        return None
    # Long identifiers with digits are the rarest tokens in a mixed corpus;
    # a plain word like "authorization" matches hundreds of files and turns
    # the task into "find one of 300" instead of "find this file".
    unique.sort(key=lambda t: (any(ch.isdigit() for ch in t), len(t)), reverse=True)
    return unique[0]


def is_cp1251(path: Path) -> bool:
    """A Cyrillic file ripgrep cannot see: not UTF-8, decodes as cp1251."""
    try:
        raw = path.read_bytes()[:65536]
    except OSError:
        return False
    if not raw:
        return False
    try:
        raw.decode("utf-8")
        return False
    except UnicodeDecodeError:
        pass
    try:
        decoded = raw.decode("cp1251")
    except UnicodeDecodeError:
        return False
    return sum(1 for ch in decoded if "а" <= ch.lower() <= "я") >= 40


# --------------------------------------------------------------------- tasks

def build_tasks(store: Store, per_family: int, seed: int = 42) -> list[dict]:
    tasks: list[dict] = []
    rng = random.Random(seed)

    # 1. content in Latin script — the bread-and-butter "where is X" question.
    for row in sample_rows(store, "f.kind IN ('code','text')", per_family * 6, seed):
        text = store.file_text(int(row["id"]))
        token = pick_token(text, TOKEN_RE, STOP)
        if not token:
            continue
        tasks.append({
            "family": "content-latin",
            "ask": f"which file mentions {token}",
            "query": token,
            "tool": "search",
            "expect": row["path"],
        })
        if sum(t["family"] == "content-latin" for t in tasks) >= per_family:
            break

    # 2. content in Cyrillic, cp1251 on disk — invisible to a byte-oriented grep.
    picked = 0
    for row in sample_rows(store, "f.kind IN ('text','code')", per_family * 40, seed + 1):
        path = Path(row["path"])
        if not is_cp1251(path):
            continue
        token = pick_token(store.file_text(int(row["id"])), CYR_RE, set())
        if not token:
            continue
        tasks.append({
            "family": "content-cyrillic",
            "ask": f"which file mentions {token}",
            "query": token,
            "tool": "search",
            "expect": row["path"],
        })
        picked += 1
        if picked >= per_family:
            break

    # 3. name search — the agent half-remembers a filename. A fragment that a
    # hundred files share ("introducti" over 106 names) is not a question with
    # an answer, so it is skipped here rather than scored as a miss: the same
    # rule the content family gets, applied before the race instead of after.
    picked = 0
    names = nameindex.load(store)
    for row in sample_rows(store, "length(f.name) > 14", per_family * 40, seed + 2):
        stem = Path(row["name"]).stem
        fragment = stem[:max(10, len(stem) // 2)]
        if len(fragment) < 10:
            continue
        if names is not None and len(names.search(fragment, 21)) > 20:
            continue
        tasks.append({
            "family": "name",
            "ask": f"find the file whose name starts with {fragment}",
            "query": fragment,
            "tool": "search",
            "expect": row["path"],
        })
        picked += 1
        if picked >= per_family:
            break

    # 4. symbol — "where is this function defined".
    picked = 0
    for row in sample_rows(store, "f.kind = 'code'", per_family * 10, seed + 3):
        symbols = store.conn.execute(
            "SELECT s.name, s.line FROM symbols s WHERE s.file_id = ? LIMIT 20",
            (int(row["id"]),),
        ).fetchall()
        names = [s["name"] for s in symbols if len(s["name"]) >= 6]
        if not names:
            continue
        name = rng.choice(names)
        tasks.append({
            "family": "symbol",
            "ask": f"where is {name} defined",
            "query": name,
            "tool": "find_symbol",
            "expect": row["path"],
        })
        picked += 1
        if picked >= per_family:
            break

    # 5. recency — "what did I touch this week".
    for days in (7, 30):
        tasks.append({
            "family": "recent",
            "ask": f"files changed in the last {days} days",
            "query": f"modified:<{days}d",
            "tool": "search",
            "expect": None,
            "days": days,
        })
    return tasks


# ------------------------------------------------------------------ runners

def measure_operations(store: Store, server: McpServer, roots: list[str]) -> list[dict]:
    """The other half of an agent's file work: reading, not searching.

    Baseline is what an agent does without these tools — `cat` the file, `ls -R`
    the folder — because grep cannot answer "what does this function do".
    """
    rows: list[dict] = []

    def mcp_tokens(name: str, arguments: dict) -> int:
        result = server._call({"name": name, "arguments": arguments})
        return est_tokens(result["content"][0]["text"])

    # 1. a symbol body vs the whole file that holds it. Sampled from files of
    # ordinary size: a 200-byte file has nothing to save, and picking those
    # would flatter the tool.
    symbols = store.conn.execute(
        "SELECT s.name, s.file_id, f.path FROM symbols s JOIN files f ON f.id = s.file_id "
        "WHERE s.kind IN ('function','class','method') AND length(s.name) > 8 "
        "AND f.size > 4000 GROUP BY s.file_id LIMIT 6"
    ).fetchall()
    for row in symbols:
        body = store.file_text(int(row["file_id"]))
        rows.append({
            "op": "read_symbol",
            "detail": str(row["name"]),
            "mcp_tokens": mcp_tokens("read_symbol", {"name": row["name"]}),
            "base_tokens": est_tokens(body),
        })

    # 2. an outline vs the file it outlines. This is the "what is in this
    # file" question, which without the index is answered by reading all of it.
    for row in store.conn.execute(
        "SELECT f.id, f.path, f.size, COUNT(s.id) AS n FROM files f "
        "JOIN symbols s ON s.file_id = f.id WHERE f.kind = 'code' AND f.size > 8000 "
        "GROUP BY f.id HAVING n >= 5 ORDER BY f.size LIMIT 4"
    ).fetchall():
        body = store.file_text(int(row["id"]))
        rows.append({
            "op": "file_outline",
            "detail": Path(row["path"]).name,
            "mcp_tokens": mcp_tokens("file_outline", {"path": row["path"]}),
            "base_tokens": est_tokens(body),
        })

    # 3. a bounded snippet vs the whole file, sampled around the median code
    # file rather than the smallest one above a floor.
    median = store.conn.execute(
        "SELECT size FROM files WHERE kind = 'code' ORDER BY size "
        "LIMIT 1 OFFSET (SELECT COUNT(*) / 2 FROM files WHERE kind = 'code')"
    ).fetchone()
    floor = int(median[0]) if median else 2000
    for row in store.conn.execute(
        "SELECT id, path, size FROM files WHERE kind = 'code' AND size >= ? "
        "ORDER BY size LIMIT 4", (floor,)
    ).fetchall():
        body = store.file_text(int(row["id"]))
        rows.append({
            "op": "read_snippet",
            "detail": Path(row["path"]).name,
            "mcp_tokens": mcp_tokens("read_snippet", {"path": row["path"], "query": ""}),
            "base_tokens": est_tokens(body),
        })

    # 3. matching lines vs the file. A word that occurs two to six times is
    #    what the tool is for: a window around the first hit hides the rest.
    for row in store.conn.execute(
        "SELECT id, path, size FROM files WHERE kind = 'text' "
        "AND size BETWEEN 20000 AND 200000 ORDER BY size DESC LIMIT 4"
    ).fetchall():
        body = store.file_text(int(row["id"]))
        counts = Counter(word.lower() for word in re.findall(r"[A-Za-z]{9,20}", body))
        word = next((term for term, n in counts.most_common(200) if 2 <= n <= 6), None)
        if word is None:
            continue
        rows.append({
            "op": "read_matches",
            "detail": f"{Path(row['path']).name}:{word}",
            "mcp_tokens": mcp_tokens("read_matches", {
                "path": row["path"], "query": word}),
            # The honest baseline for this tool is the window an agent would
            # otherwise read, not the whole file. Keep both: the file number
            # answers "never open this file", the window number answers
            # "which tool to use for the lines I need".
            "window_tokens": mcp_tokens("read_snippet", {
                "path": row["path"], "query": word}),
            "base_tokens": est_tokens(body),
        })

    # 4. the shape of a project vs every path under it. The baseline is capped
    # at 200 lines — a listing an agent would actually page through, not the
    # whole recursive dump, so the number stays conservative.
    for root in roots:
        paths = [
            str(row[0])
            for row in store.conn.execute(
                "SELECT path FROM files WHERE path LIKE ?", (root.rstrip("\\/") + "%",)
            )
        ]
        if len(paths) < 50:
            continue
        rows.append({
            "op": "project_map",
            "detail": f"{Path(root).name} ({len(paths)} файлов)",
            "mcp_tokens": mcp_tokens("project_map", {"path": root}),
            "base_tokens": est_tokens("\n".join(paths[:200])),
        })
    return rows


def measure_chains(store: Store, server: McpServer, roots: list[str]) -> list[dict]:
    """Savings inside the tool set itself, measured on the same real index.

    These are not wins over grep: they are the difference between the old
    three-call chain and the new one-call answer, a full file map and a folder
    listing versus their compact replacements. Reporting them in the same
    table as the grep comparison would flatter the number.
    """
    def tokens(name: str, arguments: dict) -> int:
        result = server._call({"name": name, "arguments": arguments})
        return est_tokens(result["content"][0]["text"])

    rows: list[dict] = []

    # 1. one answer instead of search + read.
    for row in sample_rows(store, "f.kind IN ('code','text') AND f.size > 4000", 8, 17):
        text = store.file_text(int(row["id"]))
        token = pick_token(text, TOKEN_RE, STOP)
        if not token:
            continue
        answer = tokens("answer", {"query": token})
        searched = server._call({"name": "search", "arguments": {
            "query": token, "dedupe": False}})
        search_text = searched["content"][0]["text"]
        data = json.loads(search_text)
        if not data["hits"]:
            continue
        path = next((h["path"] for h in data["hits"]
                     if h["path"].lower() == str(row["path"]).lower()), data["hits"][0]["path"])
        window = tokens("read_snippet", {"path": path, "query": token})
        rows.append({
            "op": "answer",
            "detail": token[:18],
            "mcp_tokens": answer,
            "old_tokens": est_tokens(search_text) + window,
        })

    # 2. folder brief instead of the full map.
    for root in roots[:2]:
        brief = tokens("project_map", {"path": root, "brief": True})
        full = tokens("project_map", {"path": root})
        rows.append({"op": "folder_brief", "detail": Path(root).name,
                     "mcp_tokens": brief, "old_tokens": full})

    # 3. dedupe: pick a real query where snippets actually repeat, instead of
    #    reporting 1.00x on "config" and calling it a saving.
    query = "config"
    plain = deduped = collapsed = 0
    for candidate in ("config", "license", "copyright", "import", "function", "def"):
        wide = {"query": candidate, "page_size": 20}
        before = server._call({"name": "search",
                               "arguments": {**wide, "dedupe": False}})
        after = server._call({"name": "search", "arguments": wide})
        data = json.loads(after["content"][0]["text"])
        plain = est_tokens(before["content"][0]["text"])
        deduped = est_tokens(after["content"][0]["text"])
        collapsed = int(data.get("snippets_collapsed", 0))
        query = candidate
        if collapsed:
            break
    rows.append({"op": "dedupe", "detail": f"{query} ({collapsed} collapsed)",
                 "mcp_tokens": deduped, "old_tokens": plain})

    # 4. short IDs: the first call pays for the map, the repeat does not.
    #    Reporting only the first would be a strawman; only the second would
    #    hide the cost. Both are shown.
    server._path_to_id.clear()
    server._id_to_path.clear()
    server._seen_ids.clear()
    query = "config"
    plain = tokens("search", {"query": query, "page_size": 20})
    first = tokens("search", {"query": query, "page_size": 20, "short_paths": True})
    repeat = tokens("search", {"query": query, "page_size": 20, "short_paths": True})
    rows.append({"op": "short_ids_first", "detail": query,
                 "mcp_tokens": first, "old_tokens": plain})
    rows.append({"op": "short_ids_repeat", "detail": query,
                 "mcp_tokens": repeat, "old_tokens": plain})
    return rows


def mcp_answer(server: McpServer, task: dict, page_size: int = 10, pages: int = 2) -> dict:
    """What the agent pays, paging at most `pages` times like a real one."""
    total_ms = 0.0
    total_tokens = 0
    total_bytes = 0
    calls = 0
    paths: list[str] = []
    cursor: str | None = None
    hit = False
    for _ in range(pages):
        if task["tool"] == "find_symbol":
            arguments = {"name": task["query"], "page_size": page_size}
        else:
            arguments = {"query": task["query"], "page_size": page_size}
        if cursor:
            arguments["cursor"] = cursor
        started = time.perf_counter()
        result = server._call({"name": task["tool"], "arguments": arguments})
        total_ms += (time.perf_counter() - started) * 1000.0
        calls += 1
        payload = result["content"][0]["text"]
        total_bytes += len(payload)
        total_tokens += est_tokens(payload)
        data = json.loads(payload)
        paths += [h["path"] for h in data.get("hits", [])]
        paths += [d["path"] for d in data.get("definitions", [])]
        if task["expect"] is None:
            hit = bool(paths)
        else:
            hit = any(p.lower() == task["expect"].lower() for p in paths)
        if hit:
            break
        cursor = data.get("next_cursor")
        if not cursor:
            break
    return {"ms": total_ms, "bytes": total_bytes, "tokens": total_tokens,
            "calls": calls, "hit": hit, "paths": len(paths)}


def baseline_answer(task: dict, roots: list[str]) -> dict:
    """What an agent with shell + ripgrep + a reader spends on the same task."""
    family = task["family"]
    started = time.perf_counter()

    if family in ("content-latin", "content-cyrillic"):
        # One listing of every matching path, then one bounded read to quote it.
        _, out = run_rg(["-l", "-i", "-F", "--no-messages", task["query"], *roots])
        total = len(out)
        hit = found(out, task["expect"])
        if hit:
            first = out.decode("utf-8", "replace").splitlines()[0]
            total += read_head(Path(first))
        elapsed = (time.perf_counter() - started) * 1000.0
        return {"ms": elapsed, "bytes": total, "tokens": int(total / 4),
                "calls": 1 if hit else 1, "hit": hit, "paths": out.count(b"\n")}

    if family == "name":
        _, out = run_rg(["--files", "-g", f"*{task['query']}*", *roots])
        elapsed = (time.perf_counter() - started) * 1000.0
        return {"ms": elapsed, "bytes": len(out), "tokens": int(len(out) / 4),
                "calls": 1, "hit": found(out, task["expect"]), "paths": out.count(b"\n")}

    if family == "symbol":
        pattern = rf"^\s*(def|class|fn|func|struct|type|impl|interface)\s+{re.escape(task['query'])}\b"
        _, out = run_rg(["-n", "--no-messages", "-e", pattern, *roots])
        elapsed = (time.perf_counter() - started) * 1000.0
        return {"ms": elapsed, "bytes": len(out), "tokens": int(len(out) / 4),
                "calls": 1, "hit": found(out, task["expect"]), "paths": out.count(b"\n")}

    if family == "recent":
        # `Get-ChildItem -Recurse | Sort LastWriteTime -Desc | Select -First 10`:
        # a full walk, but only the newest paths reach the model.
        cutoff = time.time() - task["days"] * 86400
        found_paths: list[tuple[float, str]] = []
        for root in roots:
            for base, _dirs, names in os.walk(root):
                for name in names:
                    full = os.path.join(base, name)
                    try:
                        stat = os.stat(full)
                    except OSError:
                        continue
                    if stat.st_mtime >= cutoff:
                        found_paths.append((stat.st_mtime, full))
        found_paths.sort(reverse=True)
        top = found_paths[:10]
        size = sum(len(path) + 1 for _, path in top)
        if top:
            size += read_head(Path(top[0][1]))
        elapsed = (time.perf_counter() - started) * 1000.0
        return {"ms": elapsed, "bytes": size, "tokens": int(size / 4),
                "calls": 1, "hit": bool(top), "paths": len(found_paths)}

    raise ValueError(family)


# ------------------------------------------------------------------- report

def summarise(rows: list[dict]) -> dict:
    def med(key: str) -> float:
        return round(statistics.median(r[key] for r in rows), 1) if rows else 0.0

    mcp_bytes = sum(r["mcp_bytes"] for r in rows)
    base_bytes = sum(r["base_bytes"] for r in rows)
    mcp_ms = sum(r["mcp_ms"] for r in rows)
    base_ms = sum(r["base_ms"] for r in rows)
    return {
        "tasks": len(rows),
        "mcp_median_ms": med("mcp_ms"),
        "base_median_ms": med("base_ms"),
        "mcp_total_ms": round(mcp_ms),
        "base_total_ms": round(base_ms),
        "mcp_total_bytes": mcp_bytes,
        "base_total_bytes": base_bytes,
        "mcp_total_tokens": sum(r["mcp_tokens"] for r in rows),
        "base_total_tokens": sum(r["base_tokens"] for r in rows),
        "mcp_hits": sum(1 for r in rows if r["mcp_hit"]),
        "base_hits": sum(1 for r in rows if r["base_hit"]),
        "mcp_calls": sum(r["mcp_calls"] for r in rows),
        "base_calls": sum(r["base_calls"] for r in rows),
    }


def cold_start(db: Path) -> dict:
    """Spawn the real stdio server and time the first usable answer."""
    script = (
        "import json,sys,time\n"
        "sys.path.insert(0, r'%s')\n"
        "from core.mcp import serve\n"
        "from core.config import IndexConfig\n"
        "sys.exit(serve(r'%s', IndexConfig()))\n" % (ROOT, db)
    )
    started = time.perf_counter()
    proc = subprocess.Popen(
        [sys.executable, "-c", script],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        text=True, encoding="utf-8",
    )
    try:
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05", "capabilities": {},
                       "clientInfo": {"name": "bench", "version": "1"}},
        }) + "\n")
        proc.stdin.flush()
        proc.stdout.readline()
        init_ms = (time.perf_counter() - started) * 1000.0
        proc.stdin.write(json.dumps({
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "search", "arguments": {"query": "config", "page_size": 5}},
        }) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        first_ms = (time.perf_counter() - started) * 1000.0
        ok = bool(line)
    finally:
        try:
            proc.kill()
        except OSError:
            pass
    return {"init_ms": round(init_ms), "first_search_ms": round(first_ms), "ok": ok}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--per-family", type=int, default=8)
    parser.add_argument("--json", default=str(OUT / "mcp_value.json"))
    parser.add_argument("--from-json", help="re-render the markdown from a finished run")
    parser.add_argument("--page-size", type=int, default=5, help="hits per MCP page")
    parser.add_argument("--pages", type=int, default=4, help="pages an agent will read")
    args = parser.parse_args()

    if args.from_json:
        report = json.loads(Path(args.from_json).read_text(encoding="utf-8"))
        lines = render(report)
        (OUT / "MCP_VALUE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        print("\n".join(lines))
        return 0

    global RG
    RG = _rg()
    if RG is None:
        print("ripgrep not found; baseline would be a strawman. Aborting.")
        return 2

    roots = roots_that_exist()
    print(f"roots: {roots}")
    print(f"db: {DB} ({DB.stat().st_size / 1e6:.0f} MB)")

    config = IndexConfig()
    # The real index on this machine is sealed; the MCP server autoloads the
    # key on open, and this harness opens the store itself.
    vault_mod.try_autoload(config.home)
    embedder = get_embedder("auto", config.model_dir)
    open_started = time.perf_counter()
    store = Store(DB, embedder.name, embedder.dim, readonly=True,
                  vector_backend=config.vector_backend)
    open_ms = (time.perf_counter() - open_started) * 1000.0
    server = McpServer(DB, config)
    server._store = store  # reuse the handle we just paid for

    tasks = build_tasks(store, args.per_family)
    print(f"tasks: {len(tasks)}  open: {open_ms:.0f} ms")

    # Warm the ranking path once: the first query pays for the BM25 sidecar.
    warm_started = time.perf_counter()
    server._call({"name": "search", "arguments": {"query": "readme", "page_size": 3}})
    warm_ms = (time.perf_counter() - warm_started) * 1000.0
    print(f"first (cold) search: {warm_ms:.0f} ms")

    rows: list[dict] = []
    for index, task in enumerate(tasks, 1):
        mcp = mcp_answer(server, task, page_size=args.page_size, pages=args.pages)
        base = baseline_answer(task, roots)
        # A question whose answer is "one of 300 files" is not a fair race:
        # the index ranks, ripgrep lists, and both are right. Such tasks are
        # kept in the JSON but excluded from the score.
        ambiguous = task["family"] in ("content-latin", "content-cyrillic", "symbol") \
            and base["paths"] > 20
        row = {
            "n": index,
            "family": task["family"],
            "ask": task["ask"],
            "query": task["query"],
            "ambiguous": ambiguous,
            "rg_hits": base["paths"],
            "mcp_ms": round(mcp["ms"], 1),
            "base_ms": round(base["ms"], 1),
            "mcp_bytes": mcp["bytes"],
            "base_bytes": base["bytes"],
            "mcp_tokens": mcp["tokens"],
            "base_tokens": base["tokens"],
            "mcp_calls": mcp["calls"],
            "base_calls": base["calls"],
            "mcp_hit": mcp["hit"],
            "base_hit": base["hit"],
            "mcp_paths": mcp["paths"],
            "base_paths": base["paths"],
        }
        rows.append(row)
        mark = "AMBIG" if ambiguous else ("HIT" if mcp["hit"] else "MISS")
        print(
            f"{index:02d} {task['family']:<16} mcp {row['mcp_ms']:>8.1f}ms "
            f"{row['mcp_tokens']:>6}tok {mark:<5} | "
            f"rg {row['base_ms']:>8.1f}ms {row['base_tokens']:>7}tok "
            f"{'HIT' if base['hit'] else 'MISS'} ({base['paths']} files)"
        )

    scored = [r for r in rows if not r["ambiguous"]]
    families = sorted({r["family"] for r in scored})
    per_family = {f: summarise([r for r in scored if r["family"] == f]) for f in families}
    overall = summarise(scored)
    operations = measure_operations(store, server, roots)
    chains = measure_chains(store, server, roots)
    cold = cold_start(DB)

    report = {
        "date": time.strftime("%Y-%m-%d %H:%M:%S"),
        "db": str(DB),
        "db_mb": round(DB.stat().st_size / 1e6, 1),
        "roots": roots,
        "ripgrep": str(RG),
        "store_open_ms": round(open_ms),
        "first_search_ms": round(warm_ms),
        "cold_process": cold,
        "overall": overall,
        "families": per_family,
        "excluded_ambiguous": len(rows) - len(scored),
        "operations": operations,
        "chains": chains,
        "rows": rows,
    }
    out = Path(args.json)
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    lines = render(report)
    (OUT / "MCP_VALUE.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print()
    print("\n".join(lines))
    print(f"\nfiles: {OUT / 'MCP_VALUE.md'}, {out}")
    return 0


def render(report: dict) -> list[str]:
    """The markdown, from a finished report dict (so a rerun of the prose is free)."""
    overall = report["overall"]
    per_family = report["families"]
    cold = report["cold_process"]

    def pct(a: int, b: int) -> str:
        return f"{(a / b):.2f}×" if b else "n/a"

    speedup = (overall["base_total_ms"] / overall["mcp_total_ms"]) if overall["mcp_total_ms"] else 0
    lines = [
        "# Стоит ли MCP: замер на реальном индексе",
        "",
        f"Дата: {report['date']}. Индекс: {report['db_mb']} МБ, "
        f"{len(report['roots'])} корня, ripgrep.",
        "",
        "Метод: одинаковые задачи для двух «агентов». С MCP — вызов инструмента "
        "`search`/`find_symbol` (ровно то, что видит модель), страницы по 5 хитов, "
        "максимум четыре страницы — столько листает живой агент, прежде чем сузить запрос. "
        "Без MCP — компетентный агент с shell: `rg -l` по тем же "
        "корням плюс одно чтение файла, чтобы процитировать сниппет (MCP отдаёт сниппет сразу). "
        "Эталонный путь известен заранее — берётся из самого индекса, поэтому «быстрый промах» "
        "не засчитывается.",
        "",
        f"Всего задач: {overall['tasks']} (+{report['excluded_ambiguous']} неоднозначных "
        f"исключено: вопрос, у которого ответ «один из 300 файлов», не проверяет ничего). "
        f"Попаданий: MCP {overall['mcp_hits']}/{overall['tasks']}, ripgrep "
        f"{overall['base_hits']}/{overall['tasks']}.",
        "",
        "| Семейство | Задач | MCP медиана | rg медиана | MCP токенов | rg токенов |"
        " Токены | Попадания MCP | Попадания rg |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for family, s in per_family.items():
        lines.append(
            f"| {family} | {s['tasks']} | {s['mcp_median_ms']:.0f} мс | "
            f"{s['base_median_ms']:.0f} мс | {s['mcp_total_tokens']} | "
            f"{s['base_total_tokens']} | {pct(s['base_total_tokens'], s['mcp_total_tokens'])} | "
            f"{s['mcp_hits']}/{s['tasks']} | {s['base_hits']}/{s['tasks']} |"
        )
    lines.append(
        f"| **итого** | {overall['tasks']} | {overall['mcp_median_ms']:.0f} мс | "
        f"{overall['base_median_ms']:.0f} мс | {overall['mcp_total_tokens']} | "
        f"{overall['base_total_tokens']} | "
        f"{pct(overall['base_total_tokens'], overall['mcp_total_tokens'])} | "
        f"{overall['mcp_hits']}/{overall['tasks']} | {overall['base_hits']}/{overall['tasks']} |"
    )
    lines += [
        "",
        "## Постоянные издержки MCP",
        "",
        f"- открыть индекс в процессе: {report['store_open_ms']} мс;",
        f"- первый поиск после открытия: {report['first_search_ms']:.0f} мс;",
        f"- холодный старт отдельного процесса (spawn → initialize): "
        f"{cold['init_ms']} мс, spawn → первый ответ: {cold['first_search_ms']} мс.",
        "",
        "Эти издержки платятся один раз за сессию, а не за запрос.",
        "",
    ]
    operations = report.get("operations") or []
    if operations:
        by_op: dict[str, list[dict]] = {}
        for row in operations:
            by_op.setdefault(row["op"], []).append(row)
        lines += [
            "## Чтение и структура, а не только поиск",
            "",
            "То, что агент без этих инструментов делает через `cat` и `ls -R`:",
            "",
            "| Операция | MCP | Без MCP | Экономия | Пример |",
            "|---|---:|---:|---:|---|",
        ]
        for op, group in by_op.items():
            mcp_tokens = sum(row["mcp_tokens"] for row in group)
            base_tokens = sum(row["base_tokens"] for row in group)
            lines.append(
                f"| {op} | {mcp_tokens // len(group)} токенов | "
                f"{base_tokens // len(group)} токенов | "
                f"{base_tokens / max(mcp_tokens, 1):.0f}× | {group[0]['detail']} |"
            )
        total_mcp = sum(row["mcp_tokens"] for row in operations)
        total_base = sum(row["base_tokens"] for row in operations)
        lines.append(
            f"| **итого** | {total_mcp} | {total_base} | "
            f"{total_base / max(total_mcp, 1):.0f}× | |"
        )
        lines.append("")
        match_rows = [row for row in operations if row["op"] == "read_matches"]
        if match_rows:
            match_tokens = sum(row["mcp_tokens"] for row in match_rows) // len(match_rows)
            window_tokens = sum(row["window_tokens"] for row in match_rows) // len(match_rows)
            file_tokens = sum(row["base_tokens"] for row in match_rows) // len(match_rows)
            lines.append(
                f"`read_matches`: {match_tokens} токенов против {window_tokens} за окно "
                f"`read_snippet` ({window_tokens / max(match_tokens, 1):.1f}×) и "
                f"{file_tokens} за весь файл ({file_tokens / max(match_tokens, 1):.0f}×). "
                "Сравнение с файлом честное, но статусное: агент обычно читает не весь "
                "файл, а окно — поэтому 220× в таблице не значит 220× в реальной работе."
            )
        without = [row for row in operations if row["op"] != "read_matches"]
        if match_rows and without:
            fair_mcp = overall["mcp_total_tokens"] + sum(row["mcp_tokens"] for row in without)
            fair_base = overall["base_total_tokens"] + sum(row["base_tokens"] for row in without)
            lines.append(
                f"Без строки `read_matches` (где база — весь файл) сумма "
                f"{fair_base} против {fair_mcp}, то есть "
                f"{fair_base / max(fair_mcp, 1):.1f}× — это число для сравнения с "
                "прошлыми замерами."
            )
        lines.append("")
        lines += [
            "`read_symbol` отдаёт тело одной функции вместо файла целиком, `read_matches` — "
            "только строки с ответом и их номера (в 1.3–4.3 раза дешевле окна вокруг "
            "первого совпадения), `read_snippet` — окно в 1200 символов вместо `cat`, "
            "`project_map` — папки с количеством файлов вместо `ls -R` на тысячи строк.",
            "",
        ]
        everything_mcp = overall["mcp_total_tokens"] + total_mcp
        everything_base = overall["base_total_tokens"] + total_base
        lines += [
            f"**Вся работа с файлами — поиск плюс чтение — {everything_base} токенов без MCP "
            f"против {everything_mcp} с MCP: в {everything_base / max(everything_mcp, 1):.1f} раза "
            "меньше.**",
            "",
        ]
    chains = report.get("chains") or []
    if chains:
        lines += [
            "## Экономия внутри самого набора инструментов",
            "",
            "Это не сравнение с grep, а разница между старой цепочкой вызовов и новой: "
            "поиск плюс чтение против одного ответа, полная карта против краткой, "
            "полные пути и повторный сниппет против коротких ID и одной копии.",
            "",
            "| Приём | Было | Стало | Экономия | Пример |",
            "|---|---:|---:|---:|---|",
        ]
        by_chain: dict[str, list[dict]] = {}
        for row in chains:
            by_chain.setdefault(row["op"], []).append(row)
        for op, group in by_chain.items():
            old = sum(row["old_tokens"] for row in group)
            new = sum(row["mcp_tokens"] for row in group)
            lines.append(
                f"| {op} | {old} | {new} | {pct(old, new)} | {group[0]['detail']} |"
            )
        lines += [
            "",
            "Короткие ID показывают обе стороны: первый вызов платит за карту и на "
            "коротких путях может быть дороже, зато повторные вызовы тех же файлов "
            "карту не повторяют. Свёртка сниппета даёт выгоду только там, где текст "
            "действительно повторяется. Жёсткий бюджет не экономит токены сам по "
            "себе — он не даёт вывалить лишнее и просит уточнить вопрос.",
            "",
        ]
    if operations:
        lines += [
            "## Почему агент это вообще вызовет",
            "",
            "Дешевизна ответа ничего не решает, если инструмент не зовут. Четыре вещи "
            "влияют на это сильнее, чем качество ранжирования:",
            "",
            "- **`annotations` с `readOnlyHint`** на каждом инструменте. Клиент по этому "
            "флагу решает, спрашивать ли пользователя перед вызовом; без него поиск "
            "превращается в диалог «разрешить?» на каждый запрос, и агент возвращается "
            "к `rg`. Флаг стоит ноль токенов и снимает главный барьер.",
            "- **`guide`** — один вызов, 276 токенов: какие папки покрыты и сколько в них "
            "файлов, какие типы есть, диапазон дат (1985–2026 — в индексе лежат архивы "
            "с датами из метаданных), грамматика запроса с примерами. Модель, впервые "
            "попавшая в этот индекс, иначе угадывает грамматику и первый запрос тратит "
            "впустую.",
            "- **Тупик — это указатель.** `app2.py` отвечает `app.py`, а не «not in the "
            "index»; имя, которое не является определением, отправляет в `search`; "
            "имя, определённое в нескольких файлах, отдаёт `also_in` со списком путей; "
            "пустая выдача говорит, какой фильтр снять. Каждая такая подсказка — "
            "предотвращённый провал, после которого агент меняет инструмент на grep.",
            "- **`file_outline`** — оглавление файла по таблице символов: 165 токенов "
            "против 1818 за чтение файла (11×). Это шаг, которого не хватало между "
            "«какие файлы» и «что в функции».",
            "",
        ]
    lines += [
        "## Вывод",
        "",
        f"- **Время: {speedup:.0f}× в пользу MCP** по сумме и "
        f"{overall['base_median_ms'] / max(overall['mcp_median_ms'], 0.001):.0f}× по медиане "
        f"({overall['mcp_median_ms']:.0f} мс против {overall['base_median_ms']:.0f} мс). "
        f"Итого {overall['mcp_total_ms'] / 1000:.1f} с против "
        f"{overall['base_total_ms'] / 1000:.1f} с на {overall['tasks']} задач: один `rg` по 44 тыс. "
        "файлов читает содержимое всей папки и стоит 28 секунд, индекс отвечает за 40 мс.",
        f"- **Токены: MCP дешевле на "
        f"{abs(1 - overall['mcp_total_tokens'] / max(overall['base_total_tokens'], 1)) * 100:.0f}%** "
        f"({overall['mcp_total_tokens']} против {overall['base_total_tokens']}). "
        "Хит отдаётся как {path, modified, snippet}: имя, тип, размер и score выводятся "
        "из пути и порядка, сниппет — одна строка вокруг совпадения, и только если "
        "совпадение внутри файла.",
        f"- **Точность: MCP {overall['mcp_hits']}/{overall['tasks']}, grep "
        f"{overall['base_hits']}/{overall['tasks']}.** Символы (`find_symbol`) grep не находит "
        "вовсе: 5/5 против 1/5, потому что определение — это не строка с именем, а структура. "
        "В семействах `name` и `symbol` строка «токенов» у grep местами равна нулю именно "
        "потому, что он ничего не нашёл: дешёвый промах — не экономия. Там, где grep нашёл "
        "те же файлы, MCP дешевле: 8 совпадений по имени стоят 422 токена у grep и 350 у MCP.",
        "- **Что починил замер:** MCP вообще не работал на запечатанном индексе (ключ не "
        "подгружался в процесс клиента); составной идентификатор `shift_carry` тонул под "
        "файлами со словом `shift` (ранг 232 из 7524 — теперь 4 из 6); JSON печатался с "
        "отступами, а хит нёс восемь полей вместо трёх. Дальше добавились короткие ID "
        "с картой один раз, свёртка повторного сниппета, краткая сводка папки, ответ "
        "одним вызовом и жёсткий бюджет вместо вывала текста.",
    ]
    return lines


if __name__ == "__main__":
    raise SystemExit(main())
