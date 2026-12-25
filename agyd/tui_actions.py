"""Slash command dispatch, anchored status-bar dropdown popovers & modal action handlers for AgydTUI."""

from __future__ import annotations

import curses
from pathlib import Path
from typing import Any

from .client import AgydAPIError
from .clipboard import copy_to_clipboard
from .config import save_config
from .theme import THEMES, apply_theme
from .tui_popups import (
    run_approval_modal,
    run_artifact_modal,
    run_diff_modal,
    run_dropdown_popover,
    run_folder_project_modal,
    run_picker_modal,
    run_prompt_modal,
    run_question_modal,
)

SLASH_OPTIONS: list[tuple[str, str]] = [
    ("/plan", "/plan · 先出实现方案再动手"),
    ("/grill-me", "/grill-me · 深度追问对齐决策"),
    ("/compact", "/compact · 压缩整理对话上下文"),
    ("/goal", "/goal · 长程目标彻底执行"),
    ("/boost", "/boost · 深度思考与多视角复核"),
    ("/learn", "/learn · 沉淀规则到长期记忆"),
    ("/sendnow", "/sendnow · 运行中立即插队发送队列/草稿 (^G)"),
    ("/add-project", "/add-project · 把文件夹或新建文件夹添加为 Project (^P)"),
    ("/new", "/new · 在桌面 AGY 新建对话 (^N)"),
    ("/diff", "/diff · 查看工作区 Git Diff (^D)"),
    ("/artifacts", "/artifacts · 浏览计划与文档 (^A)"),
    ("/model", "/model · 切换并记忆推理模型 (^O)"),
    ("/theme", "/theme · 切换 Neovim 配色主题"),
    ("/turbo", "/turbo · 切换免确认(遵循桌面Turbo) / 终端手动审批 (^K)"),
    ("/approval-mode", "/approval-mode · 切换免确认(遵循桌面Turbo) / 终端手动审批 (^K)"),
    ("/approve", "/approve · 处理待确认操作 (^Y)"),
    ("/ask", "/ask · 打开 AGY 选择题弹窗"),
    ("/thought", "/thought · 全局展开/折叠思考过程与工具详情 (^R)"),
    ("/copy", "/copy · 复制回复 / 代码块 / 整段对话到剪贴板"),
    ("/select", "/select · 切换自由鼠标拖选复制模式 (F3)"),
    ("/todo", "/todo · 展开/收起顶部 TODO 任务清单 (^T)"),
    ("/more", "/more · 加载更早的历史消息"),
    ("/find", "/find · 筛选左侧会话与项目"),
    ("/archived", "/archived · 显示/隐藏已归档对话"),
    ("/rename", "/rename · 重命名当前对话"),
    ("/pin", "/pin · 置顶/取消置顶"),
    ("/archive", "/archive · 归档当前对话"),
    ("/delete", "/delete · 永久删除当前对话"),
    ("/q", "/q · 退出 agyd (^Q)"),
]


def _pick_from_menu(
    stdscr: curses.window,
    title: str,
    options: list[tuple[str, str]],
    *,
    selected_id: str | None = None,
    anchor: tuple[int, int, bool] | None = None,
) -> str | None:
    """Show a sleek anchored dropdown when triggered from a bar pill, or centered modal otherwise."""
    if anchor is not None:
        ay, ax, drop_up = anchor
        return run_dropdown_popover(
            stdscr,
            title,
            options,
            anchor_y=ay,
            anchor_x=ax,
            selected_id=selected_id,
            drop_up=drop_up,
        )
    filtered = [(oid, lbl) for oid, lbl in options if not str(oid).startswith("__sep__")]
    return run_picker_modal(stdscr, title, filtered, selected_id=selected_id)


