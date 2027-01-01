// Every count links to its own evening. No multi-day search spanning the gaps.
import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { h } from "../core/dom.js";
import { mhz, seconds } from "../core/format.js";
import { schemeName } from "../core/names.js";
import { field, note } from "../core/parts.js";
import { dateOf, zone } from "../core/time.js";

const duration = (s) => s % 60 ? seconds(s) : `${s / 60} min`;
const rate = (n) => n.toLocaleString("en-GB", { maximumSignificantDigits: 4 });
const perHour = (sample) => rate(3600 * sample.transmissions / sample.seconds);

function row(data, { samples, identity, hz, increase }) {
  const who = identity?.name ? `${identity.name} (${identity.value})` : identity?.value;
  const label = identity ? `${who} · ${schemeName(identity.scheme)}` : mhz(hz);
  const title = identity ? h("a", { href: link("identity", { filters: { id: identity.id } }) }, label) : label;
  const earlier = samples.slice(1);
  const sum = (key) => earlier.reduce((total, sample) => total + sample[key], 0);
  const before = perHour({ transmissions: sum("transmissions"), seconds: sum("seconds") });
  const cells = samples.map((sample, i) => {
    if (!sample.seconds) return h("td", { class: "quiet" }, "No cover");
    const { from, to } = data.periods[i];
    const filters = { from, to, kind: data.kinds, freq: hz, id: identity?.id };
    const text = `${sample.transmissions} in ${duration(sample.seconds)}`;
    const aria = `${label}, ${dateOf(from)}, ${text}, open ${sample.receptions} receptions in Search`;
    return h("td", {}, h("a", { href: link("search", { filters }), "aria-label": aria }, text));
  });
  return h("tr", {}, h("th", { scope: "row" }, title), h("td", {}, `${increase > 0 ? "+" : ""}${rate(increase)}`),
    h("td", {}, perHour(samples[0])), h("td", {}, before), cells);
}

function table(data, key, title) {
  const entries = data[key];
  if (!entries?.length) return null;
  const columns = [entries[0].identity ? "Identity" : "Channel", "Change/h", "Now/h", "Past/h", ...data.periods.map((p) => dateOf(p.from))];
  return h("section", { class: "card scroll unusual" },
    h("h2", {}, title, data.totals[key] > entries.length && ` · first ${entries.length} of ${data.totals[key]}`),
    h("table", { "aria-label": title, class: "num" },
      h("thead", {}, h("tr", {}, columns.map((text) => h("th", { scope: "col" }, text)))),
      h("tbody", {}, entries.map((item) => row(data, item)))));
}

function results(view, status, data) {
  if (!data.complete) return status.replaceChildren(note(data.message));
  const [now, ...past] = data.periods;
  const used = past.filter((p) => p.seconds);
  const ranked = Object.values(data.totals).some(Boolean);
  status.replaceChildren(h("p", {}, `${dateOf(now.from)} · ${duration(now.seconds)} recorded. Earlier evenings: ${used.length} of 4. `,
    past.map((p) => `${dateOf(p.from)} (${p.seconds ? duration(p.seconds) : "not recorded"})`).join(", ")));
  if (!now.seconds) return status.append(note("No coverage on the chosen evening. Choose a different date."));
  if (data.omitted || used.length < 2 || used.reduce((n, p) => n + p.seconds, 0) < 3600) {
    status.append(note(`${data.omitted ? `${data.omitted} channels or identities left out` : "No ranking"}: not enough matching coverage. Each channel needs coverage that evening and at least an hour across two or more earlier evenings.`));
    if (!ranked) return;
  }
  if (!ranked) return status.append(note("No changes in transmissions per covered hour."));
  view.append(h("p", { class: "quiet" }, "Rates count transmissions per covered hour. Past pools the earlier evenings. Each date shows transmissions and time recorded on the relevant channels. Choose a count to see all matching receptions, including copies. Frames and unknown signals are excluded."),
    ...[table(data, "channels", "Busier channels"), table(data, "quieter_channels", "Quieter channels"),
      table(data, "busier", "Busier identities"), table(data, "quieter_identities", "Quieter identities"),
      table(data, "new", "New identities in this comparison")].filter(Boolean));
}

async function render(view, ctx) {
  const status = h("div", { role: "status" }, "Reading the recordings…");
  view.append(...ctx.head(`Compare the same local times in ${zone()} with the same weekday in the previous four weeks. An end earlier than the start means the following day.`), status);
  try {
    const filters = ctx.address.filters;
    const date = filters.date?.[0] || dateOf((await get("/analysis/choices", {}, ctx.signal)).latest || Date.now());
    const start = filters.start?.[0] ?? "18:00";
    const end = filters.end?.[0] ?? "00:00";
    const form = h("form", { class: "controls unusual-date" },
      field("Evening", { type: "date", value: date, name: "evening", required: true }),
      field("From", { type: "time", value: start, name: "start", required: true }),
      field("Before", { type: "time", value: end, name: "end", required: true }),
      h("button", { class: "btn main" }, "Compare"));
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      const selected = form.elements.evening.value;
      const after = form.elements.start.value;
      const before = form.elements.end.value;
      // Back restores the form that made the previous results.
      form.elements.evening.value = date;
      form.elements.start.value = start;
      form.elements.end.value = end;
      ctx.go(link("unusual", { filters: { date: selected, start: after, end: before } }));
    });
    if (ctx.signal.aborted) return;
    view.insertBefore(form, status);
    const data = await get("/unusual", { date, start, end, zone: zone() }, ctx.signal);
    if (!ctx.signal.aborted) results(view, status, data);
  } catch (error) {
    if (!ctx.signal.aborted) status.replaceChildren(note(error.message));
  }
}

export default { title: "Unusual evenings", styles: true, render };
