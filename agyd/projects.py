"""Antigravity Desktop project manifest reader, folder-to-project creator & sidebar tree builder."""

from __future__ import annotations

import json
import os
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from .i18n import tr

DEFAULT_PROJECTS_DIR = Path.home() / ".gemini" / "config" / "projects"
DEFAULT_DESKTOP_CONFIG = Path.home() / ".gemini" / "config" / "config.json"

DESKTOP_PERMISSION_PRESETS: dict[str, tuple[str, str]] = {
    "AGENT_PERMISSION_PRESET_TURBO": ("Turbo", "preset.turbo"),
    "AGENT_PERMISSION_PRESET_AUTO": ("Auto", "preset.auto"),
    "AGENT_PERMISSION_PRESET_REQUEST_REVIEW": ("Review", "preset.review"),
}


def read_desktop_permission_preset(config_path: Path | None = None) -> str:
    """Read Antigravity Desktop global permissionPreset (read-only) from ~/.gemini/config/config.json."""
    path = config_path or DEFAULT_DESKTOP_CONFIG
    try:
        if path.is_file():
            obj = json.loads(path.read_text(encoding="utf-8"))
            us = obj.get("userSettings") if isinstance(obj, dict) else None
            if isinstance(us, dict):
                val = str(us.get("permissionPreset") or "").strip()
                if val in DESKTOP_PERMISSION_PRESETS:
                    return val
    except Exception:
        pass
    return "AGENT_PERMISSION_PRESET_REQUEST_REVIEW"

PINNED_GROUP_ID = "__pinned__"
AUTOMATIONS_GROUP_ID = "__automations__"
OTHER_GROUP_ID = "__other__"

_AUTO_NAME_RE = re.compile(r"^(?:daily|weekly|hourly|monthly|cron|sched|scheduled|auto|automation)[-_ ]", re.IGNORECASE)
_AUTO_TITLE_RE = re.compile(
    r"^(?:Run the (?:scheduled|daily|weekly|hourly)\b|Daily .+ (?:Cycle|Ops|Routine|Patrol|Radar)\b|\[(?:Automation|Scheduled|Cron)\])",
    re.IGNORECASE,
)


def is_automation_project(proj: dict[str, Any] | None) -> bool:
    if not isinstance(proj, dict):
        return False
    if proj.get("is_automation"):
        return True
    name = str(proj.get("name") or "").strip()
    pid = str(proj.get("id") or "").strip()
    return bool(_AUTO_NAME_RE.match(name) or _AUTO_NAME_RE.match(pid))


def is_automation_conversation(conv: dict[str, Any], proj: dict[str, Any] | None = None) -> bool:
    """Detect scheduled / background automation runs so they get their own sidebar folder."""
    if conv.get("is_automation") or conv.get("automation_id") or conv.get("scheduled"):
        return True
    if is_automation_project(proj):
        return True
    ws = str(conv.get("workspace_label") or "").strip()
    if ws and _AUTO_NAME_RE.match(ws):
        return True
    title = str(conv.get("title") or "").strip()
    if title and _AUTO_TITLE_RE.match(title):
        return True
    return False


def _extract_workspace(obj: dict[str, Any]) -> tuple[str, bool, str]:
    res_block = obj.get("projectResources")
    if isinstance(res_block, dict):
        resources = res_block.get("resources")
        if isinstance(resources, list):
            for item in resources:
                if not isinstance(item, dict):
                    continue
                git_f = item.get("gitFolder")
                if isinstance(git_f, dict):
                    uri = str(git_f.get("folderUri") or "").strip()
                    if uri:
                        return (
                            uri.replace("file://", "").strip(),
                            True,
                            str(git_f.get("defaultBranch") or "main").strip() or "main",
                        )
                uri = str(item.get("folderUri") or "").strip()
                if uri:
                    return uri.replace("file://", "").strip(), False, ""
    uris = obj.get("workspaceUris") or obj.get("workspace_uris") or []
    if isinstance(uris, list) and uris:
        return str(uris[0]).replace("file://", "").strip(), False, ""
    return "", False, ""


