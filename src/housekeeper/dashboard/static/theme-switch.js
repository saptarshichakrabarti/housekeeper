// housekeeper dashboard theme switcher — Light / Dark Glass-Neobrutalism.
// External file (CSP is default-src 'self'; inline scripts are blocked).
// Persists the choice locally; no network, no telemetry.
(function () {
  "use strict";

  var STORAGE_KEY = "hk-dashboard-theme";
  var LEGACY_DARK = { dark: true, "hybrid-dark": true, "hybrid-solar": true };
  var LEGACY_LIGHT = { light: true, sober: true, hybrid: true, brutal: true };

  function currentTheme() {
    var saved = null;
    try {
      saved = window.localStorage.getItem(STORAGE_KEY);
    } catch (e) {
      saved = null;
    }
    if (saved && LEGACY_DARK[saved]) return "dark";
    if (saved && LEGACY_LIGHT[saved]) return "light";
    try {
      if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
        return "dark";
      }
    } catch (e) {
      /* ignore matchMedia errors */
    }
    return "light";
  }

  function syncButtons(active) {
    var buttons = document.querySelectorAll(".hk-theme-btn[data-theme-choice]");
    for (var i = 0; i < buttons.length; i++) {
      var isCurrent = buttons[i].getAttribute("data-theme-choice") === active;
      buttons[i].setAttribute("aria-pressed", isCurrent ? "true" : "false");
    }
  }

  function applyTheme(name) {
    var resolved = name === "dark" ? "dark" : "light";
    document.documentElement.setAttribute("data-theme", resolved);
    syncButtons(resolved);
    try {
      window.localStorage.setItem(STORAGE_KEY, resolved);
    } catch (e) {
      /* non-fatal: theme still applies for this page load */
    }
  }

  function buildSwitcher(active) {
    var wrap = document.createElement("div");
    wrap.className = "hk-theme-switch";
    wrap.setAttribute("role", "group");
    wrap.setAttribute("aria-label", "Color theme");

    var choices = [
      ["light", "Light"],
      ["dark", "Dark"],
    ];
    for (var i = 0; i < choices.length; i++) {
      (function (value, text) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "hk-theme-btn";
        btn.setAttribute("data-theme-choice", value);
        btn.setAttribute("aria-pressed", value === active ? "true" : "false");
        btn.textContent = text;
        btn.addEventListener("click", function () {
          applyTheme(value);
        });
        wrap.appendChild(btn);
      })(choices[i][0], choices[i][1]);
    }
    return wrap;
  }

  function init() {
    var active = currentTheme();
    applyTheme(active);

    var target = document.querySelector(".header-controls") || document.querySelector("header");
    if (target && !target.querySelector(".hk-theme-switch")) {
      target.appendChild(buildSwitcher(active));
    }
  }

  applyTheme(currentTheme());
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
