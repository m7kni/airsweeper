// Interactive inspection of stored frame bytes: offsets, hex, ASCII and byte spans.
import { h } from "./dom.js";
import { button } from "./parts.js";

const GROUPS = new Set(["header", "address", "control", "length", "opcode", "payload", "checksum", "ci", "ell", "tpl", "info", "other"]);
const groupOf = (group) => GROUPS.has(group) ? group : "other";
const hex2 = (byte) => byte.toString(16).padStart(2, "0");
const hex4 = (number) => number.toString(16).padStart(4, "0").toUpperCase();
const binary = (byte) => byte.toString(2).padStart(8, "0");
const printable = (byte) => byte >= 32 && byte < 127 ? String.fromCharCode(byte) : ".";

/** The exact bit sequence of these frame bytes, most significant bit of each byte first. */
export function bitsOf(hex) {
  const clean = String(hex ?? "").replace(/\s+/g, "").toLowerCase();
  if (!/^[0-9a-f]*$/.test(clean) || clean.length % 2) throw Error("The frame bytes are not valid hexadecimal.");
  return (clean.match(/../g) || []).map((pair) => binary(parseInt(pair, 16))).join("");
}

/** Select an element's contents, for the clipboard command that needs a selection. */
export function selectContents(node) {
  if (typeof getSelection !== "function") return;
  const range = document.createRange();
  range.selectNodeContents(node);
  const chosen = getSelection();
  chosen.removeAllRanges();
  chosen.addRange(range);
}

/** Copy without the clipboard API, which a browser has only over https or on this machine. */
function copyByCommand(text) {
  let filled = false;
  const fill = (event) => {
    event.clipboardData.setData("text/plain", text);
    event.preventDefault();
    filled = true;
  };
  document.addEventListener("copy", fill, { once: true });
  try {
    return document.execCommand("copy") && filled;
  } finally {
    document.removeEventListener("copy", fill);
  }
}

