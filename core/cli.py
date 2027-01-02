"""Command line entry point: autofind index / search / serve / stats."""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from . import DEFAULT_PORT

if TYPE_CHECKING:
    from .config import IndexConfig
    from .store import Store

ROOTS_META_KEY = "index_roots"
MAX_SERVER_RESPONSE_BYTES = 8 * (1 << 20)
VECTOR_BACKENDS = ("pack", "sqlite-vec", "blob")

# The command modules are imported inside `main`/handlers: importing them here
# would make every cold start pay for search/store machinery the command may
# not touch (and would drag numpy into one-shot searches).


def get_embedder(*args, **kwargs):
    # Imported lazily: the embedder module pulls numpy and Pillow, and a cold
    # CLI search should not pay for the visual stack it never touches.
    from .embed import get_embedder as _impl

    return _impl(*args, **kwargs)


def get_visual_embedder(*args, **kwargs):
    from .embed import get_visual_embedder as _impl

    return _impl(*args, **kwargs)

# doctor / evaluate / indexer / ocr / privacy / watch are imported inside the
# subcommands that need them: `autofind search` would otherwise pay ~200 ms of
# startup (doctor alone pulls the OCR stack) for machinery it never touches.

BAR_WIDTH = 28


def _add_serve_arguments(
    parser: argparse.ArgumentParser, *, include_backend_overrides: bool = True
) -> None:
    """Add the canonical `serve` options to a full or lightweight parser."""
    if include_backend_overrides:
        parser.add_argument(
            "--db", type=Path, default=argparse.SUPPRESS,
            help="path to index.db (default: <AUTOFIND_HOME>/index.db)",
        )
        parser.add_argument(
            "--vector-backend", default=argparse.SUPPRESS, choices=VECTOR_BACKENDS,
        )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")


def _serve_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="autofind serve")
    _add_serve_arguments(parser)
    return parser


def parse_serve_arguments(argv: list[str]) -> argparse.Namespace:
    """Parse the same `serve` options for the lightweight compatibility entry."""
    return _serve_argument_parser().parse_args(argv)


def _path_root(path: str) -> str:
    """The mount a file lives under, without the broken substr(path, 1, 3)."""
    drive, tail = os.path.splitdrive(str(path))
    if drive:
        return drive + os.sep
    parts = Path(tail).parts
    return str(Path(parts[0])) if parts else str(path)


def _record_roots(store, roots) -> None:
    """Persist the folders actually indexed so `watch-status` can report them."""
    try:
        known = json.loads(store.get_meta(ROOTS_META_KEY) or "[]")
        if not isinstance(known, list):
            known = []
    except (ValueError, TypeError):
        known = []
    merged = list(dict.fromkeys(
        list(known) + [str(Path(root).expanduser()) for root in roots]
    ))
    try:
        store.set_meta(ROOTS_META_KEY, json.dumps(merged, ensure_ascii=False))
        store.commit()
    except Exception:
        pass  # roots are informational; never fail a build over their metadata


def _default_backup_dir() -> Path:
    from .transfer import default_backup_dir

    return default_backup_dir()


def _add_search_arguments(sub) -> None:
    search_cmd = sub.add_parser("search", help="hybrid search over the index")
    search_cmd.add_argument("query", nargs="+", help="search query")
    search_cmd.add_argument("-n", "--limit", type=int, default=10)
    search_cmd.add_argument("--offset", type=int, default=0)
    search_cmd.add_argument("--candidates", type=int, default=50)
    search_cmd.add_argument("--kind", default=None, help="text|code|pdf|docx|image")
    search_cmd.add_argument("--sort", default=None, choices=["best", "newest", "oldest", "largest", "name"])
    search_cmd.add_argument("--files", action="store_true", help="collapse results to one row per file")
    search_cmd.add_argument("--json", action="store_true", help="machine readable output")
    # One-shot CLI searches must start fast: the static pack spends ~0.4 s
    # parsing a 17 MB tokenizer on every process launch. The desktop/server
    # path keeps `auto` (static-e5) and pays that cost once. `--embedder auto`
    # restores the higher-quality text engine here when speed is not the point.
    search_cmd.add_argument("--embedder", default="hashing", choices=["auto", "e5", "static", "hashing"])
    search_cmd.add_argument("--local", action="store_true",
                            help="search this process even when the app server is running")


class _SearchParser(argparse.ArgumentParser):
    """Probe the common command silently; canonical parser owns all errors."""

    def error(self, message):
        raise argparse.ArgumentError(None, message)

    def print_help(self, file=None):
        # argparse help actions can also be abbreviated. Let the full parser
        # print the canonical help once, rather than duplicate or truncate it.
        raise argparse.ArgumentError(None, "help requested")


