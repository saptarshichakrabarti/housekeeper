(function () {
  "use strict";

  document.documentElement.classList.add("hk-js");

  var selectedRow = null;
  var jobsWereRunning = null;
  var navDrawerOpen = false;
  var mobileMedia = window.matchMedia ? window.matchMedia("(max-width: 920px)") : null;
  var decisions = {
    "1": "DEFER", d: "DEFER",
    "2": "MARK_KEEP", m: "MARK_KEEP",
    "3": "MARK_PROTECTED", p: "MARK_PROTECTED",
    "4": "NEEDS_MORE_ANALYSIS", n: "NEEDS_MORE_ANALYSIS",
    "5": "APPROVE_FOR_REVIEW", a: "APPROVE_FOR_REVIEW",
    "6": "REJECT_RECOMMENDATION", r: "REJECT_RECOMMENDATION"
  };

  function isMobileViewport() {
    return mobileMedia ? mobileMedia.matches : window.innerWidth <= 920;
  }

  function announce(message) {
    var region = document.getElementById("review-announcer");
    if (region) region.textContent = message;
  }

  function setDrawer(open) {
    var panel = document.getElementById("detail-panel");
    var backdrop = document.getElementById("detail-backdrop");
    if (!panel) return;
    panel.classList.toggle("is-open", open);
    panel.setAttribute("aria-hidden", open ? "false" : "true");
    if (backdrop) backdrop.hidden = !open;
  }

  function getNavDropdowns() {
    return Array.prototype.slice.call(document.querySelectorAll("[data-nav-dropdown]"));
  }

  function isVisibleInSubtree(el, stopAt) {
    if (!el || el.hidden || el.disabled) return false;
    var node = el.parentElement;
    while (node && node !== stopAt) {
      if (node.tagName === "DETAILS" && !node.open) {
        var firstSummary = node.querySelector(":scope > summary");
        if (!firstSummary || (el !== firstSummary && !firstSummary.contains(el))) return false;
      }
      node = node.parentElement;
    }
    return true;
  }

  function visibleMenuItems(details) {
    var panel = details.querySelector(".nav-dropdown-panel");
    if (!panel) return [];
    var candidates = Array.prototype.slice.call(
      panel.querySelectorAll("a[href], summary.nav-advanced-toggle")
    );
    return candidates.filter(function (el) {
      return isVisibleInSubtree(el, panel);
    });
  }

  function syncDropdownAria(details) {
    var summary = details.querySelector(":scope > summary");
    if (summary) {
      summary.setAttribute("aria-expanded", details.open ? "true" : "false");
    }
    if (!details.open) {
      details.classList.remove("is-align-right");
      return;
    }
    if (!isMobileViewport()) {
      var panel = details.querySelector(".nav-dropdown-panel");
      if (panel) {
        details.classList.remove("is-align-right");
        var rect = panel.getBoundingClientRect();
        if (rect.right > window.innerWidth - 12 && rect.left > 12) {
          details.classList.add("is-align-right");
        }
      }
    }
  }

  function closeAllDropdowns(except) {
    getNavDropdowns().forEach(function (details) {
      if (details !== except && details.open) {
        details.open = false;
        syncDropdownAria(details);
      }
    });
  }

  function getDrawerFocusable(nav) {
    var candidates = Array.prototype.slice.call(
      nav.querySelectorAll("button, a[href], summary, input, select, [tabindex]:not([tabindex='-1'])")
    );
    return candidates.filter(function (el) {
      return isVisibleInSubtree(el, nav);
    });
  }

  function syncNavDrawerAccessibility(nav) {
    if (!nav) return;
    var hidden = isMobileViewport() && !navDrawerOpen;
    nav.inert = hidden;
    if (hidden) {
      nav.setAttribute("aria-hidden", "true");
    } else {
      nav.removeAttribute("aria-hidden");
    }
  }

  function setNavDrawer(open, options) {
    var nav = document.getElementById("primary-nav");
    var backdrop = document.getElementById("nav-backdrop");
    var toggle = document.querySelector(".nav-drawer-toggle");
    var header = document.querySelector(".site-header");
    if (!nav || !toggle) return;

    navDrawerOpen = Boolean(open);
    if (navDrawerOpen && isMobileViewport() && !nav.classList.contains("is-ready")) {
      nav.classList.add("is-ready");
      void nav.offsetWidth;
    }
    syncNavDrawerAccessibility(nav);
    nav.classList.toggle("is-open", navDrawerOpen);
    if (header) header.classList.toggle("has-open-drawer", navDrawerOpen);
    if (backdrop) backdrop.hidden = !navDrawerOpen;
    toggle.setAttribute("aria-expanded", navDrawerOpen ? "true" : "false");
    toggle.setAttribute(
      "aria-label",
      navDrawerOpen ? "Close navigation menu" : "Open navigation menu"
    );

    if (navDrawerOpen) {
      var activeGroup = nav.querySelector("[data-nav-dropdown].is-active-group");
      if (activeGroup && !activeGroup.open) {
        activeGroup.open = true;
        syncDropdownAria(activeGroup);
      }
      var closeBtn = nav.querySelector(".nav-drawer-close");
      if (closeBtn) closeBtn.focus();
    } else {
      closeAllDropdowns(null);
      if (options && options.restoreFocus) {
        toggle.focus();
      }
    }
  }

  function initNavigation() {
    syncNavDrawerAccessibility(document.getElementById("primary-nav"));
    getNavDropdowns().forEach(function (details) {
      syncDropdownAria(details);
      details.addEventListener("toggle", function () {
        if (details.open) closeAllDropdowns(details);
        syncDropdownAria(details);
      });
      details.addEventListener("focusout", function (event) {
        if (isMobileViewport() || !details.open) return;
        if (event.relatedTarget && !details.contains(event.relatedTarget)) {
          details.open = false;
          syncDropdownAria(details);
        }
      });
    });
  }

  function selectRow(row) {
    if (!row) return;
    if (selectedRow) {
      selectedRow.classList.remove("is-selected");
      selectedRow.removeAttribute("aria-selected");
    }
    selectedRow = row;
    row.classList.add("is-selected");
    row.setAttribute("aria-selected", "true");
    var button = row.querySelector(".review-detail-button");
    if (button) button.click();
  }

  function moveSelection(direction) {
    var rows = Array.prototype.slice.call(document.querySelectorAll(".review-row"));
    if (!rows.length) return;
    var index = selectedRow ? rows.indexOf(selectedRow) : (direction > 0 ? -1 : rows.length);
    var target = rows[Math.max(0, Math.min(rows.length - 1, index + direction))];
    target.focus();
  }

  function recordDecision(decision) {
    var form = document.querySelector("[data-review-decision-form]");
    if (!form) {
      announce("Select a review row before recording a decision.");
      return;
    }
    var select = form.querySelector("select[name=decision]");
    var session = form.querySelector("[name=session_id]");
    select.value = decision;
    if (!session || !session.value || !session.checkValidity()) {
      announce("Choose a review session, then use the shortcut again.");
      if (session) session.focus();
      return;
    }
    announce("Recording " + decision.toLowerCase().replaceAll("_", " ") + ".");
    form.requestSubmit();
  }

  function showToast(count) {
    var toast = document.createElement("div");
    toast.className = "toast toast--complete";
    toast.setAttribute("role", "status");
    toast.textContent = "Scan complete — " + Number(count || 0).toLocaleString() + " files";
    document.body.appendChild(toast);
    window.setTimeout(function () { toast.classList.add("is-visible"); }, 10);
    window.setTimeout(function () { toast.remove(); }, 5000);
  }

  function observeJobs(root) {
    var status = (root || document).querySelector && (root || document).querySelector(".jobs-status");
    if (!status && root && root.matches && root.matches(".jobs-status")) status = root;
    if (!status) return;
    var running = status.dataset.running === "true";
    if (jobsWereRunning === true && !running) {
      status.classList.add("jobs-status--complete");
      showToast(status.dataset.completedCount);
    }
    jobsWereRunning = running;
  }

  document.addEventListener("focusin", function (event) {
    var row = event.target.closest && event.target.closest(".review-row");
    if (row && row !== selectedRow) selectRow(row);
  });

  document.addEventListener("keydown", function (event) {
    var target = event.target;
    if (event.key === "Escape") {
      var detailPanel = document.getElementById("detail-panel");
      if (detailPanel && detailPanel.classList.contains("is-open")) {
        setDrawer(false);
        return;
      }
      var activeDropdown = target.closest && target.closest("[data-nav-dropdown][open]");
      if (!activeDropdown && !isMobileViewport()) {
        activeDropdown = document.querySelector("[data-nav-dropdown][open]");
      }
      if (activeDropdown) {
        event.preventDefault();
        activeDropdown.open = false;
        syncDropdownAria(activeDropdown);
        var summary = activeDropdown.querySelector(":scope > summary");
        if (summary) summary.focus();
        return;
      }
      if (navDrawerOpen) {
        event.preventDefault();
        setNavDrawer(false, { restoreFocus: true });
        return;
      }
      setDrawer(false);
      return;
    }

    if (event.key === "Tab" && navDrawerOpen && isMobileViewport()) {
      var nav = document.getElementById("primary-nav");
      if (nav) {
        var focusables = getDrawerFocusable(nav);
        if (focusables.length) {
          var first = focusables[0];
          var last = focusables[focusables.length - 1];
          if (event.shiftKey && (document.activeElement === first || !nav.contains(document.activeElement))) {
            event.preventDefault();
            last.focus();
          } else if (!event.shiftKey && document.activeElement === last) {
            event.preventDefault();
            first.focus();
          }
        }
      }
      return;
    }

    var trigger = target.closest && target.closest("summary.nav-trigger");
    if (trigger && (event.key === "ArrowDown" || event.key === "ArrowUp")) {
      var parentDropdown = trigger.closest("[data-nav-dropdown]");
      if (parentDropdown) {
        event.preventDefault();
        if (!parentDropdown.open) {
          parentDropdown.open = true;
          closeAllDropdowns(parentDropdown);
          syncDropdownAria(parentDropdown);
        }
        var items = visibleMenuItems(parentDropdown);
        if (items.length) {
          items[event.key === "ArrowDown" ? 0 : items.length - 1].focus();
        }
        return;
      }
    }

    var menuPanel = target.closest && target.closest(".nav-dropdown-panel");
    if (menuPanel && (event.key === "ArrowDown" || event.key === "ArrowUp" || event.key === "Home" || event.key === "End")) {
      var ownerDropdown = menuPanel.closest("[data-nav-dropdown]");
      if (ownerDropdown) {
        var menuItems = visibleMenuItems(ownerDropdown);
        var activeItem = target.closest && target.closest("a[href], summary.nav-advanced-toggle");
        var currentIndex = menuItems.indexOf(activeItem || target);
        if (menuItems.length && currentIndex >= 0) {
          event.preventDefault();
          var nextIndex = currentIndex;
          if (event.key === "ArrowDown") nextIndex = (currentIndex + 1) % menuItems.length;
          else if (event.key === "ArrowUp") nextIndex = (currentIndex - 1 + menuItems.length) % menuItems.length;
          else if (event.key === "Home") nextIndex = 0;
          else if (event.key === "End") nextIndex = menuItems.length - 1;
          menuItems[nextIndex].focus();
          return;
        }
      }
    }

    if (navDrawerOpen || (target.closest && target.closest("header"))) return;
    if (target.matches("input, select, textarea, [contenteditable=true]")) return;
    if (event.key === "j" || event.key === "k") {
      event.preventDefault();
      moveSelection(event.key === "j" ? 1 : -1);
      return;
    }
    if (decisions[event.key]) {
      event.preventDefault();
      recordDecision(decisions[event.key]);
    }
  });

  document.addEventListener("click", function (event) {
    if (event.target.closest && event.target.closest(".nav-drawer-toggle")) {
      setNavDrawer(!navDrawerOpen, { restoreFocus: navDrawerOpen });
      return;
    }
    if (event.target.closest && event.target.closest(".nav-drawer-close")) {
      setNavDrawer(false, { restoreFocus: true });
      return;
    }
    if (event.target.id === "nav-backdrop") {
      setNavDrawer(false, { restoreFocus: true });
      return;
    }
    if (!isMobileViewport() && !(event.target.closest && event.target.closest("[data-nav-dropdown]"))) {
      closeAllDropdowns(null);
    }
    if (event.target.closest && event.target.closest(".detail-panel-close")) {
      setDrawer(false);
      return;
    }
    if (event.target.id === "detail-backdrop") {
      setDrawer(false);
      return;
    }
    var button = event.target.closest && event.target.closest("[data-copy]");
    if (!button) return;
    navigator.clipboard.writeText(button.dataset.copy).then(function () {
      var old = button.textContent;
      button.textContent = "Copied";
      window.setTimeout(function () { button.textContent = old; }, 1500);
    });
  });

  document.addEventListener("change", function (event) {
    if (event.target.matches("[data-auto-submit]")) event.target.form.requestSubmit();
  });

  document.addEventListener("htmx:afterSwap", function (event) {
    observeJobs(event.detail.target);
    // Content landed in the drawer target: slide the fixed panel in without reflowing the table.
    if (event.detail.target && event.detail.target.id === "detail-drawer") setDrawer(true);
  });

  function handleViewportChange() {
    var nav = document.getElementById("primary-nav");
    if (!isMobileViewport()) {
      if (navDrawerOpen) {
        setNavDrawer(false);
      }
      if (nav) nav.classList.remove("is-ready");
    }
    syncNavDrawerAccessibility(nav);
  }

  window.addEventListener("resize", handleViewportChange);
  if (mobileMedia && mobileMedia.addEventListener) {
    mobileMedia.addEventListener("change", handleViewportChange);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", function () {
      initNavigation();
      observeJobs(document);
    });
  } else {
    initNavigation();
    observeJobs(document);
  }
})();
