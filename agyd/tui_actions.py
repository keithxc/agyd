"""Slash command dispatch and interactive modal action handlers for AgydTUI."""

from __future__ import annotations

import curses
from pathlib import Path
from typing import Any

from .client import AgydAPIError
from .config import save_config
from .theme import THEMES, apply_theme
from .tui_popups import (
    run_approval_modal,
    run_artifact_modal,
    run_diff_modal,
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
    ("/model", "/model · 切换推理模型 (^O)"),
    ("/theme", "/theme · 切换 Neovim 配色主题"),
    ("/approve", "/approve · 处理待确认操作 (^Y)"),
    ("/ask", "/ask · 打开 AGY 选择题弹窗"),
    ("/thought", "/thought · 全局展开/折叠思考过程与工具详情 (^R)"),
    ("/todo", "/todo · 展开/收起顶部 TODO 任务清单 (^T)"),
    ("/more", "/more · 加载更早的历史消息"),
    ("/find", "/find · 筛选左侧会话与项目"),
    ("/archived", "/archived · 显示/隐藏已归档对话"),
    ("/turbo", "/turbo · 切换免确认(遵循桌面Turbo) / 终端手动审批 (^K)"),
    ("/approval-mode", "/approval-mode · 切换免确认(遵循桌面Turbo) / 终端手动审批 (^K)"),
    ("/rename", "/rename · 重命名当前对话"),
    ("/pin", "/pin · 置顶/取消置顶"),
    ("/archive", "/archive · 归档当前对话"),
    ("/delete", "/delete · 永久删除当前对话"),
    ("/q", "/q · 退出 agyd (^Q)"),
]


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

    # Intercept quick approval inputs (y/a/n or /y /a /n) whenever an approval is pending!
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
        app._set_toast("已展开全部思考过程与工具详情" if app.show_thoughts else "已折叠思考过程（仍可点击单条展开）")
    elif low == "/todo":
        app.show_todo_expanded = not app.show_todo_expanded
        app._set_toast("已展开 TODO 清单" if app.show_todo_expanded else "已收起 TODO 清单")
    elif low == "/more":
        app._async_load_older()
    elif low == "/find":
        action_filter_sidebar(app, stdscr)
    elif low == "/archived":
        app.include_archived = not app.include_archived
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
        new_t = run_prompt_modal(stdscr, "重命名对话", "输入新标题：", str(app.detail.get("title") or ""))
        if new_t:
            try:
                app.client.update_conversation(app.active_id, title=new_t)
                app._set_toast("已重命名")
                app._async_open_conv(app.active_id)
                app._async_fetch_list()
            except AgydAPIError as exc:
                app._set_toast(str(exc))
    elif low == "/pin":
        nxt = not bool(app.detail.get("pinned"))
        try:
            app.client.update_conversation(app.active_id, pinned=nxt)
            app._set_toast("已置顶" if nxt else "已取消置顶")
            app._async_fetch_list()
        except AgydAPIError as exc:
            app._set_toast(str(exc))
    elif low == "/archive":
        try:
            app.client.update_conversation(app.active_id, archived=True)
            app._set_toast("已归档此对话")
            app._async_fetch_list()
        except AgydAPIError as exc:
            app._set_toast(str(exc))
    elif low == "/delete":
        confirm = run_prompt_modal(stdscr, "永久删除对话", "输入 DELETE 确认永久删除：")
        if confirm == "DELETE":
            try:
                app.client.delete_conversation(app.active_id)
                app.active_id = ""
                app.detail = {}
                app.messages = []
                app._set_toast("已永久删除")
                app._async_fetch_list()
            except AgydAPIError as exc:
                app._set_toast(str(exc))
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


def action_toggle_approval_mode(app: Any) -> None:
    """Toggle between default Turbo pass-through (no terminal interception) and terminal manual approval."""
    nxt = not bool(app.approval_intercept)
    app.approval_intercept = nxt
    try:
        save_config(approval_intercept=nxt)
    except Exception:
        pass
    if app.active_id:
        try:
            app.client.set_approval_mode(app.active_id, nxt)
            app.mobile_approval_enabled = nxt
            app._start_sse(app.active_id, app.max_step)
        except AgydAPIError as exc:
            app._set_toast(str(exc))
            return
    if nxt:
        app._set_toast("🛡 已开启终端手动审批（敏感工具执行前在 agyd 弹窗确认）", 3.5)
    else:
        app._set_toast(f"⚡ 已切回免确认模式（遵循桌面预设：{app.desktop_preset_short}）", 3.5)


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
    if not q or not q.get("questions"):
        app._set_toast("当前对话没有待回答的选择题")
        return
    ans = run_question_modal(stdscr, q)
    if ans:
        app._async_send(ans, immediate=app.is_running)