def _build_cli_parser(*, search_only: bool = False) -> argparse.ArgumentParser:
    parser_class = _SearchParser if search_only else argparse.ArgumentParser
    parser = parser_class(
        prog="autofind", description="Local search over files and screenshots. Nothing leaves the machine."
    )
    parser.add_argument("--db", type=Path, help="path to index.db (default: <AUTOFIND_HOME>/index.db)")
    parser.add_argument(
        "--vector-backend",
        default="pack",
        choices=VECTOR_BACKENDS,
        help="how chunk vectors are stored and searched (default: pack)",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    if search_only:
        _add_search_arguments(sub)
        return parser

    index_cmd = sub.add_parser("index", help="scan folders and build the index")
    index_cmd.add_argument("roots", nargs="+", type=Path, help="folders or files to index")
    index_cmd.add_argument("--prune", action="store_true", help="drop files that disappeared from disk")
    index_cmd.add_argument("--embedder", default="auto", choices=["auto", "e5", "static", "hashing"])
    index_cmd.add_argument("--workers", type=int, default=None,
                           help="extraction worker processes (0 = auto, 1 = single process)")
    index_cmd.add_argument("--no-ocr", action="store_true", help="skip screenshot OCR")
    index_cmd.add_argument(
        "--allow-sensitive", action="store_true", help="index password stores and key material too"
    )
    index_cmd.add_argument("--quiet", action="store_true")

    watch_cmd = sub.add_parser("watch", help="keep the index in sync with folders")
    watch_cmd.add_argument("roots", nargs="+", type=Path)
    watch_cmd.add_argument("--interval", type=float, default=2.0, help="seconds between passes")
    watch_cmd.add_argument("--settle", type=float, default=1.0, help="quiet seconds before a file is read")
    watch_cmd.add_argument("--allow-sensitive", action="store_true")

    eval_cmd = sub.add_parser("eval", help="measure Recall@k on a labelled query set")
    eval_cmd.add_argument("labels", type=Path, help="labels json")
    eval_cmd.add_argument("-n", "--limit", type=int, default=10)
    eval_cmd.add_argument("--candidates", type=int, default=200)
    eval_cmd.add_argument("--ablate", action="store_true", help="also score bm25 only and vector only")
    eval_cmd.add_argument("--verbose", action="store_true", help="print every query")
    eval_cmd.add_argument("--json", action="store_true")

    doctor_cmd = sub.add_parser("doctor", help="check the environment and the bundle budget")
    doctor_cmd.add_argument("--json", action="store_true")

    privacy_cmd = sub.add_parser("privacy", help="list or remove sensitive files already in the index")
    privacy_cmd.add_argument("action", nargs="?", default="scan", choices=["scan", "purge"])
    privacy_cmd.add_argument("--json", action="store_true")

    ocr_cmd = sub.add_parser("ocr", help="list readable languages, or fetch a script model")
    ocr_cmd.add_argument("action", nargs="?", default="languages",
                         choices=["languages", "download", "read"])
    ocr_cmd.add_argument("target", nargs="?", default=None,
                         help="language or model for `download`, image for `read`")
    ocr_cmd.add_argument("--lang", default=None,
                         help="pin one model when reading, e.g. korean, arabic, cyrillic")
    ocr_cmd.add_argument("--json", action="store_true")

    _add_search_arguments(sub)

    serve_cmd = sub.add_parser("serve", help="start the local web UI in a browser")
    _add_serve_arguments(serve_cmd, include_backend_overrides=False)

    app_cmd = sub.add_parser("app", help="open the desktop window (tray + global hotkey)")
    app_cmd.add_argument("--port", type=int, default=DEFAULT_PORT)
    # No literal here: run_app() resolves hotkeys.json:focus when this is unset.
    app_cmd.add_argument("--hotkey", default=None, help="show/hide key (default: hotkeys.json)")
    app_cmd.add_argument("--no-hotkey", action="store_true")
    app_cmd.add_argument("--no-tray", action="store_true")
    app_cmd.add_argument("--hidden", action="store_true", help="start in the tray")
    app_cmd.add_argument("--windowed", action="store_true", help="framed window instead of borderless")
    app_cmd.add_argument("--browser", action="store_true", help="use the browser even if a window is possible")

    vault_cmd = sub.add_parser("vault", help="manage the paranoid-mode key")
    vault_cmd.add_argument("action", choices=["status", "passphrase"])
    vault_cmd.add_argument("--passphrase", default=None,
                           help="passphrase for `vault passphrase` (or AUTOFIND_PASSPHRASE)")
    vault_cmd.add_argument("--json", action="store_true")
    app_cmd.add_argument("--debug", action="store_true")

    seal_cmd = sub.add_parser(
        "seal",
        help="paranoid mode: encrypt all content in the index (on | off | status)",
    )
    seal_cmd.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])

    export_cmd = sub.add_parser("export", help="export search results as CSV or JSON")
    export_cmd.add_argument("query", help="search query")
    export_cmd.add_argument("--format", default="csv", choices=["csv", "json", "md"])
    export_cmd.add_argument("--limit", type=int, default=100)
    export_cmd.add_argument("--out", dest="out", type=Path, default=None,
                            help="write to a file instead of stdout")

    uninstall_cmd = sub.add_parser("uninstall", help="remove index, vault key, autostart")
    uninstall_cmd.add_argument("--confirm", action="store_true")

    sub.add_parser("clip", help="download the CLIP model for text-to-image visual search")

    backup_cmd = sub.add_parser("backup", help="pack the index and sidecars into a timestamped ZIP")
    backup_cmd.add_argument("--to", dest="to_dir", default=None, help="target directory (default: the desktop)")

    restore_cmd = sub.add_parser("restore", help="unpack a verified backup into AUTOFIND_HOME")
    restore_cmd.add_argument("--from", dest="archive", required=True,
                             help="the .zip written by `autofind backup`")
    restore_cmd.add_argument("--force", action="store_true",
                             help="replace an existing index (kept under import-backup/)")
    restore_cmd.add_argument("--json", action="store_true")

    share_cmd = sub.add_parser("share", help="copy the results of a query as markdown to the clipboard")
    share_cmd.add_argument("query")
    share_cmd.add_argument("--limit", type=int, default=10)

    open_cmd = sub.add_parser("open", help="open the top hit of a query right now")
    open_cmd.add_argument("query")

    openq_top = sub.add_parser("pin-top", help="pin the top hit of a query")
    openq_top.add_argument("query")

    tag_cmd = sub.add_parser("tag", help="add or remove a tag on a file")
    tag_cmd.add_argument("target", help="file id or path")
    tag_cmd.add_argument("tag")
    tag_cmd.add_argument("--off", action="store_true", help="remove the tag")

    sub.add_parser("watch-status", help="show watched roots and watcher state")

    stats_cmd = sub.add_parser("stats", help="show index size and settings")
    stats_cmd.add_argument("--verbose", action="store_true", help="per-kind counts and top extensions")


    changelog_cmd = sub.add_parser("changelog", help="print the what's-new notes")
    changelog_cmd.add_argument("--lines", type=int, default=40)

    register_url = sub.add_parser("register-url", help="handle autofind:// links (search from anywhere)")
    register_url.add_argument("--remove", action="store_true")

    start_min = sub.add_parser("config", help="show or set a preference (start_minimized, content_skip_over_mb, excluded_dirs)")
    start_min.add_argument("key", nargs="?")
    start_min.add_argument("value", nargs="?")

    verify_cmd = sub.add_parser("verify", help="compare the index against disk: missing, changed, extra")
    verify_cmd.add_argument("--prune", action="store_true", help="drop missing paths from the index")

    compact_cmd = sub.add_parser("compact", help="checkpoint the WAL and VACUUM the index file")
    compact_cmd.add_argument("--deep", action="store_true", help="also merge FTS postings (more disk writes)")

    update_cmd = sub.add_parser("update", help="check GitHub for a newer release and install it")
    update_cmd.add_argument("--check", action="store_true",
                            help="only check for an update, do not install")

    autostart_cmd = sub.add_parser("autostart", help="start the app with Windows (tray, no console)")
    autostart_cmd.add_argument("action", nargs="?", default="status", choices=["on", "off", "status"])
    autostart_cmd.add_argument("--json", action="store_true")

    shortcut_cmd = sub.add_parser("shortcut", help="create desktop / Start Menu shortcuts")
    shortcut_cmd.add_argument("action", nargs="?", default="create", choices=["create", "remove"])
    shortcut_cmd.add_argument("where", nargs="?", default="all", choices=["all", "desktop", "startmenu"])

    install_cmd = sub.add_parser("install", help="autostart + shortcuts, so the app is always there")
    install_cmd.add_argument("--no-autostart", action="store_true")
    install_cmd.add_argument("--no-shortcuts", action="store_true")

    sub.add_parser("mcp", help="MCP server over stdio for AI agents (read-only)")
    sub.add_parser("cheat", help="print the query grammar")

    model_cmd = sub.add_parser("model", help="download or check pinned model packs")
    model_cmd.add_argument("action", nargs="?", default="status",
                           choices=["download", "status"])
    model_cmd.add_argument("pack", nargs="?", default="e5",
                           help="pack name (default: e5; see core.models.PACKS)")

    big_cmd = sub.add_parser("big", help="largest files in the index")
    big_cmd.add_argument("min_mb", nargs="?", type=float, default=10.0)
    big_cmd.add_argument("--limit", type=int, default=50)
    big_cmd.add_argument("--json", action="store_true")

    stale_cmd = sub.add_parser("stale", help="files not modified in N days")
    stale_cmd.add_argument("days", nargs="?", type=float, default=365.0)
    stale_cmd.add_argument("--limit", type=int, default=50)
    stale_cmd.add_argument("--json", action="store_true")

    dupes_cmd = sub.add_parser("dupes", help="files with identical content (sha256)")
    dupes_cmd.add_argument("--limit", type=int, default=50)
    dupes_cmd.add_argument("--json", action="store_true")

    dead_cmd = sub.add_parser("dead", help="indexed paths that no longer exist")
    dead_cmd.add_argument("--prune", action="store_true",
                          help="remove dead paths from the index, not just list them")
    dead_cmd.add_argument("--limit", type=int, default=100000)
    dead_cmd.add_argument("--json", action="store_true")

    top_cmd = sub.add_parser("top", help="files you open the most")
    top_cmd.add_argument("--limit", type=int, default=25)
    top_cmd.add_argument("--json", action="store_true")

    pin_cmd = sub.add_parser("pin", help="pin a file so it sits on the empty screen")
    pin_cmd.add_argument("target", help="file id, or a path inside the index")
    pin_cmd.add_argument("--off", action="store_true", help="unpin instead of pin")
    pin_cmd.add_argument("--json", action="store_true")

    pins_cmd = sub.add_parser("pins", help="list pinned files")
    pins_cmd.add_argument("--json", action="store_true")

    saved_cmd = sub.add_parser("saved", help="list, add or drop saved searches")
    saved_cmd.add_argument("query", nargs="*", help="query to save; omit to list")
    saved_cmd.add_argument("--label", default="", help="name to show instead of the query")
    saved_cmd.add_argument("--drop", type=int, default=0, metavar="ID", help="forget this saved search")
    saved_cmd.add_argument("--json", action="store_true")

    alias_cmd = sub.add_parser("alias", help="list or edit the personal dictionary")
    alias_cmd.add_argument("alias", nargs="?", default=None)
    alias_cmd.add_argument("expand", nargs="?", default=None)
    alias_cmd.add_argument("--drop", default=None, metavar="ALIAS", help="forget this alias")
    alias_cmd.add_argument("--json", action="store_true")

    note_cmd = sub.add_parser("note", help="a human note on a file (\"why did I keep this?\")")
    note_cmd.add_argument("target", help="file id, or a path inside the index")
    note_cmd.add_argument("text", nargs="*", help="the note; omit text or --off to clear")
    note_cmd.add_argument("--off", action="store_true", help="remove the note")

    sym_cmd = sub.add_parser("sym", help="find definitions in code (functions, classes, types)")
    sym_cmd.add_argument("name", help="symbol name, or a prefix of it")
    sym_cmd.add_argument("-n", "--limit", type=int, default=20)
    sym_cmd.add_argument("--json", action="store_true")

    import_cmd = sub.add_parser(
        "import", help="bring pins, rules or a file list over from another app"
    )
    import_cmd.add_argument(
        "source", nargs="?", default="kensaku",
        choices=["kensaku", "list", "everything", "recoll", "anytxt",
                 "listary", "copernic", "docfetcher", "agentransack", "auto"],
        help="kensaku: pins and searches; list: an EFU/plain file list; "
             "others: another tool's config as indexing rules",
    )
    import_cmd.add_argument("path", nargs="?", default=None,
                            help="a specific config file, folder, or list file")
    import_cmd.add_argument("--write", action="store_true", help="actually copy them in")
    import_cmd.add_argument("--json", action="store_true")

    screen_cmd = sub.add_parser(
        "screen", help="screen memory: capture / search / erase, all sealed locally"
    )
    screen_cmd.add_argument("action", nargs="?", default="status",
                            choices=["status", "now", "search", "erase"])
    screen_cmd.add_argument("--text", default=None,
                            help="`now` with --text seals that text instead of grabbing the screen")
    screen_cmd.add_argument("query", nargs="?", default=None,
                            help="`search` query")
    screen_cmd.add_argument("--json", action="store_true")

    connect_cmd = sub.add_parser("connect", help="register the MCP server with Claude Desktop / Cursor")
    connect_cmd.add_argument(
        "target", nargs="?", default="all", choices=["all", "claude-desktop", "cursor", "vscode", "print"],
        help="which client config to edit (default: all that exist)",
    )
    connect_cmd.add_argument(
        "--transport", default="stdio", choices=["stdio", "http"],
        help="stdio launches the process per client; http uses the running app",
    )
    connect_cmd.add_argument("--port", type=int, default=DEFAULT_PORT, help="port for the http transport")
    connect_cmd.add_argument("--write", action="store_true", help="actually edit the files")
    connect_cmd.add_argument("--json", action="store_true")

    return parser


def _parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    arguments = list(sys.argv[1:] if argv is None else argv)
    # A successful search parse needs only its own subparser. Keep canonical
    # help/abbreviations and errors exactly as before, including other
    # commands whose argument happens to contain the word "search".
    if "search" in arguments:
        try:
            return _build_cli_parser(search_only=True).parse_args(arguments)
        except argparse.ArgumentError:
            pass
    return _build_cli_parser().parse_args(arguments)


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = _parse_cli_args(argv)
    from .config import IndexConfig

    config = IndexConfig()
    config.vector_backend = args.vector_backend
    db_path = args.db or config.db_path
    try:
        from . import vault as _vault_mod

        _vault_mod.load(config.home)
    except Exception:
        pass  # not sealed, or the key is gone - seal/search surface it

    if args.command == "index":
        return _cmd_index(args, config, db_path)
    if args.command == "search":
        return _cmd_search(args, config, db_path)
    if args.command == "watch":
        return _cmd_watch(args, config, db_path)
    if args.command == "eval":
        return _cmd_eval(args, config, db_path)
    if args.command == "doctor":
        return _cmd_doctor(args, config, db_path)
    if args.command == "privacy":
        return _cmd_privacy(args, config, db_path)
    if args.command == "ocr":
        return _cmd_ocr(args, config)
    if args.command == "model":
        return _cmd_model(args, config)
    if args.command == "mcp":
        from .mcp import serve as serve_mcp

        return serve_mcp(db_path, config)
    if args.command == "cheat":
        return _cmd_cheat()
    if args.command == "screen":
        return _cmd_screen(args, config)
    if args.command == "connect":
        return _cmd_connect(args, config, db_path)
    if args.command == "serve":
        from .api import serve

        serve(db_path, config, port=args.port, open_browser=not args.no_browser)
        return 0
    if args.command == "app":
        return _cmd_app(args, config, db_path)
    if args.command == "seal":
        return _cmd_seal(args, config, db_path)
    if args.command == "vault":
        return _cmd_vault(args, config)
    if args.command == "export":
        return _cmd_export(args, config, db_path)
    if args.command == "uninstall":
        return _cmd_uninstall(args, config)
    if args.command in ("big", "stale", "dupes", "dead", "top"):
        return _cmd_finder(args, config, db_path)
    if args.command == "backup":
        return _cmd_backup(args, config, db_path)
    if args.command == "restore":
        return _cmd_restore(args, config)
    if args.command == "share":
        return _cmd_share(args, config, db_path)
    if args.command == "open":
        return _cmd_open_top(args, config, db_path)
    if args.command == "pin-top":
        return _cmd_pin_top(args, config, db_path)
    if args.command == "tag":
        return _cmd_tag(args, config, db_path)
    if args.command == "watch-status":
        return _cmd_watch_status(args, config, db_path)
    if args.command == "register-url":
        return _cmd_register_url(args)
    if args.command == "changelog":
        return _cmd_changelog(args)
    if args.command == "config":
        return _cmd_config(args, config)
    if args.command == "compact":
        return _cmd_compact(args, config, db_path)
    if args.command == "verify":
        return _cmd_verify(args, config, db_path)
    if args.command == "clip":
        # tools/ ships as loose scripts, not a package: load by path so an
        # installed copy finds the fetcher next to its own module tree.
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "autofind_fetch_clip", Path(__file__).resolve().parents[1] / "tools" / "fetch_clip.py")
        module = importlib.util.module_from_spec(cast(Any, spec))
        cast(Any, spec).loader.exec_module(module)
        return module.main()

    if args.command == "update":
        from .updater import (
            UpdateError,
            apply_update,
            check_update,
            current_version,
            download_update,
        )
        try:
            info = check_update()
        except UpdateError as exc:
            print(f"update check failed: {exc}", file=sys.stderr)
            return 1
        if args.check:
            if info:
                print(f"update available: v{current_version()} -> v{info['version']}")
                print(f"download: {info['url']}")
                print(f"checksum signature: {info.get('signature', 'missing')}")
            else:
                print(f"up to date (v{current_version()})")
            return 0
        if not info:
            print(f"up to date (v{current_version()})")
            return 0
        # An unsigned or unpinned checksum file is not fatal — old releases
        # predate signing — but the user deserves to know what was verified.
        state = info.get("signature", "missing")
        if state != "verified":
            print(f"warning: checksum file signature is {state}; "
                  f"only the SHA256 from the release was checked", file=sys.stderr)
        print(f"downloading v{info['version']} ({info.get('name', 'update')})...")
        try:
            # Both checks live inside the updater behind `if expected_sha256`;
            # without forwarding the hash from check_update() they are dead.
            sha256 = info.get("sha256")
            suffix = Path(info.get("name", "update.exe")).suffix.lower() or ".exe"
            staged = download_update(info["url"], info.get("size", 0), sha256, suffix=suffix)
            apply_update(staged, expected_sha256=sha256)
            print("update installed — restarting")
        except (UpdateError, OSError) as exc:
            print(f"update failed: {exc}", file=sys.stderr)
            return 1
        return 0

    if args.command == "autostart":
        return _cmd_autostart(args)
    if args.command == "shortcut":
        return _cmd_shortcut(args)
    if args.command == "install":
        return _cmd_install(args)
    if args.command == "pin":
        return _cmd_pin(args, config, db_path)
    if args.command == "note":
        return _cmd_note(args, config, db_path)
    if args.command == "pins":
        return _cmd_pins(args, config, db_path)
    if args.command == "saved":
        return _cmd_saved(args, config, db_path)
    if args.command == "alias":
        return _cmd_alias(args, config, db_path)
    if args.command == "sym":
        return _cmd_sym(args, config, db_path)
    if args.command == "import":
        return _cmd_import(args, config, db_path)
    return _cmd_stats(config, db_path, getattr(args, "verbose", False))


