/* agyd — Interactive Controller
 * - 2-state OS-reverting color-scheme toggle (shares keithmo_theme with keithxc.github.io)
 * - Native <dialog> scroll-snap mobile drawer (navigation-drawer guide + 2-rAF fallback)
 * - Accessible focusgroup tablist with roving-tabindex fallback, beforematch sync & IO fade fallback
 * - Neovim 6-palette switcher + Invoker Commands copy buttons with single-path fallback
 */
(function () {
  "use strict";

  var THEME_KEY = "keithmo_theme";

  function getDict() {
    return window.AgydI18n ? window.AgydI18n.getDict() : {};
  }

  /* ==================== 1. Color-Scheme Toggle (shared with homepage) ==================== */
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

  /* ==================== 2. Mobile Navigation Drawer (<dialog>) ==================== */
  var drawer = document.getElementById("navDrawer");
  var openBtn = document.getElementById("menuToggle");
  var closeBtn = document.getElementById("drawerClose");

  if (drawer && openBtn && closeBtn) {
    var scroller = drawer.querySelector(".drawer-scroller");
    var sheet = drawer.querySelector(".drawer-sheet");
    var supportsScrollTimeline = !!(window.CSS && CSS.supports && CSS.supports("animation-timeline: scroll()"));
    var supportsInitialTarget = !!(window.CSS && CSS.supports && CSS.supports("scroll-initial-target", "nearest"));
    var reducedMotionMQ = window.matchMedia("(prefers-reduced-motion: reduce)");
    var isOpening = false;
    var openGuardTimer = null;

    function clearOpenGuard() {
      isOpening = false;
      if (openGuardTimer) {
        clearTimeout(openGuardTimer);
        openGuardTimer = null;
      }
    }

    function onDrawerOpened() {
      clearOpenGuard();
      openBtn.setAttribute("aria-expanded", "true");
    }

    function onDrawerClosed() {
      clearOpenGuard();
      if (drawer.open) drawer.close();
      openBtn.setAttribute("aria-expanded", "false");
    }

    function openDrawer() {
      isOpening = true;
      if (openGuardTimer) clearTimeout(openGuardTimer);
      openGuardTimer = setTimeout(clearOpenGuard, 500);
      if (!drawer.open) drawer.showModal();
      openBtn.setAttribute("aria-expanded", "true");
      if (!scroller) return;
      if (!supportsScrollTimeline) {
        drawer.style.setProperty("--drawer-backdrop", "1");
      }
      if (!supportsInitialTarget && !reducedMotionMQ.matches) {
        scroller.scrollTo({ left: scroller.offsetWidth, behavior: "instant" });
        // Wait two animation frames so the jump-scroll commits before sliding in
        requestAnimationFrame(function () {
          requestAnimationFrame(function () {
            if (drawer.open) scroller.scrollTo({ left: 0, behavior: "auto" });
          });
        });
      } else {
        scroller.scrollTo({ left: 0, behavior: reducedMotionMQ.matches ? "instant" : "auto" });
      }
    }

    function closeDrawer() {
      clearOpenGuard();
      if (!drawer.open) return;
      if (scroller && !reducedMotionMQ.matches) {
        scroller.scrollTo({ left: scroller.offsetWidth, behavior: "auto" });
      } else {
        onDrawerClosed();
      }
    }

    if (scroller && sheet && "IntersectionObserver" in window) {
      var visibleThreshold = Math.min(0.05, 1 / Math.max(window.innerWidth || 320, 320));
      var drawerObserver = new IntersectionObserver(
        function (entries) {
          if (!drawer.open) return;
          var entry = entries[entries.length - 1];
          if (entry.intersectionRatio < visibleThreshold && !isOpening) onDrawerClosed();
          if (entry.intersectionRatio >= 0.99) onDrawerOpened();
        },
        { root: drawer, threshold: [visibleThreshold, 0.99] }
      );
      drawerObserver.observe(sheet);
    }

    if (!supportsScrollTimeline && scroller && sheet) {
      scroller.addEventListener("scroll", function () {
        var width = sheet.offsetWidth || 1;
        var ratio = Math.max(0, Math.min(1, 1 - scroller.scrollLeft / width));
        drawer.style.setProperty("--drawer-backdrop", String(ratio));
      }, { passive: true });
    }

    openBtn.addEventListener("click", openDrawer);
    closeBtn.addEventListener("click", closeDrawer);

    drawer.addEventListener("click", function (event) {
      if (sheet && !sheet.contains(event.target)) closeDrawer();
    });

    drawer.addEventListener("cancel", function (event) {
      if (event.cancelable) {
        event.preventDefault();
        closeDrawer();
      } else {
        openBtn.setAttribute("aria-expanded", "false");
      }
    });

    drawer.querySelectorAll("a[href^='#']").forEach(function (link) {
      link.addEventListener("click", closeDrawer);
    });
  }

  /* ==================== 3. Interactive TUI Tabs ==================== */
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

    panels.forEach(function (panel, i) {
      panel.addEventListener("beforematch", function () {
        if (tabs[i]) selectTab(tabs[i], false);
      });
    });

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

  /* ==================== 4. Neovim Palette Preview ==================== */
  var showcase = document.getElementById("tuiShowcase");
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

  /* ==================== 5. Copy Buttons (Invoker Commands + Fallback) ==================== */
  var copyTimers = new WeakMap();
  var lastAnnouncement = "";

  function reportCopy(button, ok) {
    var tip = button.nextElementSibling;
    clearTimeout(copyTimers.get(button));
    button.removeAttribute("data-copied");
    button.removeAttribute("data-failed");
    var dict = getDict();
    var msg = ok ? (dict["copy.ok"] || "Copied") : (dict["copy.fail"] || "Copy failed");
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
})();
