"use strict";

// "Show on charts" links target the report frame by name, so they work without this script.
// With it, the frame is navigated by replacing only its URL fragment (no extra history entry,
// no reload). The report reads the fragment itself. Navigating the frame (location.replace,
// allowed cross-origin) is the only thing this page does to it; it never reads its document.
(() => {
  const frame = document.getElementById("workspace-frame");
  if (!frame) return;

  // Beside the findings the charts are already in sight: keep the reader's place in the list.
  // Stacked layouts bring the charts into view and move focus with them.
  function reveal(always) {
    const box = frame.getBoundingClientRect();
    const shown = Math.min(box.bottom, innerHeight) - Math.max(box.top, 0);
    const beside = matchMedia("(min-width: 75rem)").matches;
    if (!always && beside && shown >= Math.min(box.height, innerHeight) * 0.6) return;
    frame.closest(".workspace-charts").scrollIntoView({ block: "start" });
    if (always || !beside) frame.focus({ preventScroll: true });
  }

  function mark(link) {
    for (const item of document.querySelectorAll(".findings-region[data-shown]")) {
      item.removeAttribute("data-shown");
      item.querySelector("[data-chart-link]").removeAttribute("aria-current");
    }
    const target = [...document.querySelectorAll(".findings-region [data-chart-link]")].find((item) => item.href === link.href);
    if (!target) return;
    target.closest(".findings-region").setAttribute("data-shown", "");
    target.setAttribute("aria-current", "true");
  }

  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-chart-link], a[data-frame-charts], a[data-strip-link]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    const jump = link.dataset.frameCharts;
    frame.contentWindow.location.replace(jump || link.getAttribute("href"));
    if (!jump) mark(link.matches("[data-strip-link]") ? { href: new URL(link.getAttribute("href"), location.href).href } : link);
    reveal(Boolean(jump));
  });
})();
