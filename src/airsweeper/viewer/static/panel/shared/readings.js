// Compare only text the viewer has already been allowed to show.
import { h } from "../../core/dom.js";

/** Indices of words in the second reading not shared in sequence with the first. */
export function differences(before, after) {
  const a = before.trim().split(/\s+/);
  const b = after.trim().split(/\s+/);
  const changed = new Set();
  // Do not build an unbounded quadratic table for long calls.
  if (a.length * b.length > 250000) {
    b.forEach((word, i) => { if (a[i] !== word) changed.add(i); });
    return changed;
  }
  const lengths = Array.from({ length: a.length + 1 }, () => new Uint32Array(b.length + 1));
  for (let i = 1; i <= a.length; i++) {
    for (let j = 1; j <= b.length; j++) {
      lengths[i][j] = a[i - 1] === b[j - 1] ? lengths[i - 1][j - 1] + 1 : Math.max(lengths[i - 1][j], lengths[i][j - 1]);
    }
  }
  let i = a.length;
  let j = b.length;
  while (j) {
    if (i && a[i - 1] === b[j - 1]) { i--; j--; }
    else if (i && lengths[i - 1][j] > lengths[i][j - 1]) i--;
    else changed.add(--j);
  }
  return changed;
}

/** Preserve spaces and punctuation. Mark words that differ, not the whole turn. */
export function compare(before, after) {
  if (!before || !after || before === after) return after;
  const changed = differences(before, after);
  let index = 0;
  return after.split(/(\s+)/).map((word) => word.trim() && changed.has(index++) ? h("mark", {}, word) : word);
}
