// One measurement for both the waveform and Skip silence.
const SILENCE = 0.7; // seconds. A shorter pause belongs to the speech
const EDGE = 0.15; // seconds of it to keep on each side

/** RMS levels at 50 Hz and the intervals safe to skip, in seconds. */
export function measure(samples, rate) {
  const size = Math.max(1, Math.round(rate / 50));
  const levels = new Float32Array(Math.ceil(samples.length / size));
  for (let i = 0; i < levels.length; i++) {
    const from = i * size;
    const end = Math.min(samples.length, from + size);
    let sum = 0;
    for (let j = from; j < end; j++) sum += samples[j] ** 2;
    levels[i] = Math.sqrt(sum / (end - from));
  }
  const ordered = levels.slice().sort();
  const floor = ordered[Math.floor(levels.length / 10)];
  const gaps = [];
  const result = { levels, gaps, peak: ordered.at(-1), duration: samples.length / rate };
  // Without contrast there is no evidence of silence. A single loud click is not speech.
  const threshold = Math.max(0.001, floor * 2);
  if (!(ordered[Math.floor((levels.length - 1) * 0.98)] > threshold * 2)) return result;
  let start = null;
  for (let i = 0; i <= levels.length; i++) {
    if (levels[i] < threshold) start ??= i;
    else if (start !== null) {
      const from = start * size / rate;
      const to = Math.min(samples.length, i * size) / rate;
      if (to - from >= SILENCE) gaps.push([from + (start ? EDGE : 0), to - (i < levels.length ? EDGE : 0)]);
      start = null;
    }
  }
  return result;
}

/** Paint once per change, not once per playback tick. Played bars are darker than the rest. */
export function waveform(canvas) {
  let data;
  let frame;
  let progress = 0;
  function paint() {
    const width = canvas.width = Math.round(canvas.clientWidth * devicePixelRatio);
    const height = canvas.height = Math.round(canvas.clientHeight * devicePixelRatio);
    if (!width || !height || !data) return;
    const { levels, peak, duration, gaps } = data;
    const pen = canvas.getContext("2d");
    const colour = getComputedStyle(canvas).color;
    pen.fillStyle = colour;
    pen.globalAlpha = 0.18;
    for (const [from, to] of gaps) pen.fillRect(width * from / duration, 0, width * (to - from) / duration, height);
    const cut = Math.round(width * Math.max(0, Math.min(1, progress)));
    for (let x = 0; x < width; x++) {
      let level = 0;
      for (let i = Math.floor(x * levels.length / width); i < (x + 1) * levels.length / width; i++) {
        level = Math.max(level, levels[i]);
      }
      const h = peak ? height * level / peak : 0;
      pen.globalAlpha = x < cut ? 0.95 : 0.32;
      pen.fillStyle = colour;
      pen.fillRect(x, (height - h) / 2, 1, h);
    }
  }
  function schedule() {
    cancelAnimationFrame(frame);
    frame = requestAnimationFrame(paint);
  }
  new ResizeObserver(schedule).observe(canvas);
  new MutationObserver(schedule).observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
  return function update(wave, played) {
    if (!arguments.length) {
      data = undefined;
      progress = 0;
    } else {
      if (wave !== undefined) {
        data = wave;
        progress = 0;
      }
      if (played !== undefined) progress = played;
    }
    schedule();
  };
}
