"use strict";
// Settings page: save the UDP port and run the verified index rebuild with truthful polling.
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
    // The server is the authority: whole numbers go as numbers, anything else is sent as typed and refused there.
    const value = /^-?\d{1,6}$/.test(text) ? Number(text) : text;
    saving = true;
    save.disabled = reset.disabled = true;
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
    }
  }
  form.addEventListener("submit", (event) => { event.preventDefault(); savePort(input.value); });
  reset.addEventListener("click", () => { input.value = String(defaultPort); savePort(defaultPort); });

  // -- Index rebuild ----------------------------------------------------------
  const panel = get("rebuild-panel"), start = get("rebuild-start"), cancel = get("rebuild-cancel");
  const status = get("rebuild-status"), problem = get("rebuild-error");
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
    cancel.hidden = !running;
    cancel.disabled = sending || !running || job.state === "stopping" || job.state === "finishing";
    cancel.textContent = running && job.state === "finishing" ? "Finishing…" : running && job.state === "stopping" ? "Cancelling…" : "Cancel rebuild";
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
  async function poll() {
    try {
      job = (await call("GET", `/api/app/v1/jobs/${job.id}`)).job;
      problem.textContent = "";
    } catch (error) {
      problem.textContent = "Can’t reach the local app. The rebuild keeps running while the app is open; this page will retry.";
    }
    render();
    schedule();
  }
  async function send(path) {
    sending = true;
    problem.textContent = "";
    render();
    try {
      job = (await call("POST", path, path.endsWith("/stop") ? {} : {request_id: crypto.randomUUID().replaceAll("-", "")})).job;
    } catch (error) {
      problem.textContent = error.message;
    } finally {
      sending = false;
      render();
      schedule();
    }
  }
  start.addEventListener("click", () => send("/api/app/v1/index/rebuild"));
  cancel.addEventListener("click", () => job && send(`/api/app/v1/jobs/${job.id}/stop`));

  // A refresh picks up a rebuild that is still running; leaving the page never cancels it.
  if (panel.dataset.jobId && !terminal.has(panel.dataset.jobState)) {
    job = {id: panel.dataset.jobId, state: panel.dataset.jobState};
    cancel.hidden = false;
    start.disabled = true;
    poll();
  }
})();
