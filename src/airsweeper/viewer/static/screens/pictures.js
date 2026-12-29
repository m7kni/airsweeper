import { link } from "../core/address.js";
import { get } from "../core/api.js";
import { inform } from "../core/dialog.js";
import { h } from "../core/dom.js";
import { count, mhz } from "../core/format.js";
import { anchor, button } from "../core/parts.js";
import { message } from "../core/states.js";
import { full } from "../core/time.js";

const COLOURS = [["colour", "Colour"], ["light", "Light"], ["heat", "Heat"]];
const path = (one) => `/pictures/${one.recording}/${one.key}`;
const where = ({ recording, key }, line) => link("workbench", { filters: { recording, key,
  ...(line && { first: line.first, samples: line.samples }),
} });
const source = (one) => one.source.replace(/[-_]/g, " ");
const channel = (value) => value == null ? "Channel not named" : `Channel ${value}`;

function thumbnail(one, alt, view = "colour", preview = false) {
  const words = h("p", { class: "quiet picture-unavailable", hidden: true }, "Picture unavailable. The file may be missing, damaged or offline.");
  const img = h("img", { alt, width: one.width, height: one.height, loading: preview ? "lazy" : "eager",
    on: { error: () => { img.hidden = true; words.hidden = false; } },
  });
  img.src = `/api/v1${path(one)}/image?view=${view}&preview=${preview ? 1 : 0}`;
  return { img, words };
}

const quality = (one) => one.frames ? `${count(one.frames)} checked frames` : "Measured image, no frame check";
const download = (img) => h("a", { href: img.src, download: "picture.png", class: "btn small" }, "Download PNG");

function enlarge(one, view, alt) {
  const { img, words } = thumbnail(one, alt, view);
  const pane = h("div", { class: "picture-pan", tabindex: 0, role: "region", "aria-label": "Pan picture with arrow keys or drag" }, img);
  let start;
  pane.addEventListener("pointerdown", (event) => {
    if (event.button !== 0) return;
    pane.setPointerCapture(event.pointerId);
    start = [event.clientX + pane.scrollLeft, event.clientY + pane.scrollTop];
  });
  pane.addEventListener("pointermove", (event) => {
    if (start && pane.hasPointerCapture(event.pointerId)) pane.scrollTo(start[0] - event.clientX, start[1] - event.clientY);
  });
  img.draggable = false;
  let zoom = 1;
  const amount = h("output", {}, "100%");
  function scale(value) {
    zoom = Math.max(0.25, Math.min(value, 8));
    img.width = Math.round(one.width * zoom);
    img.height = Math.round(one.height * zoom);
    amount.textContent = `${zoom * 100}%`;
  }
  const box = inform("Full resolution", h("div", { class: "acts" }, button("Zoom out", () => scale(zoom / 2)),
    amount, button("Zoom in", () => scale(zoom * 2)), button("Actual size", () => scale(1)), download(img)), words, pane);
  box.classList.add("picture-lightbox");
  pane.focus();
}

const time = (one) => h("time", { datetime: one.t }, full(one.t));
const figure = (one, view, title) => {
  const alt = `${title}: ${source(one)}, ${channel(one.channel)}, ${full(one.t)}`;
  const { img, words } = thumbnail(one, alt, view);
  const lineName = (line) => `Line ${count(line.row + 1)}`;
  const pairs = [
    ["Source", source(one)], ["Channel", `${channel(one.channel)} · ${mhz(one.frequency)}`],
    ["Captured", time(one)], ["Quality", quality(one)],
    ...[["Satellite", one.satellite], ["NORAD", one.norad], ["Elevation", one.elevation_deg != null ? `${one.elevation_deg}°` : null],
      ["SNR", one.snr_db != null ? `${one.snr_db} dB` : null]].filter(([, value]) => value != null),
    ["Processing version", h("span", { title: one.version }, one.version)],
  ];
  return h("figure", { class: "picture-run", "aria-label": title },
    h("h3", {}, title),
    h("div", { class: "picture-run-body" },
      h("div", {}, h("div", { class: "picture-image" }, img,
        one.lines?.map((line) => h("a", {
          class: "picture-mark", href: where(one, line), tabindex: "-1", "aria-hidden": "true",
          title: lineName(line), style: { top: `${(line.row + 0.5) * 100 / one.height}%` },
        }))), words, h("div", { class: "acts" }, button("Full resolution", () => enlarge(one, view, alt), { cls: "small" }), download(img))),
      h("figcaption", {}, h("dl", {}, pairs.map(([label, value]) => h("div", {}, h("dt", {}, label), h("dd", {}, value)))),
        anchor("Open recording", where(one), { cls: "small" }),
        h("div", { class: "picture-lines" }, one.lines?.length ? [h("b", {}, "Missing lines"),
          h("ul", {}, one.lines.map((line) => h("li", {}, anchor(lineName(line), where(one, line), {
            cls: "small", aria: `${lineName(line)} in the recording`,
          }))))] : h("p", { class: "quiet small" }, one.lines ? "No missing lines were reported." : "This run has no line map.")),
      ),
    ));
};

