import { svg } from "./dom.js";

const PATHS = {
  home: "M3 11l9-8 9 8M5 10v10h5v-6h4v6h5V10",
  search: "M10.5 4a6.5 6.5 0 100 13 6.5 6.5 0 000-13zM15.5 15.5L21 21",
  wave: "M2 12h3l2-7 4 14 4-11 2 4h5",
  call: "M4 10v4M8 6v12M12 3v18M16 7v10M20 10v4",
  msg: "M4 5h16v11H9l-5 4z",
  tree: "M12 4v5M12 9H5v4M12 9h7v4M3 13h4v5H3zM10 13h4v5h-4zM17 13h4v5h-4zM12 9v4",
  map: "M12 21s7-6.5 7-12a7 7 0 10-14 0c0 5.5 7 12 7 12zM12 6.5a2.5 2.5 0 100 5 2.5 2.5 0 000-5z",
  pic: "M4 5h16v14H4zM4 16l5-5 4 4 3-2 4 4",
  q: "M9 9a3 3 0 116 0c0 2-3 2.5-3 5M12 17.5v.5",
  chart: "M4 20V4M4 20h16M8 16v-5M12 16V7M16 16v-3",
  live: "M12 10a2 2 0 100 4 2 2 0 000-4zM7 7a7 7 0 000 10M17 7a7 7 0 010 10M4 4a11 11 0 000 16M20 4a11 11 0 010 16",
  tag: "M4 4h8l8 8-8 8-8-8zM8 8v.1",
  star: "M12 3l2.7 5.8 6.3.8-4.6 4.3 1.2 6.2L12 17l-5.6 3.1 1.2-6.2L3 9.6l6.3-.8z",
  x: "M5 5l14 14M19 5L5 19",
  play: "M7 4l13 8-13 8z",
  pause: "M7 4v16M17 4v16",
  next: "M5 5l10 7-10 7zM19 5v14",
  prev: "M19 5L9 12l10 7zM5 5v14",
  more: "M4 7h16M4 12h16M4 17h16",
  sensor: "M10 4a2 2 0 014 0v9a4 4 0 11-4 0zM12 9v8",
  meter: "M12 4a8 8 0 100 16 8 8 0 000-16zM12 12l3-4",
  packet: "M4 8l8-4 8 4v8l-8 4-8-4zM4 8l8 4 8-4M12 12v8",
  lock: "M6 11h12v9H6zM8 11V8a4 4 0 018 0v3",
  down: "M12 4v11M7 11l5 5 5-5M5 20h14",
  undo: "M9 6L4 11l5 5M4 11h10a5 5 0 010 10h-3",
  plus: "M12 5v14M5 12h14",
  check: "M5 12l5 5L20 7",
  warn: "M12 4l9 16H3zM12 10v4M12 17v.1",
  sun: "M12 8a4 4 0 100 8 4 4 0 000-8zM12 2v2M12 20v2M2 12h2M20 12h2M5 5l1.5 1.5M17.5 17.5L19 19M19 5l-1.5 1.5M6.5 17.5L5 19",
  recording: "M7 8a4 4 0 100 8 4 4 0 000-8zM17 8a4 4 0 100 8 4 4 0 000-8zM7 16h10",
  clock: "M12 4a8 8 0 100 16 8 8 0 000-16zM12 8v4l3 2",
  gap: "M3 12h4M17 12h4M10 5l4 14",
};

export const icon = (name) =>
  svg("svg", { class: "ic", viewBox: "0 0 24 24", "aria-hidden": "true" }, svg("path", { d: PATHS[name] }));
