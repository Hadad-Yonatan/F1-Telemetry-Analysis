"use strict";
// Synthetic demo: open (build), choose laps, cancel and reset through /api/app/v1/demo.
// Every value shown comes from the backend; the server validates every choice and runs
// the build as the app's single background operation (refresh never cancels it).
(() => {
  const get = (id) => document.getElementById(id);
  const root = get("demo");
  const tokenMeta = document.querySelector('meta[name="csrf-token"]');
  if (!root || !tokenMeta) return;
  const token = tokenMeta.content;
  const status = window.appStatus;
  const terminal = status ? status.terminal : new Set(["completed", "failed", "cancelled", "error", "interrupted"]);
  const duration = (seconds) => status ? status.format.duration(seconds) : `${Math.round(seconds || 0)} s`;
  const summary = get("demo-summary"), message = get("demo-message"), errorLine = get("demo-error");
  const jobPanel = get("demo-job"), cancel = get("demo-cancel");
  const lapsPanel = get("demo-laps"), rows = get("demo-lap-rows"), selectionLine = get("demo-selection");
  const runButton = get("demo-lap-run"), defaultButton = get("demo-lap-default");
  const ownKinds = new Set(["demo", "demo-reset"]);
  let data = null, job = null, pollTimer = null, sending = false, pending = null;
  let reference = null, compare = new Set(), renderedLaps;

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "text") node.textContent = value;
      else if (key === "className") node.className = value;
      else if (key.startsWith("data-") || key.startsWith("aria-") || ["type", "name", "value", "id"].includes(key)) node.setAttribute(key, value);
      else node[key] = value;
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  };

  async function request(method, url, payload) {
    const options = {method, cache: "no-store", credentials: "same-origin", headers: {}};
    if (payload !== undefined) {
      options.headers = {"Content-Type": "application/json", "X-CSRF-Token": token};
      options.body = JSON.stringify(payload);
    }
    let response, value;
    try {
      response = await fetch(url, options);
      value = await response.json();
    } catch (error) {
      throw new Error("Can’t reach the local app. Check that it is still running, then retry.");
    }
    if (!response.ok) throw new Error(value && value.error ? value.error.message : "The request failed.");
    return value.data;
  }

  const lapList = (laps) => laps.length === 1 ? `lap ${laps[0]}` : `laps ${laps.slice(0, -1).join(", ")} and ${laps[laps.length - 1]}`;
  const sorted = () => [...compare].sort((a, b) => a - b);
  const busy = () => sending || Boolean(job) || Boolean(data && data.recovering);

  function render() {
    const demo = data && data.demo;
    const state = !data ? "loading" : job ? (ownKinds.has(job.kind) ? "working" : "busy") : demo ? "ready" : "empty";
    root.dataset.state = state;
    get("demo-empty").hidden = state !== "empty" && !(state === "busy" && !demo);
    get("demo-ready").hidden = !demo || (job && ownKinds.has(job.kind));
    get("demo-open").disabled = busy();
    get("demo-reset").disabled = busy();
    if (state === "loading") summary.textContent = "Loading…";
    else if (data.recovering) summary.textContent = "Recovering after a restart. The demo can open once that finishes.";
    else if (state === "working") summary.textContent = job.kind === "demo" ? "Building the demo…" : "Removing the demo data…";
    else if (state === "busy") summary.textContent = "Another operation is running. The demo can open when it finishes.";
    else if (demo) summary.textContent = demo.reference_lap === null ? "Demo ready."
      : `Demo ready: reference lap ${demo.reference_lap} against ${lapList(demo.comparison_laps)}.`;
    else summary.textContent = "Not opened yet.";
    renderJob();
    renderLaps();
  }

  function renderJob() {
    jobPanel.hidden = !job;
    if (!job) return;
    const mine = ownKinds.has(job.kind);
    const verb = job.state === "stopping" ? "Cancelling" : job.state === "finishing" ? "Finishing" : null;
    get("demo-job-plate").textContent = mine ? "Demo" : "Busy";
    get("demo-job-title").textContent = !mine ? "Another operation is running. Opening the demo waits until it finishes."
      : job.kind === "demo-reset" ? "Removing the synthetic demo data"
      : `${verb || "Building"} the synthetic demo${job.reference_lap ? `: reference lap ${job.reference_lap} against ${lapList(job.comparison_laps)}` : ""}`;
    // Truthful stage and elapsed time only: the engine reports no percentage.
    get("demo-job-meta").textContent = [job.stage || "Working", duration(job.elapsed_seconds)].filter(Boolean).join(" · ");
    cancel.hidden = !(mine && job.kind === "demo");
    cancel.textContent = job.state === "finishing" ? "Finishing…" : job.state === "stopping" ? "Cancelling…" : "Cancel";
    cancel.disabled = job.state === "stopping" || job.state === "finishing";
  }

  function renderLaps() {
    const demo = data && data.demo;
    lapsPanel.hidden = !demo;
    if (!demo) return;
    const eligible = demo.laps.filter((lap) => lap.eligible).length;
    get("demo-laps-summary").textContent = `${demo.laps.length} laps · ${eligible} valid`;
    if (renderedLaps !== demo.laps) {
      renderedLaps = demo.laps;
      rows.replaceChildren(...demo.laps.map((lap) => {
        const number = lap.lap_number;
        const pick = el("input", {type: "radio", name: "demo-reference", value: String(number),
          "aria-label": `Use lap ${number} as the reference`});
        pick.addEventListener("change", () => {
          if (reference !== null && reference !== number) compare.add(reference);
          reference = number;
          compare.delete(number);
          render();
        });
        const box = el("input", {type: "checkbox", value: String(number), "aria-label": `Compare lap ${number}`});
        box.addEventListener("change", () => { box.checked ? compare.add(number) : compare.delete(number); render(); });
        return el("tr", {"data-lap": String(number), "data-eligible": String(lap.eligible)},
          el("th", {scope: "row", text: `Lap ${number}`}),
          el("td", {className: "num mono", "data-label": "Time", text: lap.lap_time || "No time"}),
          el("td", {"data-label": "Eligibility", text: lap.explanation}),
          el("td", {className: "lap-table__pick"}, el("label", {}, pick)),
          el("td", {className: "lap-table__pick"}, el("label", {}, box)));
      }));
    }
    const locked = busy();
    for (const [index, row] of Array.from(rows.rows).entries()) {
      const lap = demo.laps[index];
      const isReference = reference === lap.lap_number;
      const [radio, box] = row.querySelectorAll("input");
      radio.checked = isReference;
      radio.disabled = locked || !lap.eligible;
      box.checked = compare.has(lap.lap_number);
      box.disabled = radio.disabled || isReference;
      row.dataset.role = isReference ? "reference" : box.checked ? "comparison" : "";
    }
    const valid = reference !== null && compare.size > 0;
    const same = demo.reference_lap === reference && sorted().join(",") === demo.comparison_laps.join(",");
    selectionLine.textContent = !valid ? "Choose a reference lap and at least one lap to compare."
      : same ? `This is the current demo result: reference lap ${reference} against ${lapList(sorted())}.`
      : `Reference lap ${reference} against ${lapList(sorted())}.`;
    runButton.disabled = !valid || same || busy();
    defaultButton.disabled = busy() || !demo.default;
  }

  function adopt(next) {
    data = next;
    const demo = data.demo;
    if (demo && demo.reference_lap !== null) {
      reference = demo.reference_lap;
      compare = new Set(demo.comparison_laps);
    }
    job = data.job && !terminal.has(data.job.state) ? data.job : null;
    render();
    if (job) schedule();
  }

  const retry = get("demo-retry");
  async function load() {
    retry.hidden = true;
    root.dataset.state = "loading";
    summary.textContent = "Loading demo…";
    try {
      adopt(await request("GET", "/api/app/v1/demo"));
      errorLine.textContent = "";
    } catch (error) {
      root.dataset.state = "error";
      summary.textContent = "Demo status unavailable.";
      retry.hidden = false;
      errorLine.textContent = error.message;
    }
  }

  function schedule() {
    clearTimeout(pollTimer);
    pollTimer = setTimeout(poll, 1000);
  }

  async function poll() {
    if (!job) return;
    try {
      const {job: next} = await request("GET", `/api/app/v1/jobs/${encodeURIComponent(job.id)}`);
      if (terminal.has(next.state)) {
        const mine = ownKinds.has(next.kind);
        job = null;
        if (mine) {
          message.textContent = next.message || "";
          errorLine.textContent = next.state === "completed" || next.state === "cancelled" ? "" : (next.message || "");
          if (errorLine.textContent) message.textContent = "";
        }
        await load();
        return;
      }
      job = next;
      render();
    } catch (error) {
      errorLine.textContent = error.message;
    }
    schedule();
  }

  async function send(url, key, payload = {}) {
    if (busy()) return;
    // A retry of the same action reuses its request ID, so a lost response never starts it twice.
    if (!pending || pending.key !== key) pending = {key, id: crypto.randomUUID().replaceAll("-", "")};
    sending = true;
    errorLine.textContent = "";
    message.textContent = "";
    render();
    try {
      const {job: started} = await request("POST", url, {request_id: pending.id, ...payload});
      pending = null;
      job = started;
      sending = false;
      if (terminal.has(started.state)) { job = null; message.textContent = started.message || ""; await load(); return; }
      render();
      schedule();
    } catch (error) {
      sending = false;
      errorLine.textContent = error.message;
      render();
    }
  }

  get("demo-open").addEventListener("click", () => send("/api/app/v1/demo", "open"));
  get("demo-reset").addEventListener("click", () => send("/api/app/v1/demo/reset", "reset"));
  get("demo-lap-form").addEventListener("submit", (event) => {
    event.preventDefault();
    if (reference === null || !compare.size) return;
    send("/api/app/v1/demo", `laps:${reference}:${sorted().join(",")}`, {reference_lap: reference, comparison_laps: sorted()});
  });
  defaultButton.addEventListener("click", () => {
    const fallback = data && data.demo && data.demo.default;
    if (!fallback) return;
    reference = fallback.reference_lap;
    compare = new Set(fallback.comparison_laps);
    send("/api/app/v1/demo", "default");
  });
  cancel.addEventListener("click", async () => {
    if (!job) return;
    cancel.disabled = true;
    try {
      job = (await request("POST", `/api/app/v1/jobs/${encodeURIComponent(job.id)}/stop`, {})).job;
      render();
    } catch (error) {
      errorLine.textContent = error.message;
      cancel.disabled = false;
    }
  });
  retry.addEventListener("click", load);
  load();
})();
