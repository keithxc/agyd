"""Zero-dependency i18n runtime for agyd (default English + optional zh-TW / zh-CN)."""

from __future__ import annotations

import os
from typing import Any

from .i18n_en import STRINGS as _EN
from .i18n_zh_cn import STRINGS as _ZH_CN
from .i18n_zh_tw import STRINGS as _ZH_TW

SUPPORTED_LANGS: tuple[str, ...] = ("en", "zh-TW", "zh-CN")
LANG_OPTIONS: tuple[tuple[str, str], ...] = (
    ("en", "English (Default)"),
    ("zh-TW", "繁體中文 (zh-TW)"),
    ("zh-CN", "简体中文 (zh-CN)"),
)

_CATALOGS: dict[str, dict[str, str]] = {
    "en": _EN,
    "zh-TW": _ZH_TW,
    "zh-CN": _ZH_CN,
}


def normalize_lang(raw: str | None) -> str:
    """Normalize a locale string to one of 'en', 'zh-TW', or 'zh-CN' (defaults to 'en')."""
    s = (raw or "").strip().replace("_", "-").lower()
    if not s or s.startswith("en"):
        return "en"
    if s in ("zh-tw", "zh-hk", "zh-mo", "zh-hant", "tw", "hant"):
        return "zh-TW"
    if s.startswith("zh-hant") or "-tw" in s or "-hk" in s:
        return "zh-TW"
    if s in ("zh-cn", "zh-sg", "zh-hans", "zh", "cn", "hans") or s.startswith("zh"):
        return "zh-CN"
    return "en"


_CURRENT_LANG: str = normalize_lang(os.environ.get("AGYD_LANG", "en"))


def get_lang() -> str:
    return _CURRENT_LANG


def set_lang(lang: str | None) -> str:
    global _CURRENT_LANG
    _CURRENT_LANG = normalize_lang(lang)
    return _CURRENT_LANG


def tr(key: str, **kwargs: Any) -> str:
    """Translate a message key in the active UI language with safe English fallback."""
    cat = _CATALOGS.get(_CURRENT_LANG, _EN)
    tpl = cat.get(key)
    if tpl is None:
        tpl = _EN.get(key, key)
    if kwargs:
        try:
            return tpl.format(**kwargs)
        except Exception:
            return tpl
    return tpl
