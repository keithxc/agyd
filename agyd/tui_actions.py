"""Slash command dispatch and interactive modal action handlers for AgydTUI."""

from __future__ import annotations

import curses
from typing import Any

from .client import AgydAPIError
from .tui_popups import (
    run_approval_modal,
    run_artifact_modal,
    run_diff_modal,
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
    ("/diff", "/diff · 查看 mm4 工作区 Git Diff"),
    ("/artifacts", "/artifacts · 浏览计划与文档"),
    ("/model", "/model · 切换推理模型"),
    ("/new", "/new · 在桌面 AGY 新建对话"),
    ("/approve", "/approve · 处理待确认操作"),
    ("/ask", "/ask · 打开 AGY 选择题弹窗"),
    ("/thought", "/thought · 展开/折叠工具调用详情"),
    ("/approval-mode", "/approval-mode · 切换终端/手机接管审批开关"),
    ("/rename", "/rename · 重命名当前对话"),
    ("/pin", "/pin · 置顶/取消置顶"),
    ("/archive", "/archive · 归档当前对话"),
    ("/delete", "/delete · 永久删除当前对话"),
    ("/q", "/q · 退出 agyd"),
]


def execute_command_or_send(app: Any, stdscr: curses.window, text: str) -> None:
    low = text.strip().lower()
    if low in ("/q", "/quit", "/exit"):
        app._running = False
    elif low == "/ls":
        app.show_sidebar = True
        app.focus = "sidebar"
        app._async_fetch_list()
    elif low == "/new":
        action_new_conversation(app, stdscr)
    elif low == "/diff":
        action_diff(app, stdscr)
    elif low == "/artifacts":
        action_artifacts(app, stdscr)
    elif low == "/model":
        action_pick_model(app, stdscr)
    elif low == "/approve":
        action_approval(app, stdscr)
    elif low == "/ask":
        action_question(app, stdscr)
    elif low == "/thought":
        app.show_thoughts = not app.show_thoughts
        app._set_toast("已展开工具详情" if app.show_thoughts else "已折叠工具详情")
    elif low == "/approval-mode":
        nxt = not app.mobile_approval_enabled
        try:
            app.client.set_approval_mode(app.active_id, nxt)
            app.mobile_approval_enabled = nxt
            app._set_toast("已开启远程接管审批" if nxt else "已切回桌面审批")
        except AgydAPIError as exc:
            app._set_toast(str(exc))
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
        app.input_buf = list(text + " ")
        app.input_cursor = len(app.input_buf)
    elif low == "/help":
        chosen = run_picker_modal(stdscr, "快捷命令与帮助", SLASH_OPTIONS)
        if chosen:
            execute_command_or_send(app, stdscr, chosen)
    else:
        app._async_send(text)


def action_approval(app: Any, stdscr: curses.window) -> None:
    if not app.pending_approvals:
        app._set_toast("当前没有待确认的 AGY 工具操作")
        return
    apr = app.pending_approvals[0]
    res = run_approval_modal(stdscr, apr)
    if not res:
        return
    decision, reason, always_allow = res
    try:
        app.client.resolve_approval(
            str(apr["id"]), decision=decision, reason=reason, always_allow_tool=always_allow
        )
        app.pending_approvals = [a for a in app.pending_approvals if a.get("id") != apr.get("id")]
        app._set_toast("已批准执行" if decision == "allow" else "已拒绝执行")
    except AgydAPIError as exc:
        app._set_toast(str(exc))


def action_question(app: Any, stdscr: curses.window) -> None:
    q = app.active_question
    if not q or not q.get("questions"):
        app._set_toast("当前对话没有待回答的选择题")
        return
    ans = run_question_modal(stdscr, q)
    if ans:
        app._async_send(ans)


def action_artifacts(app: Any, stdscr: curses.window) -> None:
    if not app.artifacts:
        app._set_toast("当前对话暂无计划书或 Artifact 文档")
        return
    art = app.artifacts[-1]
    if len(app.artifacts) > 1:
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
        app._async_send(f"已审阅 {art.get('filename', '计划')}，批准执行，请继续推进。")
    elif act == "changes":
        app.input_buf = list(f"关于 {art.get('filename', '计划')}，请修改：")
        app.input_cursor = len(app.input_buf)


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


def action_new_conversation(app: Any, stdscr: curses.window) -> None:
    proj_id = ""
    if app.projects:
        p_opts = [("", "默认项目")] + [(str(p["id"]), str(p["name"])) for p in app.projects]
        picked = run_picker_modal(stdscr, "新建桌面对话 · 选择项目", p_opts, selected_id="")
        if picked is None:
            return
        proj_id = picked
    prompt = run_prompt_modal(stdscr, "新建 mm4 桌面对话", "输入要让桌面 AGY 执行的任务指令：")
    if not prompt:
        return
    try:
        res = app.client.create_conversation(prompt, project_id=proj_id, model=app.selected_model)
        cid = str(res.get("conversation_id") or "")
        app._set_toast("已在 mm4 桌面 AGY 创建对话")
        app._async_fetch_list(select_id=cid)
    except AgydAPIError as exc:
        app._set_toast(f"创建失败: {exc}")
