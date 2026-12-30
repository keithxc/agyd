"""Scrollback-friendly inline REPL (`agyd chat` / `agyd new`) for SSH, tmux & quick piping."""

from __future__ import annotations

import sys
import threading
import time
from typing import Any

from .client import AgydAPIError, AgydClient
from .formatters import format_question_answers
from .i18n import tr


def _print_message(msg: dict[str, Any]) -> None:
    role = str(msg.get("role") or "")
    if role == "tools":
        return
    tlabel = str(msg.get("time_label") or "")
    if role == "user":
        print(f"\n\033[36;1m▸ {tr('fmt.you')} ({tlabel})\033[0m")
        print(msg.get("text") or "")
    elif role == "error":
        print(f"\n\033[31;1m{tr('fmt.err_hdr')} ({tlabel})\033[0m: {msg.get('text') or ''}")
    else:
        model = str(msg.get("model") or "")
        tools = msg.get("tools") or []
        meta = f" [{model}]" if model else ""
        print(f"\n\033[32;1m◆ AGY{meta} ({tlabel})\033[0m")
        if tools:
            print(f"\033[2m  ⚡ {tr('repl.tools_prefix')}: {', '.join(tools)}\033[0m")
        if msg.get("text"):
            print(msg["text"])
        for art in msg.get("artifacts") or []:
            tag = tr("repl.art_pending") if art.get("request_feedback") else ""
            print(f"\033[33m  📄 {art.get('filename')}{tag}\033[0m")
        ask = msg.get("ask_questions")
        if isinstance(ask, dict) and ask.get("questions") and not ask.get("answered"):
            print(f"\033[33;1m{tr('repl.ask_waiting')}\033[0m")
            for qi, q in enumerate(ask["questions"], start=1):
                print(f"    {qi}. {q.get('question')}")
                for oi, opt in enumerate(q.get("options") or [], start=1):
                    print(f"       ({oi}) {opt}")