function select(label, choices, change) {
  const control = h("select", { on: { change } });
  function fill(values, value) {
    control.replaceChildren(...values.map(([key, text]) => h("option", { value: key }, text)));
    if (value != null) control.value = value;
  }
  fill(choices);
  return { node: h("label", {}, h("span", { class: "small" }, label), control), control, fill };
}

function selected({ items, complete }) {
  const [initial] = items;
  const channelKey = (one) => String(one.channel ?? "unknown");
  const choices = [...new Map(items.map((one) => [channelKey(one), channel(one.channel)]))];
  const area = h("div", { class: "picture-runs" });
  const channels = select("Channel", choices, () => updateRuns());
  const colours = select("Colour view", COLOURS, () => draw());
  const primary = select("Processing run", [], () => updateComparison());
  const compare = select("Compare with", [], () => draw());
  const mark = h("input", { type: "checkbox", on: { change: () => area.classList.toggle("marking", mark.checked) } });
  const subset = () => items.filter((one) => channelKey(one) === channels.control.value);
  const version = (one, i) => `${one.version.length > 18 ? `${one.version.slice(0, 16)}…` : one.version} (run ${i + 1})`;
  const versions = () => subset().map((one, i) => [one.key, version(one, i)]);

  function draw() {
    const one = items.find((found) => found.key === primary.control.value);
    const two = items.find((found) => found.key === compare.control.value);
    area.classList.toggle("comparing", Boolean(two));
    area.replaceChildren(figure(one, colours.control.value, two ? "First run" : "Selected run"));
    if (two) area.append(figure(two, colours.control.value, "Second run"));
  }

  function updateComparison() {
    const prior = compare.control.value;
    const others = versions().filter(([key]) => key !== primary.control.value);
    compare.fill([["", "No comparison"], ...others], others.some(([key]) => key === prior) ? prior : "");
    compare.control.disabled = !others.length;
    draw();
  }

  function updateRuns(wanted) {
    primary.fill(versions(), wanted);
    updateComparison();
  }

  updateRuns(initial.key);
  return h("section", { class: "card picture-selected", "aria-label": "Selected picture" },
    h("h2", {}, time(initial)),
    h("div", { class: "picture-controls" }, channels.node, colours.node, primary.node, compare.node,
      h("label", { class: "picture-toggle" }, mark, "Mark missing lines")),
    !complete && h("p", { class: "quiet small" }, "Only the most recent runs and the selected run are shown."),
    area);
}

function gallery({ items, after }, ctx, selection) {
  const filters = { before: ctx.filters.before?.[0], within: ctx.filters.within?.[0] };
  const current = (one) => selection?.key === one.key && selection?.recording === one.recording;
  return h("section", { "aria-label": "Recent pictures" }, h("h2", {}, "Recent pictures"),
    h("ul", { class: "picture-cards" }, items.map((one) => {
      const { img, words } = thumbnail(one, "", "colour", true);
      return h("li", { class: "card" }, h("a", {
        href: link("pictures", { filters: { ...filters, key: one.key, recording: one.recording } }),
        "aria-current": current(one) ? "true" : undefined,
        "aria-label": `${full(one.t)}, ${channel(one.channel)}, processing version ${one.version}`,
      }, img, words, time(one)),
      h("small", { class: "quiet" }, `${source(one)} · ${channel(one.channel)} · ${quality(one)}`));
    })),
    after && anchor("Older pictures", link("pictures", { filters: { before: after.key, within: after.recording } })));
}

async function render(view, ctx) {
  const body = h("div", { class: "pictures-screen" }, message("loading", { title: "Loading pictures" }));
  view.append(...ctx.head("Decoded pictures, their source and the quality of each run"), body);
  const key = ctx.filters.key?.[0], recording = ctx.filters.recording?.[0];
  const before = ctx.filters.before?.[0], within = ctx.filters.within?.[0];
  try {
    const recent = await get("/pictures", before || within ? { key: before, recording: within } : {}, ctx.signal);
    if (ctx.signal.aborted) return;
    const one = key && recording ? { key, recording } : recent.items[0];
    if (!one) {
      body.replaceChildren(message("empty", before ? {
        title: "No older pictures", text: "Return to the most recent pictures.",
        actions: [anchor("Recent pictures", link("pictures"))],
      } : { title: "No pictures have been decoded", text: "Pictures will appear here after a recorded pass has been processed." }));
      return;
    }
    const runs = await get(path(one), {}, ctx.signal);
    if (ctx.signal.aborted) return;
    body.replaceChildren(selected(runs), gallery(recent, ctx, one));
  } catch (error) {
    if (!ctx.signal.aborted) body.replaceChildren(message("error", {
      title: "Pictures could not be shown", text: error.message,
      actions: [anchor("Recent pictures", link("pictures"))],
    }));
  }
}

export default { title: "Satellite pictures", styles: true, render };
