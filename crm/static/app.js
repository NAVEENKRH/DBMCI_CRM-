(function () {
  function toast(msg, kind) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var t = document.createElement("div");
    t.className = "toast" + (kind ? " " + kind : "");
    t.textContent = msg;
    box.appendChild(t);
    setTimeout(function () { t.remove(); }, 2600);
  }
  window.crmToast = toast;

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    var ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); } finally { ta.remove(); }
    return Promise.resolve();
  }

  document.addEventListener("click", function (e) {
    // copy one number
    var c = e.target.closest("[data-copy]");
    if (c) {
      e.preventDefault(); e.stopPropagation();
      copyText(c.getAttribute("data-copy")).then(function () { toast("Number copied", "ok"); });
      return;
    }
    // copy the whole dial list for the current view
    var d = e.target.closest("[data-dial-list]");
    if (d) {
      e.preventDefault();
      d.disabled = true;
      fetch(d.getAttribute("data-dial-list"), { credentials: "same-origin" })
        .then(function (r) { return r.text().then(function (t) { return [t, r.headers.get("X-Count")]; }); })
        .then(function (res) {
          if (!res[0]) { toast("No leads in this view to copy"); return; }
          return copyText(res[0]).then(function () {
            toast("Copied " + res[1] + " number" + (res[1] === "1" ? "" : "s") + " · paste them into Speed Dialer", "ok");
          });
        })
        .catch(function () { toast("Couldn't copy — try again"); })
        .finally(function () { d.disabled = false; });
      return;
    }
    // open a lead in the side panel
    var row = e.target.closest("tr.lead");
    if (row && !e.target.closest("input,a,button,label")) {
      document.querySelectorAll("tr.lead.sel").forEach(function (r) { r.classList.remove("sel"); });
      row.classList.add("sel");
      htmx.ajax("GET", row.getAttribute("data-panel"), { target: "#panel", swap: "innerHTML" });
      document.body.classList.add("panel-open");
      var u = new URL(location.href); u.searchParams.set("lead", row.getAttribute("data-id"));
      history.replaceState(history.state, "", u);
      return;
    }
    if (e.target.closest("[data-close-panel]") || e.target.classList.contains("panel-shade")) closePanel();
  });

  function closePanel() {
    document.body.classList.remove("panel-open");
    document.querySelectorAll("tr.lead.sel").forEach(function (r) { r.classList.remove("sel"); });
    var u = new URL(location.href); u.searchParams.delete("lead");
    history.replaceState(history.state, "", u);
  }
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && document.body.classList.contains("panel-open")) closePanel();
  });

  // show date/time only for stages that use it
  function syncStageFields(scope) {
    (scope || document).querySelectorAll("[data-stage-form]").forEach(function (f) {
      var st = f.querySelector("input[name=stage]:checked");
      var v = st ? st.value : "";
      var needs = v === "Interested" || v === "Callback";
      var optional = v === "DNP" || v === "Buy Later" || v === "Untouched";
      f.querySelectorAll("[data-when]").forEach(function (el) { el.hidden = !(needs || optional); });
      f.querySelectorAll("[data-when-label]").forEach(function (el) {
        el.textContent = v === "Callback" ? "Callback at" : v === "Interested" ? "Next follow-up" : "Next try (optional)";
      });
    });
  }
  document.addEventListener("change", function (e) {
    if (e.target.name === "stage") syncStageFields(e.target.closest("[data-stage-form]").parentNode);
  });
  document.addEventListener("htmx:afterSwap", function (e) { syncStageFields(e.target); });
  document.addEventListener("DOMContentLoaded", function () {
    syncStageFields();
    var open = document.querySelector("tr.lead[data-open]");
    if (open) open.click();
  });
  // Ctrl/Cmd+Enter in a remark box = AI fill
  document.addEventListener("keydown", function (e) {
    if ((e.ctrlKey || e.metaKey) && e.key === "Enter" && e.target.name === "remark") {
      var b = e.target.closest("form").querySelector("[data-ai-fill]");
      if (b) { e.preventDefault(); b.click(); }
    }
  });

  document.body.addEventListener("leadSaved", function (e) {
    toast((e.detail && e.detail.msg) || "Saved", "ok");
  });
  document.body.addEventListener("closePanel", closePanel);
  document.body.addEventListener("htmx:responseError", function (e) {
    var s = e.detail.xhr.status;
    if (s === 403 || s === 422) return; // panel shows the message itself
    toast("Something went wrong (" + s + "). Try again.");
  });
  // select-all for bulk reassign
  document.addEventListener("change", function (e) {
    if (e.target.id === "sel-all") {
      document.querySelectorAll("input[name=ids]").forEach(function (c) { c.checked = e.target.checked; });
    }
    if (e.target.name === "ids" || e.target.id === "sel-all") {
      var n = document.querySelectorAll("input[name=ids]:checked").length;
      var bar = document.getElementById("bulkbar");
      if (bar) { bar.hidden = n === 0; bar.querySelector("[data-n]").textContent = n; }
    }
  });
})();
