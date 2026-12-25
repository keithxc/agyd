/* agyd — 6-Language i18n Controller (en, zh-TW, ja, ko, de, es)
 * Inherits keithmo_lang from keithxc.github.io when agyd_lang is unset,
 * and keeps responsive stacked-table ::before column labels synced.
 */
(function () {
  "use strict";

  var SUPPORTED = ["en", "zh-TW", "ja", "ko", "de", "es"];
  var HOMEPAGE_LANGS = ["en", "zh-TW", "ja", "ko", "de"];
  var LANG_KEY = "agyd_lang";
  var SHARED_KEY = "keithmo_lang";

  function getTable(lang) {
    var locales = window.AGYD_LOCALES || {};
    return locales[lang] || locales.en || {};
  }

  function pickLocale(tag) {
    if (!tag) return "en";
    var low = String(tag).toLowerCase();
    if (low.indexOf("zh-tw") === 0 || low.indexOf("zh-hant") === 0 || low.indexOf("zh-hk") === 0 || low.indexOf("zh") === 0) return "zh-TW";
    if (low.indexOf("ja") === 0) return "ja";
    if (low.indexOf("ko") === 0) return "ko";
    if (low.indexOf("de") === 0) return "de";
    if (low.indexOf("es") === 0) return "es";
    return "en";
  }

  function applyLang(lang) {
    if (SUPPORTED.indexOf(lang) < 0) lang = "en";
    document.documentElement.lang = lang;
    var dict = getTable(lang);

    if (dict["meta.title"]) {
      document.title = dict["meta.title"];
    }

    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (dict[key]) el.textContent = dict[key];
    });

    document.querySelectorAll("[data-i18n-aria]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-aria");
      if (dict[key]) el.setAttribute("aria-label", dict[key]);
    });

    var tbl = document.getElementById("shortcutsTable");
    if (tbl) {
      tbl.style.setProperty("--label-2", JSON.stringify(dict["tbl.colKeyboard"] || "Keyboard & Slash"));
      tbl.style.setProperty("--label-3", JSON.stringify(dict["tbl.colMouse"] || "Mouse & Popover"));
    }

    var picker = document.getElementById("langPicker");
    if (picker && picker.value !== lang) picker.value = lang;
  }

  window.AgydI18n = {
    getDict: function () {
      return getTable(document.documentElement.lang || "en");
    },
    applyLang: applyLang
  };

  var saved = null;
  try {
    saved = localStorage.getItem(LANG_KEY) || localStorage.getItem(SHARED_KEY);
  } catch (e) {}
  applyLang(SUPPORTED.indexOf(saved) >= 0 ? saved : pickLocale(navigator.language));

  var picker = document.getElementById("langPicker");
  if (picker) {
    picker.addEventListener("change", function () {
      var next = picker.value;
      applyLang(next);
      try {
        localStorage.setItem(LANG_KEY, next);
        if (HOMEPAGE_LANGS.indexOf(next) >= 0) {
          localStorage.setItem(SHARED_KEY, next);
        }
      } catch (e) {}
    });
  }
})();
