"use strict";
// The analysis view: one compared lap against the reference, drawn from the saved result's own traces.
// The zoomed stretch lives in the URL (#m=start-end), so it survives switching laps and reloading.
(() => {
  for (const menu of document.querySelectorAll(".menu")) {
    document.addEventListener("click", (event) => { if (!menu.contains(event.target)) menu.open = false; });
    menu.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && menu.open) { menu.open = false; menu.querySelector("summary").focus(); }
    });
  }
  const root = document.getElementById("analysis");
  if (!root) return;
  const body = document.getElementById("charts"), fullLap = document.getElementById("full-lap");
  const losses = [...root.querySelectorAll(".loss")];
  const NS = "http://www.w3.org/2000/svg", LEFT = 40, MINIMUM_RANGE = 20;
  const signed = (value, digits, unit) => `${value < 0 ? "−" : "+"}${Math.abs(value).toFixed(digits)}${unit}`;
  const percent = (value) => `${Math.round(value * 100)}%`;
  const CHANNELS = [
    {key: "delta_s", name: "Time lost", height: 88, text: (value) => signed(value, 3, " s"), single: true},
    {key: "speed_kph", name: "Speed", height: 170, text: (value) => `${Math.round(value)}`, unit: " km/h", step: 100},
    {key: "throttle", name: "Throttle", height: 64, text: percent, range: [0, 1]},
    {key: "brake", name: "Brake", height: 64, text: percent, range: [0, 1]},
    {key: "gear", name: "Gear", height: 52, text: (value) => (value < 0 ? "R" : value === 0 ? "N" : String(value)), stepped: true},
  ];
  let data, distance, start, end, cursor = null, charts = [], map = null, slider, shown = null, width = 0;

  function svg(tag, attrs, parent) {
    const node = document.createElementNS(NS, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (parent) parent.append(node);
    return node;
  }
  function el(tag, className, text, parent) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    if (parent) parent.append(node);
    return node;
  }
  const last = () => distance[distance.length - 1];
  function indexAt(metres) {
    let low = 0, high = distance.length - 1;
    while (low < high) { const middle = (low + high) >> 1; if (distance[middle] < metres) low = middle + 1; else high = middle; }
    return low > 0 && metres - distance[low - 1] < distance[low] - metres ? low - 1 : low;
  }
  const plot = () => Math.max(1, width - LEFT);
  const x = (metres) => LEFT + (metres - start) / (end - start) * plot();
  const metresAt = (pixel) => Math.min(end, Math.max(start, start + (pixel - LEFT) / plot() * (end - start)));

  // At most four points per pixel column (first, lowest, highest, last), so no peak is ever dropped.
  function line(values, y, stepped) {
    const from = Math.max(0, indexAt(start) - 1), to = Math.min(distance.length - 1, indexAt(end) + 1);
    const size = Math.max(1, Math.floor((to - from) / plot()));
    let path = "", previous = null;
    const add = (index) => {
      const px = x(distance[index]).toFixed(1), py = y(values[index]).toFixed(1);
      path += previous === null ? `M${px} ${py}` : stepped ? `H${px}V${py}` : `L${px} ${py}`;
      previous = index;
    };
    for (let index = from; index <= to; index += size) {
      const stop = Math.min(to, index + size - 1);
      let low = index, high = index;
      for (let at = index; at <= stop; at += 1) { if (values[at] < values[low]) low = at; if (values[at] > values[high]) high = at; }
      for (const at of [...new Set([index, low, high, stop])].sort((a, b) => a - b)) add(at);
    }
    return path;
  }
  function bounds(channel) {
    if (channel.range) return channel.range;
    const from = indexAt(start), to = indexAt(end) + 1;
    let low = Infinity, high = -Infinity;
    for (const lap of channel.single ? [data.comparison] : [data.reference, data.comparison]) {
      for (let index = from; index < to; index += 1) { low = Math.min(low, lap[channel.key][index]); high = Math.max(high, lap[channel.key][index]); }
    }
    if (channel.single) { low = Math.min(low, 0); high = Math.max(high, 0); }
    if (high - low < 1e-6) high = low + 1;
    const room = (high - low) * 0.06;
    return [low - room, high + room];
  }

  function build() {
    body.replaceChildren();
    slider = el("div", "charts__plots", "", body);
    slider.tabIndex = 0;
    slider.setAttribute("role", "slider");
    slider.setAttribute("aria-label", "Position on the lap");
    slider.setAttribute("aria-describedby", "charts-help");
    charts = CHANNELS.map((channel) => {
      const row = el("div", "chart", "", slider);
      row.dataset.channel = channel.key;
      const head = el("div", "chart__head", "", row);
      el("span", "chart__name", channel.name, head);
      const reading = el("span", "chart__reading", "", head);
      const canvas = svg("svg", {height: channel.height, "aria-hidden": "true"}, row);
      return {channel, reading, canvas};
    });
    const axis = svg("svg", {class: "axis", height: 20, "aria-hidden": "true"}, slider);
    charts.axis = axis;
    const help = el("p", "note", "Drag across a chart to zoom. Arrow keys move along the lap, Escape shows the full lap.", body);
    help.id = "charts-help";
    if (data.line) buildMap();
  }

  function buildMap() {
    const holder = el("div", "map", "");
    map = svg("svg", {role: "img", "aria-label": "Track map"}, holder);
    root.querySelector(".losses").before(holder);
    root.classList.add("analysis--map");
  }
  function mapLine(from, to) {
    const lap = data.line;
    let path = "", open = false;
    for (let index = from; index <= to; index += 1) {
      const point = lap.points[index];
      if (!point) { open = false; continue; }
      path += `${open && !lap.break_before[index] ? "L" : "M"}${point[0]} ${point[1]}`;
      open = true;
    }
    return path;
  }
  // The whole track stays put; the stretch being looked at (or every loss) is marked on it.
  function drawMap() {
    if (!map) return;
    const points = data.line.points.filter(Boolean);
    map.replaceChildren();
    if (!points.length) return;
    const across = points.map((point) => point[0]), down = points.map((point) => point[1]);
    const left = Math.min(...across), top = Math.min(...down), wide = Math.max(...across) - left, tall = Math.max(...down) - top;
    const margin = Math.max(1, Math.max(wide, tall) * 0.05);
    map.setAttribute("viewBox", `${left - margin} ${top - margin} ${wide + 2 * margin} ${tall + 2 * margin}`);
    svg("path", {class: "line line--reference", d: mapLine(0, distance.length - 1)}, map);
    if (zoomed() && !shown) svg("path", {class: "line line--stretch", d: mapLine(indexAt(start), indexAt(end))}, map);
    for (const item of shown ? [shown] : zoomed() ? [] : losses) {
      svg("path", {class: "line line--loss", d: mapLine(indexAt(Number(item.dataset.start)), indexAt(Number(item.dataset.end)))}, map);
    }
    map.dot = svg("path", {class: "map__dot", d: ""}, map);
  }

  const zoomed = () => start > distance[0] || end < last();
  function draw() {
    width = Math.floor(slider.clientWidth);
    if (width < LEFT + 20) return;
    for (const chart of charts) {
      const {channel, canvas} = chart, [low, high] = bounds(channel);
      const y = (value) => channel.height - 3 - (value - low) / (high - low) * (channel.height - 6);
      canvas.replaceChildren();
      canvas.setAttribute("width", width);
      canvas.setAttribute("viewBox", `0 0 ${width} ${channel.height}`);
      for (const item of channel.single ? losses : shown ? [shown] : []) {
        const left = Math.max(LEFT, x(Number(item.dataset.start))), right = Math.min(width, x(Number(item.dataset.end)));
        if (right > left) svg("rect", {class: item === shown ? "band band--on" : "band", x: left, y: 0, width: right - left, height: channel.height}, canvas);
      }
      const ticks = channel.single ? [0] : channel.range ? [0, 1] : [];
      if (channel.step) for (let tick = Math.ceil(low / channel.step) * channel.step; tick <= high; tick += channel.step) ticks.push(tick);
      for (const tick of ticks) {
        svg("line", {class: "grid", x1: LEFT, x2: width, y1: y(tick), y2: y(tick)}, canvas);
        svg("text", {class: "tick", x: LEFT - 6, y: Math.min(channel.height - 2, Math.max(10, y(tick) + 4)), "text-anchor": "end"}, canvas)
          .textContent = channel.range ? percent(tick) : String(tick);
      }
      const inside = svg("svg", {x: LEFT, width: plot(), height: channel.height, viewBox: `${LEFT} 0 ${plot()} ${channel.height}`}, canvas);
      if (!channel.single) svg("path", {class: "line line--reference", d: line(data.reference[channel.key], y, channel.stepped)}, inside);
      svg("path", {class: "line line--lap", d: line(data.comparison[channel.key], y, channel.stepped)}, inside);
      chart.selection = svg("rect", {class: "selection", y: 0, width: 0, height: channel.height}, canvas);
      chart.cursor = svg("line", {class: "cursor", y1: 0, y2: channel.height}, canvas);
    }
    drawAxis();
    drawMap();
    drawCursor();
    fullLap.hidden = !zoomed();
  }
  // Corner numbers where the track is known, metres otherwise; labels that would collide are left out.
  function drawAxis() {
    const axis = charts.axis;
    axis.replaceChildren();
    axis.setAttribute("width", width);
    axis.setAttribute("viewBox", `0 0 ${width} 20`);
    let marks = data.turns.map((turn) => [turn.apex_m, `T${turn.number}`]);
    if (!marks.length) {
      const step = [10, 20, 50, 100, 200, 500, 1000, 2000].find((size) => (end - start) / size <= plot() / 80) || 5000;
      for (let at = Math.ceil(start / step) * step; at <= end; at += step) marks.push([at, `${at.toLocaleString("en-US")} m`]);
    }
    let free = LEFT;
    for (const [at, label] of marks) {
      if (at < start || at > end) continue;
      const half = label.length * 3.8, centre = Math.min(width - half, Math.max(LEFT + half, x(at)));
      if (centre - half < free) continue;
      svg("text", {class: "tick", x: centre, y: 14, "text-anchor": "middle"}, axis).textContent = label;
      free = centre + half + 8;
    }
  }
  function drawCursor() {
    const index = cursor ?? indexAt(start);
    const at = distance[index];
    for (const {channel, reading, cursor: mark} of charts) {
      if (mark) { mark.setAttribute("x1", x(at)); mark.setAttribute("x2", x(at)); mark.style.display = cursor === null ? "none" : ""; }
      reading.replaceChildren();
      if (cursor === null) continue;
      if (!channel.single) el("span", "reading--reference", channel.text(data.reference[channel.key][index]), reading);
      el("span", "reading--lap", channel.text(data.comparison[channel.key][index]) + (channel.unit || ""), reading);
    }
    if (map && map.dot) {
      const point = cursor === null ? null : data.line.points[index];
      map.dot.setAttribute("d", point ? `M${point[0]} ${point[1]}h0` : "");
    }
    slider.setAttribute("aria-valuemin", Math.round(start));
    slider.setAttribute("aria-valuemax", Math.round(end));
    slider.setAttribute("aria-valuenow", Math.round(at));
    slider.setAttribute("aria-valuetext", `${Math.round(at)} metres, time lost ${signed(data.comparison.delta_s[index], 3, " seconds")}, `
      + `speed ${Math.round(data.comparison.speed_kph[index])} against ${Math.round(data.reference.speed_kph[index])} km/h`);
  }

  function zoom(from, to, item = null) {
    start = Math.max(distance[0], from);
    end = Math.min(last(), to);
    if (end - start < MINIMUM_RANGE) { start = Math.max(distance[0], end - MINIMUM_RANGE); end = Math.min(last(), start + MINIMUM_RANGE); }
    if (cursor !== null && (distance[cursor] < start || distance[cursor] > end)) cursor = null;
    shown = item;
    if (!item) for (const other of losses) other.open = false;
    const hash = zoomed() ? `#m=${Math.round(start)}-${Math.round(end)}` : "";
    history.replaceState(null, "", location.pathname + location.search + hash);
    for (const link of document.querySelectorAll("#workspace-laps a")) link.hash = hash;
    draw();
  }
  const showAll = () => zoom(distance[0], last());

  function listen() {
    for (const item of losses) item.addEventListener("toggle", () => {
      if (item.open) {
        const from = Number(item.dataset.start), to = Number(item.dataset.end), room = Math.max(60, (to - from) * 0.6);
        zoom(from - room, to + room, item);
        // Stacked screens: bring the charts to the reader. Side by side they are already in sight.
        const box = body.getBoundingClientRect();
        if (box.top > innerHeight * 0.75) root.querySelector(".charts").scrollIntoView({block: "start"});
      } else if (shown === item) showAll();
    });
    fullLap.addEventListener("click", () => { showAll(); slider.focus({preventScroll: true}); });
    let pressed = null;
    const pixel = (event) => event.clientX - slider.getBoundingClientRect().left;
    const select = (from, to) => { for (const {selection} of charts) {
      selection.setAttribute("x", Math.max(LEFT, Math.min(from, to)));
      selection.setAttribute("width", Math.max(0, Math.max(from, to) - Math.max(LEFT, Math.min(from, to))));
    } };
    slider.addEventListener("pointerdown", (event) => { if (event.button === 0) pressed = {x: pixel(event), id: event.pointerId}; });
    slider.addEventListener("pointermove", (event) => {
      cursor = indexAt(metresAt(pixel(event)));
      drawCursor();
      if (!pressed || Math.abs(pixel(event) - pressed.x) < 6) return;
      if (!slider.hasPointerCapture(pressed.id)) slider.setPointerCapture(pressed.id);
      pressed.dragged = true;
      select(pressed.x, pixel(event));
    });
    slider.addEventListener("pointerup", (event) => {
      const from = pressed;
      pressed = null;
      if (!from) return;
      cursor = indexAt(metresAt(pixel(event)));
      if (from.dragged) zoom(...[metresAt(from.x), metresAt(pixel(event))].sort((a, b) => a - b));
      else drawCursor();
    });
    slider.addEventListener("pointercancel", () => { pressed = null; select(0, 0); });
    slider.addEventListener("pointerleave", (event) => { if (!pressed && event.pointerType === "mouse") { cursor = null; drawCursor(); } });
    slider.addEventListener("keydown", (event) => {
      const step = (event.shiftKey ? 50 : 5) * ({ArrowRight: 1, ArrowUp: 1, ArrowLeft: -1, ArrowDown: -1}[event.key] || 0);
      if (event.key === "Escape") showAll();
      else if (event.key === "Home") cursor = indexAt(start);
      else if (event.key === "End") cursor = indexAt(end);
      else if (step) cursor = indexAt(Math.min(end, Math.max(start, distance[cursor ?? indexAt(start)] + step)));
      else return;
      event.preventDefault();
      drawCursor();
    });
    new ResizeObserver(() => { if (Math.floor(slider.clientWidth) !== width) draw(); }).observe(slider);
  }

  async function load() {
    try {
      const response = await fetch(root.dataset.traces, {credentials: "same-origin"});
      const value = await response.json();
      if (!response.ok) throw new Error(value.error ? value.error.message : "The charts could not be loaded.");
      data = value.data;
    } catch (error) {
      body.setAttribute("aria-busy", "false");
      const status = document.getElementById("charts-status");
      status.textContent = `${error instanceof TypeError ? "Can’t reach the local app." : error.message} `;
      const again = el("button", "btn btn--small", "Try again", status);
      again.type = "button";
      again.addEventListener("click", () => { status.textContent = "Loading charts…"; load(); });
      return;
    }
    distance = data.distance_m;
    build();
    body.setAttribute("aria-busy", "false");
    listen();
    const wanted = /^#m=(\d+)-(\d+)$/.exec(location.hash);
    if (wanted && Number(wanted[1]) < Number(wanted[2])) zoom(Number(wanted[1]), Number(wanted[2]));
    else showAll();
  }
  load();
})();