def resolve_pending_approval(
    app: Any,
    decision: str,
    *,
    reason: str = "",
    always_allow: bool = False,
) -> bool:
    """Resolve the head pending approval cleanly, auto-clearing stale 404 entries."""
    if not app.pending_approvals:
        app._set_toast("当前没有待确认的 AGY 工具操作")
        return False
    apr = app.pending_approvals[0]
    aid = str(apr.get("id") or "")
    try:
        app.client.resolve_approval(aid, decision=decision, reason=reason, always_allow_tool=always_allow)
        app.pending_approvals = [a for a in app.pending_approvals if a.get("id") != aid]
        if decision == "allow":
            msg = "✓ 已放行同类工具" if always_allow else "✓ 已批准执行"
        else:
            msg = "✕ 已拒绝执行"
        if app.pending_approvals:
            msg += f"（还有 {len(app.pending_approvals)} 项待确认）"
        app._set_toast(msg, 3.0)
        return True
    except AgydAPIError as exc:
        if exc.status_code == 404:
            app.pending_approvals = [a for a in app.pending_approvals if a.get("id") != aid]
            app._set_toast("该审批已处理或已过期，已自动刷新", 3.0)
            if app.active_id:
                app._async_open_conv(app.active_id)
            return False
        app._set_toast(f"审批失败: {exc}", 4.5)
        return False


def execute_command_or_send(app: Any, stdscr: curses.window, text: str, *, force_immediate: bool = False) -> None:
    stripped = text.strip()
    low = stripped.lower()

    # Intercept quick approval inputs (y/a/n or /y /a /n) whenever an approval is pending
    if app.pending_approvals and low in ("y", "/y", "yes"):
        resolve_pending_approval(app, "allow")
        return
    if app.pending_approvals and low in ("a", "/a"):
        resolve_pending_approval(app, "allow", always_allow=True)
        return
    if app.pending_approvals and low in ("n", "/n", "no"):
        resolve_pending_approval(app, "deny")
        return

    if low in ("/q", "/quit", "/exit"):
        app._running = False
    elif low == "/ls":
        app.show_sidebar = True
        app.focus = "sidebar"
        app._persist_ui_state()
        app._async_fetch_list()
    elif low == "/new":
        action_new_conversation(app, stdscr)
    elif low in ("/add-project", "/project", "/addfolder"):
        action_add_project(app, stdscr)
    elif low == "/diff":
        action_diff(app, stdscr)
    elif low == "/artifacts":
        action_artifacts(app, stdscr)
    elif low == "/model":
        action_pick_model(app, stdscr)
    elif low == "/theme":
        action_pick_theme(app, stdscr)
    elif low in ("/approve", "/y", "/a", "/n"):
        if low == "/y":
            resolve_pending_approval(app, "allow")
        elif low == "/a":
            resolve_pending_approval(app, "allow", always_allow=True)
        elif low == "/n":
            resolve_pending_approval(app, "deny")
        else:
            action_approval(app, stdscr)
    elif low == "/ask":
        action_question(app, stdscr)
    elif low == "/sendnow":
        action_send_now(app)
    elif low == "/thought":
        app.show_thoughts = not app.show_thoughts
        app._persist_ui_state()
        app._set_toast("已展开全部思考过程与工具详情" if app.show_thoughts else "已折叠思考过程（仍可点击单条展开）")
    elif low == "/todo":
        app.show_todo_expanded = not app.show_todo_expanded
        app._persist_ui_state()
        app._set_toast("已展开 TODO 清单" if app.show_todo_expanded else "已收起 TODO 清单")
    elif low == "/copy":
        action_copy_menu(app, stdscr)
    elif low == "/select":
        app._toggle_select_mode()
    elif low == "/more":
        app._async_load_older()
    elif low == "/find":
        action_filter_sidebar(app, stdscr)
    elif low == "/archived":
        app.include_archived = not app.include_archived
        app._persist_ui_state()
        app._set_toast("已显示归档对话" if app.include_archived else "已隐藏归档对话")
        app._async_fetch_list()
    elif low in ("/approval-mode", "/turbo"):
        action_toggle_approval_mode(app)
    elif low == "/retry":
        last_u = next((m.get("text") for m in reversed(app.messages) if m.get("role") == "user" and m.get("text")), "")
        if last_u:
            app._async_send(str(last_u))
        else:
            app._set_toast("没有可重试的用户消息")
    elif low == "/rename":
        if not app.active_id:
            app._set_toast("当前没有打开的对话")
            return
        new_t = run_prompt_modal(stdscr, "重命名对话", "输入新标题：", str(app.detail.get("title") or ""))
        if new_t:
            try:
                app.client.update_conversation(app.active_id, title=new_t)
                app._set_toast("已重命名")
                app._async_open_conv(app.active_id, restart_sse=False)
                app._async_fetch_list()
            except AgydAPIError as exc:
                app._set_toast(str(exc))
    elif low == "/pin":
        if not app.active_id:
            app._set_toast("当前没有打开的对话")
            return
        nxt = not bool(app.detail.get("pinned"))
        try:
            app.client.update_conversation(app.active_id, pinned=nxt)
            app._set_toast("已置顶" if nxt else "已取消置顶")
            app._async_fetch_list()
        except AgydAPIError as exc:
            app._set_toast(str(exc))
    elif low == "/archive":
        if not app.active_id:
            app._set_toast("当前没有可归档的对话")
            return
        app.archive_conversation(app.active_id, archived=not bool(app.detail.get("archived")))
    elif low == "/delete":
        if not app.active_id:
            app._set_toast("当前没有可删除的对话")
            return
        confirm = run_prompt_modal(stdscr, "永久删除对话", "输入 DELETE 确认永久删除：")
        if confirm == "DELETE":
            app.delete_conversation(app.active_id)
    elif low in ("/plan", "/grill-me", "/compact", "/goal", "/boost", "/learn"):
        app.input_buf.set_text(stripped + " ")
    elif low == "/help":
        chosen = run_picker_modal(stdscr, "快捷命令与帮助", SLASH_OPTIONS)
        if chosen:
            execute_command_or_send(app, stdscr, chosen)
    else:
        app.input_buf.record_history(stripped)
        if app.is_running and not force_immediate:
            app.queued_messages.append(stripped)
            app._set_toast("⏳ 已加入待发送队列（按 ^G 或点击 [⚡立即发送] 立刻插队）", 4.0)
        else:
            app._async_send(stripped, immediate=app.is_running)


