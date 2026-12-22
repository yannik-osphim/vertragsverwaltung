(function () {
  var storageKey = "osphim-theme";
  var root = document.documentElement;

  const profile = document.querySelector(".user-menu");
  const toggle = document.querySelector(".nav-toggle");
  const nav = document.getElementById("primary-nav");
  if (toggle && profile) {
    function showNav(open) {
      toggle.setAttribute("aria-expanded", String(open));
      nav.classList.toggle("expanded", open);
    }
    toggle.addEventListener("click", () => showNav(!nav.classList.contains("expanded")));
    function dismiss(event) {
      if (!profile.contains(event.target)) profile.open = false;
      if (!toggle.contains(event.target) && !nav.contains(event.target)) showNav(false);
    }
    document.addEventListener("click", dismiss);
    document.addEventListener("focusin", dismiss);
    document.addEventListener("keydown", event => {
      if (event.key !== "Escape") return;
      if (profile.open) {
        profile.open = false;
        profile.querySelector("summary").focus();
      } else if (nav.classList.contains("expanded")) {
        showNav(false);
        toggle.focus();
      }
    });
    window.matchMedia("(max-width: 899px)").addEventListener("change", () => showNav(false));
  }

  function preferredTheme() {
    if (window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches) {
      return "dark";
    }
    return "light";
  }

  function currentTheme() {
    return root.dataset.theme || preferredTheme();
  }

  function applyTheme(theme) {
    root.dataset.theme = theme;
    document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
      if (!button.closest(".profile-panel")) button.textContent = theme === "dark" ? "Hell" : "Dunkel";
      button.setAttribute("aria-pressed", theme === "dark" ? "true" : "false");
    });
  }

  try {
    applyTheme(localStorage.getItem(storageKey) || currentTheme());
  } catch (error) {
    applyTheme(currentTheme());
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest("[data-theme-toggle]");
    if (!button) {
      return;
    }
    var nextTheme = currentTheme() === "dark" ? "light" : "dark";
    try {
      localStorage.setItem(storageKey, nextTheme);
    } catch (error) {
    }
    applyTheme(nextTheme);
  });

  if (window.matchMedia) {
    var mediaQuery = window.matchMedia("(prefers-color-scheme: dark)");
    mediaQuery.addEventListener("change", function (event) {
      try {
        if (localStorage.getItem(storageKey)) {
          return;
        }
      } catch (error) {
      }
      applyTheme(event.matches ? "dark" : "light");
    });
  }
})();
