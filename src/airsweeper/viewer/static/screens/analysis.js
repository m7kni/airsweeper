// Analysis compares two ordinary Search filters. Each cell narrows one of them.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { mhz, seconds } from "../core/format.js";
import { button, field, FieldError, fieldErrors, note } from "../core/parts.js";
import { describe, megahertz, question, retype } from "../core/results.js";
import { completeQuery } from "../core/search-complete.js";
import { tableExport } from "../core/table_export.js";
import { date, dateOf, day, full, moments, time, zone, zoneName } from "../core/time.js";

const stamp = (t) => new Date(t).toISOString();
const local = (t) => `${dateOf(t)}T${time(t).slice(0, 5)}`;
const clock = (t) => `${time(t).slice(0, 5)} ${zoneName(t)}`;
const rate = (n) => n === null ? "n/a" : n.toLocaleString("en-GB", { maximumFractionDigits: 2 });

function evening(date) {
  return [stamp(moments(`${date}T18:00`)[0]), stamp(day(date)[1])];
}

function moment(text, previous, end) {
  if (previous && local(previous) === text) return previous;
  const all = moments(text);
  if (!all.length) throw new Error(`${text} does not exist in ${zone()}.`);
  return stamp(all.at(end ? -1 : 0));
}

function band(text) {
  if (!text) return "";
  const edges = text.split("..");
  if (edges.length > 2) throw new Error("Use two band edges, such as 150..151 MHz.");
  return edges.map((v) => v ? megahertz(v) : "").join("..");
}