def action_send_now(app: Any) -> None:
    """Immediately send current input draft (if non-empty) or head of queued_messages into running turn."""
    draft = app.input_buf.text.strip()
    if draft:
        app.input_buf.clear()
        app.input_buf.record_history(draft)
        app._async_send(draft, immediate=True)
        return
    if app.queued_messages:
        nxt = app.queued_messages.pop(0)
        app._async_send(nxt, immediate=True)
        return
    app._set_toast("当前没有可立即发送的草稿或排队消息")


def _apply_approval_intercept(app: Any, enabled: bool) -> None:
    app.approval_intercept = bool(enabled)
    try:
        save_config(approval_intercept=app.approval_intercept, config_path=app.client.config.config_path)
    except Exception:
        pass
    if app.active_id:
        try:
            app.client.set_approval_mode(app.active_id, app.approval_intercept)
            app.mobile_approval_enabled = app.approval_intercept
            app._start_sse(app.active_id, app.max_step)
        except AgydAPIError as exc:
            app._set_toast(str(exc))
            return
    if app.approval_intercept:
        app._set_toast("🛡 已开启终端手动审批（工具执行前在 agyd 弹窗确认）", 3.5)
    else:
        app._set_toast(f"⚡ 已切回免确认模式（遵循桌面预设：{app.desktop_preset_short}）", 3.5)


def action_toggle_approval_mode(app: Any) -> None:
    """Direct keyboard toggle (`Ctrl-K` / `/turbo`) between Turbo pass-through and terminal manual approval."""
    _apply_approval_intercept(app, not bool(app.approval_intercept))