/** Copy text, falling back to a selection when the browser refuses the clipboard API. */
export async function copyText(text, selectNode) {
  try {
    if (globalThis.navigator?.clipboard) {
      await globalThis.navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Refused. The older way may still be allowed.
  }
  if (selectNode) selectContents(selectNode);
  return copyByCommand(text);
}

/** Save bytes as a file named after the frame. */
export function saveBytes(bytes, filename) {
  const url = URL.createObjectURL(new Blob([bytes]));
  h("a", { href: url, download: filename }).click();
  setTimeout(() => URL.revokeObjectURL(url), 10_000);
}

function cleanSpans(spans, size) {
  const found = [];
  for (const one of Array.isArray(spans) ? spans : []) {
    if (!one || typeof one !== "object") continue;
    const { start, end, name, label, group } = one;
    if (!Number.isInteger(start) || !Number.isInteger(end) || start < 0 || end <= start || end > size) continue;
    if (typeof name !== "string" || !name || typeof label !== "string" || !label) continue;
    found.push({ start, end, name, label, group: groupOf(group) });
  }
  return found.sort((a, b) => a.start - b.start || a.end - b.end);
}

/** Render the frame bytes with synchronised hex/ASCII hover, range selection and span overlays. */
export function hexInspector(hex, { spans = [], onOpenBitBench, name = "frame" } = {}) {
  const clean = String(hex ?? "").replace(/\s+/g, "").toLowerCase();
  if (!/^[0-9a-f]*$/.test(clean) || clean.length % 2) throw Error("The frame bytes are not valid hexadecimal.");
  const bytes = Uint8Array.from(clean.match(/../g) || [], (pair) => parseInt(pair, 16));
  const rawHex = [...bytes].map(hex2).join("");
  const spaced = [...bytes].map(hex2).join(" ");
  const ascii = [...bytes].map(printable).join("");
  const bits = [...bytes].map(binary).join("");
  const marks = cleanSpans(spans, bytes.length);
  const covered = new Array(bytes.length).fill(-1);
  marks.forEach((span, index) => {
    for (let i = span.start; i < span.end; i++) if (covered[i] === -1) covered[i] = index;
  });

  const status = h("p", { role: "status", class: "small hex-status" });
  const readout = h("p", { class: "hex-readout", "aria-live": "polite" }, "Hover or select bytes to inspect.");
  const source = h("pre", { class: "sr", "aria-hidden": "true" });
  const hexCells = [];
  const asciiCells = [];
  const pills = [];
  let hovered = null;
  let spanHover = null;
  let selected = null;
  let selecting = false;
  let anchor = null;

  const activeSpan = () => hovered !== null && covered[hovered] !== -1 ? covered[hovered] : spanHover;
  const preview = (list) => list.slice(0, 8).join(" ") + (list.length > 8 ? " …" : "");

  function describe(start, end) {
    const slice = [...bytes.slice(start, end)];
    const where = end - start === 1 ? `Offset ${hex4(start)}` : `Offsets ${hex4(start)}-${hex4(end - 1)} (${end - start} bytes)`;
    return `${where} · dec ${preview(slice)} · hex ${preview(slice.map((b) => hex2(b).toUpperCase()))} · bin ${preview(slice.map(binary))}`;
  }

  function updateReadout() {
    const spanIndex = activeSpan();
    const span = spanIndex !== null && spanIndex >= 0 ? marks[spanIndex] : null;
    if (hovered !== null) {
      const text = describe(hovered, hovered + 1);
      readout.textContent = span ? `${text} · ${span.label}` : text;
      return;
    }
    if (span && spanHover !== null && hovered === null) {
      readout.textContent = `Span ${span.label} (${span.name}) · ${describe(span.start, span.end)}`;
      return;
    }
    if (selected) {
      const text = describe(selected[0], selected[1]);
      const covering = covered[selected[0]] !== -1 ? marks[covered[selected[0]]] : null;
      readout.textContent = covering && covering.start <= selected[0] && covering.end >= selected[1]
        ? `${text} · ${covering.label}` : text;
      return;
    }
    readout.textContent = "Hover or select bytes to inspect.";
  }

  function paint() {
    const spanIndex = activeSpan();
    const span = spanIndex !== null && spanIndex >= 0 ? marks[spanIndex] : null;
    for (const cell of [...hexCells, ...asciiCells]) {
      const at = Number(cell.getAttribute("data-offset"));
      cell.classList.toggle("is-hover", hovered === at);
      cell.classList.toggle("is-selected", selected !== null && at >= selected[0] && at < selected[1]);
      cell.classList.toggle("is-span-hover", Boolean(span && at >= span.start && at < span.end));
    }
    pills.forEach((pill, index) => {
      pill.classList.toggle("is-active", index === spanIndex);
      pill.setAttribute("aria-pressed", String(index === spanIndex));
    });
    updateReadout();
  }

  function setSelection(start, end) {
    const low = Math.max(0, Math.min(start, end, bytes.length - 1));
    const high = Math.max(low + 1, Math.min(Math.max(start, end), bytes.length));
    selected = bytes.length ? [low, high] : null;
    paint();
  }

  function hover(index) {
    hovered = index;
    paint();
  }

  function leave(index) {
    if (hovered === index) hovered = null;
    paint();
  }

  function stopSelecting() {
    selecting = false;
  }

  function cell(tag, index, text, kind) {
    const at = covered[index] === -1 ? undefined : marks[covered[index]].group;
    const node = h(tag, {
      class: kind === "hex" ? "hex-byte" : "hex-ascii-char",
      "data-kind": kind,
      "data-offset": String(index),
      "data-group": at,
    }, text);
    const enter = () => hover(index);
    const exit = () => leave(index);
    node.addEventListener("pointerenter", enter);
    node.addEventListener("mouseenter", enter);
    node.addEventListener("pointerleave", exit);
    node.addEventListener("mouseleave", exit);
    node.addEventListener("pointerdown", (event) => {
      event.preventDefault?.();
      selecting = true;
      anchor = index;
      setSelection(index, index + 1);
      document.addEventListener("pointerup", stopSelecting, { once: true });
    });
    node.addEventListener("pointerenter", () => {
      if (selecting && anchor !== null) {
        setSelection(Math.min(anchor, index), Math.max(anchor, index) + 1);
      }
    });
    node.addEventListener("pointerup", stopSelecting);
    (kind === "hex" ? hexCells : asciiCells).push(node);
    return node;
  }

  const rows = [];
  for (let rowStart = 0; rowStart < bytes.length; rowStart += 16) {
    const row = h("div", { class: "hex-row" });
    for (let half = 0; half < 2; half++) {
      const start = rowStart + half * 8;
      if (start >= bytes.length) break;
      const halfRow = h("span", { class: "hex-half-row" });
      const offset = h("span", { class: half ? "hex-offset hex-offset-second" : "hex-offset" }, hex4(start));
      const hexHalf = h("span", { class: "hex-half" });
      const asciiHalf = h("span", { class: "hex-ascii-half" });
      for (let i = start; i < Math.min(start + 8, bytes.length); i++) {
        hexHalf.append(cell("span", i, hex2(bytes[i]).toUpperCase(), "hex"));
        if (i + 1 < Math.min(start + 8, bytes.length)) hexHalf.append(" ");
        asciiHalf.append(cell("span", i, printable(bytes[i]), "ascii"));
      }
      halfRow.append(offset, hexHalf, asciiHalf);
      row.append(halfRow);
    }
    rows.push(row);
  }

  const legend = marks.length > 0 && h("div", { class: "hex-legend", role: "group", "aria-label": "Byte spans" },
    marks.map((span, index) => {
      const pill = button(span.label, () => {
        hovered = null;
        spanHover = index;
        setSelection(span.start, span.end);
      }, { cls: "small hex-pill", aria: `${span.label}, bytes ${span.start} to ${span.end - 1}` });
      pill.setAttribute("data-group", span.group);
      pill.setAttribute("data-span", String(index));
      const enter = () => { spanHover = index; paint(); };
      const exit = () => { if (spanHover === index) spanHover = null; paint(); };
      pill.addEventListener("pointerenter", enter);
      pill.addEventListener("mouseenter", enter);
      pill.addEventListener("pointerleave", exit);
      pill.addEventListener("mouseleave", exit);
      pill.addEventListener("focus", enter);
      pill.addEventListener("blur", exit);
      pills.push(pill);
      return pill;
    }));

  async function copy(text, label) {
    status.textContent = "";
    source.textContent = text;
    const copied = await copyText(text, source);
    status.textContent = copied ? "Copied."
      : `Not copied, because the browser does not allow it. The ${label} is selected: press Ctrl+C or Cmd+C, or download them.`;
  }

  const toolbar = h("div", { class: "acts hex-actions" },
    h("span", { class: "badge hex-size" }, `${bytes.length} ${bytes.length === 1 ? "byte" : "bytes"} · ${bytes.length * 8} bits`),
    button("Copy hex", () => copy(rawHex, "hex"), { cls: "small" }),
    button("Copy spaced", () => copy(spaced, "hex"), { cls: "small" }),
    button("Copy ASCII", () => copy(ascii, "text"), { cls: "small" }),
    button("Download .bin", () => saveBytes(bytes, `${name}.bin`), { cls: "small", icon: "down" }),
    button("Open in Bit Bench", () => onOpenBitBench?.(bits), { cls: "small" }));

  const element = h("div", { class: "hex-inspector" },
    toolbar,
    legend,
    h("div", { class: "hex-grid", role: "group", "aria-label": `Frame bytes: ${bytes.length} bytes, ${bytes.length * 8} bits` }, rows),
    readout,
    status,
    source);
  paint();
  return element;
}
