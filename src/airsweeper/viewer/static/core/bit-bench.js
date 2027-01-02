// Passive inspection of a candidate bit stream. A matching checksum is not a decode.
import { h } from "./dom.js";
import { button, field } from "./parts.js";

const binary = (text) => {
  const bits = text.replace(/\s/g, "");
  if (!/^[01]{1,8192}$/.test(bits)) throw Error("Enter between 1 and 8192 binary digits.");
  return bits;
};
const bytes = (bits) => (bits.match(/.{8}/g) || []).map((byte) => parseInt(byte, 2));
const hex = (n) => n.toString(16).padStart(2, "0").toUpperCase();

/** Apply one operation at a time, in the order chosen by the operator. */
export function transform(text, name) {
  const bits = binary(text);
  if (name === "Invert") return bits.replace(/./g, (bit) => bit === "1" ? "0" : "1");
  if (name === "Differential") return bits.slice(1).replace(/./g, (bit, i) => String(bit ^ bits[i]));
  if (name === "Manchester") {
    if (!/^(01|10)+$/.test(bits)) throw Error("Manchester needs pairs of opposite bits.");
    return bits.replace(/../g, (pair) => pair[0]);
  }
  if (name === "Reflect bytes") return bits.replace(/.{8}/g, (b) => [...b].reverse().join(""));
  if (name === "PN9") {
    let state = 511;
    return bits.replace(/./g, (bit) => {
      const out = bit ^ (state & 1);
      state = (state >> 1) | (((state ^ (state >> 5)) & 1) << 8);
      return String(out);
    });
  }
  return bits; // NRZ
}

/** Interpret fields most significant bit first without losing leading zeros or signed values. */
export function annotate(bits, spec) {
  let offset = 0;
  return spec.trim().split(/\s+/).filter(Boolean).map((token) => {
    const match = /^(\w+):(\d{1,3})([hsbu])$/.exec(token);
    if (!match || +match[2] < 1 || +match[2] > 64) throw Error("Use NAME:width followed by h, s, b or u (1 to 64 bits). ");
    const [, name, width, type] = match;
    const field = bits.slice(offset, offset += Number(width));
    if (field.length !== +width) throw Error(`Not enough bits for ${name}.`);
    const number = BigInt(`0b${field}`);
    const value = type === "h" ? `0x${number.toString(16).padStart(Math.ceil(+width / 4), "0")}` :
      type === "s" ? BigInt.asIntN(+width, number) : type === "b" ? field : number;
    return `${name} = ${value}`;
  }).join(" · ");
}

/** Check common trailing checksums on complete octets only. */
export function matches(bits) {
  if (bits.length % 8 || bits.length < 16) return [];
  const data = bytes(bits), results = [];
  if ((data.slice(0, -1).reduce((a, b) => a + b, 0) & 255) === data.at(-1)) results.push("Sum-8");
  for (const [name, width, polynomial, seed] of [["CRC-8/SMBUS", 8, 7, 0], ["CRC-16/XMODEM", 16, 0x1021, 0], ["CRC-16/IBM-3740", 16, 0x1021, 65535]]) {
    if (bits.length <= width) continue;
    let crc = seed;
    for (const byte of data) {
      crc ^= byte << (width - 8);
      for (let i = 0; i < 8; i++) crc = ((crc << 1) ^ (crc & (1 << (width - 1)) ? polynomial : 0)) & ((1 << width) - 1);
    }
    if (!crc) results.push(name);
  }
  return results;
}

function integer(input, fallback) {
  return input.value === "" && !input.validity.badInput ? fallback : input.valueAsNumber;
}

function raster(canvas, bits, width, starts) {
  const rows = Math.ceil(bits.length / width);
  canvas.width = width;
  canvas.height = rows;
  canvas.style.width = `${width * 5}px`;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  const hit = new Set(starts);
  for (let i = 0; i < bits.length; i++) {
    // Preamble starts keep distinct light and dark shades for one and zero.
    ctx.fillStyle = hit.has(i) ? (bits[i] === "1" ? "#ffbf66" : "#633400") : (bits[i] === "1" ? "#fff" : "#171717");
    ctx.fillRect(i % width, Math.floor(i / width), 1, 1);
  }
}

