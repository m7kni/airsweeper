// Collapse consecutive repeated receptions into one burst row. Pure, so Node tests can use it.
export const BURST_WINDOW_SECONDS = 5;

/** What must match for two rows to count as one burst, or null when nothing can repeat. */
export function burstKey(row) {
  const identity = row.primary_party || row.raw_hash || null;
  if (identity === null) return null;
  const protocol = row.type ?? row.protocol ?? "";
  const frequency = row.freq_hz ?? "";
  return `${protocol}\u0000${frequency}\u0000${identity}`;
}

/**
 * Collapse runs of consecutive rows with the same key whose times fall within one window.
 * groups keep the order they were shown in; spanSeconds is the absolute time from first to last.
 */
export function collapseBursts(rows, { windowSeconds = BURST_WINDOW_SECONDS } = {}) {
  const windowMs = windowSeconds * 1000;
  const made = [];
  for (const row of rows) {
    const key = burstKey(row);
    const at = Date.parse(row.t);
    const last = made.at(-1);
    if (key !== null && last && last.key === key && Number.isFinite(at) && Number.isFinite(last.firstTime)
        && Math.abs(at - last.firstTime) <= windowMs) {
      last.items.push(row);
      continue;
    }
    made.push({ key, items: [row], firstTime: at });
  }
  return made.map(({ key, items, firstTime }) => {
    const times = items.map((row) => Date.parse(row.t)).filter(Number.isFinite);
    const start = times.length ? Math.min(...times) : null;
    const end = times.length ? Math.max(...times) : null;
    const bestRow = items.reduce((best, row) => {
      if (!Number.isFinite(row.snr_db)) return best;
      if (!best || row.snr_db > best.snr_db) return row;
      return best;
    }, null);
    return {
      key,
      items,
      start,
      end,
      spanSeconds: start !== null && end !== null ? (end - start) / 1000 : null,
      bestSnr: bestRow?.snr_db ?? null,
      bestRow,
      firstTime,
    };
  });
}

/** The parts of a burst summary that every list shows. */
export function burstFacts(group) {
  return {
    count: group.items.length,
    span: group.spanSeconds === null ? null : `+${group.spanSeconds.toFixed(1)} s`,
    bestSnr: group.bestSnr === null ? null : `${Number(group.bestSnr.toFixed(1))} dB`,
  };
}
