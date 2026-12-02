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
      emit({reachable: true, job: job && typeof job === "object" ? job : null});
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
    listeners.push(({reachable, unavailable, job}) => {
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
      const active = reachable && isActive(job);
      const stale = active && job.state === "recording" && job.receiving_stale === true;
      board.dataset.state = !reachable ? "unreachable" : active ? job.state : "idle";
      board.dataset.kind = active ? String(job.kind) : "";
      board.toggleAttribute("data-stale", stale);
      const plate = document.getElementById("board-plate");
      if (plate) {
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
