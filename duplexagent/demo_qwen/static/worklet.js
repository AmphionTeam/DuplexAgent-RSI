// Audio worklets for the Qwen demo.
//
// mic-capture  : context rate -> 16 kHz PCM16 frames (20 ms). Fixed buffers, no
//                per-callback allocation (the previous version allocated a new
//                Float32Array every 128 samples and stuttered the render thread).
// pcm-player   : pull-based 24 kHz ring. DashScope streams faster than realtime
//                in bursts; scheduling one BufferSource per delta left gaps of
//                20-50 ms on every underrun (stuttering playback). A ring
//                plays continuously and just goes silent if the socket is late.

class MicCapture extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const o = (options && options.processorOptions) || {};
    this.targetRate = o.targetRate || 16000;
    this.frame = o.frame || 320;
    this.ratio = sampleRate / this.targetRate;
    this.cap = 16384;
    this.acc = new Float32Array(this.cap);
    this.accLen = 0;
    this.pos = 0;
    this.out = new Int16Array(this.frame);
    this.outPos = 0;
    this.rms = 0;
  }
  process(inputs) {
    const ch = inputs[0] && inputs[0][0];
    if (!ch) return true;
    if (this.accLen + ch.length > this.cap) {
      const keep = Math.max(0, (this.pos | 0) - 2);
      if (keep > 0) {
        this.acc.copyWithin(0, keep, this.accLen);
        this.accLen -= keep;
        this.pos -= keep;
      }
      if (this.accLen + ch.length > this.cap) {
        this.accLen = 0;
        this.pos = 0;
      }
    }
    this.acc.set(ch, this.accLen);
    this.accLen += ch.length;
    let s = 0;
    for (let i = 0; i < ch.length; i++) s += ch[i] * ch[i];
    this.rms = 0.8 * this.rms + 0.2 * Math.sqrt(s / ch.length);
    while (this.pos + this.ratio < this.accLen - 1) {
      const i = this.pos | 0;
      const f = this.pos - i;
      let v = this.acc[i] * (1 - f) + this.acc[i + 1] * f;
      if (v > 1) v = 1; else if (v < -1) v = -1;
      this.out[this.outPos++] = v < 0 ? (v * 32768) | 0 : (v * 32767) | 0;
      this.pos += this.ratio;
      if (this.outPos >= this.frame) {
        const copy = this.out.slice().buffer;
        this.port.postMessage({ pcm: copy, rms: this.rms }, [copy]);
        this.outPos = 0;
      }
    }
    return true;
  }
}

class PcmPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.cap = 24000 * 10; // 10 s: a long reply must not drop the tail
    this.buf = new Float32Array(this.cap);
    this.r = 0;
    this.w = 0;
    this.n = 0;
    this.started = false;
    this.preroll = 960; // 40 ms at 24 kHz: enough to absorb a jitter spike, not a noticeable lag
    this.frames = 0;
    this.srcRate = 24000;
    this.port.onmessage = (e) => {
      if (e.data && e.data.clear) {
        this.r = 0; this.w = 0; this.n = 0; this.started = false;
        return;
      }
      const src = e.data && e.data.pcm;
      if (!src) return;
      const i16 = new Int16Array(src);
      const cap = this.cap;
      const nOut = Math.max(1, Math.round(i16.length * sampleRate / this.srcRate));
      for (let o = 0; o < nOut; o++) {
        const pos = o * this.srcRate / sampleRate;
        const i = pos | 0;
        const f = pos - i;
        const a = i16[i] || 0;
        const b = i16[Math.min(i16.length - 1, i + 1)] || 0;
        if (this.n >= cap) { this.r = (this.r + 1) % cap; this.n--; }
        this.buf[this.w] = (a * (1 - f) + b * f) * (1 / 32768);
        this.w = (this.w + 1) % cap;
        this.n++;
      }
    };
  }
  process(_inputs, outputs) {
    const out = outputs[0] && outputs[0][0];
    if (!out) return true;
    if (!this.started) {
      if (this.n >= this.preroll) this.started = true;
      else {
        out.fill(0);
        return true;
      }
    }
    const cap = this.cap;
    let s = 0;
    for (let i = 0; i < out.length; i++) {
      if (this.n > 0) {
        const v = this.buf[this.r];
        out[i] = v;
        s += v * v;
        this.r = (this.r + 1) % cap;
        this.n--;
      } else {
        out[i] = 0;
      }
    }
    this.frames++;
    if (this.frames % 6 === 0) { // ~32 ms at 128-sample quantum
      this.port.postMessage({ rms: Math.sqrt(s / out.length), buffered: this.n / sampleRate });
    }
    return true;
  }
}

registerProcessor("mic-capture", MicCapture);
registerProcessor("pcm-player", PcmPlayer);
