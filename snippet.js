(function () {
  // Configuration
  var SERVER = "{{ server }}";
  var SELECTOR = '.tg-join, [data-tg-join]';

  // Cookie helper with reliable parsing
  function cookie(n) {
    var m = document.cookie.match("(^|;)\\s*" + n + "=([^;]+)");
    return m ? m[2] : "";
  }

  // Set cookie with SameSite=Lax for cross-site compatibility
  function setCookie(n, v, d) {
    var e = "";
    if (d) {
      var dt = new Date();
      dt.setTime(dt.getTime() + d * 24 * 60 * 60 * 1000);
      e = "; expires=" + dt.toUTCString();
    }
    document.cookie = n + "=" + v + e + "; path=/; SameSite=Lax";
  }

  // Async fetch with error handling and reduced motion respect
  async function fetchJSON(url, opts) {
    try {
      var r = await fetch(url, opts);
      if (!r.ok) throw new Error("HTTP " + r.status);
      return await r.json();
    } catch (e) {
      console.error("Fetch error:", e);
      return null;
    }
  }

  // Bind click handlers to join buttons
  function bind() {
    var els = document.querySelectorAll(SELECTOR);
    els.forEach(function(el) {
      if (el.__tgBound) return;
      el.__tgBound = true;

      el.addEventListener("click", onClick, { capture: true });
    });
  }

  // Click handler with accessible feedback
  function onClick(e) {
    e.preventDefault();
    e.stopPropagation();

    var el = e.currentTarget;
    if (el.__busy) return;
    el.__busy = true;

    // Visual feedback
    el.style.opacity = "0.6";
    el.style.cursor = "not-available";

    // Get fbc cookie, build if needed
    var fbc = cookie("_fbc");
    var fbclid = new URLSearchParams(location.search).get("fbclid");
    if (!fbc && fbclid) fbc = "fb.1." + Date.now() + "." + fbclid;

    // Prepare data
    var data = {
      fbp: cookie("_fbp"),
      fbc: fbc,
      url: location.href
    };

    // Fetch join link
    fetchJSON(SERVER + "/api/link", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data)
    })
    .then(function(d) {
      if (d.link) {
        window.location.href = d.link;
      } else {
        showError("Something went wrong, please try again.");
      }
    })
    .catch(function() {
      showError("Something went wrong, please try again.");
    });
  }

  // Show error message accessible to screen readers
  function showError(msg) {
    // Remove existing error
    var existing = document.querySelector(".tg-error");
    if (existing) existing.remove();

    var d = document.createElement("div");
    d.className = "tg-error";
    d.setAttribute("role", "alert");
    d.setAttribute("aria-live", "assertive");
    d.textContent = msg;

    // Insert into DOM
    var target = document.querySelector(".cta-section") || document.body;
    target.insertBefore(d, target.firstChild);

    // Auto-remove after 5 seconds
    setTimeout(function() {
      if (d && d.parentNode) d.parentNode.removeChild(d);
    }, 5000);
  }

  // Initial pageview track
  (function() {
    var fbc = cookie("_fbc");
    var fbclid = new URLSearchParams(location.search).get("fbclid");
    if (!fbc && fbclid) fbc = "fb.1." + Date.now() + "." + fbclid;

    fetchJSON(SERVER + "/api/pageview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        fbclid: fbclid || "",
        url: location.href,
        fbp: fbc || ""
      })
    });
  })();

  // Initialize
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", bind);
  } else {
    bind();
  }

  // Observe for dynamically added content
  var observer = new MutationObserver(function(mutations) {
    bind();
  });
  observer.observe(document.documentElement, {
    childList: true,
    subtree: true
  });
})();