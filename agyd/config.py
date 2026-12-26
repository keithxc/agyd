"""Configuration resolution & 0600 host-local persistence for agyd (connection + remembered UI/model prefs)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_HUB_URL = "http://127.0.0.1:8780"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agyd" / "config.json"


@dataclass(frozen=True)
class AgydConfig:
    hub_url: str = DEFAULT_HUB_URL
    api_token: str = ""
    node_id: str = "agyd-tui"
    default_model: str = ""
    theme: str = ""
    lang: str = ""
    approval_intercept: bool = False  # Default False -> honor Desktop Turbo without blocking tools
    last_conv_id: str = ""
    last_project_id: str = ""
    show_sidebar: bool = True
    show_thoughts: bool = False
    show_todo_expanded: bool = False
    include_archived: bool = False
    collapsed_groups: tuple[str, ...] | None = None
    config_path: Path = DEFAULT_CONFIG_PATH

    @property
    def base_url(self) -> str:
        raw = self.hub_url.strip().rstrip("/")
        if raw and not raw.startswith(("http://", "https://")):
            raw = "http://" + raw
        return raw or DEFAULT_HUB_URL


def _read_config_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): v for k, v in data.items() if v is not None}
    except Exception:
        pass
    return {}


def _as_bool(val: Any, default: bool) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off"):
            return False
    return default


def load_config(
    *,
    hub_url: str | None = None,
    api_token: str | None = None,
    lang: str | None = None,
    config_path: Path | None = None,
) -> AgydConfig:
    """Resolve config: CLI flags > env vars > ~/.config/agyd/config.json > localhost default."""
    cfg_path = config_path or Path(os.environ.get("AGYD_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()
    stored = _read_config_file(cfg_path)

    url = (
        (hub_url or "").strip()
        or os.environ.get("AGYD_HUB_URL", "").strip()
        or os.environ.get("LARUM_HUB_URL", "").strip()
        or str(stored.get("hub_url") or "").strip()
        or DEFAULT_HUB_URL
    )
    token = (
        (api_token or "").strip()
        or os.environ.get("AGYD_API_TOKEN", "").strip()
        or os.environ.get("LARUM_API_TOKEN", "").strip()
        or str(stored.get("api_token") or "").strip()
    )
    node_id = os.environ.get("AGYD_NODE_ID", "").strip() or str(stored.get("node_id") or "").strip() or "agyd-tui"
    default_model = str(stored.get("default_model") or "").strip()
    theme = os.environ.get("AGYD_THEME", "").strip() or str(stored.get("theme") or "").strip()
    resolved_lang = (
        (lang or "").strip()
        or os.environ.get("AGYD_LANG", "").strip()
        or str(stored.get("lang") or "").strip()
    )

    env_intercept = os.environ.get("AGYD_APPROVAL_INTERCEPT")
    approval_intercept = _as_bool(
        env_intercept if env_intercept is not None else stored.get("approval_intercept"),
        False,
    )
    last_conv_id = str(stored.get("last_conv_id") or "").strip()
    last_project_id = str(stored.get("last_project_id") or "").strip()
    show_sidebar = _as_bool(stored.get("show_sidebar"), True)
    show_thoughts = _as_bool(stored.get("show_thoughts"), False)
    show_todo_expanded = _as_bool(stored.get("show_todo_expanded"), False)
    include_archived = _as_bool(stored.get("include_archived"), False)

    raw_collapsed = stored.get("collapsed_groups")
    collapsed_groups: tuple[str, ...] | None = None
    if isinstance(raw_collapsed, list):
        collapsed_groups = tuple(str(x) for x in raw_collapsed if str(x))

    return AgydConfig(
        hub_url=url,
        api_token=token,
        node_id=node_id,
        default_model=default_model,
        theme=theme,
        lang=resolved_lang,
        approval_intercept=approval_intercept,
        last_conv_id=last_conv_id,
        last_project_id=last_project_id,
        show_sidebar=show_sidebar,
        show_thoughts=show_thoughts,
        show_todo_expanded=show_todo_expanded,
        include_archived=include_archived,
        collapsed_groups=collapsed_groups,
        config_path=cfg_path,
    )


def save_config(
    *,
    hub_url: str | None = None,
    api_token: str | None = None,
    default_model: str | None = None,
    theme: str | None = None,
    lang: str | None = None,
    approval_intercept: bool | None = None,
    last_conv_id: str | None = None,
    last_project_id: str | None = None,
    show_sidebar: bool | None = None,
    show_thoughts: bool | None = None,
    show_todo_expanded: bool | None = None,
    include_archived: bool | None = None,
    collapsed_groups: list[str] | set[str] | tuple[str, ...] | None = None,
    config_path: Path | None = None,
) -> AgydConfig:
    """Persist host-local connection & UI preferences atomically with 0600 permissions outside Git."""
    cfg_path = config_path or Path(os.environ.get("AGYD_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()
    current = _read_config_file(cfg_path)
    if hub_url is not None:
        current["hub_url"] = hub_url.strip()
    if api_token is not None:
        current["api_token"] = api_token.strip()
    if default_model is not None:
        current["default_model"] = default_model.strip()
    if theme is not None:
        current["theme"] = theme.strip()
    if lang is not None:
        current["lang"] = lang.strip()
    if approval_intercept is not None:
        current["approval_intercept"] = bool(approval_intercept)
    if last_conv_id is not None:
        current["last_conv_id"] = last_conv_id.strip()
    if last_project_id is not None:
        current["last_project_id"] = last_project_id.strip()
    if show_sidebar is not None:
        current["show_sidebar"] = bool(show_sidebar)
    if show_thoughts is not None:
        current["show_thoughts"] = bool(show_thoughts)
    if show_todo_expanded is not None:
        current["show_todo_expanded"] = bool(show_todo_expanded)
    if include_archived is not None:
        current["include_archived"] = bool(include_archived)
    if collapsed_groups is not None:
        current["collapsed_groups"] = sorted({str(x) for x in collapsed_groups if str(x)})

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(current, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, cfg_path)
    return load_config(config_path=cfg_path)