async function controls(filters, ctx) {
  const { from, to, receiver, freq, secondFrom, secondTo, secondReceiver, secondFreq, independent, q, ...rest } = filters;
  if ([from, to, secondFrom, secondTo].some((v) => v?.length > 1)) throw new Error("Give each time only once.");
  const periods = [
    { from: from?.[0], to: to?.[0], receiver, freq },
    { from: secondFrom?.[0], to: secondTo?.[0],
      receiver: secondReceiver || (independent ? undefined : receiver), freq: secondFreq || (independent ? undefined : freq) },
  ];
  async function readChoices(text) {
    const scopes = periods.map(({ receiver, freq }) => question({ receiver, freq, recording: rest.recording, q: text }));
    const read = (scope) => get("/analysis/choices", scope, ctx.signal);
    const first = read(scopes[0]);
    return Promise.all([first, scopes[0].filter === scopes[1].filter ? first : read(scopes[1])]);
  }
  const empty = { receivers: [] };
  let choices, choiceError;
  try {
    choices = await readChoices(q);
  } catch (error) {
    if (ctx.signal.aborted) throw error;
    choiceError = error;
    // Keep the bad query editable. Fall back to dates from the receiver and band
    // controls, not the unparsed search text, and do not request results yet.
    if (error.status === 400 && q?.length) choices = await readChoices().catch(() => null);
    choices ??= [empty, empty];
  }
  const same = choices[0] === choices[1];
  const { receivers, latest } = choices[0];
  const last = dateOf(latest || Date.now());
  const evenings = [evening(dateOf(day(last)[0] - 1)), evening(last)];
  periods.forEach((p, i) => {
    const recorded = choices[i].periods || [];
    const fallback = recorded[!i && same ? 1 : 0] || recorded[0];
    p.from ||= fallback?.from || evenings[i][0];
    p.to ||= fallback?.to || evenings[i][1];
  });
  const problem = h("p", { class: "problem", role: "alert", hidden: true });
  const errors = fieldErrors(problem);
  const editedTimes = new Set();
  const form = h("form", { class: "card periods", on: { input(event) {
    const { target } = event;
    if (target.type === "datetime-local") editedTimes.add(target.name);
    errors.edited(event);
  } } });
  const options = [["", "All receivers"], ...receivers.map((v) => [v, v])];
  const rows = periods.map((p, i) => {
    const title = i ? "Second" : "First";
    const when = (name, label) => field(label, { name: name + i, type: "datetime-local", required: true, value: local(p[name]) });
    const simple = !p.freq || (p.freq.length === 1 && /^\d+(\.\.\d*)?$|^\.\.\d+$/.test(p.freq[0]));
    const radios = !p.receiver || (p.receiver.length === 1 && receivers.includes(p.receiver[0]));
    return h("fieldset", { class: "controls" }, h("legend", {}, title), when("from", "From"), when("to", "Before"),
      button("Evening", () => {
        const start = form.elements[`from${i}`];
        if (!start.value) return start.reportValidity();
        const [a, b] = evening(start.value.slice(0, 10));
        start.value = local(a);
        const end = form.elements[`to${i}`];
        end.value = local(b);
        errors.edited({ target: start });
        errors.edited({ target: end });
      }, { aria: `${title} evening`, tip: `18:00 to midnight in ${zone()}` }),
      radios ? field("Receiver", { name: `receiver${i}`, options, value: p.receiver?.[0], disabled: receivers.length < 2 }) : p.receiver.join(", "),
      simple ? field("Band in MHz", { name: `freq${i}`, placeholder: "All, e.g. 150..151", value: p.freq?.[0].split("..").map((v) => v && v / 1e6).join("..") }) : p.freq.map((v) => describe("freq", v)).join(", "));
  });
  function submit(event) {
    event.preventDefault();
    errors.clear();
    const value = (name) => form.elements[name]?.value.trim();
    const read = (name, parse) => {
      try { return parse(value(name)); }
      catch (error) { throw new FieldError(error.message, name); }
    };
    let a, b;
    try {
      [a, b] = periods.map((p, i) => {
        const fromName = `from${i}`, toName = `to${i}`;
        const from = read(fromName, (text) => moment(text, p.from, false));
        const to = read(toName, (text) => moment(text, p.to, true));
        // Untouched fields may show the same minute for distinct UTC instants.
        // An edited range must not silently rely on that hidden distinction.
        const editedEqual = (editedTimes.has(fromName) || editedTimes.has(toName)) && value(fromName) === value(toName);
        if (editedEqual || Date.parse(from) >= Date.parse(to)) throw new FieldError("The start must be before the end.", fromName, toName);
        return { from, to, receiver: value(`receiver${i}`) ?? p.receiver,
          freq: form.elements[`freq${i}`] ? read(`freq${i}`, band) : p.freq };
      });
    } catch (error) {
      if (!(error instanceof FieldError)) throw error;
      const inputs = error.fields.map((name) => form.elements[name]);
      errors.show(error.message, ...inputs);
      inputs.at(-1)?.focus();
      return;
    }
    ctx.go(link("analysis", { filters: { ...rest, q: value("q"), ...a, independent: true,
      secondFrom: b.from, secondTo: b.to, secondReceiver: b.receiver, secondFreq: b.freq } }));
  }
  form.addEventListener("submit", submit);
  form.append(...rows, h("div", { class: "acts" },
    field("Search both periods", { id: "analysis-query", name: "q", value: q?.join(" "), placeholder: "Words or filters, e.g. kind:call" }),
    h("button", { class: "btn main" }, "Compare"),
    receivers.length < 2 && h("small", { class: "quiet" }, receivers.length ? "Only one receiver recorded. Receiver comparison is off." : "No receivers recorded."),
    Object.entries(rest).flatMap(([name, values]) => values.map((v) => h("span", { class: "tag" }, describe(name, v))))), problem);
  completeQuery(form.elements.q, ctx.signal);
  if (choiceError) {
    errors.show(choiceError.message, ...(choiceError.status === 400 && q?.length ? [form.elements.q] : []));
  }
  return { form, ready: !choiceError, questions: periods.map((p) => ({ ...rest, q, ...p })) };
}

