// AudioWorklet: buffer 60 ms before starting, discard the oldest sound above 160 ms.
class LivePCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.samples = new Float32Array(8192);
    this.read = this.write = this.report = 0;
    this.running = false;
    this.port.onmessage = ({ data }) => {
      const frame = new DataView(data);
      const rate = frame.getUint32(1, true);
      if (rate !== this.rate) {
        this.rate = rate;
        this.read = this.write = 0;
        this.running = false;
      }
      for (let i = 5; i < data.byteLength; i += 2) this.samples[this.write++ % this.samples.length] = frame.getInt16(i, true) / 32768;
      this.read = Math.max(this.read, this.write - Math.floor(rate * 0.16));
    };
  }
  process(inputs, outputs) {
    const output = outputs[0][0];
    if (!this.running && this.write - this.read >= this.rate * 0.06) this.running = true;
    if (!this.running) return true;
    for (let i = 0; i < output.length; i++) {
      const a = Math.floor(this.read);
      if (a + 1 >= this.write) { this.running = false; break; }
      const x = this.samples[a % this.samples.length], y = this.samples[(a + 1) % this.samples.length];
      output[i] = x + (y - x) * (this.read - a);
      this.read += this.rate / sampleRate;
    }
    if (currentFrame >= this.report) {
      let peak = 0;
      for (const value of output) peak = Math.max(peak, Math.abs(value));
      this.port.postMessage({ frame: currentFrame, peak });
      this.report = currentFrame + sampleRate / 4;
    }
    return true;
  }
}
registerProcessor("live-pcm", LivePCM);
