"use strict";
// Settings page: save the UDP port, run the verified index rebuild and clear the derived cache with truthful polling.
(() => {
  const get = (id) => document.getElementById(id);
  const form = get("port-form");
  if (!form) return;
  const {terminal, format} = window.appStatus;
  const token = document.querySelector('meta[name="csrf-token"]').content;
  const defaultPort = Number(get("settings-port").dataset.default);

  async function call(method, path, body) {
    const options = {method, headers: {}};
    if (body !== undefined) {
      options.headers = {"Content-Type": "application/json", "X-CSRF-Token": token};
      options.body = JSON.stringify(body);
    }
    const response = await fetch(path, options);
    let value = null;
    try { value = await response.json(); } catch (error) { value = null; }
    if (!response.ok || !value) {
      throw new Error(value && value.error ? value.error.message : "The local app could not complete this request.");
    }
    return value.data;
  }

  // -- UDP port ---------------------------------------------------------------
  const input = get("udp-port"), save = get("port-save"), reset = get("port-default"), note = get("port-message");
  let saving = false;
  async function savePort(raw) {
    if (saving) return;
    const text = String(raw).trim();
    // The same rule as the server, which stays the authority: a whole number from 1 to 65535.
    // An invalid entry is explained here without a request (and without a console error).
    const value = /^\d{1,5}$/.test(text) ? Number(text) : NaN;
    if (!(value >= 1 && value <= 65535)) {
      input.setAttribute("aria-invalid", "true");
      input.focus();
      note.dataset.tone = "error";
      note.textContent = `Enter a UDP port as a whole number from 1 to 65535. The saved port is still ${get("port-echo").textContent}.`;
      return;
    }
    saving = true;
    save.disabled = reset.disabled = true;
    input.readOnly = true;
    form.setAttribute("aria-busy", "true");
    note.dataset.tone = "";
    note.textContent = "Saving…";
    try {
      const data = await call("POST", "/api/app/v1/settings/udp-port", {udp_port: value});
      input.value = String(data.udp_port);
      input.removeAttribute("aria-invalid");
      get("port-echo").textContent = String(data.udp_port);
      reset.hidden = data.udp_port === defaultPort;
      note.dataset.tone = "done";
      note.textContent = `Saved. The next connection check or recording uses port ${data.udp_port}.`;
    } catch (error) {
      input.setAttribute("aria-invalid", "true");
      note.dataset.tone = "error";
      note.textContent = `${error.message} The saved port is still ${get("port-echo").textContent}.`;
    } finally {
      saving = false;
      save.disabled = reset.disabled = false;
      input.readOnly = false;
      form.setAttribute("aria-busy", "false");
    }
  }
  form.addEventListener("submit", (event) => { event.preventDefault(); savePort(input.value); });
  reset.addEventListener("click", () => { input.value = String(defaultPort); savePort(defaultPort); });

  // -- Background jobs: index rebuild and cache clearing ------------------------
  // Each is the app's one exclusive operation; the server answers 409 while another runs.
  function jobPanel({panel, start, cancel, status, problem, path, cancelLabel, problemText, onDone}) {
    let job = null, sending = false, timer = null;
    function line(className, text, state) {
      const p = document.createElement("p");
      p.className = className;
      if (state) p.dataset.state = state;
      p.textContent = text;
      status.replaceChildren(p);
    }
    function render() {
      const running = Boolean(job) && !terminal.has(job.state);
      panel.dataset.running = running ? "true" : "false";
      start.disabled = sending || running;
      if (cancel) {
        cancel.hidden = !running;
        cancel.disabled = sending || !running || job.state === "stopping" || job.state === "finishing";
        cancel.textContent = running && job.state === "finishing" ? "Finishing…" : running && job.state === "stopping" ? "Cancelling…" : cancelLabel;
      }
      if (!job) return;
      if (running) {
        // Truthful stage, elapsed time and result counts only: no invented percentage.
        const parts = [job.stage || "Working", format.duration(job.elapsed_seconds)];
        if (typeof job.results_total === "number") parts.push(`${format.count(job.results_checked || 0)} of ${format.count(job.results_total)} results checked`);
        line("rebuild-status__stage", parts.join(" · "));
      } else {
        line("rebuild-status__result", job.message || "", job.state);
      }
    }
    function schedule() {
      clearTimeout(timer);
      if (job && !terminal.has(job.state)) timer = setTimeout(poll, 1000);
    }
    function settled(before) {
      if (onDone && job && terminal.has(job.state) && !terminal.has(before)) onDone(job);
    }
    async function poll() {
      const before = job.state;
      try {
        job = (await call("GET", `/api/app/v1/jobs/${job.id}`)).job;
        problem.textContent = "";
      } catch (error) {
        problem.textContent = problemText;
      }
      render();
      settled(before);
      schedule();
    }
    async function send(target) {
      sending = true;
      problem.textContent = "";
      render();
      const before = job ? job.state : null;
      try {
        job = (await call("POST", target, target.endsWith("/stop") ? {} : {request_id: crypto.randomUUID().replaceAll("-", "")})).job;
      } catch (error) {
        problem.textContent = error.message;
      } finally {
        sending = false;
        render();
        settled(before);
        schedule();
      }
    }
    start.addEventListener("click", () => send(path));
    if (cancel) cancel.addEventListener("click", () => job && send(`/api/app/v1/jobs/${job.id}/stop`));

    // A refresh picks up a job that is still running; leaving the page never cancels it.
    if (panel.dataset.jobId && !terminal.has(panel.dataset.jobState)) {
      job = {id: panel.dataset.jobId, state: panel.dataset.jobState};
      if (cancel) cancel.hidden = false;
      start.disabled = true;
      poll();
    }
  }

  jobPanel({
    panel: get("rebuild-panel"), start: get("rebuild-start"), cancel: get("rebuild-cancel"),
    status: get("rebuild-status"), problem: get("rebuild-error"), path: "/api/app/v1/index/rebuild",
    cancelLabel: "Cancel rebuild",
    problemText: "Can’t reach the local app. The rebuild keeps running while the app is open; this page will retry.",
  });

  // The cache summary shown on this page, refreshed from the server after a clear.
  function showCache(cache) {
    const summary = get("cache-summary"), row = document.querySelector('#storage-table tr[data-key="cache"]');
    summary.dataset.state = cache.state;
    const size = format.bytes(cache.size_bytes);
    const count = `${format.count(cache.items)} ${cache.items === 1 ? "entry" : "entries"}`;
    summary.textContent = cache.state === "unreadable" ? "The cache folder can’t be read. Analyses still run, without the cache."
      : !cache.files ? "Empty." : `${count} · ${size}${cache.state === "incomplete" ? " (some items can’t be read; totals are partial)" : ""}`;
    if (row && cache.state !== "unreadable") {
      row.dataset.state = cache.state;
      const cells = row.querySelectorAll("td");
      if (cells.length === 2) {
        cells[0].textContent = cache.files ? count : "Empty";
        cells[1].textContent = size;
      }
    }
  }
  if (get("cache-panel")) {
    jobPanel({
      panel: get("cache-panel"), start: get("cache-clear"), cancel: null,
      status: get("cache-status"), problem: get("cache-error"), path: "/api/app/v1/cache/clear",
      problemText: "Can’t reach the local app. Clearing keeps running while the app is open; this page will retry.",
      onDone: async () => {
        try { showCache((await call("GET", "/api/app/v1/settings")).cache); } catch (error) { /* the page keeps the last summary */ }
      },
    });
  }
})();
