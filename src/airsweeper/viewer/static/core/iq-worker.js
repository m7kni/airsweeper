// One authorised SigMF cut per worker. No storage and no access to other clips.
let samples, loading;

async function load(url, size) {
  if (!(size > 0 && size <= 16 * 1024 * 1024 && size % 4 === 0)) throw Error("Choose a clip of at most 16 MiB.");
  const response = await fetch(url, { signal: AbortSignal.timeout(30000), cache: "no-store", mode: "same-origin" });
  if (!response.ok || Number(response.headers.get("content-length")) !== size) throw Error("This clip is no longer available at the stated size.");
  const buffer = await response.arrayBuffer();
  if (buffer.byteLength !== size) throw Error("Incomplete clip.");
  return new DataView(buffer);
}

function inspect({ clip, rate, start, stop, lower, upper, baud, modulation }) {
  const fs = clip.rate_hz, width = upper - lower;
  const first = Math.max(0, Math.floor((start - clip.first) * fs / rate));
  const end = Math.min(samples.byteLength / 4, Math.ceil((stop - clip.first) * fs / rate));
  if (end - first < 4 || !(width > 0 && width <= fs)) throw Error("Choose a wider band or longer interval.");
  // Mix the selected band to zero and smooth both components with a running boxcar.
  const step = 2 * Math.PI * (clip.centre_hz - (lower + upper) / 2) / fs;
  const length = Math.min(end - first, Math.max(1, Math.round(0.886 * fs / width)));
  const history = new Float32Array(2 * length), values = new Float32Array(end - first);
  const dots = [], stride = Math.max(1, Math.ceil(values.length / 1500));
  let i = 0, q = 0, prevI = 0, prevQ = 0, min = Infinity, max = -Infinity;
  for (let n = 0; n < values.length; n++) {
    const a = samples.getInt16(4 * (first + n), true) / 32768;
    const b = samples.getInt16(4 * (first + n) + 2, true) / 32768;
    const c = Math.cos(n * step), s = Math.sin(n * step), j = 2 * (n % length);
    i -= history[j]; q -= history[j + 1];
    i += history[j] = (a * c - b * s) / length;
    q += history[j + 1] = (a * s + b * c) / length;
    if (!(n % stride)) dots.push([i, q]);
    const value = modulation === "ASK" ? Math.hypot(i, q) : Math.atan2(q * prevI - i * prevQ, i * prevI + q * prevQ);
    values[n] = value;
    min = Math.min(min, value); max = Math.max(max, value);
    prevI = i; prevQ = q;
  }
  const eye = [], threshold = (min + max) / 2;
  const period = baud ? fs / baud : estimate(values, threshold);
  let bits = "";
  if (period >= 2 && period * 2 <= values.length && max > min) {
    for (let n = period / 2; n < values.length && bits.length < 8192; n += period) {
      bits += Number(values[Math.floor(n)] > threshold);
    }
    // Vary the offset across blocks so a regular stride does not hide repeated phases.
    for (let n = 0; n < values.length; n += stride) {
      const at = Math.min(values.length - 1, n + (Math.floor(n / stride) % stride));
      eye.push([(at / period) % 2 - 1, 2 * (values[at] - min) / (max - min) - 1]);
    }
  }
  return { dots, eye, bits, baud: bits ? fs / period : null };
}

// The most common distance between crossings is a hint, not a measured clock.
function estimate(values, threshold) {
  const runs = new Map();
  let last = 0;
  for (let n = 1; n < values.length; n++) {
    if ((values[n] > threshold) === (values[n - 1] > threshold)) continue;
    const width = n - last;
    if (last && width >= 2) runs.set(width, (runs.get(width) || 0) + 1);
    last = n;
  }
  const estimated = [...runs].sort((a, b) => b[1] - a[1] || a[0] - b[0])[0];
  // Each edge can move a sample either way. Fractional periods also
  // alternate between two adjacent widths, giving a spread of up to three.
  let sum = 0, count = 0;
  if (estimated) for (const [width, n] of runs) {
    if (Math.abs(width - estimated[0]) > Math.min(3, estimated[0] / 4)) continue;
    sum += width * n;
    count += n;
  }
  return count ? sum / count : 0;
}

self.onmessage = async ({ data }) => {
  try {
    if (data.url) loading = load(data.url, data.clip.bytes);
    samples = await loading;
    self.postMessage({ id: data.id, ...inspect(data) });
  } catch (error) { self.postMessage({ id: data.id, error: error.message }); }
};
