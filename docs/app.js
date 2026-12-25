/* agyd — Interactive Pages Controller
 * - 2-state OS-reverting color-scheme toggle synchronized across tabs
 * - Accessible focusgroup tablist with roving-tabindex fallback, beforematch find-in-page sync, & IO fade fallback
 * - Invoker Commands copy buttons with single-path click fallback & VoiceOver repeat announcement handling
 * - Bilingual EN / zh-TW switcher + Neovim palette preview
 */
(function () {
  "use strict";

  var THEME_KEY = "agyd_theme";
  var LANG_KEY = "agyd_lang";

  /* ==================== 1. Color-Scheme Toggle ==================== */
  var metaScheme = document.querySelector('meta[name="color-scheme"]');
  var darkMQ = window.matchMedia("(prefers-color-scheme: dark)");

  function getStoredTheme() {
    try {
      var v = localStorage.getItem(THEME_KEY);
      return v === "light" || v === "dark" ? v : null;
    } catch (e) {
      return null;
    }
  }

  function applyTheme(stored) {
    if (!metaScheme) return;
    var root = document.documentElement;
    root.setAttribute("data-theme-switching", "");
    metaScheme.content = stored || "light dark";
    void root.offsetWidth;
    root.removeAttribute("data-theme-switching");
  }

  var themeBtn = document.getElementById("themeToggle");
  if (themeBtn) {
    themeBtn.addEventListener("click", function () {
      var stored = getStoredTheme();
      var sys = darkMQ.matches ? "dark" : "light";
      var rendered = stored || sys;
      var target = rendered === "dark" ? "light" : "dark";
      if (target === sys) {
        try { localStorage.removeItem(THEME_KEY); } catch (e) {}
        applyTheme(null);
      } else {
        try { localStorage.setItem(THEME_KEY, target); } catch (e) {}
        applyTheme(target);
      }
    });
  }

  window.addEventListener("storage", function (e) {
    if (e.key === THEME_KEY) applyTheme(getStoredTheme());
  });

  /* ==================== 2. Interactive TUI Tabs ==================== */
  var tablist = document.querySelector(".tui-tablist");
  if (tablist) {
    var tabs = Array.prototype.slice.call(tablist.querySelectorAll('[role="tab"]'));
    var panels = Array.prototype.slice.call(document.querySelectorAll('.tui-stage [role="tabpanel"]'));
    var hasNativeFocusGroup = Object.hasOwn(HTMLElement.prototype, "focusGroup");

    function selectTab(selected, moveFocus) {
      var idx = tabs.indexOf(selected);
      if (idx < 0) return;

      tabs.forEach(function (tab, i) {
        var active = i === idx;
        tab.setAttribute("aria-selected", active ? "true" : "false");
        tab.toggleAttribute("focusgroupstart", active);
        if (!hasNativeFocusGroup) {
          tab.tabIndex = active ? 0 : -1;
        }
      });

      panels.forEach(function (panel, i) {
        var active = i === idx;
        if (active) {
          panel.removeAttribute("hidden");
          panel.setAttribute("tabindex", "0");
        } else {
          panel.hidden = "until-found";
          panel.removeAttribute("tabindex");
        }
      });

      if (moveFocus) selected.focus();

      if (selected.scrollIntoView) {
        try {
          selected.scrollIntoView({ block: "nearest", inline: "nearest", container: "nearest" });
        } catch (e) {
          selected.scrollIntoView({ block: "nearest", inline: "nearest" });
        }
      }
    }

    // Initialize roving tabindex fallback for browsers without native focusgroup
    if (!hasNativeFocusGroup) {
      tabs.forEach(function (tab, i) {
        tab.tabIndex = i === 0 ? 0 : -1;
      });
    }

    tabs.forEach(function (tab, i) {
      tab.addEventListener("click", function () {
        selectTab(tab, false);
      });
      tab.addEventListener("focus", function () {
        // Selection follows focus
        if (tab.getAttribute("aria-selected") !== "true") {
          selectTab(tab, false);
        }
      });
      tab.addEventListener("keydown", function (e) {
        if (hasNativeFocusGroup) return;
        var nextIdx = -1;
        if (e.key === "ArrowRight") nextIdx = (i + 1) % tabs.length;
        else if (e.key === "ArrowLeft") nextIdx = (i - 1 + tabs.length) % tabs.length;
        else if (e.key === "Home") nextIdx = 0;
        else if (e.key === "End") nextIdx = tabs.length - 1;
        if (nextIdx >= 0) {
          e.preventDefault();
          selectTab(tabs[nextIdx], true);
        }
      });
    });

    // Sync selection when native Find-in-Page reveals a hidden="until-found" panel
    panels.forEach(function (panel, i) {
      panel.addEventListener("beforematch", function () {
        if (tabs[i]) selectTab(tabs[i], false);
      });
    });

    // IntersectionObserver fallback for horizontal edge fades when scroll-driven animations are unsupported
    if (!(window.CSS && CSS.supports && CSS.supports("animation-timeline", "scroll()")) && "IntersectionObserver" in window) {
      var firstTab = tablist.firstElementChild;
      var lastTab = tablist.lastElementChild;
      if (firstTab && lastTab) {
        var fadeObserver = new IntersectionObserver(
          function (entries) {
            entries.forEach(function (entry) {
              if (entry.target === firstTab) {
                tablist.classList.toggle("more-start", entry.intersectionRatio < 1);
              }
              if (entry.target === lastTab) {
                tablist.classList.toggle("more-end", entry.intersectionRatio < 1);
              }
            });
          },
          { root: tablist, threshold: 1, rootMargin: "1px" }
        );
        fadeObserver.observe(firstTab);
        fadeObserver.observe(lastTab);
      }
    }
  }

  /* ==================== 3. Neovim Palette Preview ==================== */
  var showcase = document.getElementById("preview");
  var swatches = Array.prototype.slice.call(document.querySelectorAll("[data-set-tui-theme]"));
  swatches.forEach(function (btn) {
    btn.addEventListener("click", function () {
      var name = btn.getAttribute("data-set-tui-theme") || "tokyonight";
      if (showcase) showcase.setAttribute("data-tui-theme", name);
      swatches.forEach(function (b) {
        b.setAttribute("aria-pressed", b === btn ? "true" : "false");
      });
    });
  });

  /* ==================== 4. Copy Buttons (Invoker Commands + Fallback) ==================== */
  var copyTimers = new WeakMap();
  var lastAnnouncement = "";

  function copyStrings() {
    var isZh = document.documentElement.lang === "zh-TW";
    return {
      ok: isZh ? "已複製" : "Copied",
      fail: isZh ? "複製失敗" : "Copy failed"
    };
  }

  function reportCopy(button, ok) {
    var tip = button.nextElementSibling;
    clearTimeout(copyTimers.get(button));
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    var strings = copyStrings();
    var msg = ok ? strings.ok : strings.fail;
    if (msg === lastAnnouncement) msg += "\u00A0";
    lastAnnouncement = msg;
    if (tip) tip.textContent = "";
    void button.offsetWidth;
    button.setAttribute(ok ? "data-copied" : "data-failed", "");
    requestAnimationFrame(function () {
      if (tip) tip.textContent = msg;
    });
    copyTimers.set(
      button,
      setTimeout(function () {
        button.removeAttribute("data-copied");
        button.removeAttribute("data-failed");
        if (tip) tip.textContent = "";
      }, 2000)
    );
  }

  async function runCopy(button, target) {
    var text = target.matches("input, textarea") ? target.value : target.innerText.trim();
    if (!text) return;
    try {
      await navigator.clipboard.writeText(text);
      reportCopy(button, true);
    } catch (e) {
      reportCopy(button, false);
    }
  }

  if ("CommandEvent" in window) {
    document.addEventListener(
      "command",
      function (event) {
        if (event.command && event.command.indexOf("--copy") === 0 && event.source && event.target) {
          runCopy(event.source, event.target);
        }
      },
      true
    );
  } else {
    document.addEventListener("click", function (event) {
      var button = event.target.closest('button[command^="--copy"]');
      if (!button) return;
      var target = document.getElementById(button.getAttribute("commandfor") || "");
      if (target) runCopy(button, target);
    });
  }

  /* ==================== 5. Bilingual EN / zh-TW Switcher ==================== */
  var I18N = {
    en: {
      "meta.title": "agyd — Neovim-Styled Terminal TUI & CLI for Antigravity Desktop",
      "a11y.skip": "Skip to main content",
      "nav.home": "← KeithMo",
      "nav.preview": "TUI Tour",
      "nav.features": "Features",
      "nav.quickstart": "Quick Start",
      "nav.shortcuts": "Shortcuts",
      "nav.arch": "Architecture",
      "nav.langToggle": "繁中",
      "nav.langAria": "Switch language to Traditional Chinese",
      "theme.toLight": "Switch to light theme",
      "theme.toDark": "Switch to dark theme",
      "hero.eyebrow": "Python 3.10+ Stdlib · Zero Dependencies · MIT Open Source",
      "hero.titleLead": "Control Antigravity Desktop from ",
      "hero.titleAccent": "any SSH terminal.",
      "hero.lead": "A fast, Neovim-styled Curses TUI & CLI that attaches straight to your live Antigravity Desktop session — full SGR 1006 mouse & keyboard parity, Desktop folder grouping, multi-line queue with send-now injection, and SSH-friendly OSC 52 copy.",
      "hero.ctaStart": "Get Started",
      "hero.ctaRepo": "View on GitHub ↗",
      "hero.m1": "Third-party packages",
      "hero.m2": "Neovim 256-color palettes",
      "hero.m3": "Live Desktop sync (SSE)",
      "tabs.aria": "Interactive TUI views",
      "tabs.split": "Split Workspace",
      "tabs.popovers": "Top Bar Popovers",
      "tabs.queue": "Queue & Send Now",
      "tabs.todo": "TODO & Thoughts",
      "tabs.copy": "OSC 52 & Select",
      "palette.aria": "Preview Neovim terminal palettes",
      "palette.label": "Neovim Palette:",
      "feat.heading": "Built for real SSH & Neovim workflows",
      "feat.sub": "Everything stays synced with Antigravity Desktop — no separate CLI history, no heavy JS runtime, no broken wide-screen clicks.",
      "feat.f1.title": "Full Mouse & Keyboard Parity",
      "feat.f1.desc": "Native SGR 1006 extended mouse works smoothly past column 95 on ultrawide monitors. Every top-bar pill opens an anchored dropdown popover; every sidebar row, approval card, and dialog works via click, wheel, or Vim keys.",
      "feat.f2.title": "Aligned Project Folder Tree",
      "feat.f2.desc": "Groups conversations by your real Antigravity Desktop projects and pinned threads. Press Ctrl-P or run agyd add-project to register any local directory as a project without leaving the terminal.",
      "feat.f3.title": "Multi-Line Input & Send-Now Queue",
      "feat.f3.desc": "Supports Shift+Enter, Ctrl-J, trailing backslash continuation, and bracketed multi-line paste. While a turn is running, Enter queues your follow-up and Ctrl-G or clicking Send Now injects immediately.",
      "feat.f4.title": "Expandable TODO & Thinking Accordions",
      "feat.f4.desc": "Track live task checklists from the top TODO bar (Ctrl-T) and inspect reasoning traces or tool summaries inline (Ctrl-R or click). Preview Markdown artifacts with one-click Proceed approval and colorized Git diffs.",
      "feat.f5.title": "Non-Intrusive Permission Control",
      "feat.f5.desc": "Defaults to Turbo pass-through so Desktop presets run smoothly without duplicate terminal prompts. Switch to terminal intercept anytime via Ctrl-K or the top-bar badge to approve, always-allow, or deny tools inline.",
      "feat.f6.title": "SSH Clipboard Copy & State Memory",
      "feat.f6.desc": "Copy unwrapped messages or code blocks straight to your local clipboard over SSH via OSC 52, or press F3 for clean drag-select mode. Automatically inherits conversation models and remembers theme and panel layout in 0600 config.",
      "qs.heading": "Zero dependencies. Running in seconds.",
      "qs.sub": "Install directly on the host running Antigravity Desktop, then attach locally or over SSH with zero hardcoded IPs.",
      "qs.step1": "1. Install on your Antigravity Desktop host (Python 3.10+)",
      "qs.step2": "2. Launch locally or over SSH (recommended)",
      "qs.step3": "3. Scriptable CLI & optional remote Hub config",
      "tbl.heading": "Keyboard & Mouse Control Matrix",
      "tbl.sub": "Every control works with either mouse clicks or keyboard shortcuts — switch effortlessly based on your terminal setup.",
      "tbl.caption": "agyd TUI keyboard shortcuts and mouse interactions",
      "tbl.colFeature": "Capability",
      "tbl.colKeyboard": "Keyboard & Slash",
      "tbl.colMouse": "Mouse & Popover",
      "tbl.r1.f": "Top Bar Popovers",
      "tbl.r1.m": "Click [Turbo▾], [Model▾], [View▾], [Copy▾], [Menu▾]",
      "tbl.r2.f": "Project Folder Tree",
      "tbl.r2.m": "Click folder to fold/expand, click thread to switch, wheel scroll",
      "tbl.r3.f": "Multi-Line Composer",
      "tbl.r3.m": "Click input box to focus; bracketed paste preserves newlines",
      "tbl.r4.f": "Running Queue & Send Now",
      "tbl.r4.m": "Click [⚡ Send Now] or [✕ Clear] on live queue strip",
      "tbl.r5.f": "TODO & Thinking Traces",
      "tbl.r5.m": "Click top TODO bar or any ▸ 💭 Thinking header",
      "tbl.r6.f": "Approvals & Turbo Mode",
      "tbl.r6.m": "Click [✓ Allow], [✓ Always], or [✕ Deny] on card",
      "tbl.r7.f": "SSH Copy & Select Mode",
      "tbl.r7.m": "Click [Copy] / [Copy Code] (OSC 52) or Shift+Drag",
      "tbl.r8.f": "Artifacts, Diff & Theme",
      "tbl.r8.m": "Click Lualine Git branch or theme pill; click [Proceed] on plans",
      "arch.heading": "Thin client. Single source of truth.",
      "arch.sub": "agyd keeps zero duplicate databases. Conversations, transcripts, Git diffs, and hooks live exclusively on your Antigravity Desktop host.",
      "arch.n1.t": "Any Terminal / SSH Client",
      "arch.n1.d": "macOS Terminal, iTerm2, Ghostty, WezTerm, Windows Terminal, WSL, or tmux — speaks SGR 1006 mouse & OSC 52 copy.",
      "arch.n2.t": "agyd (Python 3.10+ Stdlib)",
      "arch.n2.d": "Zero-dependency curses renderer, CJK width wrapper, multi-line buffer, and thread-safe REST + W3C SSE client.",
      "arch.n3.t": "AGY Desktop Hub (127.0.0.1:8780)",
      "arch.n3.d": "Exposes clean /api/v1/agy/... JSON & SSE routes bridged straight into the running Antigravity Desktop Sidecar.",
      "arch.apiTitle": "Bridge API Surface",
      "arch.e1": "Sidecar & hooks health",
      "arch.e2": "Threads, folders & models",
      "arch.e3": "W3C SSE live delta & approvals",
      "arch.e4": "Send, queue & send-now inject",
      "arch.e5": "Register local folder as Project",
      "arch.e6": "Workspace Git diff & artifacts",
      "footer.note": "MIT Open Source · Pure Python stdlib · Static GitHub Pages · Zero cookies or analytics.",
      "footer.home": "All Software"
    },
    "zh-TW": {
      "meta.title": "agyd — Neovim 風格 Antigravity Desktop 終端 TUI 與 CLI",
      "a11y.skip": "跳至主要內容",
      "nav.home": "← KeithMo",
      "nav.preview": "介面預覽",
      "nav.features": "核心特色",
      "nav.quickstart": "快速開始",
      "nav.shortcuts": "操作對照",
      "nav.arch": "系統架構",
      "nav.langToggle": "EN",
      "nav.langAria": "Switch language to English",
      "theme.toLight": "切換至淺色主題",
      "theme.toDark": "切換至深色主題",
      "hero.eyebrow": "Python 3.10+ 標準庫 · 零第三方依賴 · MIT 開源",
      "hero.titleLead": "在任意 SSH 終端裡，",
      "hero.titleAccent": "直連操作 Antigravity Desktop。",
      "hero.lead": "輕量俐落的 Neovim 風格 Curses TUI 與 CLI，即時同步桌面端對話、專案資料夾、Artifacts 與 Git Diff——完整支援 SGR 1006 寬屏滑鼠與鍵盤雙操作、多行輸入佇列插隊，以及跨 SSH 的 OSC 52 一鍵複製。",
      "hero.ctaStart": "立即開始",
      "hero.ctaRepo": "前往 GitHub ↗",
      "hero.m1": "外部套件依賴",
      "hero.m2": "內建 Neovim 256 色主題",
      "hero.m3": "即時桌面端同步 (SSE)",
      "tabs.aria": "互動 TUI 功能視圖",
      "tabs.split": "分割工作區",
      "tabs.popovers": "頂欄下拉選單",
      "tabs.queue": "佇列與立即發送",
      "tabs.todo": "TODO 與思考展開",
      "tabs.copy": "OSC 52 複製選取",
      "palette.aria": "預覽 Neovim 終端配色",
      "palette.label": "Neovim 配色：",
      "feat.heading": "為真實 SSH 與 Neovim 工作流而生",
      "feat.sub": "所有資料與 Antigravity Desktop 保持單一真相來源——不分裂對話歷史、不載入肥大前端框架、超寬終端每個按鈕都能精準點擊。",
      "feat.f1.title": "滑鼠與鍵盤完整雙操控",
      "feat.f1.desc": "原生解析 SGR 1006 擴展滑鼠協議，突破 95 欄限制；頂欄每個膠囊皆可點擊展開錨定下拉選單，側邊欄、審批卡片與彈窗同步支援點擊、滾輪與 Vim 快捷鍵。",
      "feat.f2.title": "對齊桌面端資料夾專案樹",
      "feat.f2.desc": "依照 Antigravity Desktop 真實專案資料夾與置頂對話自動分組。按 Ctrl-P 或執行 agyd add-project 即可直接把本機目錄新增為專案。",
      "feat.f3.title": "多行輸入與執行中立即插隊",
      "feat.f3.desc": "支援 Shift+Enter、Ctrl-J、行尾反斜線續行與多行括號貼上。對話執行中按 Enter 自動排入待發佇列，按 Ctrl-G 或點擊「立即發送」可即時插隊注入。",
      "feat.f4.title": "可展開 TODO 清單與思考過程",
      "feat.f4.desc": "點擊頂部 TODO 條或按 Ctrl-T 展開多步進度清單，點擊或按 Ctrl-R 展開思考軌跡與工具詳情；內建 Markdown Artifact 預覽、一鍵 Proceed 確認與彩色 Git Diff。",
      "feat.f5.title": "不打擾的 Turbo / 審批控制",
      "feat.f5.desc": "預設透傳桌面端 Turbo / Auto / Review 權限設定，不額外彈出多餘終端確認；隨時可按 Ctrl-K 或點頂欄切換為終端攔截模式，直接在卡片上允許、同類放行或拒絕。",
      "feat.f6.title": "SSH 剪貼簿複製與狀態記憶",
      "feat.f6.desc": "點訊息或程式碼塊旁的複製按鈕即透過 OSC 52 寫入本機剪貼簿，按 F3 進入純淨拖選模式。自動繼承對話模型並以 0600 權限記住主題、面板與摺疊狀態。",
      "qs.heading": "零依賴，數秒啟動。",
      "qs.sub": "直接安裝在執行 Antigravity Desktop 的主機上，本機或透過 SSH 連線即可自動對接 127.0.0.1:8780，無需寫死遠端 IP。",
      "qs.step1": "1. 於 Antigravity Desktop 主機安裝（Python 3.10+）",
      "qs.step2": "2. 本機啟動或透過 SSH 直連（推薦）",
      "qs.step3": "3. 可腳本化的 CLI 與選用遠端設定",
      "tbl.heading": "鍵盤與滑鼠雙操作對照表",
      "tbl.sub": "每個核心功能皆同時提供鍵盤快捷鍵、斜線指令與滑鼠點擊操作，隨手切換不中斷節奏。",
      "tbl.caption": "agyd TUI 鍵盤快捷鍵與滑鼠互動對照",
      "tbl.colFeature": "功能項目",
      "tbl.colKeyboard": "鍵盤與斜線指令",
      "tbl.colMouse": "滑鼠與下拉選單",
      "tbl.r1.f": "頂欄互動下拉選單",
      "tbl.r1.m": "點擊 [Turbo▾]、[模型▾]、[視圖▾]、[複製▾]、[選單▾]",
      "tbl.r2.f": "專案資料夾側邊欄",
      "tbl.r2.m": "點擊資料夾摺疊展開、點擊切換對話、滾輪捲動",
      "tbl.r3.f": "多行輸入框",
      "tbl.r3.m": "點擊輸入框聚焦；括號貼上完整保留換行",
      "tbl.r4.f": "執行中佇列與立即發送",
      "tbl.r4.m": "點擊即時佇列條上的 [⚡ 立即發送] 或 [✕ 清空]",
      "tbl.r5.f": "TODO 清單與思考過程",
      "tbl.r5.m": "點擊頂部 TODO 條或任意 ▸ 💭 思考過程標題",
      "tbl.r6.f": "工具審批與 Turbo 模式",
      "tbl.r6.m": "直接點擊審批卡 [✓ 允許]、[✓ 同類放行] 或 [✕ 拒絕]",
      "tbl.r7.f": "SSH 複製與選擇模式",
      "tbl.r7.m": "點擊 [複製] / [複製程式碼]（OSC 52）或 Shift+拖選",
      "tbl.r8.f": "Artifacts、Git Diff 與主題",
      "tbl.r8.m": "點擊 Lualine Git 分支或主題標籤；計畫頁可點 [Proceed]",
      "arch.heading": "極簡用戶端，單一資料來源。",
      "arch.sub": "agyd 不維護重複資料庫；所有對話、Transcript、Git Diff 與工具 Hooks 都留在 Antigravity Desktop 主機上。",
      "arch.n1.t": "任意終端 / SSH 用戶端",
      "arch.n1.d": "macOS Terminal、iTerm2、Ghostty、WezTerm、Windows Terminal、WSL 或 tmux——原生支援 SGR 1006 滑鼠與 OSC 52。",
      "arch.n2.t": "agyd（Python 3.10+ 標準庫）",
      "arch.n2.d": "零外部依賴 Curses 渲染器、CJK 等寬折行、多行輸入緩衝與執行緒安全 REST + W3C SSE 用戶端。",
      "arch.n3.t": "AGY Desktop Hub (127.0.0.1:8780)",
      "arch.n3.d": "透過清晰的 /api/v1/agy/... JSON 與 SSE 介面直連運作中的 Antigravity Desktop Sidecar。",
      "arch.apiTitle": "Bridge API 介面一覽",
      "arch.e1": "Sidecar 與 Hooks 連線狀態",
      "arch.e2": "對話列表、專案資料夾與模型",
      "arch.e3": "W3C SSE 即時增量與審批事件",
      "arch.e4": "發送、排入佇列與立即插隊注入",
      "arch.e5": "將本機資料夾註冊為專案",
      "arch.e6": "工作區 Git Diff 與 Artifacts 內容",
      "footer.note": "MIT 開源授權 · 純 Python 標準庫 · GitHub Pages 靜態站點 · 零 Cookie 與追蹤。",
      "footer.home": "全部軟體作品"
    }
  };

  function detectLang() {
    try {
      var saved = localStorage.getItem(LANG_KEY);
      if (saved === "en" || saved === "zh-TW") return saved;
    } catch (e) {}
    var nav = (navigator.language || "").toLowerCase();
    if (nav.indexOf("zh") === 0) return "zh-TW";
    return "en";
  }

  function applyLang(lang) {
    var dict = I18N[lang] || I18N.en;
    document.documentElement.lang = lang;
    if (dict["meta.title"]) document.title = dict["meta.title"];

    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (dict[key]) el.textContent = dict[key];
    });

    document.querySelectorAll("[data-i18n-aria]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-aria");
      if (dict[key]) el.setAttribute("aria-label", dict[key]);
    });

    var langBtn = document.getElementById("langToggle");
    if (langBtn && dict["nav.langAria"]) {
      langBtn.setAttribute("aria-label", dict["nav.langAria"]);
    }

    // Sync responsive stacked-table ::before column labels
    var tbl = document.getElementById("shortcutsTable");
    if (tbl) {
      tbl.style.setProperty("--label-2", JSON.stringify(dict["tbl.colKeyboard"] || "Keyboard & Slash"));
      tbl.style.setProperty("--label-3", JSON.stringify(dict["tbl.colMouse"] || "Mouse & Popover"));
    }
  }

  var currentLang = detectLang();
  applyLang(currentLang);

  var langToggle = document.getElementById("langToggle");
  if (langToggle) {
    langToggle.addEventListener("click", function () {
      currentLang = currentLang === "en" ? "zh-TW" : "en";
      try { localStorage.setItem(LANG_KEY, currentLang); } catch (e) {}
      applyLang(currentLang);
    });
  }
})();
