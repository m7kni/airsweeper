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

/** Keep candidate bursts in this panel only. The operator chooses the alignment. */
export function bitBench() {
  const current = h("textarea", { rows: 2, maxlength: 8192, "aria-label": "Sliced bits" });
  const other = h("textarea", { rows: 2, maxlength: 8192, "aria-label": "Comparison bits" });
  const spec = h("input", { placeholder: "ID:16h TEMP:12s CRC:8h", maxlength: 512, "aria-label": "Field format" });
  const offset = h("input", { type: "number", min: -8192, max: 8192, value: 0, "aria-label": "Alignment" });
  const out = h("div"), error = h("p", { role: "status" });
  const operations = ["NRZ", "Invert", "Differential", "Manchester", "Reflect bytes", "PN9"];
  const op = field("Transform", { "aria-label": "Transform", options: operations.map((name) => [name, name]) });
  function show(operation) {
    out.replaceChildren();
    error.textContent = "";
    try {
      const bits = transform(current.value, operation);
      if (operation) current.value = bits;
      const raw = bytes(bits);
      out.append(h("p", {}, `${bits.length} bits · ${raw.map(hex).join(" ")} · ${raw.map((b) => b >= 32 && b < 127 ? String.fromCharCode(b) : ".").join("")}`),
        h("p", {}, `Possible checks: ${matches(bits).join(", ") || "none"}`));
      if (other.value.trim()) {
        const reference = binary(other.value), shift = offset.valueAsNumber;
        if (!offset.validity.valid || !Number.isInteger(shift)) throw Error("Choose a whole bit offset.");
        const xor = [...bits].map((bit, i) => reference[i + shift] == null ? "." : bit ^ reference[i + shift]).join("");
        out.append(h("code", { "aria-label": "Aligned XOR" }, xor.split(/(1+)/).map((part) => part.startsWith("1") ? h("mark", {}, part) : part)));
      }
      out.append(h("p", {}, annotate(bits, spec.value)));
    } catch (e) { error.textContent = e.message; }
  }
  for (const input of [current, other, spec, offset]) input.addEventListener("input", () => show());
  const element = h("div", { style: { "overflow-wrap": "anywhere" } }, h("h3", {}, "Bit bench"),
    h("div", { class: "acts" }, h("label", {}, "Sliced bits ", current), op,
      button("Transform bits", () => show(op.querySelector("select").value)),
      button("Keep for comparison", () => { other.value = current.value; show(); })),
    h("div", { class: "acts" }, h("label", {}, "Comparison bits ", other), h("label", {}, "Alignment ", offset), h("label", {}, "Field format ", spec)), out, error);
  return { element, set(bits) {
    current.value = bits;
    if (bits) show();
    else { out.replaceChildren(); error.textContent = ""; }
  } };
}