def scan_local_projects(projects_dir: Path | None = None) -> list[dict[str, Any]]:
    """Read local Antigravity Desktop project manifests (~/.gemini/config/projects/*.json)."""
    root = projects_dir or DEFAULT_PROJECTS_DIR
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for p in sorted(root.glob("*.json")):
        try:
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, dict):
                continue
            pid = str(obj.get("id") or p.stem).strip()
            ws_path, is_git, default_branch = _extract_workspace(obj)
            name = str(obj.get("name") or obj.get("displayName") or "").strip() or (Path(ws_path).name if ws_path else pid)
            is_system = (
                pid in ("outside-of-project", "default-cli-project")
                or not ws_path
                or name.startswith("daily-")
                or "/" in name
            )
            items.append(
                {
                    "id": pid,
                    "name": name,
                    "workspace_path": ws_path,
                    "is_git": is_git,
                    "default_branch": default_branch,
                    "is_system": is_system,
                }
            )
        except Exception:
            continue
    items.sort(key=lambda it: str(it.get("name") or "").lower())
    return items


def merge_projects(
    hub_projects: list[dict[str, Any]],
    local_projects: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge Hub-provided project list with richer local manifest metadata on the Desktop host."""
    by_id: dict[str, dict[str, Any]] = {}
    for lp in local_projects or []:
        pid = str(lp.get("id") or "").strip()
        if pid:
            by_id[pid] = dict(lp)
    for hp in hub_projects or []:
        pid = str(hp.get("id") or "").strip()
        if not pid:
            continue
        cur = by_id.get(pid, {"id": pid})
        name = str(hp.get("name") or cur.get("name") or pid)
        ws = str(hp.get("workspace_path") or cur.get("workspace_path") or "")
        is_git = bool(hp.get("is_git") if "is_git" in hp else cur.get("is_git", False))
        if "is_system" in hp:
            is_system = bool(hp["is_system"])
        elif "is_system" in cur:
            is_system = bool(cur["is_system"])
        else:
            is_system = pid in ("outside-of-project", "default-cli-project") or name.startswith("daily-") or "/" in name
        by_id[pid] = {
            "id": pid,
            "name": name,
            "workspace_path": ws,
            "is_git": is_git,
            "is_system": is_system,
        }
    return sorted(by_id.values(), key=lambda it: str(it.get("name") or "").lower())


def create_local_project(
    folder_path: str,
    *,
    name: str = "",
    create_dir: bool = False,
    projects_dir: Path | None = None,
) -> dict[str, Any]:
    """Create or reuse an Antigravity Desktop project manifest for a local folder."""
    raw = (folder_path or "").strip()
    if not raw:
        raise ValueError(tr("proj.err_empty"))
    target = Path(raw).expanduser().resolve()
    if target.exists() and not target.is_dir():
        raise ValueError(tr("proj.err_not_dir", target=target))
    if not target.exists():
        if not create_dir:
            raise ValueError(tr("proj.err_missing", target=target))
        target.mkdir(parents=True, exist_ok=True)

    root = projects_dir or DEFAULT_PROJECTS_DIR
    target_str = str(target)
    for existing in scan_local_projects(root):
        ws = str(existing.get("workspace_path") or "")
        if ws and str(Path(ws).expanduser().resolve()) == target_str:
            return {"ok": True, "created": False, "project": existing}

    proj_name = (name or "").strip() or target.name
    is_git = (target / ".git").exists()
    default_branch = "main"
    if is_git:
        try:
            proc = subprocess.run(
                ["git", "-C", target_str, "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            br = (proc.stdout or "").strip()
            if br and br != "HEAD":
                default_branch = br
        except Exception:
            pass

    pid = str(uuid.uuid4())
    folder_uri = target.as_uri()
    resource: dict[str, Any] = (
        {"gitFolder": {"folderUri": folder_uri, "defaultBranch": default_branch}}
        if is_git
        else {"folderUri": folder_uri}
    )
    manifest: dict[str, Any] = {
        "id": pid,
        "name": proj_name,
        "projectResources": {"resources": [resource]},
        "permissionGrants": {"v2Migrated": True},
        "settings": {},
        "isWorkspaceOnly": False,
    }
    root.mkdir(parents=True, exist_ok=True)
    dest = root / f"{pid}.json"
    tmp = dest.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, dest)
    return {
        "ok": True,
        "created": True,
        "project": {
            "id": pid,
            "name": proj_name,
            "workspace_path": target_str,
            "is_git": is_git,
            "is_system": False,
        },
    }


def _conv_sort_key(c: dict[str, Any], done_ids: set[str] | None = None) -> tuple[int, int, int, str]:
    cid = str(c.get("id") or "")
    return (
        1 if int(c.get("pending_approval_count") or 0) > 0 else 0,
        1 if c.get("is_running") else 0,
        1 if (done_ids and cid in done_ids) else 0,
        str(c.get("updated_at") or ""),
    )


def build_sidebar_rows(
    conversations: list[dict[str, Any]],
    projects: list[dict[str, Any]],
    collapsed_groups: set[str],
    *,
    filter_text: str = "",
    active_conv_id: str = "",
    done_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Build Antigravity Desktop-aligned sidebar tree: Pinned -> Workspace Folders -> Other/Automations."""
    q = (filter_text or "").strip().lower()
    done_set = done_ids or set()
    proj_by_id: dict[str, dict[str, Any]] = {str(p.get("id") or ""): p for p in projects if p.get("id")}

    def _matches_conv(c: dict[str, Any]) -> bool:
        if not q:
            return True
        hay = " ".join(
            [
                str(c.get("title") or ""),
                str(c.get("workspace_label") or ""),
                str(c.get("summary") or ""),
                str(c.get("id") or ""),
            ]
        ).lower()
        return q in hay

    pinned_convs: list[dict[str, Any]] = []
    folder_convs: dict[str, list[dict[str, Any]]] = {}
    auto_convs: list[dict[str, Any]] = []
    other_convs: list[dict[str, Any]] = []

    for c in conversations:
        if not _matches_conv(c):
            continue
        if c.get("pinned"):
            pinned_convs.append(c)
            continue
        pid = str(c.get("project_id") or "")
        pinfo = proj_by_id.get(pid)
        if is_automation_conversation(c, pinfo):
            auto_convs.append(c)
        elif pinfo and not pinfo.get("is_system"):
            folder_convs.setdefault(pid, []).append(c)
        else:
            other_convs.append(c)

    rows: list[dict[str, Any]] = []

    # 1) Pinned section (mirrors Antigravity Desktop top pinned items)
    if pinned_convs:
        pinned_convs.sort(key=lambda c: _conv_sort_key(c, done_set), reverse=True)
        collapsed = (PINNED_GROUP_ID in collapsed_groups) and not q
        rows.append(
            {
                "kind": "group",
                "group_id": PINNED_GROUP_ID,
                "project_id": "",
                "label": tr("group.pinned"),
                "icon": "★",
                "count": len(pinned_convs),
                "collapsed": collapsed,
                "is_git": False,
                "workspace_path": "",
                "can_new": False,
                "pending_count": sum(int(c.get("pending_approval_count") or 0) for c in pinned_convs),
                "running_count": sum(1 for c in pinned_convs if c.get("is_running")),
                "done_count": sum(1 for c in pinned_convs if str(c.get("id") or "") in done_set),
            }
        )
        if not collapsed:
            for c in pinned_convs:
                rows.append({"kind": "conv", "group_id": PINNED_GROUP_ID, "project_id": str(c.get("project_id") or ""), "conv": c})

    # 2) Workspace folder projects (active folders first by recency, then empty folders alphabetically)
    user_projects = [p for p in projects if not p.get("is_system")]
    for pid, clist in folder_convs.items():
        if pid not in proj_by_id:
            ws_lbl = str(clist[0].get("workspace_label") or pid[:8])
            user_projects.append({"id": pid, "name": ws_lbl, "workspace_path": "", "is_git": False, "is_system": False})

    def _proj_rank(p: dict[str, Any]) -> tuple[int, int, int, int, str, str]:
        pid = str(p["id"])
        clist = folder_convs.get(pid) or []
        has_pending = 1 if any(int(c.get("pending_approval_count") or 0) > 0 for c in clist) else 0
        has_running = 1 if any(c.get("is_running") for c in clist) else 0
        has_done = 1 if any(str(c.get("id") or "") in done_set for c in clist) else 0
        has_items = 1 if clist else 0
        latest = max((str(c.get("updated_at") or "") for c in clist), default="")
        # Negate name order via secondary sort below; handle active vs empty cleanly.
        return (has_pending, has_running, has_done, has_items, latest, "")

    active_projs = [p for p in user_projects if folder_convs.get(str(p["id"]))]
    empty_projs = [p for p in user_projects if not folder_convs.get(str(p["id"]))]
    active_projs.sort(key=_proj_rank, reverse=True)
    empty_projs.sort(key=lambda p: str(p.get("name") or "").lower())

    for p in active_projs + empty_projs:
        pid = str(p["id"])
        pname = str(p.get("name") or pid[:8])
        clist = folder_convs.get(pid) or []
        if q and not clist and q not in pname.lower() and q not in str(p.get("workspace_path") or "").lower():
            continue
        clist.sort(key=lambda c: _conv_sort_key(c, done_set), reverse=True)
        collapsed = (pid in collapsed_groups) and not q
        rows.append(
            {
                "kind": "group",
                "group_id": pid,
                "project_id": pid,
                "label": pname,
                "icon": "◈" if p.get("is_git") else "◇",
                "count": len(clist),
                "collapsed": collapsed,
                "is_git": bool(p.get("is_git")),
                "workspace_path": str(p.get("workspace_path") or ""),
                "can_new": True,
                "pending_count": sum(int(c.get("pending_approval_count") or 0) for c in clist),
                "running_count": sum(1 for c in clist if c.get("is_running")),
                "done_count": sum(1 for c in clist if str(c.get("id") or "") in done_set),
            }
        )
        if not collapsed:
            for c in clist:
                rows.append({"kind": "conv", "group_id": pid, "project_id": pid, "conv": c})

    # 3) Automations (dedicated folder for scheduled / daily-* / cron runs)
    if auto_convs:
        auto_convs.sort(key=lambda c: _conv_sort_key(c, done_set), reverse=True)
        has_active_auto = any(str(c.get("id") or "") == active_conv_id for c in auto_convs)
        collapsed = (AUTOMATIONS_GROUP_ID in collapsed_groups) and not q and not has_active_auto
        rows.append(
            {
                "kind": "group",
                "group_id": AUTOMATIONS_GROUP_ID,
                "project_id": "",
                "label": tr("group.automations"),
                "icon": "⚙",
                "count": len(auto_convs),
                "collapsed": collapsed,
                "is_git": False,
                "workspace_path": "",
                "can_new": False,
                "pending_count": sum(int(c.get("pending_approval_count") or 0) for c in auto_convs),
                "running_count": sum(1 for c in auto_convs if c.get("is_running")),
                "done_count": sum(1 for c in auto_convs if str(c.get("id") or "") in done_set),
            }
        )
        if not collapsed:
            for c in auto_convs:
                rows.append(
                    {"kind": "conv", "group_id": AUTOMATIONS_GROUP_ID, "project_id": str(c.get("project_id") or ""), "conv": c}
                )

    # 4) Other (Outside of Project, CLI Project, ungrouped ad-hoc chats)
    if other_convs:
        other_convs.sort(key=lambda c: _conv_sort_key(c, done_set), reverse=True)
        has_active = any(str(c.get("id") or "") == active_conv_id for c in other_convs)
        collapsed = (OTHER_GROUP_ID in collapsed_groups) and not q and not has_active
        rows.append(
            {
                "kind": "group",
                "group_id": OTHER_GROUP_ID,
                "project_id": "outside-of-project",
                "label": tr("group.other"),
                "icon": "◌",
                "count": len(other_convs),
                "collapsed": collapsed,
                "is_git": False,
                "workspace_path": "",
                "can_new": True,
                "pending_count": sum(int(c.get("pending_approval_count") or 0) for c in other_convs),
                "running_count": sum(1 for c in other_convs if c.get("is_running")),
                "done_count": sum(1 for c in other_convs if str(c.get("id") or "") in done_set),
            }
        )
        if not collapsed:
            for c in other_convs:
                rows.append(
                    {"kind": "conv", "group_id": OTHER_GROUP_ID, "project_id": str(c.get("project_id") or ""), "conv": c}
                )

    return rows
