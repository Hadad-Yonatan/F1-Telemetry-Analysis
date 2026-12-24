"use strict";
(() => {
  const get = (id) => document.getElementById(id);
  const {labels, format, isActive, subscribe} = window.appStatus;
  let job = null;
  // Running background work (verify, analysis, index rebuild) or recovery, from status.js.
  let busy = null;
  let sending = false;
  let available = false;
  let wasUnavailable = false;
  function controls() {
    const active = isActive(job);
    const blocked = !active && Boolean(busy);
    get("probe").disabled = !available || sending || active || blocked;
    get("record").disabled = !available || sending || active || blocked;
    get("stop").hidden = !active;
    get("stop").disabled = !available || sending || !active || job.state === "stopping";
    const saved = available && !active && !blocked && job?.state === "saved";
    get("record-saved").hidden = !saved;
    get("record").classList.toggle("btn--primary", !saved);
    get("record-actions").setAttribute("aria-busy", String(sending));
  }
  function plate() {
    const board = get("record-board");
    const active = isActive(job);
    const stale = active && job.state === "recording" && job.receiving_stale;
    board.dataset.state = !available ? "unreachable" : job ? job.state : "idle";
    board.dataset.kind = job ? job.kind : "";
    board.toggleAttribute("data-stale", Boolean(stale));
    const element = get("record-plate");
    if (!available) element.textContent = "Offline";
    else if (!job) element.textContent = "Ready";
    else if (active && job.kind === "record") {
      if (element.firstElementChild?.classList.contains("rec-dot")) return;
      element.textContent = "Rec";
      const dot = document.createElement("span");
      dot.className = "rec-dot";
      dot.setAttribute("aria-hidden", "true");
      element.prepend(dot);
    }
    else if (active) element.textContent = "Check";
    else if (job.state === "saved") element.textContent = "Saved";
    else if (job.state === "completed") element.textContent = "Passed";
    else element.textContent = {timed_out: "Timed out", cancelled: "Cancelled", interrupted: "Interrupted"}[job.state] || "Failed";
  }
  function showBusy() {
    const board = get("record-board");
    board.dataset.state = "busy";
    board.dataset.kind = busy.kind;
    board.removeAttribute("data-stale");
    get("record-plate").textContent = busy.plate;
    get("state").textContent = busy.label;
    get("message").textContent = busy.reason;
    get("traffic").textContent = "";
    get("counts").hidden = true;
    controls();
  }
  function showOffline() {
    // Same words as the shared status board on other pages; nothing here is current.
    get("state").textContent = "Can’t reach the local app";
    get("message").textContent = "A recording may still be running. Reopen the app to check; this page cannot confirm it stopped.";
    get("traffic").textContent = "";
    get("counts").hidden = true;
    // Why the buttons are disabled; replaces any request error from before the app stopped.
    get("request-error").textContent = "Cannot reach the local app. Recording controls return when it answers again.";
    plate();
    controls();
  }
  function show(value) {
    job = value;
    if (busy && !isActive(job)) {
      showBusy();
      return;
    }
    const state = job ? labels[job.state] || job.state : "Ready to check connection or record";
    if (get("state").textContent !== state) get("state").textContent = state;
    get("message").textContent = job ? job.message : "Recording continues if you leave this page. Use Stop to save it.";
    get("traffic").textContent = job && job.state === "recording" ? (job.receiving_stale ? "No recent telemetry. Recording remains open; you can stop safely." : "Receiving telemetry") : "";
    get("counts").hidden = !job;
    if (job) {
      get("elapsed").textContent = format.duration(job.elapsed_seconds);
      get("packets").textContent = format.count(job.packets_received);
      get("records").textContent = format.count(job.records_written);
      get("bytes").textContent = format.bytes(job.payload_bytes);
      get("bytes").title = `${format.count(job.payload_bytes)} bytes`;
      get("filename").textContent = job.state === "saved" ? job.filename : job.kind === "probe" ? "Connection checks never save a file" : "Not saved yet";
    }
    plate();
    controls();
  }
  async function read(response) {
    const value = await response.json();
    if (!response.ok) throw new Error(value.error ? value.error.message : "The local app could not complete this request.");
    return value.data;
  }
  subscribe(({reachable, unavailable, job: value, busy: blocking}) => {
    if (unavailable) {
      available = false;
      wasUnavailable = true;
      get("state").textContent = "Recording status unavailable";
      get("request-error").textContent = `${unavailable} A recording may still be running; this page cannot confirm it stopped.`;
      get("record-plate").textContent = "Unknown";
      get("record-board").dataset.state = "unreachable";
      controls();
    } else if (reachable) {
      available = true;
      if (wasUnavailable) get("request-error").textContent = "";
      wasUnavailable = false;
      busy = blocking || null;
      show(value);
    } else {
      available = false;
      wasUnavailable = true;
      showOffline();
    }
  });
  async function action(path, body, trigger) {
    const focused = document.activeElement === trigger;
    sending = true;
    controls();
    get("request-error").textContent = "";
    try {
      const data = await read(await fetch(path, {
        method: "POST", headers: {"Content-Type": "application/json", "X-CSRF-Token": document.querySelector('meta[name="csrf-token"]').content},
        body: JSON.stringify(body)
      }));
      show(data.job);
    } catch (error) {
      get("request-error").textContent = error.message;
    } finally {
      sending = false;
      controls();
      if (focused && (document.activeElement === document.body || document.activeElement === trigger)) {
        const stop = get("stop"), saved = get("record-saved");
        const target = !stop.disabled ? stop : !saved.hidden ? saved
          : !trigger.disabled && !trigger.hidden ? trigger : get("state");
        target.focus({preventScroll: true});
      }
    }
  }
  for (const kind of ["probe", "record"]) {
    get(kind).addEventListener("click", (event) => action(`/api/app/v1/${kind}`,
      {request_id: crypto.randomUUID().replaceAll("-", "")}, event.currentTarget));
  }
  get("stop").addEventListener("click", (event) => action(`/api/app/v1/jobs/${job.id}/stop`, {}, event.currentTarget));
})();
