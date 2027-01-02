// Packet diff: header deltas, decoded fields, readings and an aligned byte/XOR view.
import { bitBench } from "../../core/bit-bench.js";
import { h } from "../../core/dom.js";
import { hz } from "../../core/format.js";
import { bitsOf } from "../../core/hex-inspector.js";
import { compareItems, hexDiff } from "../../core/packet-diff.js";
import { button, choice, note } from "../../core/parts.js";
import { words } from "../../panel/shared/item.js";

const STATUS = { changed: "Changed", added: "Added", removed: "Removed", same: "Same" };

const signed = (value, digits = 2) => {
  const rounded = Number(value.toFixed(digits));
  return `${rounded > 0 ? "+" : ""}${rounded}`;
};
const signedUnit = (value, digits, unit) => `${signed(value, digits)}${unit ? ` ${unit}` : ""}`;
const signedHz = (value) => `${value > 0 ? "+" : ""}${hz(value)}`;

function partText(part) {
  if (!part) return h("span", { class: "quiet" }, "not set");
  if (part.hidden) return h("span", { class: "quiet" }, part.hidden);
  if (part.value === undefined) return h("span", { class: "quiet" }, "not set");
  return words(part);
}

function delta(label, value, name) {
  return h("div", { "data-delta": name }, h("dt", {}, label), h("dd", {}, value));
}

function sameOrPair(left, right) {
  if (left === right) return `${left} (same)`;
  return `${left} → ${right}`;
}

