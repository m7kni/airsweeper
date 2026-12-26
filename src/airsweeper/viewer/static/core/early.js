// A plain script, so that the chosen theme is set before the first paint.
try {
  const { theme } = JSON.parse(localStorage.getItem("airsweeper-viewer")) || {};
  if (theme) document.documentElement.dataset.theme = theme;
} catch {
  // Storage is off or damaged. The system theme applies.
}
