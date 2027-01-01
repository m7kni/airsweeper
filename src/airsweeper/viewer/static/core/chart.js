// Charts. Every one has the same numbers as a table underneath, so none depends on sight or a mouse.
// A value is a number, null for "not recorded", or {value, href} to open the items behind it.
import { $, h, svg } from "./dom.js";
import { count } from "./format.js";
import { hideTip, showTip } from "./tips.js";

const read = (v) => (v !== null && typeof v === "object" ? v : { value: v });
const words = (value, unit = "") => (value === null || value === undefined ? "Not recorded" : `${count(value)} ${unit}`.trim());
const percent = (part, whole) => `${(part / whole) * 100}%`;

/** The next round number, for the top of a scale. */
function round(max) {
  const step = 10 ** Math.floor(Math.log10(max));
  return [1, 2, 4, 5, 10].map((n) => n * step).find((n) => n >= max);
}

function numbers(columns, rows, tools) {
  const cell = (v) => {
    if (typeof v === "string") return h("td", {}, v);
    const { value, href } = read(v);
    return h("td", { class: "num" }, href ? h("a", { href }, words(value)) : words(value));
  };
  return h("details", { class: "tbl" }, h("summary", {}, "Show as a table"), tools,
    h("div", { class: "scroll" },
      h("table", {}, h("thead", {}, h("tr", {}, columns.map((c) => h("th", { scope: "col" }, c)))),
        h("tbody", {}, rows.map(([name, ...values]) => h("tr", {}, h("th", { scope: "row" }, name), values.map(cell)))))));
}

const figure = (label, cls, drawing, table) => h("figure", { class: `chart ${cls}`.trim(), "aria-label": label }, drawing, table);

/** One mark of a chart. It is a link when there are items to open. */
const spot = (cls, { href }, text, ...inside) =>
  h(href ? "a" : "span", { class: cls, href, "data-tip": text, "aria-label": text, role: href ? undefined : "img" }, inside);

/** Upright bars. rows: [{label, short, values}]. series: the name of each value in a row. */
export function columns({ label, rows, series = ["Items"], unit = "items", x = "When" }) {
  const top = round(Math.max(2, ...rows.flatMap((r) => r.values.map((v) => read(v).value ?? 0))));
  const every = Math.ceil(rows.length / 8);
  const bar = (r, v, i) => {
    const { value, href } = read(v);
    const text = [r.label, series.length > 1 && series[i], words(value, unit)].filter(Boolean).join("\n");
    const none = value === null || value === undefined;
    return spot(none ? "hit none" : "hit", { href }, text, !none && h("i", { class: `s${i + 1}`, style: { height: percent(value, top) } }));
  };
  return figure(label, "", [
    series.length > 1 && h("ul", { class: "legend" }, series.map((s, i) => h("li", {}, h("i", { class: `sw s${i + 1}` }), s))),
    h("div", { class: "scroll" }, h("div", { class: "columns" },
      h("div", { class: "yax" }, [top, top / 2, 0].map((n) => h("span", {}, count(n)))),
      h("div", { class: "plot" }, rows.map((r) => h("div", { class: `colg n${r.values.length}` }, r.values.map((v, i) => bar(r, v, i))))),
      h("div", { class: "xax" }, rows.map((r, i) => h("span", {}, i % every ? "" : r.short || r.label))))),
  ], numbers([x, ...series], rows.map((r) => [r.label, ...r.values])));
}

/** Bars for a ranking. rows: [{label, value}]. Optional tableTools appear inside the table disclosure. */
export function bars({ label, rows, unit = "items", x = "Name", tableTools }) {
  const top = Math.max(1, ...rows.map((r) => read(r.value).value ?? 0));
  return figure(label, "", h("div", { class: "bars" }, rows.map((r) => {
    const { value, href } = read(r.value);
    return spot("bar", { href }, `${r.label}: ${words(value, unit)}`, h("span", { class: "bl" }, r.label),
      h("span", { class: "bt" }, h("i", { style: { width: percent(value ?? 0, top) } })), h("span", { class: "bv" }, words(value)));
  })), numbers([x, unit], rows.map((r) => [r.label, r.value]), tableTools));
}

/** Squares by row and column. rows: [{label, values}], with one value for each of columns. */
export function heat({ label, columns: names, rows, unit = "items", x = "When" }) {
  const top = Math.max(1, ...rows.flatMap((r) => r.values.map((v) => read(v).value ?? 0)));
  const square = (r, v, i) => {
    const { value, href } = read(v);
    const cls = value === null || value === undefined ? "hc none" : "hc";
    const cell = spot(cls, { href }, `${r.label}, ${names[i]}\n${words(value, unit)}`);
    cell.style.setProperty("--h", value ? percent(0.12 * top + 0.88 * value, top) : "0%");
    return cell;
  };
  return figure(label, "", [
    h("div", { class: "scroll" },
      h("div", { class: "heat", style: { "grid-template-columns": `auto repeat(${names.length}, minmax(22px, 1fr))` } },
        h("span"), names.map((n, i) => h("span", { class: "hx" }, names.length > 14 && i % 3 ? "" : n)),
        rows.map((r) => [h("span", { class: "hy" }, r.label), r.values.map((v, i) => square(r, v, i))]))),
    h("div", { class: "hkey" }, h("span", {}, "None"), h("i"), h("span", {}, count(top))),
  ], numbers([x, ...names], rows.map((r) => [r.label, ...r.values])));
}

