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

function inspect({ clip, rate, start, stop, lower, upper, baud }) {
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
    const value = Math.atan2(q * prevI - i * prevQ, i * prevI + q * prevQ);
    values[n] = value;
    min = Math.min(min, value); max = Math.max(max, value);
    prevI = i; prevQ = q;
  }
  const eye = [], period = fs / baud;
  if (period >= 2 && period * 2 <= values.length && max > min) {
    // Vary the offset across blocks so a regular stride does not hide repeated phases.
    for (let n = 0; n < values.length; n += stride) {
      const at = Math.min(values.length - 1, n + (Math.floor(n / stride) % stride));
      eye.push([(at / period) % 2 - 1, 2 * (values[at] - min) / (max - min) - 1]);
    }
  }
  return { dots, eye };
}

self.onmessage = async ({ data }) => {
  try {
    if (data.url) loading = load(data.url, data.clip.bytes);
    samples = await loading;
    self.postMessage({ id: data.id, ...inspect(data) });
  } catch (error) { self.postMessage({ id: data.id, error: error.message }); }
};
