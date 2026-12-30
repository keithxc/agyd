"""CLI entry point for agyd — terminal TUI & CLI controller for Antigravity Desktop."""

from __future__ import annotations

import argparse
import sys
from typing import Any

from . import __version__
from .bridge_plugin import (
    DEFAULT_BRIDGE_PORT,
    DEFAULT_DAEMON_HOST,
    DEFAULT_DAEMON_PORT,
    install_bridge_plugin,
    uninstall_bridge_plugin,
)
from .client import AgydAPIError, AgydClient
from .config import DEFAULT_HUB_URL, load_config, save_config
from .daemon import ensure_local_daemon, is_daemon_healthy, run_daemon, stop_local_daemon
from .formatters import truncate_width
from .i18n import SUPPORTED_LANGS, get_lang, set_lang, tr
from .repl import run_inline_repl
from .tui import AgydTUI


def _resolve_target_conv(client: AgydClient, target: str) -> str:
    listed = client.list_conversations(limit=50, include_archived=True)
    convs: list[dict[str, Any]] = listed.get("conversations") or []
    if not target:
        if not convs:
            raise AgydAPIError(tr("cli.no_convs"))
        return str(convs[0]["id"])
    if target.isdigit():
        idx = int(target) - 1
        if 0 <= idx < len(convs):
            return str(convs[idx]["id"])
        raise AgydAPIError(tr("cli.idx_out_of_range", target=target, total=len(convs)))
    for c in convs:
        cid = str(c.get("id") or "")
        if cid == target or cid.startswith(target):
            return cid
    return target


def _cmd_ls(client: AgydClient, *, include_archived: bool) -> int:
    data = client.list_conversations(limit=35, include_archived=include_archived)
    bridge = data.get("bridge") or {}
    convs = data.get("conversations") or []
    state_dot = tr("cli.state_connected") if bridge.get("can_send") else tr("cli.state_disconnected")
    print(tr("cli.ls_header", url=client.config.base_url, state=state_dot, count=len(convs)))
    for idx, c in enumerate(convs, start=1):
        apr = int(c.get("pending_approval_count") or 0)
        mark = "⚠" if apr > 0 else ("●" if c.get("is_running") else ("★" if c.get("pinned") else " "))
        ws = f"[{c.get('workspace_label')}]" if c.get("workspace_label") else ""
        title = truncate_width(str(c.get("title") or ""), 44)
        tlabel = str(c.get("time_label") or "")
        cid_short = str(c.get("id") or "")[:8]
        print(f" {idx:>2}. {mark} {title:<46} {ws:<16} {tlabel:<10} ({cid_short})")
    return 0


def _cmd_doctor(client: AgydClient) -> int:
    st = client.status()
    print(f"agyd v{__version__}")
    print(f"  Daemon URL      : {client.config.base_url}")
    print(f"  Token Configured: {'yes' if client.config.api_token else 'no (localhost/open mode)'}")
    print(f"  Bridge Plugin   : {st.get('sidecar_id') or 'agyd-bridge/bridge'} (installed={st.get('sidecar_installed')})")
    print(f"  Sidecar Running : {st.get('sidecar_running')} (port={st.get('port')})")
    print(f"  Can Send        : {st.get('can_send')}")
    print(f"  Can Create      : {st.get('can_create')}")
    print(f"  Hooks Installed : {st.get('hooks_installed')}")
    print(f"  LS Env Ready    : {st.get('has_ls_env')}")
    if st.get("error"):
        print(f"  Error           : {st.get('error')}")
    if not st.get("sidecar_installed"):
        print("\nNext step: run `agyd setup` to install the standalone agyd-bridge Antigravity plugin.")
    elif not st.get("sidecar_running"):
        print("\nNext step: restart Antigravity Desktop (or enable 'agyd Antigravity Bridge' in Plugins) so the sidecar starts.")
    return 0 if st.get("sidecar_running") else 2


