"""Configuration resolution & 0600 host-local persistence for agyd."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_HUB_URL = "http://127.0.0.1:8780"
DEFAULT_CONFIG_PATH = Path.home() / ".config" / "agyd" / "config.json"


@dataclass(frozen=True)
class AgydConfig:
    hub_url: str = DEFAULT_HUB_URL
    api_token: str = ""
    node_id: str = "agyd-tui"
    default_model: str = ""
    theme: str = ""
    approval_intercept: bool = False  # Default False -> honor Desktop Turbo without blocking tools
    config_path: Path = DEFAULT_CONFIG_PATH

    @property
    def base_url(self) -> str:
        raw = self.hub_url.strip().rstrip("/")
        if raw and not raw.startswith(("http://", "https://")):
            raw = "http://" + raw
        return raw or DEFAULT_HUB_URL


def _read_config_file(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if v is not None}
    except Exception:
        pass
    return {}


def load_config(
    *,
    hub_url: str | None = None,
    api_token: str | None = None,
    config_path: Path | None = None,
) -> AgydConfig:
    """Resolve config: CLI flags > env vars > ~/.config/agyd/config.json > localhost default."""
    cfg_path = config_path or Path(os.environ.get("AGYD_CONFIG", str(DEFAULT_CONFIG_PATH))).expanduser()
    stored = _read_config_file(cfg_path)

    url = (
        (hub_url or "").strip()
        or os.environ.get("AGYD_HUB_URL", "").strip()
        or os.environ.get("LARUM_HUB_URL", "").strip()
        or stored.get("hub_url", "").strip()
        or DEFAULT_HUB_URL
    )
    token = (
        (api_token or "").strip()
        or os.environ.get("AGYD_API_TOKEN", "").strip()
        or os.environ.get("LARUM_API_TOKEN", "").strip()
        or stored.get("api_token", "").strip()
    )
    node_id = os.environ.get("AGYD_NODE_ID", "").strip() or stored.get("node_id", "").strip() or "agyd-tui"
    default_model = stored.get("default_model", "").strip()
    theme = os.environ.get("AGYD_THEME", "").strip() or stored.get("theme", "").strip()
    raw_intercept = os.environ.get("AGYD_APPROVAL_INTERCEPT", stored.get("approval_intercept", "false")).strip().lower()
    approval_intercept = raw_intercept in ("1", "true", "yes", "on")
    return AgydConfig(
        hub_url=url,
        api_token=token,
        node_id=node_id,
        default_model=default_model,
        theme=theme,
        approval_intercept=approval_intercept,
        config_path=cfg_path,
    )


def save_config(
    *,
    hub_url: str | None = None,
    api_token: str | None = None,
    default_model: str | None = None,
    theme: str | None = None,
    approval_intercept: bool | None = None,
    config_path: Path | None = None,
) -> AgydConfig:
    """Persist host-local connection settings with 0600 permissions outside Git."""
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
    if approval_intercept is not None:
        current["approval_intercept"] = "true" if approval_intercept else "false"

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = cfg_path.with_suffix(".json.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump(current, fh, ensure_ascii=False, indent=2)
    os.replace(tmp, cfg_path)
    return load_config(config_path=cfg_path)