// Only remove typed clauses that the new, narrower filter already implies.
// The parser reports character positions, even for a multi-word clause.
function search({ filters, data }, cell) {
  const next = { ...filters, from: cell.from, to: cell.to };
  const narrowed = ["from", "to"];
  if (cell.hz != null) {
    next.freq = cell.hz;
    narrowed.push("frequencies");
  }
  if (cell.seconds != null) {
    next.kind = "call";
    narrowed.push("kinds");
  }
  if (cell.seconds == null && !data.read.some((part) => "kinds" in part.filter)) {
    next.kind = data.filter.kinds;
  }
  let q = question(filters).q;
  let removed;
  for (const part of data.read.slice().reverse()) {
    if (removed !== part.at[0] && narrowed.some((key) => key in part.filter)) {
      q = retype(q, part.at);
      removed = part.at[0];
    }
  }
  return link("search", { filters: { ...next, q } });
}

function chart(series, title, key, label) {
  const cells = series.data[key];
  if (!cells.length) return null;
  const head = (text) => h("th", { scope: "col" }, text);
  const receptions = h("th", { scope: "col", "aria-label": "Receptions" },
    h("span", { class: "receptions-full" }, "Receptions"),
    h("abbr", { class: "receptions-short", title: "Receptions" }, "Rec."));
  const headers = [head(title), receptions, ...["Sent¹", "Covered", "Rec/h", "Sent/h"].map(head)];
  const rows = cells.map((cell) => {
    const text = label(cell);
    const covered = cell.covered_seconds;
    const n = cell.receptions;
    const bar = h("a", { class: "activity", href: search(series, cell), "aria-label": `${text}, ${n} receptions, open in Search` },
      h("span", { class: "track", "aria-hidden": "true" }, h("span", { style: { width: `calc(${100 * n}% / var(--max-${key}))` } })), n);
    return h("tr", {}, h("th", { scope: "row" }, text), h("td", {}, !covered && !n ? "Not recorded" : bar),
      [covered || n ? cell.transmissions : "n/a", covered ? seconds(covered) : "None", rate(cell.receptions_per_hour), rate(cell.transmissions_per_hour)].map((v) => h("td", {}, v)));
  });
  const name = `${series.title}: ${title}`;
  const exported = cells.map((cell) => ({
    ...(key === "channels" ? { channel_hz: cell.hz } : { start: cell.from, end: cell.to }),
    receptions: cell.covered_seconds || cell.receptions ? cell.receptions : null,
    transmissions: cell.covered_seconds || cell.receptions ? cell.transmissions : null,
    covered_seconds: cell.covered_seconds,
    receptions_per_hour: cell.receptions_per_hour,
    transmissions_per_hour: cell.transmissions_per_hour,
  }));
  return [tableExport(`analysis-${series.title.toLowerCase()}-${key}`, exported, {
    label: `Export ${name}`, scope: `Displayed rows: ${name}`,
  }), h("table", { class: "num", "aria-label": name },
    h("thead", {}, h("tr", {}, headers)), h("tbody", {}, rows))];
}

function results(series) {
  const { data, title } = series;
  const { total, gaps } = data;
  const table = (heading, key, label) => chart(series, heading, key, label);
  const heading = `${title} · ${date(total.from)} · ${clock(total.from)} to ${dateOf(total.from) !== dateOf(total.to) ? date(total.to) + " " : ""}${clock(total.to)}`;
  return h("section", { class: "card period scroll" }, h("h2", {}, heading),
    h("a", { href: search(series, total) }, `${total.receptions} receptions · ${total.transmissions} transmissions`),
    h("p", { class: "quiet" }, `${seconds(total.covered_seconds)} covered · ${rate(total.receptions_per_hour)} receptions and ${rate(total.transmissions_per_hour)} transmissions per covered hour`),
    total.frames > 0 && note(`${total.frames} raw frames count as receptions only.`),
    table("Hour", "hours", (c) => `${data.days.length > 1 ? date(c.from) + " " : ""}${clock(c.from)}`),
    table("Day", "days", (c) => date(c.from)), table("Busiest channels", "channels", (c) => mhz(c.hz)),
    h("h3", {}, "Longest gaps between matching calls"),
    gaps.length ? h("ul", {}, gaps.map((gap) => h("li", {}, h("a", { href: search(series, gap) }, `${seconds(gap.seconds)} · ${mhz(gap.hz)} · calls from ${full(gap.from)}`))))
      : h("p", { class: "quiet" }, "No measurable gap on the same channel."));
}