def run_inline_repl(client: AgydClient, conv_id: str, *, model: str = "") -> int:
    try:
        detail = client.get_detail(conv_id, limit=20)
    except AgydAPIError as exc:
        print(tr("repl.open_err", cid=conv_id, exc=exc), file=sys.stderr)
        return 1

    print(f"\033[1m══ {detail.get('title') or conv_id} ({detail.get('workspace_label') or 'AGY Desktop'}) ══\033[0m")
    for m in (detail.get("messages") or [])[-8:]:
        _print_message(m)

    state_lock = threading.Lock()
    state: dict[str, Any] = {
        "max_step": int(detail.get("max_step") or 0),
        "pending_approvals": list(detail.get("pending_approvals") or []),
        "active_question": detail.get("active_question"),
        "answered_q_steps": set(),
        "artifacts": list(detail.get("artifacts") or []),
        "last_tool": "",
    }
    stop_evt = threading.Event()

    def _sse_loop() -> None:
        while not stop_evt.is_set():
            try:
                cursor = state["max_step"]
                for evt, data in client.stream_events(conv_id, after_step=cursor, stop_event=stop_evt):
                    if stop_evt.is_set():
                        break
                    with state_lock:
                        if evt == "state":
                            tool = str(data.get("active_tool") or "")
                            if data.get("is_running") and tool and tool != state["last_tool"]:
                                state["last_tool"] = tool
                                print(f"\n\033[2m  ◌ {tr('repl.calling_tool', tool=tool)}\033[0m", flush=True)
                            prev_ids = {a.get("id") for a in state["pending_approvals"]}
                            state["pending_approvals"] = list(data.get("pending_approvals") or [])
                            aq = data.get("active_question")
                            aq_step = int((aq or {}).get("step_index") or 0) if isinstance(aq, dict) else 0
                            if (
                                not isinstance(aq, dict)
                                or aq.get("answered")
                                or aq_step in state["answered_q_steps"]
                                or (aq_step > 0 and state["max_step"] > aq_step)
                            ):
                                state["active_question"] = None
                            else:
                                state["active_question"] = aq
                            if "artifacts" in data:
                                state["artifacts"] = list(data.get("artifacts") or [])
                            for apr in state["pending_approvals"]:
                                if apr.get("id") not in prev_ids:
                                    print(
                                        f"\n\033[33;1m{tr('repl.apr_header', tool=apr.get('tool_name'), summary=apr.get('summary'))}\033[0m\n"
                                        f"{tr('repl.apr_hint')}",
                                        flush=True,
                                    )
                        elif evt == "delta":
                            for m in data.get("messages") or []:
                                if m.get("role") != "user":
                                    _print_message(m)
                            state["max_step"] = max(state["max_step"], int(data.get("max_step") or 0))
                            sys.stdout.flush()
            except Exception:
                if stop_evt.is_set():
                    break
                time.sleep(1.5)

    th = threading.Thread(target=_sse_loop, daemon=True)
    th.start()

    print(f"\n\033[2m{tr('repl.help_bar')}\033[0m")
    try:
        while True:
            try:
                line = input("\033[36m› \033[0m").strip()
            except (EOFError, KeyboardInterrupt):
                print()
                break
            if not line:
                continue
            if line in ("/q", "/quit", "/exit"):
                break
            if line in ("/y", "/a", "/n"):
                with state_lock:
                    aprs = list(state["pending_approvals"])
                if not aprs:
                    print(tr("repl.no_apr"))
                    continue
                apr = aprs[0]
                dec = "deny" if line == "/n" else "allow"
                always = line == "/a"
                try:
                    client.resolve_approval(str(apr["id"]), decision=dec, always_allow_tool=always)
                    print(tr("repl.apr_done"))
                except AgydAPIError as exc:
                    print(tr("repl.apr_fail", exc=exc))
                continue
            if line == "/ask":
                with state_lock:
                    q = state.get("active_question")
                if not q or not q.get("questions"):
                    print(tr("repl.no_ask"))
                    continue
                if not q.get("interactive") or q.get("desktop_blocking"):
                    print(tr("tui.toast.q_desktop_only"))
                    continue
                sels: dict[int, list[str]] = {}
                cust: dict[int, str] = {}
                for qi, item in enumerate(q["questions"]):
                    print(f"\n{qi + 1}. {item.get('question')}")
                    opts = item.get("options") or []
                    for oi, opt in enumerate(opts, start=1):
                        print(f"  [{oi}] {opt}")
                    raw_ans = input(tr("repl.ask_prompt")).strip()
                    picked: list[str] = []
                    for tok in raw_ans.replace("，", ",").split(","):
                        t = tok.strip()
                        if t.isdigit() and 1 <= int(t) <= len(opts):
                            picked.append(opts[int(t) - 1])
                        elif t:
                            cust[qi] = t
                    sels[qi] = picked
                formatted = format_question_answers(q["questions"], sels, cust)
                if formatted:
                    try:
                        res = client.answer_question(conv_id, answer=formatted, model=model)
                        if res.get("desktop_question_blocking") or res.get("resolved_question") is False:
                            print(tr("tui.toast.q_desktop_blocking"))
                        else:
                            with state_lock:
                                q_step = int(q.get("step_index") or 0)
                                if q_step > 0:
                                    state["answered_q_steps"].add(q_step)
                                state["active_question"] = None
                            print(tr("repl.ask_sent"))
                    except AgydAPIError as exc:
                        print(tr("repl.send_err", exc=exc))
                continue
            if line == "/proceed":
                with state_lock:
                    arts = list(state["artifacts"])
                fname = arts[-1].get("filename", tr("repl.plan_default")) if arts else tr("repl.plan_default")
                client.send_message(conv_id, tr("repl.proceed_msg", fname=fname), model=model)
                print(tr("repl.proceed_sent", fname=fname))
                continue
            if line == "/diff":
                diff = client.get_diff(conv_id)
                if not diff.get("available"):
                    print(tr("repl.no_diff"))
                else:
                    print(f"{diff.get('repo_name')} ({diff.get('branch')}) +{diff.get('insertions')} -{diff.get('deletions')}")
                    for f in diff.get("file_diffs") or []:
                        print(f"  {f['path']} (+{f['additions']} -{f['deletions']})")
                continue
            try:
                client.send_message(conv_id, line, model=model)
            except AgydAPIError as exc:
                print(tr("repl.send_err", exc=exc))
    finally:
        stop_evt.set()
    return 0