/** Keep the original burst and a bounded reversible working copy in this panel only. */
export function bitBench() {
  const current = h("textarea", { rows: 2, maxlength: 8192, "aria-label": "Sliced bits" });
  const working = h("textarea", { rows: 2, readonly: true, "aria-label": "Working bits" });
  const other = h("textarea", { rows: 2, maxlength: 8192, "aria-label": "Comparison bits" });
  const spec = h("input", { placeholder: "ID:16h TEMP:12s CRC:8h", maxlength: 512, "aria-label": "Field format" });
  const offset = h("input", { type: "number", min: -8192, max: 8192, value: 0, "aria-label": "Alignment" });
  const width = h("input", { type: "number", min: 1, max: 256, value: 16, required: true });
  const find = h("input", { type: "search", maxlength: 256, placeholder: "Binary pattern" });
  const start = h("input", { type: "number", min: 0, placeholder: "0" });
  const end = h("input", { type: "number", min: 1, placeholder: "End of bits" });
  const canvas = h("canvas", { role: "img", "aria-label": "Bit raster", style: { "image-rendering": "pixelated", "max-width": "100%", display: "block" } });
  const scroll = h("div", { role: "region", "aria-label": "Scrollable bit raster", tabindex: "0", hidden: true,
    style: { "max-height": "16rem", overflow: "auto" } });
  const out = h("div"), error = h("p", { role: "status" });
  const found = h("p", { role: "status", "aria-label": "Preamble matches" });
  const checks = h("p", { role: "status", "aria-label": "Slice checks" });
  const history = h("p", { role: "status", "aria-label": "Transform steps" });
  const operations = ["NRZ", "Invert", "Differential", "Manchester", "Reflect bytes", "PN9"];
  const op = field("Transform", { "aria-label": "Transform", options: operations.map((name) => [name, name]) });
  const chosen = op.querySelector("select");
  let steps = [], at = 0, sourceError = "";
  const undo = button("Undo transform", () => { at--; show(); });
  const redo = button("Redo transform", () => { at++; show(); });
  const apply = button("Transform bits", () => {
    try {
      const next = transform(steps[at].bits, chosen.value);
      if (next !== steps[at].bits) {
        steps.splice(++at, steps.length, { bits: next, name: chosen.value });
      }
      show();
    } catch (e) { error.textContent = e.message; }
  });
  const keep = button("Keep for comparison", () => { other.value = working.value; show(); });

  function show() {
    out.replaceChildren();
    found.textContent = checks.textContent = "";
    error.textContent = sourceError;
    const bits = steps[at]?.bits ?? "";
    working.value = bits;
    undo.disabled = at === 0;
    redo.disabled = at + 1 >= steps.length;
    apply.disabled = !bits || at >= 64;
    keep.disabled = !bits;
    history.textContent = at ? `${at} of ${steps.length - 1} steps: ${steps.slice(1, at + 1).map(({ name }) => name).join(" → ")}`
      : steps.length > 1 ? "Original bits. Redo to restore transforms." : "";
    if (at === 64) history.append(". Undo or edit the source before applying more transforms.");
    scroll.hidden = !bits || !width.validity.valid;
    if (scroll.hidden) canvas.remove();
    if (!steps.length) return;
    const { length } = bits;
    start.max = Math.max(0, length - 1);
    end.max = length;
    const a = integer(start, 0), b = integer(end, length);
    if (Number.isInteger(a) && Number.isInteger(b) && 0 <= a && a < b && b <= length) {
      const slice = bits.slice(a, b);
      checks.textContent = slice.length < 16 || slice.length % 8 ? "Checks need at least two complete octets in the slice."
        : `Possible checks: ${matches(slice).join(", ") || "none"}`;
    } else if (length) checks.textContent = "Choose whole slice bounds within the working bits, with the end after the start.";
    const pattern = find.value.replace(/\s/g, ""), positions = [];
    if (pattern) {
      if (/^[01]+$/.test(pattern)) {
        for (let i = bits.indexOf(pattern); i !== -1; i = bits.indexOf(pattern, i + 1)) positions.push(i);
        found.textContent = positions.length ? `${positions.length} ${positions.length === 1 ? "match" : "matches"} at bit ${positions.slice(0, 24).join(", ")}${positions.length > 24 ? ", …" : ""}` : "No matching preamble or sync word.";
      } else found.textContent = "Enter a binary preamble or sync word.";
    }
    if (!scroll.hidden) {
      if (!canvas.parentElement) scroll.append(canvas);
      raster(canvas, bits, width.valueAsNumber, positions);
    }
    const raw = bytes(bits);
    out.append(h("p", {}, `${length} bits · ${raw.map(hex).join(" ")} · ${raw.map((b) => b >= 32 && b < 127 ? String.fromCharCode(b) : ".").join("")}`));
    try {
      if (other.value.trim()) {
        const reference = binary(other.value), shift = offset.valueAsNumber;
        if (!offset.validity.valid || !Number.isInteger(shift)) throw Error("Choose a whole bit offset.");
        const xor = [...bits].map((bit, i) => reference[i + shift] == null ? "." : bit ^ reference[i + shift]).join("");
        out.append(h("code", { "aria-label": "Aligned XOR" }, xor.split(/(1+)/).map((part) => part.startsWith("1") ? h("mark", {}, part) : part)));
      }
      out.append(h("p", {}, annotate(bits, spec.value)));
    } catch (e) { error.textContent = e.message; }
  }
  function useSource() {
    steps = [];
    at = 0;
    sourceError = start.value = end.value = "";
    if (current.value) {
      try { steps.push({ bits: binary(current.value) }); }
      catch (e) { sourceError = e.message; }
    }
    show();
  }
  current.addEventListener("input", useSource);
  for (const input of [other, spec, offset, width, find, start, end]) input.addEventListener("input", show);
  const element = h("div", { style: { "overflow-wrap": "anywhere" } }, h("h3", {}, "Bit bench"),
    h("div", { class: "acts" }, h("label", {}, "Sliced bits ", current), op, apply, undo, redo, keep),
    h("label", {}, "Working bits ", working), history,
    h("div", { class: "acts" }, h("label", {}, "Bits per row ", width), h("label", {}, "Preamble or sync word ", find)),
    h("p", { class: "quiet small" }, "Raster: dark is 0, light is 1; coloured cells mark the start of a match."), found, scroll,
    h("div", { class: "acts" }, h("label", {}, "Check start bit ", start), h("label", {}, "Check end bit (exclusive) ", end)), checks,
    h("p", { class: "quiet small" }, "Bit positions start at zero in the working copy. A matching check is not a decode."),
    h("div", { class: "acts" }, h("label", {}, "Comparison bits ", other), h("label", {}, "Alignment ", offset), h("label", {}, "Field format ", spec)), out, error);
  show();
  return {
    element,
    set(bits) { current.value = bits; useSource(); },
    setComparison(bits) { other.value = bits || ""; show(); },
    setPair(bits, comparison, shift = 0) {
      current.value = bits || "";
      other.value = comparison || "";
      offset.value = String(Number.isFinite(shift) ? shift : 0);
      useSource();
    },
  };
}