def action_permission_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored top-bar dropdown for switching Turbo pass-through vs Terminal manual approval."""
    cur_id = "manual" if app.approval_intercept else "turbo"
    opts: list[tuple[str, str]] = [
        ("turbo", f"⚡ 免确认模式（跟随桌面 {app.desktop_preset_short}）"),
        ("manual", "🛡 终端手动审批（敏感工具执行前在 agyd 确认）"),
        ("__sep__1", "─────────────────────────────"),
        ("__sep__2", f"ℹ 桌面全局预设：{app.desktop_preset_short}（可在桌面设置切换）"),
    ]
    if app.pending_approvals:
        opts.insert(0, ("open_pending", f"⚠ 立即处理待确认审批 ({len(app.pending_approvals)})"))
    chosen = _pick_from_menu(stdscr, "权限与审批模式 (^K)", opts, selected_id=cur_id, anchor=anchor)
    if chosen == "turbo":
        _apply_approval_intercept(app, False)
    elif chosen == "manual":
        _apply_approval_intercept(app, True)
    elif chosen == "open_pending":
        action_approval(app, stdscr)


def action_copy_text(app: Any, label: str, text: str) -> None:
    clean = (text or "").strip()
    if not clean:
        app._set_toast(f"没有可复制的{label}")
        return
    ok, via = copy_to_clipboard(clean)
    if ok:
        app._set_toast(f"✓ 已复制{label}到剪贴板 ({len(clean)} 字符 · {via})", 3.5)
    else:
        app._set_toast(f"复制失败（可按 F3 或 Shift+拖选直接复制）", 4.0)


def action_copy_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored dropdown for one-click copying (last reply, last code block, full chat, or F3 drag-select)."""
    opts: list[tuple[str, str]] = [
        ("last_agy", "📋 复制最后一条 AGY 回复"),
        ("last_code", "📋 复制最后一段代码块"),
        ("last_user", "📋 复制我最后一条消息"),
        ("all_chat", "📋 复制当前已加载对话全文"),
        ("__sep__1", "─────────────────────────"),
        ("select_mode", "🖱 进入自由鼠标拖选模式 (F3 · 无需按 Shift)"),
        ("__sep__2", "ℹ 提示：普通模式下按住 Shift+拖选 也可随时选中"),
    ]
    chosen = _pick_from_menu(stdscr, "复制与选中文本", opts, anchor=anchor)
    if chosen == "select_mode":
        app._toggle_select_mode(True)
    elif chosen == "last_agy":
        last = next((str(m.get("text") or "") for m in reversed(app.messages) if m.get("role") == "assistant" and str(m.get("text") or "").strip()), "")
        action_copy_text(app, "最后一条 AGY 回复", last)
    elif chosen == "last_user":
        last = next((str(m.get("text") or "") for m in reversed(app.messages) if m.get("role") == "user" and str(m.get("text") or "").strip()), "")
        action_copy_text(app, "最后一条我的消息", last)
    elif chosen == "last_code":
        code_txt = ""
        for m in reversed(app.messages):
            for blk in reversed(m.get("blocks") or []):
                if blk.get("kind") == "code" and str(blk.get("text") or "").strip():
                    code_txt = str(blk.get("text"))
                    break
            if code_txt:
                break
        action_copy_text(app, "最后一段代码块", code_txt)
    elif chosen == "all_chat":
        parts = []
        for m in app.messages:
            role = m.get("role")
            txt = str(m.get("text") or "").strip()
            if role in ("user", "assistant") and txt:
                who = "你" if role == "user" else "AGY"
                parts.append(f"## {who}\n\n{txt}")
        action_copy_text(app, "对话全文", "\n\n".join(parts))


