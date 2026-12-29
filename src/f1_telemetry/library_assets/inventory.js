"use strict";
// Sessions page recording inventory: list, filter, rename, archive, background verification and analysis.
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
  const analysisLabels = {ready: "Analysis ready", unanalysed: "Unanalysed", failed: "Analysis failed",
    analysing: "Analysing", no_laps: "No comparable laps", interrupted: "Analysis interrupted",
    unsupported: "Not analysable"};
  const analysisNotes = {no_laps: "Needs two valid laps", interrupted: "The app stopped during analysis"};
  // Every operation that can be running while Sessions is open, in plain words.
  const jobCopy = {
    verify: {plate: "Verify", verb: "Verifying", cancel: "Cancel verification"},
    analyze: {plate: "Analyse", verb: "Analysing", cancel: "Cancel analysis"},
    rebuild_index: {plate: "Index", verb: "Rebuilding", subject: "the session index", cancel: "Cancel rebuild"},
    demo: {plate: "Demo", verb: "Building", subject: "the synthetic demo", cancel: "Cancel demo"},
    "demo-reset": {plate: "Demo", verb: "Removing", subject: "the synthetic demo data", cancel: null},
    other: {plate: "Busy", verb: "Running", subject: "another operation", cancel: null},
  };
  let items = [], job = null, chained = null, drawn = "", pollTimer = null, editing = null, draft = null, loaded = false, recovering = false, recoveryTimer = null;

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
    return stamp(ns ? nsToMs(ns) : null);
  }
  function stamp(ms) {
    if (ms === null || !Number.isFinite(ms)) return null;
    const date = new Date(ms), pad = (n) => String(n).padStart(2, "0");
    return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }
  function duration(ns) {
    const ms = ns ? nsToMs(ns) : null;
    return ms === null || !status ? null : status.format.duration(ms / 1000);
  }
  // Newest first: the recorded time once verified, until then when the app first saw the file.
  const order = (item) => item.created_unix_ns ? nsToMs(item.created_unix_ns) : (item.first_seen || 0) * 1000;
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
      // Several results of one recording are told apart by their stored laps (and algorithm when
      // the laps alone repeat), in visible link text rather than only a hover title.
      const labels = item.results.map((result) => result.label);
      item.results.forEach((result, index) => {
        let text = "Open analysis";
        if (item.results.length > 1) {
          text = result.label || `Analysis ${index + 1}`;
          if (result.label && labels.filter((label) => label === result.label).length > 1) text += ` · algorithm ${result.algorithm_version}`;
        }
        links.append(el("li", {}, el("a", {href: `/workspace/${encodeURIComponent(result.bundle_id)}`,
          text, title: `Algorithm ${result.algorithm_version}`})));
      });
      cell.append(links);
      if (item.integrity === "verified") {
        cell.append(el("a", {className: "result-links__choose", href: `/analysis/${encodeURIComponent(item.id)}`,
          "data-action": "choose-laps", text: "Choose laps", title: `Choose the reference and comparison laps for ${title(item)}`}));
      }
    } else if (item.analysis) {
      cell.className = "state-cell";
      cell.append(el("span", {className: "state-tag", "data-state": item.analysis, text: analysisLabels[item.analysis]}));
      const note = item.analysis_note || analysisNotes[item.analysis];
      if (note) cell.append(el("span", {className: "state-cell__note", text: note}));
    } else {
      const text = {verified: "Library unavailable", invalid: "Not analysable", recording: "Still recording"}[item.integrity] || "Verify first";
      cell.append(el("span", {className: "unknown", text, title: "Analysis results are matched by the verified file digest."}));
    }
    return cell;
  }

  function nameCell(item) {
    const head = el("th", {scope: "row", className: "name-cell"});
    if (editing === item.id) {
      const input = el("input", {type: "text", value: draft ?? item.display_name ?? "", maxLength: 120, id: `rename-${item.id}`,
        "aria-label": `Display name for ${item.basename}`, placeholder: item.basename});
      const form = el("form", {className: "rename-form"}, input,
        el("button", {className: "btn btn--primary btn--small", type: "submit", text: "Save"}),
        el("button", {className: "btn btn--quiet btn--small", type: "button", text: "Cancel", onclick: () => { stopEditing(); render(); focusAction(item.id, "rename"); }}));
      form.addEventListener("submit", (event) => {
        event.preventDefault();
        mutate(`/api/app/v1/captures/${item.id}/name`, {display_name: input.value}, `Renamed to “${input.value.trim() || item.basename}”.`, stopEditing, [item.id, "rename"]);
      });
      input.addEventListener("keydown", (event) => { if (event.key === "Escape") { stopEditing(); render(); focusAction(item.id, "rename"); } });
      input.addEventListener("input", () => { draft = input.value; });
      head.append(form);
    } else {
      head.append(el("span", {className: "name-cell__title", text: title(item)}));
      if (item.display_name) head.append(el("span", {className: "name-cell__file", text: item.basename}));
      if (item.archived) head.append(el("span", {className: "tag", text: "Archived"}));
    }
    return head;
  }

  // One next step per recording; everything else waits behind "More".
  function actionsCell(item) {
    const busy = Boolean(job) || recovering;
    const fresh = item.integrity === "unverified" || item.integrity === "interrupted";
    const cell = el("td", {className: "row-actions"}), set = el("div", {className: "row-actions__set"});
    const button = (action, text, onclick, primary) => el("button", {type: "button", "data-action": action, text, onclick,
      className: `btn btn--small ${primary ? "btn--primary" : "btn--quiet"}`, "aria-label": `${text} ${title(item)}`});
    const lock = (node) => { node.disabled = busy; return node; };
    if (item.can_analyse) {
      const again = item.analysis === "failed" || item.analysis === "interrupted";
      set.append(lock(button("analyse", again ? "Analyse again" : "Analyse", () => begin(item, "analyze"), true)));
    } else if (item.can_verify && fresh) {
      set.append(lock(button("verify-analyse", "Verify and analyse", () => begin(item, "verify", true), true)));
    }
    const menu = el("div", {className: "row-more__menu"});
    if (item.can_verify) menu.append(lock(button("verify", fresh ? "Verify only" : "Verify again", () => begin(item, "verify"))));
    menu.append(button("rename", "Rename", () => { editing = item.id; draft = null; render(); get(`rename-${item.id}`).focus(); }),
      button("archive", item.archived ? "Unarchive" : "Archive", () => mutate(`/api/app/v1/captures/${item.id}/archive`,
        {archived: !item.archived}, `${item.archived ? "Unarchived" : "Archived"} “${title(item)}”.`, null, null)));
    const more = el("details", {className: "row-more", "data-row": item.id},
      el("summary", {"aria-label": `More actions for ${title(item)}`, "data-action": "more", text: "More"}), menu);
    set.append(more);
    cell.append(set);
    return cell;
  }

  function stopEditing() { editing = null; draft = null; }

  // A rebuilt list puts the reader back where they were: same control, same caret, same open menu.
  function keepPlace() {
    const active = list.contains(document.activeElement) ? document.activeElement : null;
    const row = active && active.closest("tr[data-id]"), open = list.querySelector(".row-more[open]");
    const id = row && row.dataset.id, action = active && active.dataset.action, openId = open && open.dataset.row;
    const caret = active && active.id.startsWith("rename-") ? [active.id, active.selectionStart, active.selectionEnd] : null;
    return () => {
      const menu = openId && list.querySelector(`.row-more[data-row="${openId}"]`);
      if (menu) menu.open = true;
      const input = caret && get(caret[0]);
      if (input) { input.focus({preventScroll: true}); input.setSelectionRange(caret[1], caret[2]); }
      else if (id && action) focusNow(id, action);
    };
  }

  function focusNow(id, action) {
    const row = list.querySelector(`tr[data-id="${id}"]`);
    let target = row && row.querySelector(`[data-action="${action}"]`);
    // The action sits in a closed menu: return to the control that opens it.
    if (action !== "more" && target && target.closest("details:not([open])")) target = row.querySelector('[data-action="more"]');
    if (target) target.focus({preventScroll: true});
  }
  const focusAction = (id, action) => requestAnimationFrame(() => focusNow(id, action));

  function render() {
    if (!loaded) return;
    // The running operation is authoritative between listings.
    const view = items.map((item) => {
      if (!job || job.capture_id !== item.id) return item;
      if (job.kind === "analyze") return {...item, analysis: "analysing", analysis_note: null, can_analyse: false, can_verify: false};
      if (job.kind !== "verify" || item.integrity === "verifying") return item;
      return {...item, integrity: "verifying", can_verify: false, can_analyse: false};
    });
    const visible = view.filter(matches).sort((a, b) => order(b) - order(a));
    // Polling must not rebuild an unchanged list: that would drop focus, open menus and a half-typed name.
    const next = JSON.stringify([visible, items.length, editing, Boolean(job), recovering, filtering()]);
    const unchanged = next === drawn;
    drawn = next;
    const archivedCount = items.filter((item) => item.archived).length;
    const count = (n, word) => `${grouped.format(n)} ${word}${n === 1 ? "" : "s"}`;
    summary.textContent = filtering()
      ? `${count(visible.length, "recording")} of ${grouped.format(items.length)} ${visible.length === 1 ? "matches" : "match"} these filters.`
      : `${count(items.length - archivedCount, "recording")}${archivedCount ? ` · ${grouped.format(archivedCount)} archived` : ""}.`;
    const filterCount = get("inventory-filter-count");
    const extraFilters = Number(Boolean(filters.state.value)) + Number(Boolean(filters.track.value)) + Number(filters.archived.value !== "active");
    filterCount.hidden = !extraFilters;
    filterCount.textContent = `${extraFilters} active`;
    if (unchanged) return;
    const restore = keepPlace();
    list.replaceChildren();
    list.setAttribute("aria-busy", "false");
    root.dataset.state = items.length ? "ready" : "empty";
    if (!items.length) {
      list.append(el("div", {className: "empty"}, el("p", {text: "No recordings yet."}),
        el("p", {className: "empty__hint", text: "Recordings you save from Record, or .f1cap files placed in the recordings folder, appear here."}),
        el("a", {className: "btn", href: "/", text: "Go to Record"})));
      return;
    }
    if (!visible.length) {
      list.append(el("div", {className: "empty"}, el("p", {text: "No recordings match these filters."}),
        el("button", {className: "btn", type: "button", text: "Clear filters", onclick: clearFilters})));
      return;
    }
    const labels = ["Recording", "Track", "Recorded", "State", "Analysis", "Actions"];
    const head = el("thead", {}, el("tr", {}, ...labels.map((label) => el("th", {scope: "col", text: label}))));
    const body = el("tbody");
    const note = (text) => text ? el("span", {className: "cell-note", text}) : null;
    for (const item of visible) {
      const unknown = (value) => value ? document.createTextNode(value) : el("span", {className: "unknown", text: "Unknown"});
      const recorded = clock(item.created_unix_ns), length = duration(item.observed_duration_ns);
      const seen = recorded || !item.first_seen ? null : stamp(item.first_seen * 1000);
      body.append(el("tr", {"data-id": item.id, "data-integrity": item.integrity},
        nameCell(item),
        el("td", {}, el("span", {"data-track": ""}, unknown(item.track)), note(item.session)),
        el("td", {}, unknown(recorded), note(length ? `${length} long` : seen ? `Added ${seen}` : null)),
        stateCell(item), analysisCell(item), actionsCell(item)));
    }
    // Narrow screens stack each row; every value keeps its column name.
    for (const row of body.rows) Array.from(row.cells).forEach((cell, index) => { if (index) cell.dataset.label = labels[index]; });
    list.append(el("div", {className: "table-wrap table-wrap--menus"}, el("table", {className: "inventory-table stack-table"}, head, body)));
    restore();
  }

  function renderJob() {
    const panel = get("inventory-job"), cancel = get("inventory-cancel");
    panel.hidden = !job && !recovering;
    panel.dataset.kind = job ? job.kind : "recovering";
    if (!job) {
      if (!recovering) return;
      get("inventory-job-plate").textContent = "Recovering";
      get("inventory-job-title").textContent = "Recovering after a restart";
      get("inventory-job-meta").textContent = "Waiting for the previous analysis to stop. Nothing new can start until it has.";
      cancel.hidden = true;
      return;
    }
    const item = items.find((entry) => entry.id === job.capture_id);
    const copy = jobCopy[job.kind] || jobCopy.other;
    const verb = job.state === "stopping" ? "Cancelling" : job.state === "finishing" ? "Finishing" : copy.verb;
    get("inventory-job-plate").textContent = copy.plate;
    get("inventory-job-title").textContent = copy.subject
      ? `${verb} ${copy.subject}` : `${verb} ${item ? title(item) : job.basename || "a recording"}`;
    // Truthful stage and elapsed time only: the engine reports no percentage.
    const parts = [job.stage || "Working", status ? status.format.duration(job.elapsed_seconds) : ""];
    if (job.kind === "verify") {
      parts.push(`${grouped.format(job.records_read || 0)} records`);
      if (typeof job.source_size_bytes === "number") parts.push(`${bytes(job.bytes_read || 0)} of ${bytes(job.source_size_bytes)} read`);
      if (chained && chained === job.capture_id) parts.push("analysis starts next, keep this page open");
    } else if (job.kind === "rebuild_index" && typeof job.results_total === "number") {
      parts.push(`${grouped.format(job.results_checked || 0)} of ${grouped.format(job.results_total)} results checked`);
    }
    get("inventory-job-meta").textContent = parts.filter(Boolean).join(" · ");
    cancel.hidden = !copy.cancel;
    cancel.textContent = job.state === "finishing" ? "Finishing…" : job.state === "stopping" ? "Cancelling…" : copy.cancel || "";
    cancel.disabled = job.state === "stopping" || job.state === "finishing";
  }

  function announce(done) {
    message.replaceChildren(done.message || "");
    if (done.kind === "analyze" && done.state === "ready" && done.bundle_id) {
      message.append(" ", el("a", {href: `/workspace/${encodeURIComponent(done.bundle_id)}`, text: "Open analysis"}));
      refreshAnalysed();
    } else if (done.kind === "rebuild_index") {
      refreshAnalysed();
    } else if (done.kind === "demo" && done.state === "completed") {
      message.append(" ", el("a", {href: "/demo/workspace", text: "Open demo workspace"}));
    }
  }

  // The analysed-sessions list is server-rendered; after a new result or an index rebuild,
  // fetch this same page (same filters and page) and swap in its list and count.
  async function refreshAnalysed() {
    const results = get("analysed-results"), count = get("analysed-count");
    if (!results) return;
    results.setAttribute("aria-busy", "true");
    try {
      const response = await fetch(window.location.pathname + window.location.search,
        {headers: {Accept: "text/html"}, credentials: "same-origin", cache: "no-store"});
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const fresh = new DOMParser().parseFromString(await response.text(), "text/html");
      const freshResults = fresh.getElementById("analysed-results"), freshCount = fresh.getElementById("analysed-count");
      if (!freshResults) throw new Error("No list in the page");
      results.replaceChildren(...Array.from(freshResults.childNodes, (node) => document.importNode(node, true)));
      if (count && freshCount) count.textContent = freshCount.textContent;
      const stale = get("analysed-stale");
      if (stale) stale.remove();
    } catch (error) {
      // Say the list is out of date rather than show a stale count as current.
      if (!get("analysed-stale")) {
        get("analysed-heading").after(el("p", {className: "notice", id: "analysed-stale"},
          "This list may be out of date. ", el("a", {href: window.location.pathname + window.location.search, text: "Reload this list"})));
      }
    } finally {
      results.setAttribute("aria-busy", "false");
    }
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
        const done = job, onCancel = document.activeElement === get("inventory-cancel");
        announce(done);
        job = null;
        await load();
        if (await analyseNext(done, onCancel)) return;
      }
      renderJob();
      render();
    } catch (error) {
      errorLine.textContent = `${error.message} The operation keeps running; status will update when the app answers.`;
    }
    schedulePoll();
  }

  async function load() {
    try {
      const data = await request("GET", "/api/app/v1/captures");
      items = data.captures;
      if (data.job && !job) { job = data.job; schedulePoll(); }
      recovering = Boolean(data.recovering);
      clearTimeout(recoveryTimer);
      // A replacement app stays Recovering until the previous worker has stopped.
      if (recovering) recoveryTimer = setTimeout(load, 1000);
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
          el("button", {className: "btn", type: "button", text: "Try again", onclick: load})));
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

  // "Verify and analyse": the second step starts only if verification found an analysable Time Trial.
  async function analyseNext(done, takeFocus = false) {
    const wanted = chained;
    chained = null;
    if (!wanted || done.kind !== "verify" || done.state !== "completed" || done.capture_id !== wanted) return false;
    const item = items.find((entry) => entry.id === wanted);
    if (item && item.integrity !== "verified" && !job) return false; // the row says why
    if (job || !item || !item.can_analyse) {
      message.append(" Analysis did not start.", job ? " Another operation is running; choose Analyse when it ends." : "");
      return false;
    }
    await begin(item, "analyze", false, takeFocus);
    return true;
  }

  async function begin(item, action, thenAnalyse = false, takeFocus = true) {
    chained = thenAnalyse ? item.id : null;
    const pressed = document.activeElement;
    errorLine.textContent = "";
    message.textContent = "";
    try {
      const data = await request("POST", `/api/app/v1/captures/${item.id}/${action}`,
        {request_id: crypto.randomUUID().replaceAll("-", "")});
      job = terminal.has(data.job.state) ? null : data.job;
      if (!job) announce(data.job);
      // Only a press moves focus here, and only if the reader has not moved on while the app answered:
      // an unprompted jump would let the next key cancel the work.
      const stayed = document.activeElement === pressed || document.activeElement === document.body;
      renderJob();
      render();
      if (job) { if (takeFocus && stayed) get("inventory-cancel").focus(); schedulePoll(); return; }
      await load();
      await analyseNext(data.job);
    } catch (error) {
      chained = null;
      errorLine.textContent = error.message;
    }
  }

  get("inventory-cancel").addEventListener("click", async () => {
    const waiting = chained;
    chained = null;
    if (!job) {
      // Pressed between the two steps, while the list reloads.
      if (waiting) message.textContent = "Cancelled before analysis started. The recording stays verified.";
      return;
    }
    errorLine.textContent = "";
    try {
      const data = await request("POST", `/api/app/v1/jobs/${job.id}/stop`, {});
      job = data.job;
      if (terminal.has(job.state)) { announce(job); job = null; await load(); }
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
  // Row menus behave like menus: one open at a time, closed by Escape or a press elsewhere.
  const closeMenus = (except) => { for (const menu of list.querySelectorAll(".row-more[open]")) if (menu !== except) menu.open = false; };
  document.addEventListener("click", (event) => closeMenus(event.target.closest(".row-more")));
  list.addEventListener("keydown", (event) => {
    const menu = event.key === "Escape" && event.target.closest(".row-more[open]");
    if (menu) { menu.open = false; menu.querySelector("summary").focus(); }
  });
  get("inventory-refresh").addEventListener("click", () => { message.textContent = ""; load(); });
  load();
})();