def _cmd_diff(client: AgydClient, target: str, scope: str) -> int:
    cid = _resolve_target_conv(client, target)
    diff = client.get_diff(cid, scope=scope)
    if not diff.get("available"):
        print(tr("cli.no_diff"))
        return 0
    print(f"{diff.get('repo_name')} ({diff.get('branch')}) · {diff.get('files_changed')} files  +{diff.get('insertions')} -{diff.get('deletions')}\n")
    for f in diff.get("file_diffs") or []:
        print(f"\033[36;1m══ {f['path']} (+{f['additions']} -{f['deletions']})\033[0m")
        for line in f.get("lines") or []:
            k = line.get("kind")
            t = line.get("text") or ""
            if k == "add":
                print(f"\033[32m{t}\033[0m")
            elif k == "del":
                print(f"\033[31m{t}\033[0m")
            elif k == "hunk":
                print(f"\033[36m{t}\033[0m")
            else:
                print(t)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="agyd",
        description="Zero-dependency Neovim-styled terminal TUI & CLI controller for Antigravity Desktop.",
    )
    p.add_argument("--version", action="version", version=f"agyd {__version__}")
    p.add_argument("--url", help=f"Override agyd daemon URL (default: {DEFAULT_HUB_URL})")
    p.add_argument("--token", help="Override daemon API token")
    p.add_argument("--lang", choices=list(SUPPORTED_LANGS), help="UI language (default: en)")
    p.add_argument("--plain", action="store_true", help="Use inline REPL instead of full-screen curses TUI")

    sub = p.add_subparsers(dest="cmd")

    p_setup = sub.add_parser("setup", help="Install standalone agyd-bridge plugin into Antigravity Desktop")
    p_setup.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help=f"agyd daemon port (default: {DEFAULT_DAEMON_PORT})")
    p_setup.add_argument("--bridge-port", type=int, default=DEFAULT_BRIDGE_PORT, help=f"Sidecar loopback port (default: {DEFAULT_BRIDGE_PORT})")
    p_setup.add_argument("--uninstall", action="store_true", help="Uninstall agyd-bridge plugin from Antigravity Desktop")

    p_serve = sub.add_parser("serve", help="Run the standalone agyd HTTP+SSE daemon for Antigravity Desktop")
    p_serve.add_argument("--host", default=DEFAULT_DAEMON_HOST, help=f"Bind address (default: {DEFAULT_DAEMON_HOST})")
    p_serve.add_argument("--port", type=int, default=DEFAULT_DAEMON_PORT, help=f"Listen port (default: {DEFAULT_DAEMON_PORT})")
    p_serve.add_argument("--token", default="", help="Optional API token (required if exposing beyond localhost)")
    p_serve.add_argument("--daemon", action="store_true", help="Start in background and exit")
    p_serve.add_argument("--stop", action="store_true", help="Stop background daemon")

    p_ls = sub.add_parser("ls", help="List Antigravity Desktop conversations")
    p_ls.add_argument("--archived", action="store_true", help="Include archived conversations")

    p_chat = sub.add_parser("chat", help="Open inline REPL (or TUI with --tui) for a conversation")
    p_chat.add_argument("target", nargs="?", default="", help="Index from `agyd ls` or conversation ID prefix")
    p_chat.add_argument("-m", "--model", default="", help="Model override")
    p_chat.add_argument("--tui", action="store_true", help="Open directly in full-screen TUI")

    p_new = sub.add_parser("new", help="Create a new Antigravity Desktop conversation")
    p_new.add_argument("-p", "--project", default="", help="Project ID or name")
    p_new.add_argument("-m", "--model", default="", help="Model ID")
    p_new.add_argument("--tui", action="store_true", help="Attach in full-screen TUI after creation")
    p_new.add_argument("prompt", nargs="+", help="Initial task prompt")

    p_diff = sub.add_parser("diff", help="Show Git diff for a conversation workspace")
    p_diff.add_argument("target", nargs="?", default="", help="Index or conversation ID prefix")
    p_diff.add_argument("--scope", default="", choices=["", "working", "last_commit"])

    sub.add_parser("doctor", help="Check AGY Hub & Antigravity Desktop Sidecar connectivity")

    p_cfg = sub.add_parser("config", help="View or save host-local ~/.config/agyd/config.json")
    p_cfg.add_argument("--set-url", default=None, help="Persist AGY Hub URL")
    p_cfg.add_argument("--set-token", default=None, help="Persist Hub API token")
    p_cfg.add_argument("--set-model", default=None, help="Persist default model ID")
    p_cfg.add_argument("--set-theme", default=None, help="Persist Neovim theme preset (e.g. tokyonight-night)")
    p_cfg.add_argument("--set-lang", default=None, choices=list(SUPPORTED_LANGS), help="Persist UI language (en, zh-TW, zh-CN)")

    p_proj = sub.add_parser("add-project", help="Register a folder as an Antigravity Desktop Project")
    p_proj.add_argument("path", help="Folder path to register as a project")
    p_proj.add_argument("-n", "--name", default="", help="Optional custom project display name")
    p_proj.add_argument("--mkdir", action="store_true", help="Create the folder if it does not exist yet")
    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "setup":
        if args.uninstall:
            removed = uninstall_bridge_plugin()
            print("Removed agyd-bridge plugin." if removed else "agyd-bridge plugin was not installed.")
            return 0
        d_url = f"http://127.0.0.1:{args.port}"
        info = install_bridge_plugin(daemon_url=d_url, bridge_port=args.bridge_port)
        started = ensure_local_daemon(d_url, force_port=True)
        print(f"Installed agyd-bridge plugin -> {info['plugin_dir']}")
        print(f"  Bridge State  : {info['state_path']} (0600)")
        print(f"  Sidecar Port  : 127.0.0.1:{info['bridge_port']}")
        print(f"  Daemon URL    : {info['daemon_url']} (running={started})")
        print("\nNext step: restart Antigravity Desktop once so it loads the `agyd-bridge` sidecar & hooks, then run `agyd doctor`.")
        return 0

    if args.cmd == "serve":
        if args.stop:
            stopped = stop_local_daemon()
            print("Stopped agyd daemon." if stopped else "No running background agyd daemon found.")
            return 0
        if args.daemon:
            d_url = f"http://127.0.0.1:{args.port}"
            if is_daemon_healthy(d_url):
                print(f"agyd daemon already running on {d_url}")
                return 0
            ok = ensure_local_daemon(d_url, wait_sec=4.0, force_port=True)
            print(f"Started agyd daemon on {d_url}" if ok else f"Failed to start agyd daemon on {d_url}")
            return 0 if ok else 1
        return run_daemon(host=args.host, port=args.port, api_token=args.token or "")

    if args.cmd == "config":
        if args.set_url is not None or args.set_token is not None or args.set_model is not None or args.set_theme is not None or args.set_lang is not None:
            saved = save_config(
                hub_url=args.set_url,
                api_token=args.set_token,
                default_model=args.set_model,
                theme=args.set_theme,
                lang=args.set_lang,
            )
            set_lang(args.lang or saved.lang)
            print(tr("cli.config_saved", path=saved.config_path))
        cfg = load_config(hub_url=args.url, api_token=args.token, lang=args.lang)
        set_lang(cfg.lang)
        print(f"Hub URL : {cfg.base_url}")
        print(f"Token   : {'<set>' if cfg.api_token else '<empty>'}")
        print(f"Model   : {cfg.default_model or '<default>'}")
        print(f"Theme   : {cfg.theme or '<auto from Neovim>'}")
        print(f"Lang    : {cfg.lang or get_lang()}")
        return 0

    cfg = load_config(hub_url=args.url, api_token=args.token, lang=args.lang)
    set_lang(cfg.lang)
    ensure_local_daemon(cfg.base_url)
    client = AgydClient(cfg)

    try:
        if args.cmd == "ls":
            return _cmd_ls(client, include_archived=bool(args.archived))
        if args.cmd == "doctor":
            return _cmd_doctor(client)
        if args.cmd == "diff":
            return _cmd_diff(client, args.target, args.scope)
        if args.cmd == "add-project":
            res = client.create_project(args.path, name=args.name, create_dir=bool(args.mkdir))
            proj = res.get("project") or {}
            status = tr("cli.proj_created") if res.get("created") else tr("cli.proj_exists")
            print(f"{status}: {proj.get('name')} ({proj.get('id')}) -> {proj.get('workspace_path')}")
            return 0
        if args.cmd == "chat":
            cid = _resolve_target_conv(client, args.target)
            if args.tui and sys.stdout.isatty():
                return AgydTUI(client, initial_conv_id=cid).run()
            return run_inline_repl(client, cid, model=args.model or cfg.default_model)
        if args.cmd == "new":
            prompt_text = " ".join(args.prompt).strip()
            proj_id = args.project
            if proj_id:
                listed = client.list_conversations(limit=5)
                for pr in listed.get("projects") or []:
                    if pr.get("id") == proj_id or str(pr.get("name", "")).lower() == proj_id.lower():
                        proj_id = str(pr["id"])
                        break
            res = client.create_conversation(prompt_text, project_id=proj_id, model=args.model or cfg.default_model)
            cid = str(res.get("conversation_id") or "")
            print(tr("cli.conv_created", cid=cid))
            if cid:
                if args.tui and sys.stdout.isatty():
                    return AgydTUI(client, initial_conv_id=cid).run()
                return run_inline_repl(client, cid, model=args.model or cfg.default_model)
            return 0

        # Default: launch full-screen TUI if interactive TTY, else inline REPL on latest conversation.
        if sys.stdout.isatty() and sys.stdin.isatty() and not args.plain:
            return AgydTUI(client).run()
        cid = _resolve_target_conv(client, "")
        return run_inline_repl(client, cid, model=cfg.default_model)
    except AgydAPIError as exc:
        print(f"agyd error: {exc}", file=sys.stderr)
        return 1
