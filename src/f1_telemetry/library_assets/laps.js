"use strict";
// Analysis: list analysed recordings, and choose the reference and comparison laps for one.
// Lap times, eligibility and reasons come from the backend; the server validates every choice.
(() => {
  const get = (id) => document.getElementById(id);
  const status = window.appStatus;
  const terminal = status ? status.terminal : new Set(["ready", "failed", "cancelled", "error", "interrupted", "no_laps", "completed"]);
  const duration = (seconds) => status ? status.format.duration(seconds) : `${Math.round(seconds || 0)} s`;

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "text") node.textContent = value;
      else if (key === "className") node.className = value;
      else if (key.startsWith("data-") || key.startsWith("aria-") || ["type", "href", "name", "value", "for", "id"].includes(key)) node.setAttribute(key, value);
      else node[key] = value;
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  };

  async function request(method, url, payload, token) {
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
      throw Object.assign(new Error("Can’t reach the local app. Check that it is still running, then retry."), {network: true});
    }
    if (!response.ok) throw Object.assign(new Error(value && value.error ? value.error.message : "The request failed."), {status: response.status});
    return {data: value.data, status: response.status};
  }

  const lapList = (laps) => laps.length === 1 ? `lap ${laps[0]}` : `laps ${laps.slice(0, -1).join(", ")} and ${laps[laps.length - 1]}`;
  const describe = (reference, laps) => `Reference lap ${reference} · comparing ${lapList(laps)}`;
  // Every result opens in the telemetry workspace (the report with app controls around it).
  const workspaceUrl = (bundleId) => `/workspace/${encodeURIComponent(bundleId)}`;
  const sessionLink = (bundleId, text) => el("a", {href: workspaceUrl(bundleId), text});

  // -- Analysis index: recordings that have a first analysis -----------------------------------
  const picker = get("lap-picker");
  if (picker) {
    const list = get("lap-picker-list"), summary = get("lap-picker-summary");
    const retry = get("lap-picker-retry");
    async function loadRecordings() {
      picker.dataset.state = "loading";
      list.setAttribute("aria-busy", "true");
      retry.hidden = true;
      summary.textContent = "Loading analysed recordings…";
      try {
        const {data} = await request("GET", "/api/app/v1/captures");
        const analysed = data.captures.filter((item) => item.results.length && !item.archived);
        picker.dataset.state = analysed.length ? "ready" : "empty";
        summary.textContent = analysed.length
          ? `${analysed.length} analysed ${analysed.length === 1 ? "recording" : "recordings"}`
          : "Verify and analyse a Time Trial in Sessions to choose its laps here.";
        const order = (item) => Number(BigInt(item.created_unix_ns || "0") / 1000000n);
        analysed.sort((a, b) => order(b) - order(a));
        list.replaceChildren(...analysed.map((item) => {
          const name = item.display_name || item.basename;
          return el("li", {},
            el("h3", {}, el("span", {className: "recording-list__name", text: name}), item.track ? el("span", {className: "cell-note", text: item.track}) : null),
            el("ul", {className: "result-links", "aria-label": `Results for ${name}`}, ...item.results.map((result, index) => {
              // The same laps analysed by two versions are told apart by the version.
              const repeated = result.label && item.results.filter((other) => other.label === result.label).length > 1;
              const text = result.label || (item.results.length > 1 ? `Analysis ${index + 1}` : "Open analysis");
              return el("li", {}, sessionLink(result.bundle_id, repeated ? `${text} · algorithm ${result.algorithm_version}` : text));
            })),
            el("a", {className: "btn btn--small", href: `/analysis/${encodeURIComponent(item.id)}`, "aria-label": `Choose laps for ${name}`, text: "Choose laps"}));
        }));
      } catch (error) {
        picker.dataset.state = "error";
        summary.textContent = `Recordings unavailable. ${error.message}`;
        retry.hidden = false;
      } finally {
        list.setAttribute("aria-busy", "false");
      }
    }
    retry.addEventListener("click", loadRecordings);
    loadRecordings();
    return;
  }

  // -- Choosing laps for one recording ---------------------------------------------------------
  const root = get("lap-choice");
  const tokenMeta = document.querySelector('meta[name="csrf-token"]');
  if (!root || !tokenMeta) return;
  const token = tokenMeta.content;
  const captureId = root.dataset.capture;
  const form = get("lap-form"), rows = get("lap-rows"), summary = get("lap-choice-summary");
  const selectionLine = get("lap-selection"), runButton = get("lap-run"), defaultButton = get("lap-default");
  const message = get("lap-message"), errorLine = get("lap-error");
  const jobPanel = get("lap-job"), cancel = get("lap-cancel");
  let data = null, reference = null, compare = new Set(), job = null, pollTimer = null, reloadTimer = null;
  let sending = false, pending = null;

  const key = () => `${reference}:${[...compare].sort((a, b) => a - b).join(",")}`;
  const eligible = (number) => data && data.laps.some((lap) => lap.lap_number === number && lap.eligible);
  const sorted = () => [...compare].sort((a, b) => a - b);
  const matching = () => data && data.results.find((result) => result.reference_lap === reference
    && result.comparison_laps.join(",") === sorted().join(","));
  const ours = () => job && job.kind === "analyze" && job.capture_id === captureId;

  // URL state: ?reference=N&compare=a,b restores the selection on refresh and back/forward.
  function fromUrl() {
    const params = new URLSearchParams(location.search);
    if (!params.has("reference") && !params.has("compare")) return null;
    const number = (text) => /^[1-9][0-9]{0,2}$/.test(text) ? Number(text) : NaN;
    return {reference: number(params.get("reference") || ""),
      compare: (params.get("compare") || "").split(",").filter(Boolean).map(number)};
  }
  function toUrl(push) {
    const url = `${location.pathname}?reference=${reference}&compare=${sorted().join(",")}`;
    if (url === location.pathname + location.search) return;
    history[push ? "pushState" : "replaceState"](null, "", url);
  }
  // Explains a link whose laps can't be used, in the backend's own words, then falls back to the default.
  function problem(wanted) {
    const laps = new Map(data.laps.map((lap) => [lap.lap_number, lap]));
    const check = (number, role) => {
      if (!Number.isInteger(number)) return "The link’s lap numbers are not valid.";
      const lap = laps.get(number);
      if (!lap) return `Lap ${number} is not part of this recording.`;
      if (!lap.eligible) return `Lap ${number} can’t be ${role}: ${lap.explanation}.`;
      return null;
    };
    const first = check(wanted.reference, "the reference");
    if (first) return first;
    if (!wanted.compare.length) return "The link chooses no laps to compare.";
    for (const number of wanted.compare) {
      if (number === wanted.reference) return `Lap ${number} is the reference, so it can’t also be compared with itself.`;
      const found = check(number, "compared");
      if (found) return found;
    }
    if (new Set(wanted.compare).size !== wanted.compare.length) return "The link lists a lap more than once.";
    return null;
  }
  function applyUrl() {
    const wanted = fromUrl();
    const fallback = data.default || {reference_lap: null, comparison_laps: []};
    let note = "";
    if (wanted) {
      note = problem(wanted);
      if (!note) {
        reference = wanted.reference;
        compare = new Set(wanted.compare);
        return "";
      }
    }
    reference = fallback.reference_lap;
    compare = new Set(fallback.comparison_laps);
    return note ? `${note} Showing the default laps instead.` : "";
  }

  let renderedLaps;
  function renderRows() {
    if (renderedLaps !== data.laps) {
      renderedLaps = data.laps;
      rows.replaceChildren(...data.laps.map((lap) => {
        const number = lap.lap_number;
        const radio = el("input", {type: "radio", name: "reference", value: String(number),
          "aria-label": `Use lap ${number} as the reference`});
        const box = el("input", {type: "checkbox", name: "compare", value: String(number),
          "aria-label": `Compare lap ${number}`});
        radio.addEventListener("change", () => choose(number, null));
        box.addEventListener("change", () => choose(null, number));
        return el("tr", {"data-lap": String(number), "data-eligible": String(lap.eligible)},
          el("th", {scope: "row", text: `Lap ${number}`}),
          lap.lap_time ? el("td", {className: "num", text: lap.lap_time})
            : el("td", {className: "num"}, el("span", {className: "unknown", text: "No time"})),
          el("td", {className: "state-cell"},
            el("span", {className: "state-tag", "data-state": lap.eligible ? "verified" : "invalid", text: lap.eligible ? "Eligible" : "Excluded"}),
            lap.eligible ? null : el("span", {className: "state-cell__note", text: lap.explanation})),
          el("td", {className: "lap-table__pick"}, el("label", {}, radio)),
          el("td", {className: "lap-table__pick"}, el("label", {}, box)));
      }));
    }
    const locked = busy();
    for (const [index, row] of Array.from(rows.rows).entries()) {
      const lap = data.laps[index];
      const isReference = reference === lap.lap_number;
      const [radio, box] = row.querySelectorAll("input");
      radio.checked = isReference;
      radio.disabled = locked || !lap.eligible;
      box.checked = compare.has(lap.lap_number);
      box.disabled = radio.disabled || isReference;
      box.setAttribute("aria-label", isReference ? `Lap ${lap.lap_number} is the reference` : `Compare lap ${lap.lap_number}`);
      row.dataset.role = isReference ? "reference" : box.checked ? "comparison" : "";
    }
  }

  const busy = () => sending || Boolean(job) || Boolean(data && data.recovering);

  function render() {
    if (!data) return;
    renderRows();
    const valid = reference !== null && compare.size > 0;
    const existing = valid ? matching() : null;
    selectionLine.replaceChildren();
    if (!valid) {
      selectionLine.textContent = reference === null ? "Choose a reference lap." : "Choose at least one lap to compare with the reference.";
    } else {
      selectionLine.append(`${describe(reference, sorted())}. `);
      if (existing) selectionLine.append("Already analysed: ", sessionLink(existing.bundle_id, "Open this result"));
      else selectionLine.append("Not analysed yet.");
    }
    runButton.disabled = !valid || busy();
    runButton.textContent = existing ? "Show result" : "Run analysis";
    defaultButton.disabled = busy() || !data.default;
    const results = get("lap-results");
    get("lap-results-wrap").hidden = !data.results.length;
    results.replaceChildren(...data.results.map((result) => el("li", {"data-current": String(result === existing)},
      sessionLink(result.bundle_id, describe(result.reference_lap, result.comparison_laps)),
      result.default ? el("span", {className: "tag", text: "Default"}) : null)));
    renderJob();
  }

  function renderJob() {
    jobPanel.hidden = !job && !(data && data.recovering);
    if (!job) {
      if (data && data.recovering) {
        get("lap-job-plate").textContent = "Recovering";
        get("lap-job-title").textContent = "Recovering after a restart";
        get("lap-job-meta").textContent = "Waiting for the previous analysis to stop. Nothing new can start until it has.";
        cancel.hidden = true;
      }
      return;
    }
    const mine = ours();
    const verb = job.state === "stopping" ? "Cancelling" : job.state === "finishing" ? "Finishing" : job.kind === "verify" ? "Verifying" : "Analysing";
    get("lap-job-plate").textContent = job.kind === "verify" ? "Verify" : job.kind.startsWith("demo") ? "Demo" : "Analyse";
    get("lap-job-title").textContent = mine && job.reference_lap
      ? `${verb}: ${describe(job.reference_lap, job.comparison_laps)}`
      : mine ? `${verb} this recording`
      : job.kind === "demo" || job.kind === "demo-reset" ? `${job.kind === "demo" ? "Building" : "Removing"} the synthetic demo. Choosing laps waits until it finishes.`
      : `${verb} another recording. Choosing laps waits until it finishes.`;
    // Truthful stage and elapsed time only: the engine reports no percentage.
    get("lap-job-meta").textContent = [job.stage || "Working", duration(job.elapsed_seconds)].filter(Boolean).join(" · ");
    cancel.hidden = !mine;
    cancel.textContent = job.state === "finishing" ? "Finishing…" : "Cancel analysis";
    cancel.disabled = job.state === "stopping" || job.state === "finishing";
  }

  function announce(done) {
    message.replaceChildren(done.message || "");
    if (done.state === "ready" && done.bundle_id) message.append(" ", sessionLink(done.bundle_id, "Open analysis"));
  }

  function choose(newReference, toggled) {
    if (busy()) return;
    if (newReference !== null) {
      reference = newReference;
      compare.delete(newReference);
    }
    if (toggled !== null) {
      if (compare.has(toggled)) compare.delete(toggled);
      else compare.add(toggled);
    }
    message.textContent = "";
    errorLine.textContent = "";
    toUrl(true);
    render();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (job) pollTimer = setTimeout(poll, 1000);
  }
  async function poll() {
    if (!job) return;
    try {
      const {data: value} = await request("GET", `/api/app/v1/jobs/${job.id}`);
      const mine = ours();
      job = value.job;
      if (terminal.has(job.state)) {
        if (mine) announce(job);
        job = null;
        await load(false);
        return;
      }
      errorLine.textContent = "";
      render();
    } catch (error) {
      errorLine.textContent = `${error.message} The operation keeps running; status will update when the app answers.`;
    }
    schedulePoll();
  }

  async function load(first) {
    try {
      const {data: value} = await request("GET", `/api/app/v1/captures/${encodeURIComponent(captureId)}/laps`);
      data = value;
      const title = data.capture.display_name || data.capture.basename;
      get("lap-title").textContent = `Choose laps · ${title}`;
      document.title = `Choose laps · ${title} · F1 25 Telemetry`;
      const eligibleCount = data.laps.filter((lap) => lap.eligible).length;
      summary.textContent = `${data.laps.length} ${data.laps.length === 1 ? "lap" : "laps"} · ${eligibleCount} eligible`;
      root.dataset.state = "ready";
      form.hidden = false;
      if (first) {
        const note = applyUrl();
        if (note) errorLine.textContent = note;
        else if (!data.default) errorLine.textContent = "This recording has fewer than two eligible laps, so there is nothing to compare.";
        toUrl(false);
      }
      job = data.job && !terminal.has(data.job.state) ? data.job : null;
      clearTimeout(reloadTimer);
      // A replacement app stays Recovering until the previous worker has stopped.
      if (data.recovering) reloadTimer = setTimeout(() => load(false), 1000);
      render();
      schedulePoll();
    } catch (error) {
      if (data) { errorLine.textContent = error.message; return; }
      root.dataset.state = "error";
      summary.textContent = "Laps unavailable.";
      form.hidden = true;
      errorLine.textContent = "";
      message.replaceChildren(error.message, " ", el("a", {href: "/sessions", text: "Open Sessions"}));
    }
  }

  form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (busy() || reference === null || !compare.size) return;
    const existing = matching();
    if (existing) { location.href = workspaceUrl(existing.bundle_id); return; }
    // A retried click for the same selection reuses its request ID, so it never starts a second run.
    if (!pending || pending.key !== key()) pending = {key: key(), id: crypto.randomUUID().replaceAll("-", "")};
    sending = true;
    message.textContent = "";
    errorLine.textContent = "";
    render();
    try {
      const {data: value} = await request("POST", `/api/app/v1/captures/${encodeURIComponent(captureId)}/analyze`,
        {request_id: pending.id, reference_lap: reference, comparison_laps: sorted()}, token);
      pending = null;
      sending = false;
      if (value.result) {
        message.replaceChildren(`${value.result.message} `, sessionLink(value.result.bundle_id, "Open analysis"));
        await load(false);
        return;
      }
      job = terminal.has(value.job.state) ? null : value.job;
      if (!job) { announce(value.job); await load(false); return; }
      render();
      cancel.focus();
      schedulePoll();
    } catch (error) {
      if (!error.network) pending = null;
      sending = false;
      errorLine.textContent = error.message;
      render();
    }
  });

  defaultButton.addEventListener("click", () => {
    if (!data.default || busy()) return;
    reference = data.default.reference_lap;
    compare = new Set(data.default.comparison_laps);
    message.textContent = "";
    errorLine.textContent = "";
    toUrl(true);
    render();
  });

  cancel.addEventListener("click", async () => {
    if (!ours()) return;
    errorLine.textContent = "";
    try {
      const {data: value} = await request("POST", `/api/app/v1/jobs/${job.id}/stop`, {}, token);
      job = value.job;
      if (terminal.has(job.state)) { announce(job); job = null; await load(false); return; }
      render();
      schedulePoll();
    } catch (error) {
      errorLine.textContent = error.message;
    }
  });

  // Back/forward restore the selection held in the URL; nothing is sent to the server.
  window.addEventListener("popstate", () => {
    if (!data) return;
    const note = applyUrl();
    errorLine.textContent = note;
    message.textContent = "";
    render();
  });
  load(true);
})();
