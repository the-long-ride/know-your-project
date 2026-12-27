// Live sync progress over Server-Sent Events, and the reset confirmation.
// No inline scripts: the page's Content-Security-Policy forbids them.
(function () {
  "use strict";

  var MAX_EVENTS = 50;
  var ACTIVE = { running: true, stopping: true };

  function byId(id) { return document.getElementById(id); }

  function setText(id, value) {
    var el = byId(id);
    if (el) { el.textContent = value; }
  }

  function duration(value) {
    // Sync events carry durations already formatted ("1m06s").
    if (typeof value === "string" && value) { return value; }
    if (typeof value !== "number" || value < 0) { return "–"; }
    var s = Math.floor(value);
    var h = Math.floor(s / 3600);
    var m = Math.floor((s % 3600) / 60);
    s = s % 60;
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    if (h) { return h + "h " + pad(m) + "m"; }
    if (m) { return m + "m " + pad(s) + "s"; }
    return s + "s";
  }

  function timestamp(date) {
    function pad(n) { return (n < 10 ? "0" : "") + n; }
    return date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) +
      " " + pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
  }

  function renderState(state) {
    var phase = byId("sync-phase");
    if (phase) {
      phase.textContent = state.phase;
      phase.className = "badge badge-" + state.phase;
    }
    setText("sync-target", state.target || (state.phase === "idle" ? "" : "everything"));
    var running = !!ACTIVE[state.phase];
    var start = byId("sync-start");
    var stop = byId("sync-stop");
    if (start) { start.disabled = running; }
    if (stop) { stop.disabled = !running; }
    var error = byId("sync-error");
    if (error) {
      error.textContent = state.error || "";
      error.hidden = !state.error;
    }
    var p = state.progress || {};
    var percent = typeof p.percent === "number" ? p.percent : 0;
    var bar = byId("sync-progress");
    if (bar) { bar.value = percent; bar.textContent = percent + "%"; }
    setText("sync-percent", percent + "%");
    setText("sync-done", (p.done || 0) + " / " + (p.total || 0));
    setText("sync-skipped", String(p.skipped || 0));
    setText("sync-failed", String(p.failed || 0));
    setText("sync-tokens", (p.tokens_in || 0) + " / " + (p.tokens_out || 0));
    setText("sync-calls", String(p.llm_calls || 0));
    setText("sync-elapsed", duration(p.elapsed));
    setText("sync-eta", duration(p.eta));
  }

  function renderEvent(event) {
    var list = byId("sync-events");
    if (!list) { return; }
    var empty = list.querySelector(".empty");
    if (empty) { empty.remove(); }
    var item = document.createElement("li");
    var time = document.createElement("time");
    time.textContent = timestamp(new Date());
    var name = document.createElement("strong");
    name.textContent = event.event;
    item.appendChild(time);
    item.appendChild(document.createTextNode(" "));
    item.appendChild(name);
    Object.keys(event).forEach(function (key) {
      if (key === "event") { return; }
      var kv = document.createElement("span");
      kv.className = "kv";
      var value = event[key];
      kv.textContent = key + "=" + (typeof value === "object" ? JSON.stringify(value) : value);
      item.appendChild(document.createTextNode(" "));
      item.appendChild(kv);
    });
    list.insertBefore(item, list.firstChild);
    while (list.children.length > MAX_EVENTS) { list.removeChild(list.lastChild); }
  }

  function liveProgress(panel) {
    if (!window.EventSource) { return; }
    var lastPhase = null;
    var source = new EventSource(panel.getAttribute("data-events-url"));
    source.onmessage = function (message) {
      var data;
      try { data = JSON.parse(message.data); } catch (e) { return; }
      if (data.state) {
        renderState(data.state);
        // A sync that just ended changes the release and checkpoint tables.
        if (lastPhase && ACTIVE[lastPhase] && !ACTIVE[data.state.phase]) {
          source.close();
          window.setTimeout(function () { window.location.reload(); }, 1000);
        }
        lastPhase = data.state.phase;
      }
      if (data.event) { renderEvent(data.event); }
    };
  }

  // A form with data-confirm asks before it is sent (the CSP rules out inline handlers).
  function confirmations() {
    document.addEventListener("submit", function (event) {
      var message = event.target.getAttribute && event.target.getAttribute("data-confirm");
      if (message && !window.confirm(message)) { event.preventDefault(); }
    });
  }

  function resetConfirmation() {
    var input = byId("reset-confirm");
    var button = byId("reset-submit");
    if (!input || !button) { return; }
    var expected = input.getAttribute("data-expected");
    function update() { button.disabled = input.value.trim() !== expected; }
    input.addEventListener("input", update);
    update();
  }

  document.addEventListener("DOMContentLoaded", function () {
    var panel = byId("sync-panel");
    if (panel) { liveProgress(panel); }
    confirmations();
    resetConfirmation();
  });
})();