const columns = ["Channel", "Period 1 rate", "Period 2 rate", "Delta", "Change (%)"];
const signed = (n) => `${n > 0 ? "+" : ""}${rate(n)}`;

function difference(cells, hz = null) {
  const [a, b] = cells.map((c) => c.transmissions_per_hour);
  const delta = a === null || b === null ? null : b - a;
  return { cells, values: [hz, a, b, delta, a && delta !== null ? 100 * delta / a : null] };
}

const comparisonKeys = ["channel_hz", "period_1_transmissions_per_hour", "period_2_transmissions_per_hour", "delta_per_hour", "change_percent",
  "period_1_start", "period_1_end", "period_2_start", "period_2_end"];

// Preserve the existing comparison.csv bytes. Cells are only ISO timestamps, numbers or null.
const comparisonCSV = (rows) => [comparisonKeys, ...rows.map((row) => comparisonKeys.map((key) => row[key]))]
  .map((row) => row.join(",")).join("\r\n");

function comparison(series, channels, matched) {
  const total = difference(series.map(({ data }) => data.total));
  const rows = channels.map((hz) => difference(matched.map((m) => m.get(hz)), hz));
  const dates = series.flatMap(({ data }) => [data.total.from, data.total.to]);
  const exported = [];
  const body = h("tbody", {});
  let sort = 0;
  let descending = false;
  const arrows = columns.map(() => h("span", { "aria-hidden": "true" }));
  const heads = columns.map((label, i) => h("th", { scope: "col" }, button(label, () => {
    descending = sort === i ? !descending : i !== 0;
    sort = i;
    redraw();
  }, { cls: "link" }), arrows[i]));

  function row({ cells, values: [hz, a, b, delta, percent] }) {
    return h("tr", {}, h("th", { scope: "row" }, hz === null ? "All selected bands" : mhz(hz)),
      [a, b].map((n, i) => h("td", {}, n === null ? "n/a" : h("a", { href: search(series[i], cells[i]) }, rate(n)))),
      h("td", {}, signed(delta)), h("td", {}, percent === null ? "n/a" : `${signed(percent)}%`));
  }
  function redraw() {
    heads.forEach((head, i) => {
      if (i === sort) head.setAttribute("aria-sort", descending ? "descending" : "ascending");
      else head.removeAttribute("aria-sort");
      arrows[i].textContent = i === sort ? (descending ? " ↓" : " ↑") : "";
    });
    rows.sort(({ values: a }, { values: b }) => {
      if (a[sort] === null || b[sort] === null) return (a[sort] === null) - (b[sort] === null) || a[0] - b[0];
      return (a[sort] - b[sort]) * (descending ? -1 : 1) || a[0] - b[0];
    });
    body.replaceChildren(...rows.map(row));
    const ordered = [total, ...rows].map(({ values }) => {
      const fields = [...values, ...dates];
      return Object.fromEntries(comparisonKeys.map((key, i) => [key, fields[i]]));
    });
    exported.splice(0, exported.length, ...ordered);
  }
  redraw();
  return h("section", { class: "card scroll" }, h("h2", {}, "Period comparison"),
    h("p", { class: "quiet" }, "Transmissions per covered hour. Channel rows include the busiest channels from either period. Percentage change is unavailable without coverage in both periods or when Period 1 has a zero rate."),
    tableExport("comparison", exported, { label: "Export period comparison", scope: "Displayed total and channels in table order",
      csvLabel: "Download comparison CSV", csvText: comparisonCSV }),
    h("table", { class: "num", "aria-label": "Period totals" },
      h("thead", {}, h("tr", {}, ["Scope", ...columns.slice(1)].map((label) => h("th", { scope: "col" }, label)))),
      h("tbody", {}, row(total))),
    rows.length ? h("table", { class: "num", "aria-label": "Channel comparison" }, h("thead", {}, h("tr", {}, heads)), body) : null);
}