/**
 * Readings in time order. An optional high draws a range without joining gaps.
 * breakBefore or a step longer than gap breaks the line. A point's open function
 * handles ordinary clicks and Enter while its href still works in a new tab.
 */
export function line({ label, points, from, to, gap = Infinity, dots, small, showX = String, showY = (y) => y.toFixed(1), x = "Time", y = "Value" }) {
  const value = (p) => p.text ?? showY(p.y);
  const rows = points.map((p) => [showX(p.x), p.href ? h("a", { href: p.href, on: { click(event) {
    if (!p.open || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    p.open(event.currentTarget);
  } } }, value(p)) : value(p)]);
  const table = h("details", { class: "tbl" }, h("summary", {}, "Show as a table"),
    h("div", { class: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { scope: "col" }, x), h("th", { scope: "col" }, y))),
      h("tbody", {}, rows.map(([a, b]) => h("tr", {}, h("td", {}, a), h("td", { class: "num" }, b)))))));
  if (!points.length) return figure(label, "line", h("p", { class: "quiet" }, "No readings."), table);

  const ys = points.flatMap((p) => [p.y, p.high ?? p.y]);
  const [min, max] = [Math.min(...ys), Math.max(...ys)];
  const pad = (max - min || 1) * 0.08;
  const [low, high, first, last] = [min - pad, max + pad, from ?? points[0].x, to ?? points.at(-1).x];
  const left = (p) => (last === first ? 500 : ((p.x - first) / (last - first)) * 1000);
  const down = (p) => 200 - ((p.y - low) / (high - low)) * 200;
  const at = (p, i, start) => `${start ? "M" : "L"}${left(p).toFixed(1)} ${down(p).toFixed(1)}`;
  // A point with a gap on both sides is a path of no length. The round line end draws it as a dot.
  const path = points.map((p, i) => {
    if (p.high !== undefined) return at(p, i, true) + `V${down({ y: p.high }).toFixed(1)}`;
    const start = dots || i === 0 || p.breakBefore || p.x - points[i - 1].x > gap;
    const next = points[i + 1];
    const alone = start && (dots || !next || next.breakBefore || next.x - p.x > gap);
    return at(p, i, start) + (alone ? "h0" : "");
  }).join("");

  const cross = h("span", { class: "cross", hidden: true });
  const dot = h("span", { class: "dotm", hidden: true });
  const plot = h("div", { class: "plot" },
    svg("svg", { viewBox: "0 0 1000 200", preserveAspectRatio: "none", "aria-hidden": "true" }, svg("path", { d: path, class: dots ? "dots" : undefined })), cross, dot);
  let now = 0;
  const show = (i) => {
    now = Math.max(0, Math.min(points.length - 1, i));
    const p = points[now];
    const r = plot.getBoundingClientRect();
    cross.hidden = dot.hidden = false;
    cross.style.left = dot.style.left = percent(left(p), 1000);
    dot.style.top = percent(down(p), 200);
    const text = `${showX(p.x)}\n${value(p)}`;
    drawing.setAttribute("aria-valuetext", text);
    drawing.setAttribute("aria-valuenow", now + 1);
    showTip(text, r.left + (left(p) / 1000) * r.width, r.top + (down(p) / 200) * r.height);
  };
  const hide = () => {
    cross.hidden = dot.hidden = true;
    hideTip();
  };
  const nearest = (event) => {
    const r = plot.getBoundingClientRect();
    const want = ((event.clientX - r.left) / r.width) * 1000;
    return points.reduce((best, p, i) => (Math.abs(left(p) - want) < Math.abs(left(points[best]) - want) ? i : best), 0);
  };
  const press = () => {
    const point = points[now];
    if (point.open) point.open(drawing);
    else if (point.href) location.hash = point.href;
  };
  const keys = (event) => {
    const by = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
    if (by) show(now + by);
    else if (event.key === "Enter") press();
    else return;
    event.preventDefault();
  };
  const drawing = h("div", {
    "data-line": true, tabindex: "0", role: "slider", "aria-label": `${label}. Lowest ${showY(min)}, highest ${showY(max)}. Left and right arrow keys read the values.`,
    "aria-valuemin": 1, "aria-valuemax": points.length, "aria-valuenow": 1, "aria-valuetext": `${showX(points[0].x)}, ${value(points[0])}`,
    on: { keydown: keys, pointermove: (e) => show(nearest(e)), pointerleave: hide, blur: hide, click: (e) => { show(nearest(e)); press(); } },
  },
  h("div", { class: "cols" }, !small && h("div", { class: "yax" }, [high, (low + high) / 2, low].map((v) => h("span", {}, showY(v)))), plot),
  !small && h("div", { class: "xax ends" }, [first, (first + last) / 2, last].map((v) => h("span", {}, showX(v)))));
  return figure(label, small ? "line small" : "line", drawing, table);
}
