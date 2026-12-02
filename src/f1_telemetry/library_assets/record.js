"use strict";
(() => {
  const get = (id) => document.getElementById(id);
  const terminal = new Set(["saved", "completed", "cancelled", "timed_out", "buffer_full", "error", "interrupted"]);
  const labels = {waiting: "Waiting for telemetry", connected: "Connection verified; preparing recording", recording: "Recording", stopping: "Stopping safely", saved: "Recording saved", completed: "Last connection check passed", cancelled: "Cancelled", timed_out: "Connection timed out", buffer_full: "Connection buffer full", error: "Operation failed", interrupted: "Previous operation interrupted"};
  let job = null;
  let sending = false;
  let available = false;
  let wasUnavailable = false;
  function controls() {
    const active = job && !terminal.has(job.state);
    get("probe").disabled = !available || sending || active;
    get("record").disabled = !available || sending || active;
    get("stop").disabled = !available || sending || !active || job.state === "stopping";
  }
  function show(value) {
    job = value;
    get("state").textContent = job ? labels[job.state] || job.state : "Ready to check connection or record";
    get("message").textContent = job ? job.message : "Recording continues if you refresh or close this page. Use Stop to finish safely.";
    get("traffic").textContent = job && job.state === "recording" ? (job.receiving_stale ? "No recent telemetry. Recording remains open; you can stop safely." : "Receiving telemetry") : "";
    get("counts").hidden = !job;
    if (job) {
      get("elapsed").textContent = `${job.elapsed_seconds.toFixed(1)} s`;
      get("packets").textContent = String(job.packets_received);
      get("records").textContent = String(job.records_written);
      get("bytes").textContent = String(job.payload_bytes);
      get("filename").textContent = job.state === "saved" ? job.filename : "Not saved yet";
    }
    controls();
  }
  async function read(response) {
    const value = await response.json();
    if (!response.ok) throw new Error(value.error ? value.error.message : "The local app could not complete this request.");
    return value.data;
  }
  async function poll() {
    try {
      const data = await read(await fetch("/api/app/v1/status", {cache: "no-store"}));
      available = true;
      if (wasUnavailable) get("request-error").textContent = "";
      wasUnavailable = false;
      show(data.job);
    } catch (error) {
      available = false;
      wasUnavailable = true;
      get("request-error").textContent = "Cannot reach the local app. A recording may still be running. Reopen the app to check; this page cannot confirm it stopped.";
      controls();
    } finally {
      setTimeout(poll, 1000);
    }
  }
  async function action(path, body) {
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
    }
  }
  for (const kind of ["probe", "record"]) {
    get(kind).addEventListener("click", () => action(`/api/app/v1/${kind}`, {request_id: crypto.randomUUID().replaceAll("-", "")}));
  }
  get("stop").addEventListener("click", () => action(`/api/app/v1/jobs/${job.id}/stop`, {}));
  poll();
})();