def _cmd_shortcut(args) -> int:
    from . import shortcut

    if not shortcut.supported():
        print("shortcuts are Windows-only for now", file=sys.stderr)
        return 1
    try:
        if args.action == "remove":
            removed = shortcut.remove(args.where)
            for path in removed:
                print(f"removed {path}")
            if not removed:
                print("nothing to remove")
            return 0
        written = shortcut.create(args.where)
    except Exception as exc:
        print(f"{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for path in written:
        print(f"created {path}")
    return 0


def _cmd_install(args) -> int:
    from . import autostart, shortcut

    code = 0
    if not args.no_autostart:
        try:
            command = autostart.enable()
            print(f"autostart on: {command}")
        except Exception as exc:
            print(f"autostart failed: {exc}", file=sys.stderr)
            code = 1
    if not args.no_shortcuts:
        try:
            for path in shortcut.create("all"):
                print(f"shortcut: {path}")
        except Exception as exc:
            print(f"shortcuts failed: {exc}", file=sys.stderr)
            code = 1
    print()
    print("start it now:   run.py app")
    print("turn it off:    autofind autostart off && autofind shortcut remove")
    return code


def _cmd_autostart(args) -> int:
    from . import autostart

    if args.action == "on":
        try:
            command = autostart.enable()
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(f"{autostart.VALUE_NAME} will start with Windows:")
        print(f"  {command}")
        print("turn it off with: autofind autostart off")
        return 0

    if args.action == "off":
        removed = autostart.disable()
        print("removed" if removed else "was not enabled")
        return 0

    state = autostart.status()
    if args.json:
        print(json.dumps(state, ensure_ascii=False))
        return 0
    if not state["supported"]:
        print("autostart is Windows-only for now")
        return 0
    print(f"{state['name']}: {'on' if state['enabled'] else 'off'}")
    print(f"command: {state.get('registered') or state['command']}")
    return 0


def _shell_binary() -> Path | None:
    """The native WebView2 shell, when it has been built for this layout."""
    import sys as _sys
    from pathlib import Path as _Path

    name = "autofind-shell.exe" if os.name == "nt" else "autofind-shell"
    if getattr(_sys, "frozen", False):
        meipass = getattr(_sys, "_MEIPASS", None)
        candidates = []
        if meipass:
            candidates.append(_Path(meipass) / name)
        candidates.append(_Path(_sys.executable).resolve().parent / name)
    else:
        candidates = [_Path(__file__).resolve().parent.parent
                      / "shell-app" / "target" / "release" / name]
    return next((c for c in candidates if c.is_file()), None)


def _cmd_app(args, config: IndexConfig, db_path: Path) -> int:
    from .app import open_app

    config.ensure_home()
    if args.browser:
        from .api import serve

        serve(db_path, config, port=args.port, open_browser=True)
        return 0
    # The Rust shell shows the window in tens of milliseconds (window first,
    # WebView2 after the backend answers) and stays resident like the kensaku
    # tray app. It has no tray icon or global hotkey of its own, so it only
    # replaces the pywebview path when neither was requested; pywebview stays
    # the fallback whenever the binary is missing.
    shell = _shell_binary() if (args.no_tray and args.no_hotkey) else None
    if shell is not None:
        import os
        import subprocess
        import sys

        env = os.environ.copy()
        env["PYTHON"] = sys.executable
        env["AUTOFIND_HOME"] = str(config.home)
        if getattr(sys, "frozen", False):
            env["AUTOFIND_FROZEN"] = "1"
        env["AUTOFIND_PORT"] = str(args.port)
        subprocess.Popen(
            [str(shell)],
            cwd=str(Path(__file__).resolve().parent.parent),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        return 0
    app_kwargs: dict = {
        "db_path": db_path,
        "config": config,
        "port": args.port,
        "tray": not args.no_tray,
        "start_hidden": args.hidden,
        "borderless": not args.windowed,
        "debug": args.debug,
    }
    if args.no_hotkey:
        app_kwargs["hotkey"] = None           # explicitly disabled
    elif args.hotkey:
        app_kwargs["hotkey"] = args.hotkey    # explicit override
    # Omitted otherwise: run_app reads the configured chord from hotkeys.json.
    code = open_app(**app_kwargs)
    if code != 0:
        # No window available: the UI still has to open somehow.
        from .api import serve

        print("falling back to the browser", file=sys.stderr)
        serve(db_path, config, port=args.port, open_browser=True)
        return 0
    return code


def _cmd_index(args, config: IndexConfig, db_path: Path) -> int:
    # A rebuild recreates every row; per-commit fsync only slows the crawl.
    # The index can be regenerated, so WAL durability is not needed here.
    os.environ.setdefault("AUTOFIND_FAST_INDEX", "1")
    from .indexer import run_index
    from .ocr import engine_report
    from .store import Store

    config.ensure_home()
    if args.no_ocr:
        config.ocr_enabled = False
    if getattr(args, "allow_sensitive", False):
        config.allow_sensitive = True
    embedder = get_embedder(args.embedder, config.model_dir)
    visual = get_visual_embedder(config.model_dir)
    store = Store(db_path, embedder.name, embedder.dim, vector_backend=config.vector_backend)
    try:
        started = time.perf_counter()
        stats = run_index(
            args.roots,
            config,
            store,
            embedder,
            visual,
            prune=args.prune,
            progress=None if args.quiet else _progress,
            workers=args.workers,
        )
        elapsed = time.perf_counter() - started
    finally:
        _record_roots(store, args.roots)
        store.close()

    print()
    print(f"text embedder  {embedder.name}")
    print(f"visual         {visual.name}")
    print(f"ocr            {engine_report(config.ocr_languages)['active'] or 'none'}")
    print(f"scanned        {stats.scanned}")
    print(f"indexed        {stats.indexed}")
    print(f"  of which images {stats.images}")
    print(f"skipped        {stats.skipped}")
    print(f"  duplicates   {stats.duplicates}")
    print(f"failed         {stats.failed}")
    print(f"chunks         {stats.chunks}")
    if stats.pruned:
        print(f"pruned         {stats.pruned}")
    if stats.rehashed:
        print(f"rehashed       {stats.rehashed}  (phash backfill for burst grouping)")
    if stats.sensitive:
        print(f"skipped private {stats.sensitive}")
        for path, reason in stats.sensitive_examples[:3]:
            print(f"  · {path}  ({reason})")
    print(f"time           {elapsed:.1f}s  ({stats.files_per_second:.1f} files/s)")
    if os.environ.get("AUTOFIND_SHOW_TIMINGS"):
        timings = " ".join(
            f"{key}={value:.2f}s" for key, value in sorted(stats.timings.items())
        )
        if timings:
            print(f"timings        {timings}")
    for path, error in stats.errors[:5]:
        print(f"  ! {path}: {error}", file=sys.stderr)
    return 0


def _server_search(config: IndexConfig, db_path: Path, args) -> dict | None:
    """Ask the running app server to search instead of opening the index here.

    Kensaku's cold CLI number comes from the same shape: their binary talks to
    a warm daemon. The app writes its port to `<home>/app.port` while it runs;
    one cheap HTTP GET with a hard deadline answers in single-digit
    milliseconds from a warm server, which beats every millisecond of local
    index loading (the sealed BM25 sidecar alone costs ~450 ms to decrypt).
    Any failure — no port file, dead server, wrong index, timeout — falls
    through to the local path without a word.
    """
    if getattr(args, "local", False):
        return None
    try:
        if db_path.resolve() != config.db_path.resolve():
            return None  # a custom --db is not what the server is serving
    except OSError:
        return None
    port = _read_app_port(config.home)
    if not port:
        return None
    # A leftover port file from a crashed session is common, and a failed
    # loopback connect costs ~2 s of SYN retries on Windows — the lock is the
    # only honest evidence that something is listening.
    from .applock import is_running

    if not is_running(config.home):
        return None
    query = " ".join(args.query)
    from http.client import HTTPConnection
    from urllib.parse import urlencode

    params = {"q": query, "limit": str(max(args.limit, 1)), "offset": str(args.offset)}
    if args.sort:
        params["sort"] = args.sort
    if args.kind:
        params["kind"] = args.kind
    path = f"/api/search?{urlencode(params)}"
    # This is an app-owned loopback endpoint, not a general web request.
    # Avoid loading proxy/redirect machinery or following a stale/miswired
    # listener to another host; retain the local fallback and socket timeout.
    conn = HTTPConnection("127.0.0.1", port, timeout=3)
    try:
        conn.request("GET", path, headers={"Connection": "close"})
        with conn.getresponse() as response:
            if not 200 <= response.status < 300:
                return None
            # A bad/miswired server must not be able to make the CLI buffer an
            # unbounded body into RAM; the local index remains the fallback.
            payload = json.loads(response.read(MAX_SERVER_RESPONSE_BYTES).decode("utf-8"))
    except Exception:
        return None
    finally:
        conn.close()
    if not isinstance(payload, dict):
        return None
    hits = payload.get("hits")
    if hits is None or (not hits and payload.get("ms", 0) and payload.get("total")):
        # an answer that clearly did not come from the search route
        return None
    return payload


def _read_app_port(home: Path) -> int | None:
    try:
        return int((home / "app.port").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def _print_search_payload(payload: dict, args) -> int:
    """Format a server payload exactly like the local path prints its page."""
    query = payload.get("query", "")
    elapsed_ms = payload.get("ms", 0)
    total = payload.get("total", 0)
    approx = bool(payload.get("approx"))
    hits = payload.get("hits", [])
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    if not hits:
        print(f"nothing found for «{query}» ({elapsed_ms:.0f} ms)")
        return 1
    chips = "  ".join(f"[{chip['label']}]" for chip in payload.get("chips") or [])
    header = (
        f"{len(hits)} of {'≈' if approx else ''}{total} in {elapsed_ms:.0f} ms — «{query}»"
    )
    print(header)
    if chips:
        print(chips)
    print()
    if args.files:
        for position, hit in enumerate(hits, start=1):
            print(f"{position:2}. {hit.get('score', 0):.4f}  {hit.get('path', '')}")
        return 0
    for position, hit in enumerate(hits, start=1):
        name = hit.get("path", "").rsplit("\\", 1)[-1].rsplit("/", 1)[-1]
        channels = "+".join(hit.get("channels") or [])
        print(f"{position:2}. {hit.get('score', 0):.4f}  [{channels}]  {name}")
        print(f"    {hit.get('path', '')}")
        if hit.get("snippet"):
            print(f"    {hit['snippet']}")
        print()
    return 0


def _cmd_search(args, config: IndexConfig, db_path: Path) -> int:
    # The running server answers in ~5 ms from a warm index; everything that
    # can go wrong with the delegation falls through to the local path below.
    served = _server_search(config, db_path, args)
    if served is not None:
        return _print_search_payload(served, args)

    from .personal import expand_aliases
    from .query import understand
    from .search import search_page
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}; run: autofind index <folder>", file=sys.stderr)
        return 2
    embedder = get_embedder(args.embedder, config.model_dir)
    store = Store(db_path, embedder.name, embedder.dim, readonly=True,
                  vector_backend=config.vector_backend, ram_bm25=False)
    try:
        query = " ".join(args.query)
        started = time.perf_counter()
        # Expand the dictionary before parsing, so `cv` behaves the same here as
        # it does in the window.
        query, applied = expand_aliases(store, query)
        page = search_page(
            store, embedder, query, limit=args.limit, offset=args.offset, sort=args.sort,
            parsed=understand(query), load_usage=True, applied=applied,
        )
        elapsed_ms = (time.perf_counter() - started) * 1000
    finally:
        store.close()

    if args.json:
        payload = {
            "query": query,
            "ms": round(elapsed_ms, 1),
            "total": page.total,
            "approx": page.approx,
            "sort": page.sort,
            "chips": page.chips,
            "hits": [
                {
                    "path": hit.path,
                    "kind": hit.kind,
                    "score": hit.score,
                    "channels": list(hit.channels),
                    "snippet": hit.snippet,
                    "mtime": hit.mtime,
                    "size": hit.size,
                }
                for hit in page.hits
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if not page.hits:
        print(f"nothing found for «{query}» ({elapsed_ms:.0f} ms)")
        return 1

    chips = "  ".join(f"[{chip['label']}]" for chip in page.chips)
    header = f"{len(page.hits)} of {'≈' if page.approx else ''}{page.total} in {elapsed_ms:.0f} ms — «{query}»"
    print(header)
    if chips:
        print(chips)
    print()
    if args.files:
        for position, hit in enumerate(page.hits, start=1):
            print(f"{position:2}. {hit.score:.4f}  {hit.path}")
        return 0

    for position, hit in enumerate(page.hits, start=1):
        channels = "+".join(hit.channels)
        print(f"{position:2}. {hit.score:.4f}  [{channels}]  {hit.name}")
        print(f"    {hit.path}")
        if hit.snippet:
            print(f"    {hit.snippet}")
        print()
    return 0


def _cmd_screen(args, config: IndexConfig) -> int:
    """Screen-memory mode: capture, search, or guaranteed-erase."""
    from .screen_memory import ScreenMemory

    memory = ScreenMemory(config.home, create=args.action in ("now", "search"))
    if args.action == "status":
        state = {
            "home": str(config.home),
            "frames": memory.frame_count() if memory.db_path.exists() else 0,
            "key": memory.key_path.exists(),
        }
        print(json.dumps(state, ensure_ascii=False, indent=2) if args.json else
              f"screen memory: {state['frames']} frame(s), key {'present' if state['key'] else 'absent'}")
        return 0
    if args.action == "now":
        if args.text:
            frame_id = memory.capture_text("cli", args.text)
            payload = {"id": frame_id, "text": args.text}
        else:
            payload = memory.capture_screen(config=config)
        if args.json:
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"captured #{payload['id']}: {payload.get('text', '')[:160]}")
        return 0
    if args.action == "search":
        query = args.query or ""
        hits = memory.search(query)
        if args.json:
            print(json.dumps({"query": query, "hits": hits}, ensure_ascii=False, indent=2))
        elif not hits:
            print(f"nothing in screen memory for «{query}»")
        else:
            for hit in hits:
                print(f"{hit['id']:5}. {hit['day']:<10} {hit['snippet'][:160]}")
        return 0 if hits or args.json else 1
    if args.action == "erase":
        result = memory.erase_all()
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"erased: {', '.join(result['removed']) or 'nothing'}; key gone: {result['erasable']}")
        return 0
    return 0


def _cmd_connect(args, config: IndexConfig, db_path: Path) -> int:
    from . import connect

    transport = args.transport
    value = connect.entry(transport, config, args.port, db_path)

    if args.target == "print":
        print(connect.snippet(transport, config, args.port, db_path))
        return 0

    chosen = connect.targets() if args.target == "all" else [connect.find(args.target)]
    chosen = [target for target in chosen if target is not None]
    if not chosen:
        print(f"unknown target: {args.target}", file=sys.stderr)
        return 2

    results: list[dict[str, object]] = []
    for target in chosen:
        exists = target.path.exists()
        # "all" only touches configs that already exist: creating a Cursor config
        # on a machine without Cursor is noise, not a feature.
        if args.target == "all" and not exists:
            results.append({"target": target.name, "path": str(target.path), "skipped": "not installed"})
            continue
        changed, message = connect.write(target, value, dry_run=not args.write)
        results.append({
            "target": target.name,
            "path": str(target.path),
            "written": bool(args.write) and changed,
            "message": message,
        })

    if args.json:
        print(json.dumps({"transport": transport, "results": results}, ensure_ascii=False, indent=2))
        return 0

    for item in results:
        if item.get("skipped"):
            print(f"  {item['target']:<16} пропущено ({item['skipped']})")
            continue
        verb = "записано" if item["written"] else "будет записано (--write, чтобы применить)"
        print(f"  {item['target']:<16} {verb}: {item['path']}")
        if not args.write:
            print()
            print(item["message"])
    if transport == "http":
        print(f"\nтокен лежит в {config.home / connect.TOKEN_FILE}; приложение должно быть запущено")
    else:
        print("\nклиент запустит `autofind mcp` сам, приложение может быть закрыто")
    return 0


def _cmd_cheat() -> int:
    from .query import cheat_sheet

    print("грамматика запроса\n")
    for syntax, meaning in cheat_sheet():
        print(f"  {syntax:<22} {meaning}")
    print("\nобычные фразы тоже работают:")
    for example in (
        "скриншоты за прошлую неделю",
        "самые большие файлы",
        "3 дня назад ошибка",
        "вчерашние документы",
        "pdf про индексы",
    ):
        print(f"  {example}")
    return 0


def _cmd_watch(args, config: IndexConfig, db_path: Path) -> int:
    from .watch import Watcher, watch_forever

    config.ensure_home()
    if getattr(args, "allow_sensitive", False):
        config.allow_sensitive = True

    def report(changed: list[str], removed: list[str], result: dict) -> None:
        parts = []
        if result.get("indexed"):
            parts.append(f"{result['indexed']} updated")
        if result.get("removed"):
            parts.append(f"{result['removed']} removed")
        if result.get("failed"):
            parts.append(f"{result['failed']} failed")
        stamp = time.strftime("%H:%M:%S")
        print(f"  {stamp}  {', '.join(parts) or 'no change'}")
        for path in (changed[:2] + removed[:1]):
            print(f"          {path}")

    watcher = Watcher(
        args.roots,
        config,
        db_path,
        interval=args.interval,
        settle=args.settle,
        on_batch=report,
    )
    return watch_forever(watcher)


def _cmd_eval(args, config: IndexConfig, db_path: Path) -> int:
    from .evaluate import compare_channels, evaluate, format_report, load_labels
    from .store import Store

    if args.limit <= 0 or args.candidates <= 0:
        print("eval limit and candidates must be positive", file=sys.stderr)
        return 2

    if not db_path.exists():
        print(f"no index at {db_path}; run: autofind index <folder>", file=sys.stderr)
        return 2
    try:
        labels = load_labels(args.labels)
    except (OSError, ValueError) as exc:
        print(f"cannot read labels: {exc}", file=sys.stderr)
        return 2

    embedder = get_embedder("auto", config.model_dir)
    store = Store(db_path, embedder.name, embedder.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        report = evaluate(store, embedder, labels, limit=args.limit, candidates=args.candidates)
        ablation = (
            compare_channels(store, embedder, labels, limit=args.limit, candidates=args.candidates)
            if args.ablate
            else {}
        )
    finally:
        store.close()

    if args.json:
        payload = report.as_dict()
        if ablation:
            payload["ablation"] = {name: value.as_dict() for name, value in ablation.items()}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print(format_report(report, verbose=args.verbose))
    if ablation:
        print("\nablation")
        for name, value in ablation.items():
            print(
                f"  {name:<7} recall@{args.limit} {value.recall:.3f}   mrr {value.mrr:.3f}   "
                f"p95 {value.latency['p95']:.1f} ms"
            )
    return 0


def _cmd_doctor(args, config: IndexConfig, db_path: Path) -> int:
    from .doctor import collect as collect_doctor
    from .doctor import format_report as format_doctor

    data = collect_doctor(config, db_path)
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    print(format_doctor(data))
    return 0


def _cmd_ocr(args, config: IndexConfig) -> int:
    from .ocr import OcrUnavailable, coverage, ocr_image
    from .ocr import engine as ocr_engine
    from .ocr import languages as ocr_languages

    if args.action == "languages":
        cover = coverage()
        if args.json:
            print(json.dumps(cover, ensure_ascii=False, indent=2))
            return 0
        print(f"windows packs  {', '.join(cover['windows']) or 'none'}")
        print(f"models         {', '.join(cover['models']) or 'none'}")
        print(f"readable now   {cover['total']} languages")
        missing = [model for model in ocr_languages.MODELS if model not in cover["models"]]
        if missing:
            print(f"one download   {', '.join(missing)}  (autofind ocr download all)")
        for language in cover["languages"]:
            print(f"  {language['tag']:<8} {language['name']:<18} {language['hello']}")
        return 0

    if args.action == "download":
        target = (args.target or "all").lower()
        if target == "indra":
            # The accurate tier is its own pinned pack with its own downloader;
            # it is not a rapidocr script model.
            from .ocr import indra

            def _progress(name: str, done: int, total: int) -> None:
                if total:
                    sys.stderr.write(f"\r  {name:<14} {done / 1048576:7.1f} / {total / 1048576:7.1f} MB")
                    if done == total:
                        sys.stderr.write("\n")
                sys.stderr.flush()

            try:
                directory = indra.download_pack(progress=_progress)
                problem = indra.verify_pack()
            except (RuntimeError, OSError) as exc:
                print(f"download failed: {exc}", file=sys.stderr)
                return 1
            if problem is not None:
                print(f"download failed: {problem}", file=sys.stderr)
                return 1
            print(f"indra ready in {directory}")
            return 0
        if target not in ("all", "*") and target not in ocr_languages.MODELS:
            print(f"unknown OCR model: {target}. available: {', '.join(ocr_languages.MODELS)}", file=sys.stderr)
            return 2
        models = list(ocr_languages.MODELS) if target in ("all", "*") else [target]
        if "indra" in models:
            models.remove("indra")  # not a rapidocr model; download it explicitly
        failed = 0
        for model in models:
            if model in ("multi",):
                continue  # ships with the package
            engine = ocr_engine.RapidOcrMulti(model)
            print(f"{model:<12}", end=" ", flush=True)
            try:
                engine.recognize(_probe_image())
            except Exception as exc:
                failed += 1
                print(f"failed: {str(exc)[:120]}")
                continue
            print("ok")
        print(f"models on disk: {', '.join(sorted(ocr_engine.downloaded_models())) or 'none'}")
        return 1 if failed else 0

    if not args.target:
        print("usage: autofind ocr read <image> [--lang korean]", file=sys.stderr)
        return 2
    lang = (getattr(args, "lang", None) or "").lower()
    if lang and lang not in ocr_languages.MODELS:
        print(f"unknown OCR model: {lang}. available: {', '.join(ocr_languages.MODELS)}", file=sys.stderr)
        return 2
    preferred = f"rapidocr:{lang}" if lang else None
    # Match the indexer's OCR settings so `autofind ocr read` reads a screenshot
    # exactly the way indexing did (CJK fallback and its model/keys included).
    try:
        result = ocr_image(
            args.target, config.ocr_languages, preferred,
            cjk=config.ocr_cjk,
            cjk_model=config.ocr_cjk_model,
            cjk_keys=config.ocr_cjk_keys,
        )
    except (OcrUnavailable, OSError) as exc:
        print(f"OCR failed: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps({"engine": result.engine, "text": result.text}, ensure_ascii=False, indent=2))
    else:
        print(f"[{result.engine}]")
        print(result.text)
    return 0


def _cmd_model(args, config: IndexConfig) -> int:
    """Download or inspect a pinned model pack (README: `autofind model download e5`)."""
    from . import models as model_packs

    if args.pack not in model_packs.PACKS:
        print(f"unknown pack: {args.pack}. available: {', '.join(model_packs.PACKS)}",
              file=sys.stderr)
        return 2
    status = model_packs.pack_status(args.pack)
    if args.action == "status":
        print(json.dumps(status, ensure_ascii=False, indent=2))
        return 0 if status["available"] else 1
    if status["available"]:
        print(f"{args.pack} is already in place: {status['pack_dir']}")
        return 0

    def progress(name: str, done: int, total: int) -> None:
        if total:
            sys.stderr.write(f"\r  {name:<18} {done / 1048576:7.1f} / {total / 1048576:7.1f} MB")
            if done == total:
                sys.stderr.write("\n")
        sys.stderr.flush()

    try:
        directory = model_packs.download_pack(args.pack, progress=progress)
    except (RuntimeError, OSError) as exc:
        print(f"download failed: {exc}", file=sys.stderr)
        return 1
    print(f"{args.pack} ready in {directory}")
    return 0


def _probe_image():
    """An image with text on it, so the recogniser actually loads its model.

    A blank canvas only exercises the detector: rapidocr builds the recognition
    model lazily, on the first text box it finds, so `download` against a blank
    image reports success and downloads nothing.
    """
    from PIL import Image, ImageDraw, ImageFont

    image = Image.new("RGB", (480, 120), "white")
    draw = ImageDraw.Draw(image)
    try:
        font = ImageFont.load_default(size=56)
    except TypeError:  # Pillow < 10 has no size argument
        font = ImageFont.load_default()
    draw.text((20, 30), "Test 123 hello", font=font, fill="black")
    return image


def _cmd_privacy(args, config: IndexConfig, db_path: Path) -> int:
    from .privacy import indexed_sensitive, purge_indexed
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    embedder = get_embedder("auto", config.model_dir)
    if args.action == "purge":
        from .applock import release, try_acquire

        lock = try_acquire(config.home)
        if lock is None:
            print("privacy purge failed: close AutoFind before deleting index artifacts", file=sys.stderr)
            return 1
        try:
            store = Store(db_path, embedder.name, embedder.dim, vector_backend=config.vector_backend)
            try:
                result = purge_indexed(store, categories=config.privacy_categories)
            finally:
                store.close()
        except (OSError, sqlite3.Error) as exc:
            print(f"privacy purge failed: {exc}", file=sys.stderr)
            return 1
        finally:
            release(lock)
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"removed {result['removed']} sensitive file(s) from the index")
            for path in result["files"]:
                print(f"  · {path}")
        return 0

    store = Store(db_path, embedder.name, embedder.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        found = indexed_sensitive(store, categories=config.privacy_categories)
    finally:
        store.close()
    if args.json:
        print(json.dumps({"count": len(found), "files": found}, ensure_ascii=False, indent=2))
        return 0
    if not found:
        print("no sensitive files in the index")
        return 0
    print(f"{len(found)} file(s) the filter would skip today:")
    for item in found:
        print(f"  {item['reason']:<32} {item['path']}")
    print("\nremove them with: autofind privacy purge")
    return 0


def _cmd_stats(config: IndexConfig, db_path: Path, verbose: bool = False) -> int:
    from collections import Counter

    from .ocr import engine_report
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}")
        return 2
    embedder = get_embedder("auto", config.model_dir)
    visual = get_visual_embedder(config.model_dir)
    store = Store(db_path, embedder.name, embedder.dim, readonly=True, vector_backend=config.vector_backend)
    by_kind: Counter[str] = Counter()
    by_ext: Counter[str] = Counter()
    try:
        stats = store.stats()
        symbols = store.symbol_count()
        pins = len(store.pinned_ids())
        if verbose:
            # Count in SQL scan order, keeping Python suffix semantics and
            # Counter's first-seen tie ordering without retaining every row.
            cursor = store.conn.execute("SELECT kind, name FROM files")
            try:
                cursor.row_factory = None
                for kind, name in cursor:
                    by_kind[str(kind)] += 1
                    by_ext[Path(name).suffix.lower() or "(none)"] += 1
            finally:
                cursor.close()
    finally:
        store.close()
    print(f"db             {db_path}")
    print(f"text embedder  {embedder.name}")
    print(f"visual         {visual.name}")
    print(f"ocr            {engine_report(config.ocr_languages)['active'] or 'none'}")
    print(f"files          {stats['files']}")
    print(f"chunks         {stats['chunks']}")
    print(f"images         {stats['images']}  (с OCR-текстом: {stats['ocr_images']})")
    print(f"vectors        {stats['vectors']}")
    print(f"definitions    {symbols}")
    print(f"pinned         {pins}")
    print(f"size           {stats['db_bytes'] / 1024 / 1024:.1f} MB")
    if verbose:
        print("kinds:")
        for kind, count in by_kind.most_common():
            print(f"  {kind:<16} {count}")
        print("top extensions:")
        for ext, count in by_ext.most_common(20):
            print(f"  {ext:<16} {count}")
    return 0


def _open_store(config: IndexConfig, db_path: Path, readonly: bool = True) -> Store:
    from .store import Store

    embedder = get_embedder("auto", config.model_dir)
    return Store(
        db_path, embedder.name, embedder.dim,
        readonly=readonly, vector_backend=config.vector_backend,
    )


def _resolve_file_target(store: Store, target: str) -> int:
    """Resolve a SQLite-sized decimal id first, otherwise use path matching."""
    if target.isdecimal():
        try:
            candidate = int(target)
        except ValueError:
            candidate = 0
        if 0 < candidate <= (1 << 63) - 1:
            row = store.file_by_id(candidate)
            if row:
                return int(row["id"])
    # Paths retain forgiving slash and case matching, including digit-like
    # names that are not valid database ids.
    return int(store.resolve_paths([target]).get(target, 0))


def _cmd_pin(args, config: IndexConfig, db_path: Path) -> int:
    from .personal import pin

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=False)
    try:
        target = args.target.strip()
        file_id = _resolve_file_target(store, target)
        if not file_id:
            print(f"not in the index: {target}", file=sys.stderr)
            return 1
        state = pin(store, file_id, not args.off)
        store.commit()
        row = store.file_by_id(file_id)
    finally:
        store.close()
    if args.json:
        print(json.dumps({"id": file_id, "pinned": state, "path": cast(sqlite3.Row, row)["path"]}, ensure_ascii=False))
    else:
        print(f"{'pinned' if state else 'unpinned'} {cast(sqlite3.Row, row)['path']}")
    return 0


def _cmd_backup(args, config: IndexConfig, db_path: Path) -> int:
    """A timestamped ZIP of the whole index: safe to copy, safe to restore."""
    from .transfer import export_index

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    target_dir = Path(args.to_dir) if args.to_dir else _default_backup_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    archive = target_dir / f"autofind-backup-{stamp}.zip"
    manifest = export_index(db_path, archive)
    print(f"backup: {archive}")
    print(f"  files in archive: {len(manifest['entries'])}")
    return 0


def _cmd_restore(args, config: IndexConfig) -> int:
    """Restore a backup with the same verified path the API/transfer layer uses."""
    from .applock import release, try_acquire
    from .transfer import import_index, import_status

    # Restore stages an entire profile under AUTOFIND_HOME, including its
    # index.db sidecars. Do not silently overwrite that database when the
    # global --db flag names a different one.
    requested_db = getattr(args, "db", None)
    if requested_db is not None:
        try:
            same_index = Path(requested_db).expanduser().resolve() == config.db_path.resolve()
        except (OSError, RuntimeError):
            same_index = False
        if not same_index:
            print("restore targets AUTOFIND_HOME/index.db; --db must match that profile", file=sys.stderr)
            return 2

    archive = Path(args.archive).expanduser()
    if not archive.is_file():
        print(f"no archive at {archive}", file=sys.stderr)
        return 2
    # A running desktop app holds live SQLite connections and mmapped sidecars.
    # Hold the same instance lock for the entire restore so a concurrent launch
    # cannot reopen half-installed data.
    lock = try_acquire(config.home)
    if lock is None:
        print("restore failed: close AutoFind before restoring an index", file=sys.stderr)
        return 1
    try:
        manifest = import_index(archive, config.home, force=bool(args.force))
    except (ValueError, FileExistsError, OSError) as exc:
        print(f"restore failed: {exc}", file=sys.stderr)
        return 1
    finally:
        release(lock)
    if args.json:
        print(json.dumps(manifest, ensure_ascii=False))
    else:
        print(import_status(manifest))
        print(f"index home: {config.home}")
    return 0


def _results_markdown(store, embedder, query: str, limit: int) -> str:
    from .personal import expand_aliases
    from .query import understand
    from .search import search_page

    expanded, applied = expand_aliases(store, query)
    page = search_page(store, embedder, expanded, limit=limit,
                       parsed=understand(expanded), load_usage=True, applied=applied)
    lines = [f"# AutoFind: {query}", ""]
    for hit in page.hits:
        lines.append(f"- **{hit.name}** — `{hit.path}` ({hit.kind}, {hit.size} B)")
        if hit.snippet:
            lines.append(f"  > {hit.snippet[:160]}")
    return "\n".join(lines)


def _cmd_share(args, config: IndexConfig, db_path: Path) -> int:
    """Results as markdown straight onto the clipboard: chat-ready."""
    from .embed import get_embedder
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    emb = get_embedder("auto", config.model_dir)
    store = Store(db_path, emb.name, emb.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        text = _results_markdown(store, emb, args.query, args.limit)
    finally:
        store.close()
    try:
        import subprocess
        subprocess.run(["clip"], input=text.encode("utf-16-le"), check=True)
        print(f"copied {text.count(chr(10))} lines to the clipboard")
        return 0
    except (OSError, subprocess.CalledProcessError):
        print(text)
        return 0


def _top_hit(store, embedder, query: str):
    from .personal import expand_aliases
    from .query import understand
    from .search import search_page

    expanded, applied = expand_aliases(store, query)
    page = search_page(store, embedder, expanded, limit=1,
                       parsed=understand(expanded), load_usage=True, applied=applied)
    return page.hits[0] if page.hits else None


def _cmd_open_top(args, config: IndexConfig, db_path: Path) -> int:
    """`autofind open invoice` - the best hit opens, no UI round trip."""
    from .embed import get_embedder
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    emb = get_embedder("auto", config.model_dir)
    store = Store(db_path, emb.name, emb.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        hit = _top_hit(store, emb, args.query)
    finally:
        store.close()
    if hit is None:
        print("no results", file=sys.stderr)
        return 1
    try:
        os.startfile(hit.path)
    except (OSError, AttributeError) as exc:
        print(f"cannot open {hit.path}: {exc}", file=sys.stderr)
        return 1
    # Match the GUI: only a successful open feeds frecency and top files.
    # An unavailable writer must not turn an already successful open into
    # a failed command. Recheck the file ID in case the index changed meanwhile.
    try:
        writer = Store(db_path, emb.name, emb.dim, readonly=False,
                       vector_backend=config.vector_backend)
        try:
            row = writer.file_by_id(int(hit.file_id))
            if row is not None and row["path"] == hit.path:
                writer.record_open(int(hit.file_id))
                writer.commit()
        finally:
            writer.close()
    except (sqlite3.Error, OSError, RuntimeError):
        pass
    print(hit.path)
    return 0


def _cmd_pin_top(args, config: IndexConfig, db_path: Path) -> int:
    """Pin the top hit of a query without leaving the terminal."""
    from .embed import get_embedder
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    emb = get_embedder("auto", config.model_dir)
    store = Store(db_path, emb.name, emb.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        hit = _top_hit(store, emb, args.query)
    finally:
        store.close()
    if hit is None:
        print("no results", file=sys.stderr)
        return 1
    store = _open_store(config, db_path, readonly=False)
    try:
        # The last rowid can be reused after indexing removes a file. Verify
        # the selected path under the same writer transaction as the pin.
        store.conn.execute("BEGIN IMMEDIATE")
        row = store.file_by_id(int(hit.file_id))
        if row is None or row["path"] != hit.path:
            print("index changed since search; retry pin-top", file=sys.stderr)
            return 1
        store.set_pin(int(hit.file_id), True)
        store.commit()
        print(f"pinned {hit.path}")
    finally:
        store.close()
    return 0


def _cmd_tag(args, config: IndexConfig, db_path: Path) -> int:
    tag = " ".join(str(args.tag or "").split())[:64]
    if not tag:
        print("tag required", file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=False)
    try:
        target = args.target.strip()
        file_id = _resolve_file_target(store, target)
        if not file_id:
            print(f"not in the index: {target}", file=sys.stderr)
            return 1
        store.set_tag(file_id, tag, on=not args.off)
        store.commit()
        print(("tag removed" if args.off else "tagged") + f": {tag}")
    finally:
        store.close()
    return 0


def _cmd_watch_status(args, config: IndexConfig, db_path: Path) -> int:
    """Which roots are watched and whether the watcher is alive."""
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path)
    try:
        try:
            roots = json.loads(store.get_meta(ROOTS_META_KEY) or "[]")
            if not isinstance(roots, list):
                roots = []
        except (ValueError, TypeError):
            roots = []
        if not roots:
            # Legacy index that predates the roots metadata: report real
            # mount prefixes instead of `substr(path,1,3)` (always "C:\\" on
            # Windows, a broken "/ho" fragment on POSIX).
            roots = sorted({
                _path_root(row[0]) for row in store.conn.execute("SELECT path FROM files")
            })
    finally:
        store.close()
    # The marker is evidence only when its PID can actually be checked.
    alive = "no"
    lock = Path(str(db_path) + ".watch")
    try:
        pid = int(lock.read_text(encoding="utf-8").strip())
        import psutil
        alive = "yes" if pid > 0 and psutil.pid_exists(pid) else "no"
    except FileNotFoundError:
        pass  # the watcher may have stopped since the roots were loaded
    except (ValueError, OSError, ImportError):
        alive = "unknown"
    print(f"watcher alive: {alive}")
    for root in roots:
        print(f"  root: {root}")
    return 0


def _cmd_register_url(args) -> int:
    """autofind://search?q=... from the Run dialog or any app."""
    import winreg

    key_path = r"Software\Classes\autofind"
    if args.remove:
        try:
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path + r"\shell\open\command")
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path + r"\shell\open")
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path + r"\shell")
            winreg.DeleteKey(winreg.HKEY_CURRENT_USER, key_path)
            print("autofind:// handler removed")
        except FileNotFoundError:
            print("no handler registered")
        except PermissionError:
            print("could not remove the handler: another process holds the key", file=sys.stderr)
            return 1
        return 0
    command = f'"{sys.executable}" "{Path(__file__).resolve().parent.parent / "run.py"}" --url "%1"'
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path) as key:
        winreg.SetValueEx(key, "URL Protocol", 0, winreg.REG_SZ, "")
        winreg.SetValueEx(key, None, 0, winreg.REG_SZ, "URL:AutoFind Search")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, key_path + r"\shell\open\command") as key:
        winreg.SetValueEx(key, None, 0, winreg.REG_SZ, command)
    print("autofind:// registered")
    return 0


