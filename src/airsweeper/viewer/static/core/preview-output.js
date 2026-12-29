// PCM is already at the output device rate. Never allocate on the audio thread.
class PreviewOutput extends AudioWorkletProcessor {
  constructor() {
    super();
    this.index = 0;
    this.port.onmessage = (event) => { this.samples = event.data; };
  }
  process(_, outputs) {
    if (!this.samples) return true;
    const out = outputs[0][0];
    for (let i = 0; i < out.length && this.index < this.samples.length; i++) out[i] = this.samples[this.index++];
    if (this.index < this.samples.length) return true;
    this.port.postMessage("done");
    return false;
  }
}
registerProcessor("clip-preview", PreviewOutput);