def action_view_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored top-bar dropdown for display toggles (Thoughts, TODO card, Sidebar, Archived, Select Mode)."""
    opts: list[tuple[str, str]] = [
        ("thoughts", f"{'✓' if app.show_thoughts else '○'} 展开全部思考过程与工具 (^R)"),
        ("todo", f"{'✓' if app.show_todo_expanded else '○'} 展开顶部 TODO 任务卡片 (^T)"),
        ("sidebar", f"{'✓' if app.show_sidebar else '○'} 显示左侧项目栏 (^B)"),
        ("archived", f"{'✓' if app.include_archived else '○'} 显示已归档对话 (A)"),
        ("select_mode", f"{'✓' if app.select_mode else '○'} 自由鼠标拖选复制模式 (F3)"),
        ("__sep__1", "─────────────────────────"),
        ("refresh", "↻ 立即刷新会话与项目列表"),
    ]
    chosen = _pick_from_menu(stdscr, "视图与显示选项", opts, anchor=anchor)
    if chosen == "thoughts":
        app.show_thoughts = not app.show_thoughts
        app._persist_ui_state()
        app._set_toast("已展开全部思考过程" if app.show_thoughts else "已折叠思考过程", 2.0)
    elif chosen == "todo":
        app.show_todo_expanded = not app.show_todo_expanded
        app._persist_ui_state()
    elif chosen == "sidebar":
        app.show_sidebar = not app.show_sidebar
        if not app.show_sidebar:
            app.focus = "input"
        app._persist_ui_state()
    elif chosen == "archived":
        app.include_archived = not app.include_archived
        app._persist_ui_state()
        app._async_fetch_list()
    elif chosen == "select_mode":
        app._toggle_select_mode()
    elif chosen == "refresh":
        app._async_fetch_list()
        app._set_toast("已刷新桌面项目与会话列表", 2.0)


def action_quick_menu(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Anchored dropdown for quick session actions + full slash palette."""
    opts: list[tuple[str, str]] = [
        ("/find", "🔍 筛选左侧项目与会话 (/)"),
        ("/rename", "✎ 重命名当前对话"),
        ("/pin", f"{'★ 取消置顶' if app.detail.get('pinned') else '★ 置顶当前对话'}"),
        ("/more", "↑ 加载更早历史消息"),
        ("/archive", "📦 取消归档当前对话" if app.detail.get("archived") else "📦 归档当前对话"),
        ("/delete", "🗑 永久删除当前对话"),
        ("__sep__1", "─────────────────────"),
        ("__palette__", "⌘ 打开全部快捷命令面板… (F1)"),
        ("/q", "✕ 退出 agyd (^Q)"),
    ]
    chosen = _pick_from_menu(stdscr, "会话与快捷操作", opts, anchor=anchor)
    if chosen == "__palette__":
        picked = run_picker_modal(stdscr, "快捷命令面板（鼠标点击或键盘选择）", SLASH_OPTIONS)
        if picked:
            execute_command_or_send(app, stdscr, picked)
    elif chosen:
        execute_command_or_send(app, stdscr, chosen)


def action_approval(app: Any, stdscr: curses.window) -> None:
    """Open live non-blocking approval modal and chain cleanly through multiple pending approvals."""
    if not app.pending_approvals:
        app._set_toast("当前没有待确认的 AGY 工具操作")
        return
    while app.pending_approvals:
        apr = app.pending_approvals[0]
        res = run_approval_modal(stdscr, apr, app=app, queue_total=len(app.pending_approvals))
        if not res:
            return
        decision, reason, always_allow = res
        resolve_pending_approval(app, decision, reason=reason, always_allow=always_allow)


def action_approval_deny_with_reason(app: Any, stdscr: curses.window) -> None:
    if not app.pending_approvals:
        app._set_toast("当前没有待确认的 AGY 工具操作")
        return
    tool_name = str(app.pending_approvals[0].get("tool_name") or "tool")
    reason = run_prompt_modal(stdscr, "拒绝执行原因", f"说明为何拒绝 {tool_name}：")
    if reason is not None:
        resolve_pending_approval(app, "deny", reason=reason)


def action_question(app: Any, stdscr: curses.window) -> None:
    q = app.active_question
    if not q or q.get("answered") or not q.get("questions"):
        app._set_toast("当前对话没有待回答的选择题")
        return
    ans = run_question_modal(stdscr, q)
    if ans:
        app.submit_question_answer(q, ans)