def _cmd_changelog(args) -> int:
    for name in ("WHATSNEW.TXT", "CHANGELOG.md"):
        path = Path(__file__).resolve().parent.parent / name
        if path.exists():
            from itertools import islice

            with open(path, encoding="utf-8", errors="replace") as fh:
                lines = list(islice(fh, max(0, args.lines)))
            print("\n".join(line.rstrip("\n") for line in lines))
            return 0
    print("no changelog file in this build")
    return 0


def _cmd_config(args, config: IndexConfig) -> int:
    """Show or set a preference the app actually reads.

    `prefs.json` had no readers: the command printed success while nothing
    changed. Settings now go to settings.json (read by IndexConfig) and the
    window flag goes to window.txt (read by the native shell). The fallback
    window.json belongs to the Python window and is not modified.
    """
    import re

    from .config import MAX_FILE_BYTES, read_settings, save_settings

    settings = read_settings(config.home)

    def window_start_minimized(value: bool | None = None) -> bool:
        path = config.home / "window.txt"
        defaults = ["0", "0", "920", "720", "0", "0", "0"]
        try:
            parts = path.read_text(encoding="utf-8").split()
            if len(parts) < 5:
                parts = defaults
            else:
                # Match the native shell's geometry validation before filling
                # legacy five-field records with the two optional flags.
                for field in parts[:4]:
                    if not re.fullmatch(r"[+-]?[0-9]+", field) or not -(2**31) <= int(field) < 2**31:
                        raise ValueError("invalid native window geometry")
                parts += ["0"] * (7 - len(parts))
        except (OSError, ValueError):
            parts = defaults
        if value is None:
            return parts[5].lower() in ("1", "true", "yes", "on")
        parts[5] = "1" if value else "0"
        config.ensure_home()
        path.write_text(" ".join(parts[:7]), encoding="utf-8")
        return value

    effective = {
        "start_minimized": window_start_minimized(),
        "content_skip_over_mb": config.content_skip_over_mb,
        "excluded_dirs": sorted(config.excluded_dirs),
    }
    if not args.key:
        print(json.dumps({**settings, **effective}, indent=2, ensure_ascii=False))
        return 0
    if args.key not in ("start_minimized", "content_skip_over_mb", "excluded_dirs"):
        print(f"unknown setting: {args.key} "
              "(start_minimized, content_skip_over_mb, excluded_dirs)",
              file=sys.stderr)
        return 2
    if args.value is None:
        print(json.dumps(effective[args.key], indent=2, ensure_ascii=False))
        return 0
    raw = args.value
    if args.key == "excluded_dirs":
        # A JSON array replaces the built-in list. An empty array means "index
        # even build/dist/node_modules" — useful only for a deliberate crawl.
        try:
            names = json.loads(raw)
        except ValueError:
            print("excluded_dirs expects a JSON array of directory names", file=sys.stderr)
            return 2
        if not isinstance(names, list) or any(
            not isinstance(name, str) or not name or "/" in name or "\\" in name
            for name in names
        ):
            print("excluded_dirs expects plain directory names, not paths", file=sys.stderr)
            return 2
        value: object = names
    elif args.key == "start_minimized":
        if raw.lower() in ("on", "true", "1"):
            value = True
        elif raw.lower() in ("off", "false", "0"):
            value = False
        else:
            print("start_minimized expects on/off", file=sys.stderr)
            return 2
    else:
        try:
            value = int(raw)
        except ValueError:
            print(f"{args.key} expects an integer number of MB", file=sys.stderr)
            return 2
        limit = MAX_FILE_BYTES // (1024 * 1024)
        if not 0 <= value <= limit:
            print(f"{args.key} must be between 0 and {limit} MB", file=sys.stderr)
            return 2
    try:
        config.ensure_home()
        if args.key == "start_minimized":
            window_start_minimized(bool(value))
        else:
            settings[args.key] = value
            save_settings(config.home, settings)
    except OSError as exc:
        print(f"cannot save setting {args.key}: {exc}", file=sys.stderr)
        return 2
    print(f"{args.key} = {value!r}")
    return 0


