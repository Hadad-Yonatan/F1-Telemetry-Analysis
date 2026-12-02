"use strict";
// Sessions page recording inventory: list, filter, rename, archive and background verification.
(() => {
  const root = document.getElementById("inventory");
  const tokenMeta = document.querySelector('meta[name="csrf-token"]');
  if (!root || !tokenMeta) return;
  const token = tokenMeta.content;
  const get = (id) => document.getElementById(id);
  const list = get("inventory-list"), summary = get("inventory-summary");
  const message = get("inventory-message"), errorLine = get("inventory-error");
  const filters = {search: get("inventory-search"), state: get("inventory-state"),
    track: get("inventory-track"), archived: get("inventory-archived")};
  const status = window.appStatus;
  const terminal = status ? status.terminal : new Set();
  const grouped = new Intl.NumberFormat("en-US");
  const integrityLabels = {unverified: "Unverified", verifying: "Verifying", verified: "Verified",
    invalid: "Invalid", interrupted: "Interrupted", recording: "Recording"};
  const analysisLabels = {ready: "Analysis ready", unanalysed: "Unanalysed", failed: "Analysis failed"};
  let items = [], job = null, pollTimer = null, editing = null, loaded = false;

  const el = (tag, attrs = {}, ...children) => {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "text") node.textContent = value;
      else if (key === "className") node.className = value;
      else if (key.startsWith("data-") || key.startsWith("aria-") || key === "type" || key === "href" || key === "title") node.setAttribute(key, value);
      else node[key] = value;
    }
    for (const child of children) if (child !== null && child !== undefined) node.append(child);
    return node;
  };
  const bytes = (value) => status ? status.format.bytes(value) : `${value} B`;
  const nsToMs = (value) => {
    try { return Number(BigInt(value) / 1000000n); } catch (error) { return null; }
  };
  function clock(ns) {
    const ms = ns ? nsToMs(ns) : null;
    if (ms === null || !Number.isFinite(ms)) return null;
    const date = new Date(ms), pad = (n) => String(n).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }
  function duration(ns) {
    const ms = ns ? nsToMs(ns) : null;
    return ms === null || !status ? null : status.format.duration(ms / 1000);
  }
  const title = (item) => item.display_name || item.basename;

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
    if (!response.ok) throw Object.assign(new Error(value && value.error ? value.error.message : "The request failed."), {status: response.status});
    return value.data;
  }

  function matches(item) {
    const archived = filters.archived.value;
    if (archived === "active" && item.archived) return false;
    if (archived === "archived" && !item.archived) return false;
    const state = filters.state.value;
    if (state && item.integrity !== state && item.analysis !== state) return false;
    const track = filters.track.value;
    if (track === "unknown" && item.track) return false;
    if (track && track !== "unknown" && item.track !== track) return false;
    const query = filters.search.value.trim().toLocaleLowerCase();
    if (query && ![item.display_name, item.basename, item.track].some((text) => text && text.toLocaleLowerCase().includes(query))) return false;
    return true;
  }
  const filtering = () => Boolean(filters.search.value.trim() || filters.state.value || filters.track.value || filters.archived.value !== "active");

  function updateTracks() {
    const current = filters.track.value;
    const names = [...new Set(items.map((item) => item.track).filter(Boolean))].sort();
    for (const option of [...filters.track.options].slice(2)) option.remove();
    for (const name of names) filters.track.append(el("option", {value: name, text: name}));
    filters.track.value = [...filters.track.options].some((option) => option.value === current) ? current : "";
  }

  function stateCell(item) {
    const cell = el("td", {className: "state-cell"},
      el("span", {className: "state-tag", "data-state": item.integrity, text: integrityLabels[item.integrity] || "Unknown"}));
    if (item.problem) cell.append(el("span", {className: "state-cell__note", text: item.problem}));
    else if (item.changed_since_verification) cell.append(el("span", {className: "state-cell__note", text: "Changed since last check"}));
    if (item.recording_interrupted && item.integrity !== "interrupted") cell.append(el("span", {className: "state-cell__note", text: "Recording was interrupted"}));
    return cell;
  }

  function analysisCell(item) {
    const cell = el("td");
    if (item.results.length) {
      const links = el("ul", {className: "result-links"});
      item.results.forEach((result, index) => links.append(el("li", {},
        el("a", {href: `/sessions/${encodeURIComponent(result.bundle_id)}`,
          text: item.results.length === 1 ? "Open analysis" : `Analysis ${index + 1}`,
          title: `Algorithm ${result.algorithm_version}`}))));
      cell.append(links);
    } else if (item.analysis) {
      cell.append(el("span", {className: "state-tag", "data-state": item.analysis, text: analysisLabels[item.analysis]}));
    } else {
      const text = {verified: "Library unavailable", invalid: "Not analysable", recording: "Still recording"}[item.integrity] || "Verify first";
      cell.append(el("span", {className: "unknown", text, title: "Analysis results are matched by the verified file digest."}));
    }
    return cell;
  }

  function nameCell(item) {
    const head = el("th", {scope: "row", className: "name-cell"});
    if (editing === item.id) {
      const input = el("input", {type: "text", value: item.display_name || "", maxLength: 120, id: `rename-${item.id}`,
        "aria-label": `Display name for ${item.basename}`, placeholder: item.basename});
      const form = el("form", {className: "rename-form"}, input,
        el("button", {className: "btn btn--primary btn--small", type: "submit", text: "Save"}),
        el("button", {className: "btn btn--quiet btn--small", type: "button", text: "Cancel", onclick: () => { editing = null; render(); focusAction(item.id, "rename"); }}));
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        mutate(`/api/app/v1/captures/${item.id}/name`, {display_name: input.value}, `Renamed to “${input.value.trim() || item.basename}”.`, () => { editing = null; }, [item.id, "rename"]);
      });
      input.addEventListener("keydown", (event) => { if (event.key === "Escape") { editing = null; render(); focusAction(item.id, "rename"); } });
      head.append(form);
      requestAnimationFrame(() => input.focus());
    } else {
      head.append(el("span", {className: "name-cell__title", text: title(item)}));
      if (item.display_name) head.append(el("span", {className: "name-cell__file mono", text: item.basename}));
      if (item.archived) head.append(el("span", {className: "tag", text: "Archived"}));
    }
    return head;
  }

  function actionsCell(item) {
    const busy = Boolean(job);
    const cell = el("td", {className: "row-actions"});
    if (item.can_verify) {
      cell.append(el("button", {className: "btn btn--secondary btn--small", type: "button", disabled: busy, "data-action": "verify",
        "aria-label": `${item.integrity === "unverified" || item.integrity === "interrupted" ? "Verify" : "Verify again"} ${title(item)}`,
        text: item.integrity === "unverified" || item.integrity === "interrupted" ? "Verify" : "Verify again",
        onclick: () => verify(item)}));
    }
    cell.append(el("button", {className: "btn btn--quiet btn--small", type: "button", "data-action": "rename",
      "aria-label": `Rename ${title(item)}`, text: "Rename", onclick: () => { editing = item.id; render(); }}));
    cell.append(el("button", {className: "btn btn--quiet btn--small", type: "button", "data-action": "archive",
      "aria-label": `${item.archived ? "Unarchive" : "Archive"} ${title(item)}`, text: item.archived ? "Unarchive" : "Archive",
      onclick: () => mutate(`/api/app/v1/captures/${item.id}/archive`, {archived: !item.archived},
        `${item.archived ? "Unarchived" : "Archived"} “${title(item)}”.`, null, null)}));
    return cell;
  }

  function focusAction(id, action) {
    requestAnimationFrame(() => {
      const row = list.querySelector(`tr[data-id="${id}"]`);
      const target = row && row.querySelector(`[data-action="${action}"]`);
      if (target) target.focus();
    });
  }

  function render() {
    if (!loaded) return;
    // The running operation is authoritative between listings.
    const view = items.map((item) => job && job.capture_id === item.id && item.integrity !== "verifying"
      ? {...item, integrity: "verifying", can_verify: false} : item);
    const visible = view.filter(matches);
    const archivedCount = items.filter((item) => item.archived).length;
    const count = (n, word) => `${grouped.format(n)} ${word}${n === 1 ? "" : "s"}`;
    summary.textContent = filtering()
      ? `${count(visible.length, "recording")} of ${grouped.format(items.length)} ${visible.length === 1 ? "matches" : "match"} these filters.`
      : `${count(items.length - archivedCount, "recording")}${archivedCount ? ` · ${grouped.format(archivedCount)} archived` : ""}.`;
    list.replaceChildren();
    list.setAttribute("aria-busy", "false");
    root.dataset.state = items.length ? "ready" : "empty";
    if (!items.length) {
      list.append(el("div", {className: "empty"}, el("p", {text: "No recordings yet."}),
        el("p", {className: "empty__hint", text: "Recordings you save from Record, or .f1cap files placed in the recordings folder, appear here."}),
        el("a", {className: "btn btn--secondary", href: "/", text: "Go to Record"})));
      return;
    }
    if (!visible.length) {
      list.append(el("div", {className: "empty"}, el("p", {text: "No recordings match these filters."}),
        el("button", {className: "btn btn--secondary", type: "button", text: "Clear filters", onclick: clearFilters})));
      return;
    }
    const head = el("thead", {}, el("tr", {}, ...["Recording", "Recorded", "Duration", "Track", "Session", "State", "Analysis", "Actions"]
      .map((label) => el("th", {scope: "col", text: label}))));
    const body = el("tbody");
    for (const item of visible) {
      const unknown = (value) => value ? document.createTextNode(value) : el("span", {className: "unknown", text: "Unknown"});
      body.append(el("tr", {"data-id": item.id, "data-integrity": item.integrity},
        nameCell(item),
        el("td", {className: "mono"}, unknown(clock(item.created_unix_ns))),
        el("td", {className: "num"}, unknown(duration(item.observed_duration_ns))),
        el("td", {}, unknown(item.track)),
        el("td", {}, unknown(item.session)),
        stateCell(item), analysisCell(item), actionsCell(item)));
    }
    list.append(el("div", {className: "scroll table-wrap"}, el("table", {className: "data-table inventory-table"}, head, body)));
  }

  function renderJob() {
    const panel = get("inventory-job");
    panel.hidden = !job;
    if (!job) return;
    const item = items.find((entry) => entry.id === job.capture_id);
    get("inventory-job-title").textContent = `${job.state === "stopping" ? "Cancelling" : "Verifying"} ${item ? title(item) : job.basename}`;
    const parts = [job.stage || "Working", status ? status.format.duration(job.elapsed_seconds) : ""];
    parts.push(`${grouped.format(job.records_read || 0)} records`);
    if (typeof job.source_size_bytes === "number") parts.push(`${bytes(job.bytes_read || 0)} of ${bytes(job.source_size_bytes)} read`);
    get("inventory-job-meta").textContent = parts.filter(Boolean).join(" · ");
    get("inventory-cancel").disabled = job.state === "stopping";
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (job) pollTimer = setTimeout(pollJob, 1000);
  }
  async function pollJob() {
    if (!job) return;
    try {
      const data = await request("GET", `/api/app/v1/jobs/${job.id}`);
      job = data.job;
      if (terminal.has(job.state)) {
        message.textContent = job.message;
        job = null;
        await load();
      }
      renderJob();
      render();
    } catch (error) {
      errorLine.textContent = `${error.message} Verification keeps running; status will update when the app answers.`;
    }
    schedulePoll();
  }

  async function load() {
    try {
      const data = await request("GET", "/api/app/v1/captures");
      items = data.captures;
      if (data.job && !job) { job = data.job; schedulePoll(); }
      loaded = true;
      errorLine.textContent = "";
      updateTracks();
      renderJob();
      render();
    } catch (error) {
      if (!loaded) {
        root.dataset.state = "error";
        summary.textContent = "Recordings unavailable.";
        list.setAttribute("aria-busy", "false");
        list.replaceChildren(el("div", {className: "empty"}, el("p", {text: "Couldn’t load recordings."}),
          el("p", {className: "empty__hint", text: error.message}),
          el("button", {className: "btn btn--secondary", type: "button", text: "Try again", onclick: load})));
      } else {
        errorLine.textContent = error.message;
      }
    }
  }

  async function mutate(url, payload, done, after, focus) {
    errorLine.textContent = "";
    try {
      await request("POST", url, payload);
      if (after) after();
      message.textContent = done;
      await load();
      if (focus) focusAction(...focus);
    } catch (error) {
      errorLine.textContent = error.message;
    }
  }

  async function verify(item) {
    errorLine.textContent = "";
    message.textContent = "";
    try {
      const data = await request("POST", `/api/app/v1/captures/${item.id}/verify`,
        {request_id: crypto.randomUUID().replaceAll("-", "")});
      job = terminal.has(data.job.state) ? null : data.job;
      if (!job) message.textContent = data.job.message;
      renderJob();
      render();
      if (job) { get("inventory-cancel").focus(); schedulePoll(); } else await load();
    } catch (error) {
      errorLine.textContent = error.message;
    }
  }

  get("inventory-cancel").addEventListener("click", async () => {
    if (!job) return;
    errorLine.textContent = "";
    try {
      const data = await request("POST", `/api/app/v1/jobs/${job.id}/stop`, {});
      job = data.job;
      if (terminal.has(job.state)) { message.textContent = job.message; job = null; await load(); }
      renderJob();
      render();
      schedulePoll();
    } catch (error) {
      errorLine.textContent = error.message;
    }
  });

  function clearFilters() {
    get("inventory-filters").reset();
  }
  get("inventory-filters").addEventListener("submit", (event) => event.preventDefault());
  get("inventory-filters").addEventListener("reset", () => setTimeout(render));
  for (const control of Object.values(filters)) control.addEventListener(control.tagName === "INPUT" ? "input" : "change", render);
  get("inventory-refresh").addEventListener("click", () => { message.textContent = ""; load(); });
  load();
})();