async function aligned(series, ctx) {
  const channels = [...new Set(series.flatMap(({ data }) => data.channels.map((c) => c.hz)))];
  const matched = await Promise.all(series.map(async ({ data, filters }) => {
    const cells = new Map(data.channels.map((c) => [c.hz, c]));
    const missing = channels.filter((hz) => !cells.has(hz));
    if (missing.length) {
      const extra = await get("/analysis", { ...question(filters), channel: missing }, ctx.signal);
      if (!extra.complete) throw new Error(extra.message);
      if (!extra.comparison_channels) throw new Error("Channel comparison is not available yet.");
      for (const cell of extra.comparison_channels) cells.set(cell.hz, cell);
    }
    return cells;
  }));
  return comparison(series, channels, matched);
}

async function render(view, ctx) {
  const status = h("div", { role: "status" }, "Reading the recordings…");
  view.append(...ctx.head(`Compare two periods in ${zone()}. Evening runs from 18:00 to midnight. Band and time ranges exclude the upper edge.`), status);
  try {
    const { form, ready, questions } = await controls(ctx.address.filters, ctx);
    if (ctx.signal.aborted) return;
    view.insertBefore(form, status);
    if (!ready) return status.remove();
    const slots = ["First", "Second"].map((title) => h("div", { class: "card period", role: "status" }, `${title}: reading the recordings…`));
    const pair = h("div", { class: "comparisons" }, slots);
    const complete = [];
    status.replaceChildren(h("span", { class: "quiet small" }, "Choose a count to open its receptions in Search. ¹ Sent counts distinct transmissions in each row. Rates use time recorded in any selected band, counting overlaps once. Add kind:signal to compare unknown signals."));
    view.append(pair);
    // Keep each finished period usable even if the other needs a shorter range.
    // Rescale without replacing a focused link.
    const series = await Promise.all(questions.map(async (filters, i) => {
      const title = i ? "Second" : "First";
      try {
        const data = await get("/analysis", question(filters), ctx.signal);
        if (ctx.signal.aborted) return;
        if (!data.complete) return slots[i].replaceChildren(note(`${title}: ${data.message}`));
        const section = results({ filters, title, data });
        complete.push(data);
        for (const key of ["hours", "days", "channels"]) {
          const max = Math.max(1, ...complete.flatMap((d) => d[key].map((cell) => cell.receptions)));
          pair.style.setProperty(`--max-${key}`, max);
        }
        slots[i].replaceWith(section);
        return { filters, title, data };
      } catch (error) {
        if (!ctx.signal.aborted) slots[i].replaceChildren(note(`${title}: ${error.message}`));
      }
    }));
    if (ctx.signal.aborted) return;
    if (complete.some((data) => data.loading)) status.append(note("Recordings and copies are still being checked. These figures may change."));
    if (series.every(Boolean)) {
      const [a, b] = series.map(({ data }) => data.total.covered_seconds);
      if (a !== b) status.append(note("Unequal coverage. Compare the rates per covered hour."));
      try {
        const table = await aligned(series, ctx);
        if (!ctx.signal.aborted) view.insertBefore(table, pair);
      } catch (error) {
        if (!ctx.signal.aborted) status.append(note(error.message));
      }
    }
  } catch (error) {
    if (!ctx.signal.aborted) status.replaceChildren(note(error.message));
  }
}

export default { title: "Analysis", styles: true, render };