def _cmd_finder(args, config: IndexConfig, db_path: Path) -> int:
    """big / stale / dupes / dead / top — corpus questions, one SQL each."""
    import math

    from . import finders

    # argparse's float type accepts NaN and infinity; the size conversion and
    # SQLite's signed 64-bit integer binding cannot handle those thresholds.
    if args.command == "big":
        threshold = args.min_mb * 1048576
        if not math.isfinite(threshold) or not -(1 << 63) <= threshold < (1 << 63):
            print("big threshold must be a finite size within SQLite integer range", file=sys.stderr)
            return 2
    if args.command == "stale" and not math.isfinite(args.days * 86400):
        print("stale threshold must be a finite number of days", file=sys.stderr)
        return 2
    if args.command == "dead" and args.limit < 0:
        print("dead --limit must be non-negative", file=sys.stderr)
        return 2
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    # `dead --prune` writes; the default read-only store made it fail with
    # "attempt to write a readonly database" after printing the report.
    store = _open_store(config, db_path, readonly=not getattr(args, "prune", False))
    try:
        if args.command == "big":
            rows = finders.biggest(store.conn, min_mb=args.min_mb, limit=args.limit)
        elif args.command == "stale":
            rows = finders.stale(store.conn, days=args.days, limit=args.limit)
        elif args.command == "dupes":
            rows = finders.duplicates(store.conn, limit=args.limit)
        elif args.command == "dead":
            rows = finders.dead_paths(store.conn, limit=args.limit)
            if args.prune and rows:
                removed = finders.prune_dead(store, rows)
                print(f"pruned {removed} dead paths", file=sys.stderr if args.json else sys.stdout)
        else:  # top
            rows = finders.most_opened(store.conn, limit=args.limit)
    finally:
        store.close()

    if args.json:
        print(json.dumps(
            [{"name": r.name, "path": r.path, "kind": r.kind, "size": r.size,
              "mtime": r.mtime, "score": r.score} for r in rows],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not rows:
        print("nothing found")
        return 0
    for r in rows:
        size_mb = r.size / 1048576
        print(f"  {size_mb:9.1f} MB  {r.path}" if args.command == "big"
              else f"  {r.score:>6}  {r.path}")
    return 0


def _cmd_compact(args, config: IndexConfig, db_path: Path) -> int:
    """Explicit maintenance only: optional FTS merge, then physical compaction."""
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    from .applock import release, try_acquire

    lock = try_acquire(config.home)
    if lock is None:
        print("compact failed: close AutoFind before compacting the index", file=sys.stderr)
        return 1
    store = None
    try:
        store = _open_store(config, db_path, readonly=False)
        t0 = time.perf_counter()
        store.commit()
        if store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            print("compact failed: index WAL is in use; close other readers", file=sys.stderr)
            return 1
        before = db_path.stat().st_size
        if args.deep and not store.sealed:
            # Merge FTS segments (including deleted postings) before VACUUM
            # releases the freed pages. Sealed indexes have no plaintext FTS.
            store.conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES('optimize')")
            store.commit()
        store.conn.execute("VACUUM")
        store.commit()
        if store.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
            print("compact completed, but WAL is still in use; retry with readers closed", file=sys.stderr)
            return 1
        after = db_path.stat().st_size
        print(f"compacted in {time.perf_counter() - t0:.1f}s ({before:,} -> {after:,} bytes)")
        return 0
    except (OSError, sqlite3.Error, RuntimeError) as exc:
        if store is not None:
            try:
                store.rollback()
            except sqlite3.Error:
                pass  # preserve the primary failure if SQLite already aborted
        print(f"compact failed: {exc}", file=sys.stderr)
        return 1
    finally:
        try:
            if store is not None:
                store.close()
        finally:
            release(lock)


def _cmd_verify(args, config: IndexConfig, db_path: Path) -> int:
    """Index vs disk: missing paths, changed sizes, and a --prune that drops them."""
    from . import finders

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=not args.prune)
    try:
        rows = store.conn.execute("SELECT id, path, size, mtime FROM files").fetchall()
        missing = []
        changed = 0
        unavailable = 0
        for row in rows:
            try:
                st = os.stat(row["path"])
            except (FileNotFoundError, NotADirectoryError):
                missing.append((int(row["id"]), row["path"]))
                continue
            except (OSError, ValueError):
                unavailable += 1
                continue
            # The indexer treats a file as changed on size *or* mtime; verify
            # has to use the same rule or it silently misses edited files.
            if (st.st_size != int(row["size"] or 0)
                    or abs(st.st_mtime - float(row["mtime"] or 0)) >= 1e-6):
                changed += 1
        for _, path in missing:
            print(f"  missing: {path}")
        status = f"checked {len(rows)}: {len(missing)} missing, {changed} changed"
        if unavailable:
            status += f", {unavailable} unavailable"
        print(status)
        if args.prune and missing:
            found = [finders.Found(path=path, name="", kind="", size=0, mtime=0)
                     for _, path in missing]
            removed = finders.prune_dead(store, found)
            print(f"pruned {removed} missing paths")
    finally:
        store.close()
    return 0


def _cmd_note(args, config: IndexConfig, db_path: Path) -> int:
    """Set, replace or clear the human note on one file."""
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=False)
    try:
        target = args.target.strip()
        file_id = _resolve_file_target(store, target)
        if not file_id:
            print(f"not in the index: {target}", file=sys.stderr)
            return 1
        text = " ".join(args.text or []).strip()
        if args.off or not text:
            store.set_note(file_id, None)
            print("note cleared")
        else:
            store.set_note(file_id, text)
            print(f"note saved on {target}")
    finally:
        store.close()
    return 0


