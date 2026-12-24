"use strict";

// Task 8: "Show on charts" links target the report frame by name, so they work without
// this script. With it, the frame is navigated by replacing only its URL fragment (no
// extra history entry, no reload) and brought into view with keyboard focus. The
// report reads the fragment itself. Navigating the frame (location.replace, allowed
// cross-origin) is the only thing this page does to it; it never reads its document.
(() => {
  const frame = document.getElementById("workspace-frame");
  if (!frame) return;
  document.addEventListener("click", (event) => {
    const link = event.target.closest("a[data-chart-link], a[data-frame-charts]");
    if (!link || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    frame.contentWindow.location.replace(link.dataset.frameCharts || link.href);
    frame.scrollIntoView({ block: "start" });
    frame.focus();
  });
})();
