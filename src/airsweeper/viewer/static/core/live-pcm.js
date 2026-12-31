// AudioWorklet: buffer 60 ms before starting, discard the oldest sound above 160 ms.
class LivePCM extends AudioWorkletProcessor {
  constructor() {
    super();
    this.left = new Float32Array(8192);
    this.right = new Float32Array(8192);
    this.read = this.write = this.report = 0;
    this.running = false;
    this.port.onmessage = ({ data }) => {
      const frame = new DataView(data);
      const rate = frame.getUint32(1, true);
      const stereo = Boolean(frame.getUint8(0) & 0x80);
      if (rate !== this.rate || stereo !== this.stereo) {
        this.rate = rate;
        this.stereo = stereo;
        this.read = this.write = 0;
        this.running = false;
      }
      for (let i = 5; i < data.byteLength; i += stereo ? 4 : 2) {
        const at = this.write++ % this.left.length;
        this.left[at] = frame.getInt16(i, true) / 32768;
        if (stereo) this.right[at] = frame.getInt16(i + 2, true) / 32768;
      }
      this.read = Math.max(this.read, this.write - Math.floor(rate * 0.16));
    };
  }
  process(inputs, outputs) {
    if (!this.running && this.write - this.read >= this.rate * 0.06) this.running = true;
    if (!this.running) return true;
    const [left, right] = outputs[this.stereo ? 1 : 0];
    for (let i = 0; i < left.length; i++) {
      const a = Math.floor(this.read);
      if (a + 1 >= this.write) { this.running = false; break; }
      const first = a % this.left.length, next = (a + 1) % this.left.length;
      const fraction = this.read - a;
      left[i] = this.left[first] + (this.left[next] - this.left[first]) * fraction;
      if (right) right[i] = this.right[first] + (this.right[next] - this.right[first]) * fraction;
      this.read += this.rate / sampleRate;
    }
    if (currentFrame >= this.report) {
      let peak = 0;
      for (const channel of outputs[this.stereo ? 1 : 0]) {
        for (const value of channel) peak = Math.max(peak, Math.abs(value));
      }
      this.port.postMessage({ frame: currentFrame, peak });
      this.report = currentFrame + sampleRate / 4;
    }
    return true;
  }
}
registerProcessor("live-pcm", LivePCM);
