(function () {
  // One connection indicator in the top bar (19 Nov 2026). The server banner, the console's "connected" line, a message's
  // delivery check and "no response yet" each said the same thing their own way; now every source reports here and the
  // most serious state is the one shown. An entry may belong to one section (tab) and is shown only while that section is open.
  var P = window.Portal = window.Portal || {};
  var RANK = { error: 3, warn: 2, info: 1 };
  var entries = {}, order = 0, node = null, dot, label, buttons, trigger, details, detailText;
  var early = P.status && P.status._entries || {};

  function build() {
    if (node) return node;
    var header = document.querySelector(".mode-header");
    if (!header) return null;
    dot = document.createElement("span");
    dot.className = "conn-dot";
    dot.setAttribute("aria-hidden", "true");
    label = document.createElement("span");
    label.className = "conn-text";
    buttons = document.createElement("span");
    buttons.className = "conn-actions";
    node = document.createElement("span");
    node.id = "connection-status";
    node.className = "conn";
    trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "conn-trigger";
    trigger.setAttribute("aria-expanded", "false");
    trigger.setAttribute("aria-controls", "connection-details");
    trigger.append(dot, label);
    node.setAttribute("role", "status");
    node.setAttribute("aria-live", "polite");
    node.append(trigger);
    details = document.createElement("div");
    details.className = "conn-details";
    details.id = "connection-details";
    details.hidden = true;
    detailText = document.createElement("p");
    details.append(detailText, buttons);
    document.body.appendChild(details);
    trigger.addEventListener("click", function () {
      details.hidden = !details.hidden;
      trigger.setAttribute("aria-expanded", String(!details.hidden));
      if (!details.hidden) place();
    });
    document.addEventListener("click", function (event) {
      if (!details.hidden && !details.contains(event.target) && !trigger.contains(event.target)) {
        details.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
      }
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && !details.hidden) {
        details.hidden = true;
        trigger.setAttribute("aria-expanded", "false");
        trigger.focus();
      }
    });
    window.addEventListener("resize", function () { if (!details.hidden) place(); });
    header.appendChild(node);
    return node;
  }

  function visible(entry) {
    return !entry.tab || entry.tab === P.currentTab;
  }

  function place() {
    var rect = trigger.getBoundingClientRect();
    var view = window.visualViewport;
    var left = view ? view.offsetLeft : 0, top = view ? view.offsetTop : 0;
    var screenWidth = view ? view.width : window.innerWidth, screenHeight = view ? view.height : window.innerHeight;
    var width = Math.min(320, screenWidth - 24);
    details.style.width = width + "px";
    details.style.left = Math.max(left + 12, Math.min(rect.right - width, left + screenWidth - width - 12)) + "px";
    details.style.top = Math.max(top + 12, Math.min(top + screenHeight - details.offsetHeight - 12, rect.bottom + 8)) + "px";
  }

  function render() {
    if (!build()) return;
    var best = null;
    Object.keys(entries).forEach(function (key) {
      var e = entries[key];
      if (!visible(e)) return;
      if (!best || RANK[e.level] > RANK[best.level] || RANK[e.level] === RANK[best.level] && e.at > best.at) best = e;
    });
    var level = best ? best.level : "ok";
    node.dataset.level = level;
    node.toggleAttribute("data-busy", !!(best && best.busy));
    node.setAttribute("role", level === "error" ? "alert" : "status");
    var text = best ? best.text : "Connected";
    label.textContent = text;
    node.dataset.state = best ? text : "connected";
    trigger.title = text;
    trigger.setAttribute("aria-label", text);
    detailText.textContent = best && best.detail ? best.detail : text;
    node.title = best && best.detail ? best.detail : "";
    buttons.textContent = "";
    (best && best.actions || []).forEach(function (a) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "conn-action" + (a.className ? " " + a.className : "");
      b.textContent = a.label;
      b.addEventListener("click", a.run);
      buttons.appendChild(b);
    });
  }

  P.status = {
    // level: error, warn or info; options: tab (the section it belongs to), detail (the long explanation), busy (something is in
    // progress, the dot pulses), actions [{label, run, className}].
    set: function (key, level, text, options) {
      options = options || {};
      var same = entries[key];
      entries[key] = { level: RANK[level] ? level : "info", text: text, tab: options.tab || null, detail: options.detail || "", busy: !!options.busy,
        actions: options.actions || [], at: same && same.text === text && same.level === level ? same.at : ++order };
      render();
    },
    clear: function (key) {
      if (!entries[key]) return;
      delete entries[key];
      render();
    },
    get: function (key) { return entries[key] || null; },
    render: render
  };

  Object.keys(early).forEach(function (key) { var e = early[key]; P.status.set(key, e.level, e.text, e.options); });
  window.addEventListener("portal-tab", render);
  window.addEventListener("portal-identity-reset", function () { entries = {}; render(); });
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", render);
  else render();
})();