def _cmd_pins(args, config: IndexConfig, db_path: Path) -> int:
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path)
    try:
        rows = store.pinned_rows(limit=200)
    finally:
        store.close()
    if args.json:
        print(json.dumps(
            [{"id": int(row["id"]), "path": row["path"], "kind": row["kind"]} for row in rows],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not rows:
        print("nothing pinned yet: autofind pin <path>")
        return 0
    for row in rows:
        print(f"  {int(row['id']):<7} {row['path']}")
    return 0


def _cmd_saved(args, config: IndexConfig, db_path: Path) -> int:
    from .personal import drop, save

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=False)
    try:
        if args.drop:
            gone = drop(store, args.drop)
            if args.json:
                print(json.dumps({"dropped": gone}))
            else:
                print("forgotten" if gone else "no such saved search")
            return 0 if gone else 1
        if args.query:
            item = save(store, " ".join(args.query), args.label)
            if args.json:
                print(json.dumps(item, ensure_ascii=False))
            else:
                print(f"saved #{item['id']}: {item['query']}")
            return 0
        rows = store.saved_searches()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        store.close()  # one close for every branch, including exceptions
    if args.json:
        print(json.dumps(
            [{"id": int(row["id"]), "query": row["query"], "label": row["label"],
              "used": int(row["used"] or 0)} for row in rows],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not rows:
        print("no saved searches yet: autofind saved \"type:pdf про индексы\"")
        return 0
    for row in rows:
        used = f"  ×{int(row['used'] or 0)}" if row["used"] else ""
        print(f"  {int(row['id']):<4} {row['query']}{used}")
    return 0


def _cmd_alias(args, config: IndexConfig, db_path: Path) -> int:
    from .personal import forget, teach

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path, readonly=False)
    try:
        if args.drop:
            gone = forget(store, args.drop)
            if args.json:
                print(json.dumps({"dropped": gone}))
            else:
                print(f"forgot {args.drop}" if gone else "no such alias")
            return 0 if gone else 1
        if args.alias is not None or args.expand is not None:
            item = teach(store, args.alias or "", args.expand or "")
            if args.json:
                print(json.dumps(item, ensure_ascii=False))
            else:
                print(f"{item['alias']} → {item['expand']}")
            return 0
        table = store.aliases()
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    finally:
        store.close()  # one close for every branch, including exceptions
    if args.json:
        print(json.dumps(table, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    if not table:
        print('dictionary is empty: autofind alias cv "резюме"')
        return 0
    for alias, expand in sorted(table.items()):
        print(f"  {alias:<16} → {expand}")
    return 0


def _cmd_sym(args, config: IndexConfig, db_path: Path) -> int:
    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    store = _open_store(config, db_path)
    try:
        rows = store.find_symbols(args.name, args.limit)
    finally:
        store.close()
    if args.json:
        print(json.dumps(
            [{"name": row["name"], "kind": row["kind"], "line": int(row["line"]),
              "path": row["path"], "text": row["text"]} for row in rows],
            ensure_ascii=False, indent=2,
        ))
        return 0
    if not rows:
        print(f"no definition matches {args.name!r}")
        return 1
    for row in rows:
        print(f"  {row['kind']:<9} {row['name']:<28} {row['path']}:{int(row['line'])}")
    return 0


def _cmd_import(args, config: IndexConfig, db_path: Path) -> int:
    if args.source in ("list", "everything", "recoll", "anytxt", "auto",
                       "docfetcher", "agentransack", "copernic", "listary"):
        if args.source == "list":
            return _import_file_list(args, config, db_path)
        return _import_rules(args, config)
    from .migrate import apply, find_sources

    if not db_path.exists():
        print(f"no index at {db_path}; run: autofind index <folder>", file=sys.stderr)
        return 2
    extra = [args.path] if args.path else []
    sources = find_sources(extra)
    if not sources:
        print("no kensaku config found.")
        print("point at it directly:  autofind import kensaku \"C:\\Users\\you\\AppData\\Roaming\\kensaku\"")
        return 1
    store = _open_store(config, db_path, readonly=False)
    try:
        report = apply(store, sources, write=args.write)
    finally:
        store.close()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    verb = "copied" if args.write else "would copy"
    for item in report["sources"]:
        print(f"  {item['path']}")
        print(f"    {item['pins']} pins · {item['saved']} saved · {item['aliases']} aliases")
    print()
    print(f"{verb} {report['pins']} pins, {report['saved']} saved searches, {report['aliases']} aliases")
    if report["missing"]:
        print(f"{len(report['missing'])} pinned file(s) are not in the index yet:")
        for path in report["missing"][:5]:
            print(f"  · {path}")
        if len(report["missing"]) > 5:
            print(f"  … and {len(report['missing']) - 5} more")
        print("index those folders and run the import again")
    if not args.write:
        print("\nnothing written; add --write to keep it")
    return 0


def _import_file_list(args, config: IndexConfig, db_path: Path) -> int:
    """Seed names from another tool's export: names become searchable at once,
    content is extracted by the next normal index run."""
    import csv
    from contextlib import closing, nullcontext
    from itertools import chain

    from .importers import detect_format, iter_list, read_list, seed_index

    if not args.path:
        print("give the list file:  autofind import list export.efu --write", file=sys.stderr)
        return 2
    source = Path(args.path)
    bounded = os.environ.get("AUTOFIND_STREAM_IMPORT_LIST", "0") == "1"
    try:
        if not source.exists():
            print(f"list not found: {source}", file=sys.stderr)
            return 2
        fmt = detect_format(source)
        source_entries = closing(iter_list(source, fmt)) if bounded else nullcontext(read_list(source, fmt))
    except (OSError, ValueError, csv.Error) as exc:
        print(f"cannot read file list {source}: {exc}", file=sys.stderr)
        return 2

    class ListReadError(Exception):
        pass

    def checked_entries(entries):
        # Streaming source validation can fail after the first row. Keep its
        # error separate from errors writing the index, and preserve rollback.
        try:
            yield from entries
        except (OSError, ValueError, csv.Error) as exc:
            raise ListReadError(str(exc)) from exc

    try:
        with source_entries as entries:
            iterator = iter(checked_entries(entries)) if bounded else iter(entries)
            first = next(iterator, None)
            if first is None:
                print(f"{fmt} list is empty: {source}", file=sys.stderr)
                return 1
            remaining = chain((first,), iterator)
            if not args.write:
                count = len(entries) if isinstance(entries, list) else sum(1 for _ in remaining)
                if args.json:
                    print(json.dumps({"format": fmt, "entries": count, "write": False}, ensure_ascii=False))
                else:
                    print(f"{fmt} list: {count} entries. add --write to seed the index")
                return 0
            if not db_path.exists():
                # The legacy reader validated the whole file even without a DB.
                if bounded:
                    for _ in remaining:
                        pass
                print(f"no index at {db_path}; run: autofind index <folder>", file=sys.stderr)
                return 2
            store = _open_store(config, db_path, readonly=False)
            try:
                report = seed_index(store, remaining)
                # No partial import if the input fails late: only commit after
                # the reader finishes. close() rolls back an unfinished write.
                store.commit()
            finally:
                store.close()
    except ListReadError as exc:
        print(f"cannot read file list {source}: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps({**report, "format": fmt}, ensure_ascii=False, indent=2))
        return 0
    print(f"seeded {report['added']} names from the {fmt} list "
          f"({report['skipped']} already indexed); the next `autofind index` run fills their text")
    return 0


def _import_rules(args, config: IndexConfig) -> int:
    """Turn another tool's configuration into AutoFind indexing rules."""
    from .importers import read_rules

    path = args.path
    if not path:
        guess = _guess_tool_config(args.source)
        if guess is None:
            print(f"give the config file:  autofind import {args.source} <path> [--write]",
                  file=sys.stderr)
            return 2
        path = guess
    try:
        rules = read_rules(args.source, path)
    except FileNotFoundError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if not rules.roots and not rules.exclusions and not rules.queries and not rules.bookmarks:
        print(f"{args.source}: nothing recognised in {path}", file=sys.stderr)
        return 1
    if not args.write:
        if args.json:
            payload = {"source": rules.source, "roots": rules.roots,
                       "exclusions": rules.exclusions,
                       "queries": rules.queries, "bookmarks": rules.bookmarks,
                       "write": False}
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"{rules.source} rules from {path}")
            for root in rules.roots:
                print(f"  + {root}")
            for item in rules.exclusions:
                print(f"  - {item}")
            for query in rules.queries:
                print(f"  ? {query}")
            for bookmark in rules.bookmarks:
                print(f"  * {bookmark}")
            print("\nnothing written; add --write to keep it")
        return 0
    from .importers import apply_rules, import_bookmarks, import_queries

    saved = apply_rules(config.home, rules)
    if (rules.queries or rules.bookmarks) and config.db_path.exists():
        store = _open_store(config, config.db_path, readonly=False)
        try:
            if rules.queries:
                saved = saved | {"queries": import_queries(store, rules.queries)}
            if rules.bookmarks:
                saved = saved | {"bookmarks": import_bookmarks(store, rules.bookmarks)}
        finally:
            store.close()
    if args.json:
        print(json.dumps(saved | {"write": True}, ensure_ascii=False, indent=2))
        return 0
    print(f"merged {len(rules.roots)} root(s) and {len(rules.exclusions)} exclusion(s) "
          f"into index-rules.json; run `autofind index <root>` to fill them")
    if rules.queries:
        print(f"copied {saved.get('queries', 0)} saved search(es)")
    if rules.bookmarks:
        print(f"pinned {saved.get('bookmarks', 0)} bookmarked file(s) found in the index")
    return 0


def _guess_tool_config(source: str) -> str | None:
    """Common config locations, so `autofind import recoll` works bare."""
    appdata = os.environ.get("APPDATA", "")
    candidates = {
        "recoll": [Path.home() / ".recoll" / "recoll.conf",
                   Path(os.environ.get("LOCALAPPDATA", "")) / "recoll" / "recoll.conf"],
        "everything": [Path(appdata) / "Everything" / "Everything.ini"],
        "anytxt": [Path(appdata) / "AnyTXT" / "anytxt.ini",
                   Path(appdata) / "AnyTXT" / "config.ini"],
        "docfetcher": [Path.home() / ".docfetcher" / "docfetcher.conf",
                       Path(appdata) / "DocFetcher" / "docfetcher.properties"],
        "agentransack": [Path(appdata) / "Mythicsoft" / "Agent Ransack" / "searches.xml",
                         Path(appdata) / "Mythicsoft" / "Agent Ransack" / "settings.ini"],
    }
    for candidate in candidates.get(source, []):
        if candidate and candidate.exists():
            return str(candidate)
    return None


def _progress(position: int, total: int, status: str, path: str) -> None:
    if total == 0:
        return
    if sys.stderr.isatty():
        filled = int(BAR_WIDTH * position / total)
        bar = "█" * filled + "·" * (BAR_WIDTH - filled)
        print(f"\r  {bar} {position}/{total} {status:<12}", end="", file=sys.stderr, flush=True)
    elif position % 100 == 0 or position == total:
        print(f"  {position}/{total} {status}", file=sys.stderr, flush=True)


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (ValueError, OSError):
                pass


def _cmd_vault(args, config: IndexConfig) -> int:
    """Inspect the key, or enable the portable passphrase-wrapped vault."""
    from . import vault as vault_mod

    if args.action == "status":
        mode = vault_mod.key_mode(config.home)
        data = {"mode": mode, "key": str(vault_mod.key_path(config.home)),
                "present": bool(mode)}
        if args.json:
            print(json.dumps(data, ensure_ascii=False))
        else:
            print(f"key mode     {mode or 'not configured'}")
            print(f"key file     {data['key']} ({'present' if mode else 'missing'})")
        return 0 if mode else 1

    from .applock import release, try_acquire

    # Creating a vault key cannot race the running server's key creation or
    # another CLI seal transition. They all own this profile lock.
    lock = try_acquire(config.home)
    if lock is None:
        print("vault setup failed: close AutoFind before changing the vault", file=sys.stderr)
        return 1
    try:
        secret = args.passphrase or os.environ.get(vault_mod.PASSPHRASE_ENV)
        if not secret:
            try:
                import getpass

                secret = getpass.getpass("vault passphrase (>= 8 characters): ")
            except (EOFError, OSError):
                print("no passphrase supplied", file=sys.stderr)
                return 2
        try:
            vault_mod.enable_passphrase(config.home, secret)
        except vault_mod.VaultError as exc:
            print(f"cannot set passphrase: {exc}", file=sys.stderr)
            return 1
        print(f"portable vault enabled at {vault_mod.key_path(config.home)}")
        return 0
    finally:
        release(lock)


def _cmd_seal(args, config: IndexConfig, db_path: Path) -> int:
    """Paranoid mode: encrypt (or decrypt) every content blob in the index."""
    from . import vault as vault_mod
    from .store import Store

    action = args.action
    if action == "status":
        sealed = False
        try:
            embedder = get_embedder("auto", config.model_dir)
            store = Store(db_path, embedder.name, embedder.dim, readonly=True)
            try:
                sealed = store.sealed
            finally:
                store.close()
        except Exception as exc:
            print(f"status: cannot open the index ({exc})")
            return 1
        key = vault_mod.key_path(config.home)
        print(f"sealed        {sealed}")
        print(f"vault key     {key} ({'present' if key.exists() else 'missing'})")
        if sealed and not key.exists():
            print("WARNING: the index is sealed but the key is gone - "
                  "content is unreadable until vault.key is restored or the index is rebuilt")
        return 0

    if action not in ("on", "off"):
        print(f"unknown action {action!r}", file=sys.stderr)
        return 2

    from .applock import release, try_acquire

    # Seal/unseal replaces derived artifacts and switches the cache/key mode.
    # Hold the profile lease before opening the vault or the writable Store,
    # and keep it through Store.close() just like privacy purge and restore.
    lock = try_acquire(config.home)
    if lock is None:
        print("seal failed: close AutoFind before changing index encryption", file=sys.stderr)
        return 1
    try:
        if not db_path.exists():
            print(f"no index at {db_path}; run: autofind index <folder>", file=sys.stderr)
            return 2

        # The embedder name must match the one used by the index; encryption is
        # orthogonal to the embedder.
        embedder = get_embedder("auto", config.model_dir)
        try:
            if action == "on":
                vault_mod.enable(config.home)
            else:
                vault_mod.load(config.home)
        except vault_mod.VaultError as exc:
            prefix = "cannot enable paranoid mode" if action == "on" else "cannot decrypt"
            print(f"{prefix}: {exc}", file=sys.stderr)
            return 1

        store = Store(db_path, embedder.name, embedder.dim, readonly=False,
                      vector_backend=config.vector_backend)
        try:
            t0 = time.perf_counter()
            if action == "on":
                store.seal_index()
                print(f"sealed in {time.perf_counter() - t0:.1f}s")
                print(f"vault key     {vault_mod.key_path(config.home)}")
                print("WARNING: vault.key must be preserved - "
                      "if it is deleted, sealed content is unreadable and the index must be rebuilt")
            else:
                store.unseal_index()
                print(f"unsealed in {time.perf_counter() - t0:.1f}s (FTS rebuilt)")
        finally:
            store.close()
        return 0
    finally:
        release(lock)


def _cmd_export(args, config: IndexConfig, db_path: Path) -> int:
    """Export search results as CSV or JSON, mirroring the web export."""
    import csv as _csv
    import io as _io

    from .embed import get_embedder
    from .personal import expand_aliases
    from .query import understand
    from .search import search_page
    from .search_output import format_file_date
    from .store import Store

    if not db_path.exists():
        print(f"no index at {db_path}", file=sys.stderr)
        return 2
    emb = get_embedder("auto", config.model_dir)
    store = Store(db_path, emb.name, emb.dim, readonly=True, vector_backend=config.vector_backend)
    try:
        expanded, applied = expand_aliases(store, args.query)
        page = search_page(store, emb, expanded, limit=args.limit,
                          parsed=understand(expanded), load_usage=True, applied=applied)
        tags = store.tags_for(hit.file_id for hit in page.hits)
    finally:
        store.close()

    rows = page.hits
    fmt = args.format
    if fmt == "md":
        lines = [f"# AutoFind: {args.query}", ""]
        for hit in rows:
            lines.append(f"- **{hit.name}** — `{hit.path}` ({hit.kind}, {hit.size} B)")
            if hit.snippet:
                lines.append(f"  > {hit.snippet[:160]}")
        body = "\n".join(lines).encode("utf-8")
    elif fmt == "csv":

        buffer = _io.StringIO()
        writer = _csv.writer(buffer)
        writer.writerow(["name", "path", "kind", "size", "modified", "score", "opens", "tags"])
        for hit in rows:
            writer.writerow([
                hit.name,
                hit.path,
                hit.kind,
                hit.size,
                format_file_date(hit.mtime),
                round(float(hit.score), 6),
                hit.opens,
                "; ".join(tags.get(hit.file_id, [])),
            ])
        # The BOM is what makes Excel open a UTF-8 CSV as UTF-8 instead of
        # mangling every Cyrillic file name — same as the web export.
        body = buffer.getvalue().encode("utf-8-sig")
    else:
        payload = {
            "query": args.query,
            "total": page.total,
            "exported": len(rows),
            "hits": [
                {
                    "file_id": hit.file_id,
                    "name": hit.name,
                    "path": hit.path,
                    "kind": hit.kind,
                    "size": hit.size,
                    "mtime": hit.mtime,
                    "score": round(float(hit.score), 6),
                    "opens": hit.opens,
                    "tags": tags.get(hit.file_id, []),
                }
                for hit in rows
            ],
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")

    out = args.out
    if out:
        try:
            Path(out).write_bytes(body)
        except OSError as exc:
            print(f"cannot write export {out}: {exc}", file=sys.stderr)
            return 2
        print(f"exported {len(rows)} results to {out}")
    else:
        sys.stdout.buffer.write(body)
        sys.stdout.buffer.write(b"\n")
    return 0


def _cmd_uninstall(args, config: IndexConfig) -> int:
    """Clean uninstaller: removes the whole home, autostart, shortcuts."""
    from .autostart import disable as _disable_autostart
    from .shortcut import remove as _remove_shortcuts

    home = config.home
    if not home.exists():
        print("nothing to remove")
        return 0

    # `--confirm` is the parser's flag; the raw `yes` attribute stays accepted
    # because tests and older callers pass it directly.
    if getattr(args, "confirm", False) or getattr(args, "yes", False):
        import shutil
        # Downloaded models and the release key are expensive to replace and
        # are not index data. Keep them; remove everything the app writes.
        preserve = {"models", "release-key.pem", "import-backup"}
        try:
            entries = list(home.iterdir()) if home.exists() else []
            if any(entry.name in preserve for entry in entries):
                for entry in entries:
                    if entry.name in preserve:
                        continue
                    if entry.is_dir() and not entry.is_symlink():
                        shutil.rmtree(entry)
                    else:
                        entry.unlink()
                if not any(home.iterdir()):
                    home.rmdir()
            else:
                shutil.rmtree(home)
        except OSError as exc:
            print(f"failed to remove {home}: {exc}", file=sys.stderr)
            return 1
        _disable_autostart()
        _remove_shortcuts()
        print("uninstalled")
        return 0
    else:
        key = home / "vault.key"
        key_status = "present" if key.exists() else "missing"
        print(f"dry run - vault key={key_status}")
        print(f"index={home / 'index.db'}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