export function packetDiffView(a, b) {
  const found = compareItems(a, b);
  const deltaBar = h("dl", { class: "diff-deltas", "aria-label": "Packet differences" },
    delta("Δt", found.time.deltaSeconds === null ? "not known" : signedUnit(found.time.deltaSeconds, 3, "s"), "time"),
    delta("Frequency Δ", found.frequency.deltaHz === null ? "not known" : signedHz(found.frequency.deltaHz), "frequency"),
    delta("SNR Δ", found.snr.deltaDb === null ? "not known" : signedUnit(found.snr.deltaDb, 1, "dB"), "snr"),
    delta("Protocol", sameOrPair(found.protocol.a, found.protocol.b), "protocol"),
    delta("Protection", sameOrPair(found.protection.a, found.protection.b), "protection"));

  let changedOnly = false;
  const fieldBody = h("tbody");
  const measureBody = h("tbody");
  function fillTables() {
    const fields = found.fields.filter((row) => !changedOnly || row.status !== "same");
    fieldBody.replaceChildren(...(fields.length ? fields.map((row) => {
      const delta = row.status !== "same" && row.delta !== null && row.delta !== undefined
        ? h("small", { class: "quiet" }, ` ${signedUnit(row.delta, row.name.startsWith("position.") ? 5 : 2, row.unit)}`)
        : null;
      return h("tr", { "data-field": row.name, "data-status": row.status, class: row.status === "same" ? "" : "is-changed" },
        h("th", { scope: "row" }, row.label, h("small", { class: "quiet" }, ` ${row.name}`)),
        h("td", {}, partText(row.a)), h("td", {}, partText(row.b)), h("td", {}, STATUS[row.status], delta));
    })
      : [h("tr", {}, h("td", { colspan: 4, class: "quiet" }, "No decoded fields to compare."))]));
    const readings = found.measurements.filter((row) => !changedOnly || row.status !== "same");
    measureBody.replaceChildren(...(readings.length ? readings.map((row) => {
      const value = row.delta === null ? "not comparable" : signedUnit(row.delta, 2, row.unit);
      return h("tr", { "data-measurement": row.name, "data-status": row.status, class: row.status === "same" ? "" : "is-changed" },
        h("th", { scope: "row" }, row.label), h("td", {}, partText(row.a)), h("td", {}, partText(row.b)), h("td", {}, value));
    }) : [h("tr", {}, h("td", { colspan: 4, class: "quiet" }, "No measurements to compare."))]));
  }
  const toggle = choice("Fields to show", [["all", "All"], ["changed", "Changed only"]], "all", (value) => {
    changedOnly = value === "changed";
    fillTables();
  });
  fillTables();

  const rawA = typeof a.raw === "string" ? a.raw : "";
  const rawB = typeof b.raw === "string" ? b.raw : "";
  const shiftInput = h("input", { type: "number", step: "1", value: "0", "aria-label": "Shift B (bytes)" });
  const summary = h("p", { class: "quiet small", role: "status", "aria-live": "polite" });
  const grid = h("div", { class: "hex-diff-grid" });
  const benchBox = h("div", { class: "hex-bench" });
  let bench = null;

  const openBench = button("Open pair in Bit Bench", () => {
    try {
      const bitsA = bitsOf(rawA), bitsB = bitsOf(rawB);
      if (!bench) {
        bench = bitBench();
        benchBox.append(bench.element);
      }
      const shift = Number.isInteger(shiftInput.valueAsNumber) ? shiftInput.valueAsNumber : 0;
      bench.setPair(bitsA, bitsB, -shift * 8);
    } catch (error) {
      benchBox.replaceChildren(note(error.message));
    }
  }, { cls: "small", disabled: !rawA || !rawB });

  function drawHex() {
    const shift = Number.isInteger(shiftInput.valueAsNumber) ? shiftInput.valueAsNumber : 0;
    const diff = hexDiff(rawA, rawB, shift);
    if (diff.invalid) {
      summary.textContent = "The stored frame bytes are not valid hexadecimal.";
      grid.replaceChildren();
      return;
    }
    const countA = diff.bytes.filter((one) => one.a !== null).length;
    const countB = diff.bytes.filter((one) => one.b !== null).length;
    summary.textContent = `A: ${countA} ${countA === 1 ? "byte" : "bytes"} · B: ${countB} ${countB === 1 ? "byte" : "bytes"} · ${diff.differing} differing ${diff.differing === 1 ? "byte" : "bytes"} · ${diff.xorBits} differing ${diff.xorBits === 1 ? "bit" : "bits"}`;
    const rows = [];
    for (let i = 0; i < diff.bytes.length; i += 8) {
      const chunk = diff.bytes.slice(i, i + 8);
      const first = chunk[0].offset;
      const offset = `${first < 0 ? "-" : ""}${Math.abs(first).toString(16).padStart(4, "0").toUpperCase()}`;
      const side = (name) => h("td", { class: `hex-${name}` }, chunk.map((one) => {
        const value = one[name];
        const classes = ["hex-diff-byte", value === null ? "is-gap" : one.differs ? "is-diff" : ""].filter(Boolean).join(" ");
        return h("span", { class: classes, "data-side": name, "data-offset": String(one.offset) },
          value === null ? ".." : value.toString(16).padStart(2, "0").toUpperCase());
      }));
      const xor = h("td", { class: "hex-xor" }, chunk.map((one) => {
        if (one.xor === null) return h("span", { class: "hex-diff-byte is-gap", "data-offset": String(one.offset) }, "..");
        const bits = one.xor.toString(2).padStart(8, "0");
        return h("span", { class: `hex-diff-byte xor-byte${one.differs ? " is-diff" : ""}`, "data-offset": String(one.offset) },
          h("span", { class: "xor-hex" }, one.xor.toString(16).padStart(2, "0").toUpperCase()),
          h("span", { class: "xor-bits", "aria-hidden": "true" },
            [...bits].map((bit) => (bit === "1" ? h("mark", { class: "xor-bit" }, bit) : h("span", {}, bit)))));
      }));
      rows.push(h("tr", {}, h("td", { class: "hex-offset" }, offset), side("a"), side("b"), xor));
    }
    grid.replaceChildren(h("table", { class: "wide hex-diff-table", "aria-label": "Aligned byte and XOR diff" },
      h("thead", {}, h("tr", {}, ["Offset", "A", "B", "XOR"].map((label) => h("th", { scope: "col" }, label)))),
      h("tbody", {}, rows)));
  }
  shiftInput.addEventListener("input", () => {
    drawHex();
    if (bench) openBench.dispatchEvent(new Event("click"));
  });
  drawHex();

  return h("div", { class: "packet-diff" },
    h("section", { class: "card", "aria-label": "Header deltas" }, deltaBar),
    h("section", { class: "card", "aria-label": "Fields and measurements diff" },
      h("div", { class: "acts" }, toggle),
      h("h2", {}, "Decoded fields"),
      h("div", { class: "scroll card flush" }, h("table", { class: "wide", "aria-label": "Decoded field differences" },
        h("thead", {}, h("tr", {}, ["Field", "A", "B", "Change"].map((label) => h("th", { scope: "col" }, label)))), fieldBody)),
      h("h2", {}, "Measurements"),
      h("div", { class: "scroll card flush" }, h("table", { class: "wide", "aria-label": "Measurement differences" },
        h("thead", {}, h("tr", {}, ["Measurement", "A", "B", "Delta"].map((label) => h("th", { scope: "col" }, label)))), measureBody))),
    h("section", { class: "card", "aria-label": "Aligned byte and XOR diff" },
      h("div", { class: "acts" }, h("label", {}, "Shift B (bytes) ", shiftInput), openBench),
      summary, grid, benchBox));
}
