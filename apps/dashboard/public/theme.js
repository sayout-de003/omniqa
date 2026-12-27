// Runs before first paint, so a stored theme never flashes. A file, not inline, to allow a strict CSP.
try {
  var t = localStorage.getItem("omniqa.theme");
  if (t === "light" || t === "dark") document.documentElement.dataset.theme = t;
} catch (e) {}
