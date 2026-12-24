"use strict";
// One read-only status poll per page, shared by the status board and the Record page.
(() => {
  // The server renders its single terminal-state tuple into the shell.
  const terminal = new Set((document.body.dataset.terminal || "").split(" ").filter(Boolean));
  const labels = {waiting: "Waiting for telemetry", connected: "Connection verified; preparing recording", recording: "Recording", stopping: "Stopping safely", saved: "Recording saved", completed: "Last connection check passed", cancelled: "Cancelled", timed_out: "Connection timed out", buffer_full: "Connection buffer full", error: "Operation failed", interrupted: "Previous operation interrupted"};
  const grouped = new Intl.NumberFormat("en-US");
  const number = (value) => (typeof value === "number" && Number.isFinite(value) ? value : 0);
  const format = {
    duration(seconds) {
      const total = Math.max(0, Math.floor(number(seconds)));
      const h = Math.floor(total / 3600), m = Math.floor((total % 3600) / 60), s = total % 60;
      const pad = (n) => String(n).padStart(2, "0");
      return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
    },
    count: (value) => grouped.format(number(value)),
    bytes(value) {
      const units = ["B", "KB", "MB", "GB", "TB"];
      let amount = Math.max(0, number(value)), unit = 0;
      while (amount >= 1000 && unit < units.length - 1) { amount /= 1000; unit += 1; }
      return unit ? `${amount.toFixed(amount < 10 ? 2 : 1)} ${units[unit]}` : `${amount} B`;
    },
    clock(unix) {
      const value = number(unix);
      return value ? new Date(value * 1000).toLocaleTimeString([], {hour: "2-digit", minute: "2-digit", hourCycle: "h23"}) : "";
    },
    label: (job) => labels[job.state] || "Unknown state",
  };
  // Background work (verification, analysis, index rebuild, demo, cache clearing) shares the one
  // operation lease with recording. Cancel places match where a Cancel button really exists;
  // unknown kinds name none.
  const busyCopy = {
    verify: {plate: "Verify", verb: "Verifying", subject: "a recording", cancel: "Cancel it in Sessions."},
    analyze: {plate: "Analyse", verb: "Analysing", subject: "a recording", cancel: "Cancel it in Sessions or on its lap selection page."},
    rebuild_index: {plate: "Index", verb: "Rebuilding", subject: "the session index", cancel: "Cancel it in Sessions or Settings."},
    demo: {plate: "Demo", verb: "Building", subject: "the synthetic demo", cancel: "Cancel it in Sessions or on the Demo page."},
    "demo-reset": {plate: "Demo", verb: "Removing", subject: "the synthetic demo data", cancel: "It can’t be cancelled."},
    clear_cache: {plate: "Cache", verb: "Clearing", subject: "the analysis cache", cancel: "It was started in Settings and can’t be cancelled.",
                  link: {href: "/settings", text: "Open Settings"}},
  };
  // {plate, label, reason} for running background work or recovery, else null.
  function describeBusy(busy) {
    if (!busy) return null;
    if (busy.recovering && !busy.operation) {
      return {kind: "recovering", plate: "Wait", label: "Recovering after a restart", elapsed: null,
              reason: "A previous analysis is still stopping. Recording and connection checks can start once it has stopped, usually within a few seconds."};
    }
    const operation = busy.operation;
    if (!operation || terminal.has(operation.state)) return null;
    const copy = busyCopy[operation.kind] || {plate: "Busy", verb: "Working on", subject: "another operation", cancel: ""};
    const verb = operation.state === "stopping" ? "Cancelling" : operation.state === "finishing" ? "Finishing" : copy.verb;
    const wait = "Recording and connection checks are unavailable until it finishes.";
    const how = operation.state === "stopping" ? "It is being cancelled." : operation.state === "finishing" ? "Its result is being saved and can no longer be cancelled." : copy.cancel;
    return {kind: String(operation.kind), plate: copy.plate, label: `${verb} ${copy.subject}`, elapsed: operation.elapsed_seconds, reason: how ? `${wait} ${how}` : wait,
            link: copy.link || {href: "/sessions", text: "Open Sessions"}};
  }
  const listeners = [];
  let last = {reachable: true, job: undefined};
  function emit(value) {
    last = value;
    for (const listener of listeners) {
      try { listener(value); } catch (error) { /* One broken view must not stop polling. */ }
    }
  }
  async function poll() {
    try {
      const response = await fetch("/api/app/v1/status", {cache: "no-store", credentials: "same-origin"});
      const value = await response.json();
      if (!response.ok && value && value.error && typeof value.error.message === "string") {
        // The app answered but could not read operation storage: status is unknown, not offline.
        emit({reachable: true, unavailable: value.error.message, job: last.job === undefined ? null : last.job});
        return;
      }
      if (!response.ok || !value || typeof value.data !== "object" || value.data === null) throw new Error("status");
      const job = value.data.job;
      // Background work (verify, analysis, index rebuild) or recovery holding the one
      // operation lease. Absent fields mean unknown: the server's 409 still refuses a start.
      const operation = value.data.operation;
      const busy = describeBusy({operation: operation && typeof operation === "object" ? operation : null,
                                 recovering: value.data.recovering === true});
      emit({reachable: true, job: job && typeof job === "object" ? job : null, busy});
    } catch (error) {
      emit({reachable: false, job: last.job === undefined ? null : last.job});
    } finally {
      setTimeout(poll, 1000);
    }
  }
  const isActive = (job) => Boolean(job) && !terminal.has(job.state);
  window.appStatus = Object.freeze({
    terminal, labels, format, isActive,
    subscribe(listener) {
      listeners.push(listener);
      if (last.job !== undefined) listener(last);
    },
  });

  const board = document.getElementById("status-board");
  if (board) {
    const text = (id, value) => { const element = document.getElementById(id); if (element) element.textContent = value; };
    let announced = null;
    const link = document.getElementById("board-link");
    const recordHref = link ? link.getAttribute("href") : "";
    listeners.push(({reachable, unavailable, job, busy}) => {
      const active = reachable && isActive(job);
      board.toggleAttribute("data-last-job", Boolean(reachable && !unavailable && job && !active && !busy));
      if (link) link.setAttribute("href", recordHref);
      if (unavailable) {
        board.dataset.state = "unreachable";
        board.dataset.kind = "";
        board.removeAttribute("data-stale");
        text("board-plate", "Unknown");
        text("board-label", "Recording status unavailable");
        const hidden = document.getElementById("board-elapsed");
        if (hidden) hidden.hidden = true;
        text("board-meta", "A recording may still be running. Open Record to check.");
        text("board-link", "Go to Record");
        if (announced !== null && announced !== "unavailable") text("board-live", "Recording status unavailable.");
        announced = "unavailable";
        return;
      }
      if (!active && reachable && busy) {
        // Background work blocks recording; say so instead of a stale "Ready".
        board.dataset.state = "busy";
        board.dataset.kind = busy.kind;
        board.removeAttribute("data-stale");
        text("board-plate", busy.plate);
        text("board-label", busy.label);
        const shown = document.getElementById("board-elapsed");
        if (shown) {
          shown.hidden = typeof busy.elapsed !== "number";
          shown.textContent = shown.hidden ? "" : format.duration(busy.elapsed);
        }
        text("board-meta", busy.reason);
        text("board-link", busy.link ? busy.link.text : "Open Sessions");
        if (link) link.setAttribute("href", busy.link ? busy.link.href : "/sessions");
        const transition = `busy:${busy.label}`;
        if (announced !== null && transition !== announced) text("board-live", `${busy.label}.`);
        announced = transition;
        return;
      }
      const stale = active && job.state === "recording" && job.receiving_stale === true;
      board.dataset.state = !reachable ? "unreachable" : active ? job.state : "idle";
      board.dataset.kind = active ? String(job.kind) : "";
      board.toggleAttribute("data-stale", stale);
      const plate = document.getElementById("board-plate");
      if (plate && !(active && job.kind === "record" && plate.firstElementChild?.classList.contains("rec-dot"))) {
        plate.textContent = !reachable ? "Offline" : !active ? "Ready" : job.kind === "probe" ? "Check" : "Rec";
        if (active && job.kind === "record") {
          const dot = document.createElement("span");
          dot.className = "rec-dot";
          dot.setAttribute("aria-hidden", "true");
          plate.prepend(dot);
        }
      }
      const label = !reachable ? "Can’t reach the local app" : active ? format.label(job) : "No recording in progress";
      text("board-label", label);
      const elapsed = document.getElementById("board-elapsed");
      if (elapsed) {
        elapsed.hidden = !active;
        elapsed.textContent = active ? format.duration(job.elapsed_seconds) : "";
      }
      let meta;
      if (!reachable) meta = "A recording may still be running. Reopen the app to check; this page cannot confirm it stopped.";
      else if (active && job.kind === "record") meta = `${format.count(job.packets_received)} packets · ${stale ? "No recent telemetry — still recording" : job.state === "recording" ? "Receiving" : "Waiting for telemetry"}`;
      else if (active) meta = `Listening on UDP ${board.dataset.udpPort}`;
      else if (job) meta = `Last: ${format.label(job)} · started ${format.clock(job.created)}`;
      else meta = `Listening only while checking or recording · UDP ${board.dataset.udpPort}`;
      text("board-meta", meta);
      text("board-link", active ? "Open recording" : "Go to Record");
      const transition = `${reachable}:${active ? job.state : "idle"}:${stale}`;
      if (announced !== null && transition !== announced) text("board-live", `${label}.`);
      announced = transition;
    });
  }
  poll();
})();