def action_artifacts(app: Any, stdscr: curses.window) -> None:
    if not app.artifacts:
        app._set_toast("当前对话暂无计划书或 Artifact 文档")
        return
    art = app.pending_feedback_artifact or app.artifacts[-1]
    if len(app.artifacts) > 1 and not app.pending_feedback_artifact:
        opts = [
            (str(a["path"]), f"{a.get('filename', '')}" + (" [待批准]" if a.get("request_feedback") else ""))
            for a in app.artifacts
        ]
        picked = run_picker_modal(stdscr, "选择计划或文档", opts)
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
    )
    if act == "proceed":
        app._async_send(f"已审阅 {art.get('filename', '计划')}，批准执行，请继续推进。", immediate=app.is_running)
    elif act == "changes":
        app.input_buf.set_text(f"关于 {art.get('filename', '计划')}，请修改：")
        app.focus = "input"


def action_diff(app: Any, stdscr: curses.window) -> None:
    if not app.active_id:
        return
    try:
        diff = app.client.get_diff(app.active_id)
        run_diff_modal(stdscr, diff)
    except AgydAPIError as exc:
        app._set_toast(str(exc))


def action_pick_model(app: Any, stdscr: curses.window) -> None:
    models = app.models
    if not models:
        try:
            models = app.client.models()
            app.models = models
        except AgydAPIError:
            models = [{"id": "", "label": "默认模型"}]
    opts = [(str(m.get("id") or ""), str(m.get("label") or m.get("id") or "默认模型")) for m in models]
    chosen = run_picker_modal(stdscr, "选择推理模型", opts, selected_id=app.selected_model)
    if chosen is not None:
        app.selected_model = chosen
        app._set_toast(f"已切换模型：{chosen or '默认模型'}")


def action_pick_theme(app: Any, stdscr: curses.window) -> None:
    opts = [(k, pal.label) for k, pal in THEMES.items()]
    chosen = run_picker_modal(stdscr, "切换 Neovim 配色主题", opts, selected_id=app.theme_name)
    if chosen:
        pal = apply_theme(chosen)
        app.theme_name = pal.name
        try:
            save_config(theme=pal.name)
        except Exception:
            pass
        app._set_toast(f"已切换主题：{pal.label}", 2.5)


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
        app._set_toast(
            f"✓ 已添加 Project：{pname}" if created else f"Project 已存在：{pname}",
            3.5,
        )
        app._async_fetch_list()
        # Offer immediate first conversation in the newly added project
        if pid:
            prompt = run_prompt_modal(
                stdscr,
                f"在 {pname} 中新建对话（可选）",
                "直接输入首条任务指令，或按 Esc 仅保留项目：",
            )
            if prompt:
                cres = app.client.create_conversation(prompt, project_id=pid, model=app.selected_model)
                cid = str(cres.get("conversation_id") or "")
                app._set_toast(f"已在 {pname} 中创建对话")
                app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(f"添加项目失败: {exc}", 4.5)


def action_new_conversation(app: Any, stdscr: curses.window, *, preselected_project_id: str | None = None) -> None:
    proj_id = preselected_project_id
    if proj_id is None:
        default_pid = str(app.detail.get("project_id") or "")
        user_projs = [p for p in app.projects if not p.get("is_system")]
        sys_projs = [p for p in app.projects if p.get("is_system")]
        p_opts: list[tuple[str, str]] = [("", "默认项目"), ("__add_new__", "+ 添加新文件夹为 Project…")]
        for p in user_projs:
            ws = f"  ({p['workspace_path']})" if p.get("workspace_path") else ""
            p_opts.append((str(p["id"]), f"◈ {p['name']}{ws}"))
        for p in sys_projs:
            p_opts.append((str(p["id"]), f"◌ {p['name']}"))
        picked = run_picker_modal(stdscr, "新建桌面对话 · 选择项目", p_opts, selected_id=default_pid)
        if picked is None:
            return
        if picked == "__add_new__":
            action_add_project(app, stdscr)
            return
        proj_id = picked

    proj_name = next((str(p.get("name") or "") for p in app.projects if p.get("id") == proj_id), "默认项目")
    prompt = run_prompt_modal(stdscr, f"新建桌面对话 · {proj_name}", "输入要让桌面 AGY 执行的任务指令：")
    if not prompt:
        return
    try:
        res = app.client.create_conversation(prompt, project_id=proj_id, model=app.selected_model)
        cid = str(res.get("conversation_id") or "")
        if proj_id:
            app.collapsed_groups.discard(proj_id)
        app._set_toast(f"已在 {proj_name} 创建对话")
        app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(f"创建失败: {exc}", 4.5)