def action_artifacts(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    if not app.artifacts:
        app._set_toast("当前对话暂无计划书或 Artifact 文档")
        return
    art = app.pending_feedback_artifact or app.artifacts[-1]
    if len(app.artifacts) > 1 or (anchor is not None and len(app.artifacts) >= 1):
        opts = [
            (str(a["path"]), f"📄 {a.get('filename', '')}" + (" [待批准]" if a.get("request_feedback") else ""))
            for a in app.artifacts
        ]
        picked = _pick_from_menu(stdscr, "计划书与文档 (^A)", opts, selected_id=str(art.get("path") or ""), anchor=anchor)
        if not picked:
            return
        art = next((a for a in app.artifacts if a.get("path") == picked), art)
    try:
        doc = app.client.get_artifact(app.active_id, str(art["path"]))
    except AgydAPIError as exc:
        app._set_toast(str(exc))
        return
    act = run_artifact_modal(
        stdscr,
        str(doc.get("filename") or art.get("filename") or "artifact.md"),
        str(doc.get("content") or ""),
        request_feedback=bool(art.get("request_feedback")),
        image_renderer=getattr(app, "render_inline_image", None),
    )
    if act == "proceed":
        app.dismiss_pending_feedback(art)
        app._async_send(f"已审阅 {art.get('filename', '计划')}，批准执行，请继续推进。", immediate=app.is_running)
    elif act == "changes":
        app.input_buf.set_text(f"关于 {art.get('filename', '计划')}，请修改：")
        app.focus = "input"


def action_diff(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    if not app.active_id:
        return
    scope = ""
    if anchor is not None:
        opts = [
            ("", "自动选择（优先未提交改动）"),
            ("working", "仅工作区未提交改动 (working)"),
            ("last_commit", "最近一次 Commit 改动 (last_commit)"),
        ]
        picked = _pick_from_menu(stdscr, "查看 Git Diff (^D)", opts, selected_id="", anchor=anchor)
        if picked is None:
            return
        scope = picked
    try:
        diff = app.client.get_diff(app.active_id, scope=scope)
        run_diff_modal(stdscr, diff)
    except AgydAPIError as exc:
        app._set_toast(str(exc))


def action_pick_model(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    """Pick model from anchored dropdown & persist remembered default (while supporting Desktop inheritance)."""
    models = app.models
    if not models:
        try:
            models = app.client.models()
            app.models = models
        except AgydAPIError:
            models = []
    conv_model = str(app.detail.get("model") or "")
    conv_short = str(app.detail.get("model_short") or conv_model or "系统默认")
    opts: list[tuple[str, str]] = [
        ("__inherit__", f"继承对话/桌面默认 ({conv_short})"),
        ("__sep__1", "─────────────────────────"),
    ]
    for m in models:
        mid = str(m.get("id") or "")
        mlbl = str(m.get("label") or mid or "默认模型")
        if mid:
            opts.append((mid, mlbl))

    cur_sel = app.selected_model if app.selected_model else "__inherit__"
    chosen = _pick_from_menu(stdscr, "推理模型（自动记忆 ^O）", opts, selected_id=cur_sel, anchor=anchor)
    if chosen is None:
        return
    if chosen == "__inherit__":
        if app.active_id:
            app.conv_model_overrides.pop(app.active_id, None)
        app.remembered_model = ""
        app.selected_model = conv_model
        try:
            save_config(default_model="", config_path=app.client.config.config_path)
        except Exception:
            pass
        app._set_toast(f"已切回继承模式：{conv_short}", 2.5)
    else:
        app.selected_model = chosen
        app.remembered_model = chosen
        if app.active_id:
            app.conv_model_overrides[app.active_id] = chosen
        try:
            save_config(default_model=chosen, config_path=app.client.config.config_path)
        except Exception:
            pass
        lbl = next((str(m.get("label") or chosen) for m in models if m.get("id") == chosen), chosen)
        app._set_toast(f"✓ 已切换并记忆模型：{lbl}", 3.0)


def action_pick_theme(
    app: Any,
    stdscr: curses.window,
    *,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    opts = [(k, pal.label) for k, pal in THEMES.items()]
    chosen = _pick_from_menu(stdscr, "Neovim 配色主题", opts, selected_id=app.theme_name, anchor=anchor)
    if chosen:
        pal = apply_theme(chosen)
        app.theme_name = pal.name
        try:
            save_config(theme=pal.name, config_path=app.client.config.config_path)
        except Exception:
            pass
        app._set_toast(f"✓ 已切换并记忆主题：{pal.label}", 2.5)


def action_filter_sidebar(app: Any, stdscr: curses.window) -> None:
    val = run_prompt_modal(stdscr, "筛选项目与会话", "输入关键词（留空清除筛选）：", app.sidebar_filter)
    if val is not None:
        app.sidebar_filter = val.strip()
        app.show_sidebar = True
        app._rebuild_sidebar()
        if app.sidebar_filter:
            app.focus = "sidebar"
            app._set_toast(f"筛选：{app.sidebar_filter}", 2.0)


def action_add_project(app: Any, stdscr: curses.window) -> None:
    """Browse/create a folder and register it as an Antigravity Desktop Project."""
    start = Path.home() / "mygit"
    if not start.is_dir():
        start = Path.home()
    res = run_folder_project_modal(stdscr, start_dir=start)
    if not res:
        return
    folder_path, proj_name, create_dir = res
    try:
        out = app.client.create_project(folder_path, name=proj_name, create_dir=create_dir)
        proj = out.get("project") or {}
        pid = str(proj.get("id") or "")
        pname = str(proj.get("name") or proj_name)
        created = bool(out.get("created"))
        if pid:
            app.collapsed_groups.discard(pid)
            app.last_project_id = pid
            app._persist_ui_state()
        app._set_toast(
            f"✓ 已添加 Project：{pname}" if created else f"Project 已存在：{pname}",
            3.5,
        )
        app._async_fetch_list()
        if pid:
            prompt = run_prompt_modal(
                stdscr,
                f"在 {pname} 中新建对话（可选）",
                "直接输入首条任务指令，或按 Esc 仅保留项目：",
            )
            if prompt:
                use_model = app.remembered_model or app.selected_model
                cres = app.client.create_conversation(prompt, project_id=pid, model=use_model)
                cid = str(cres.get("conversation_id") or "")
                app._set_toast(f"已在 {pname} 中创建对话")
                app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(f"添加项目失败: {exc}", 4.5)


def action_new_conversation(
    app: Any,
    stdscr: curses.window,
    *,
    preselected_project_id: str | None = None,
    anchor: tuple[int, int, bool] | None = None,
) -> None:
    proj_id = preselected_project_id
    if proj_id is None:
        default_pid = str(app.detail.get("project_id") or app.last_project_id or "")
        user_projs = [p for p in app.projects if not p.get("is_system")]
        sys_projs = [p for p in app.projects if p.get("is_system")]
        p_opts: list[tuple[str, str]] = [
            ("__add_new__", "+ 添加新文件夹为 Project…"),
            ("__sep__1", "─────────────────────────"),
            ("", "默认项目"),
        ]
        for p in user_projs:
            p_opts.append((str(p["id"]), f"◈ {p['name']}"))
        if sys_projs:
            p_opts.append(("__sep__2", "─── 其他 / 系统 ───"))
            for p in sys_projs:
                p_opts.append((str(p["id"]), f"◌ {p['name']}"))
        picked = _pick_from_menu(stdscr, "新建桌面对话 · 选择项目 (^N)", p_opts, selected_id=default_pid, anchor=anchor)
        if picked is None:
            return
        if picked == "__add_new__":
            action_add_project(app, stdscr)
            return
        proj_id = picked

    if proj_id:
        app.last_project_id = proj_id
        app._persist_ui_state()
    proj_name = next((str(p.get("name") or "") for p in app.projects if p.get("id") == proj_id), "默认项目")
    prompt = run_prompt_modal(stdscr, f"新建桌面对话 · {proj_name}", "输入要让桌面 AGY 执行的任务指令：")
    if not prompt:
        return
    try:
        use_model = app.remembered_model or app.selected_model
        res = app.client.create_conversation(prompt, project_id=proj_id, model=use_model)
        cid = str(res.get("conversation_id") or "")
        if proj_id:
            app.collapsed_groups.discard(proj_id)
            app._persist_ui_state()
        app._set_toast(f"已在 {proj_name} 创建对话")
        app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(f"创建失败: {exc}", 4.5)
