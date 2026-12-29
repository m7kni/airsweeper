// Stream the authorised SigMF file. Retain only bounded mono output and filter state.
export function demodulator(mode, rate, frequency, outputRate) {
  const sideband = mode === "USB" ? 1500 : mode === "LSB" ? -1500 : 0;
  const bandwidth = sideband ? 1400 : mode === "CW" ? 250 : mode === "WFM" ? 90000 : 6000;
  const gain = 1 - Math.exp(-2 * Math.PI * bandwidth / rate);
  const low = 1 - Math.exp(-2 * Math.PI * Math.min(outputRate * 0.4, mode === "WFM" ? 15000 : 3500) / rate);
  const beat = sideband || (mode === "CW" ? 700 : 0);
  let i = 0, q = 0, i2 = 0, q2 = 0, dc = 0, audio = 0, n = 0;
  return (a, b) => {
    const angle = -2 * Math.PI * (frequency + sideband) * n / rate;
    const c = Math.cos(angle), s = Math.sin(angle);
    i += gain * (a * c - b * s - i);
    q += gain * (a * s + b * c - q);
    const lastI = i2, lastQ = q2;
    i2 += gain * (i - i2);
    q2 += gain * (q - q2);
    const shift = 2 * Math.PI * beat * n++ / rate;
    let value;
    if (beat) value = i2 * Math.cos(shift) - q2 * Math.sin(shift);
    else if (mode === "AM") value = Math.hypot(i2, q2);
    else value = Math.atan2(q2 * lastI - i2 * lastQ, i2 * lastI + q2 * lastQ) / Math.PI;
    dc += 0.002 * (value - dc);
    audio += low * (value - dc - audio);
    return audio;
  };
}

async function render({ url, clip, first = 0, count, frequency, mode, outputRate }) {
  const rate = clip.rate_hz, end = Math.min(clip.bytes / 4, first + (count ?? Infinity), first + rate * 30);
  if (!(first >= 0 && end > first)) throw Error("Choose a valid time range.");
  const response = await fetch(url, { mode: "same-origin", cache: "no-store", signal: AbortSignal.timeout(30000) });
  if (!response.ok || Number(response.headers.get("content-length")) !== clip.bytes) throw Error("This clip is not available.");
  const reader = response.body.getReader();
  const next = demodulator(mode, rate, (frequency ?? clip.centre_hz) - clip.centre_hz, outputRate);
  const pcm = new Float32Array(Math.ceil((end - first) * outputRate / rate));
  let seen = 0, written = 0, peak = 1e-6, tail = new Uint8Array();
  try {
    while (seen < end) {
      const { done, value } = await reader.read();
      if (done) throw Error("Incomplete clip.");
      const block = new Uint8Array(tail.length + value.length);
      block.set(tail);
      block.set(value, tail.length);
      const data = new DataView(block.buffer);
      tail = block.slice(block.length - block.length % 4);
      for (let j = 0; j + 4 <= block.length && seen < end; j += 4) {
        if (seen++ < first) continue;
        const sample = next(data.getInt16(j, true) / 32768, data.getInt16(j + 2, true) / 32768);
        peak = Math.max(peak, Math.abs(sample));
        while (written * rate < (seen - first) * outputRate) pcm[written++] = sample;
      }
    }
  } finally { await reader.cancel(); }
  for (let i = 0; i < pcm.length; i++) pcm[i] *= 0.15 / peak;
  return pcm;
}

self.onmessage = async (event) => {
  try {
    const pcm = await render(event.data);
    self.postMessage({ pcm }, [pcm.buffer]);
  } catch (error) { self.postMessage({ error: error.message }); }
};
