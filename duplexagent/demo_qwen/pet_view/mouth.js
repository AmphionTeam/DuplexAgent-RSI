// Mouth shapes from the audio she is actually playing.
// The five vowels come from a coarse formant guess (language-agnostic).
// HeadAudio (MIT, Mika Suominen) adds fifteen visemes when its model has loaded.
// The mapping onto VRM vowels follows open-annie's mouth.js.

import { Training } from "./headaudio/training.mjs";
import { HeadAudio } from "./headaudio/headaudio.mjs";

const VOWELS = ["aa", "ih", "ou", "ee", "oh"];
const VISEMES = ["aa", "E", "ih", "oh", "ou", "PP", "SS", "TH", "DD", "FF", "kk", "nn", "RR", "CH", "sil"];
const BANDS = [[250, 700], [700, 1200], [1200, 2200], [2200, 3600], [3600, 8000]];
const POSE = {
  aa: { aa: 1.0 },
  E: { ee: 0.7, aa: 0.3 },
  ih: { ih: 0.8, ee: 0.1 },
  oh: { oh: 0.9, aa: 0.1 },
  ou: { ou: 0.95 },
  PP: {},
  FF: { ih: 0.1 },
  TH: { ee: 0.22, aa: 0.08 },
  DD: { ee: 0.2, ih: 0.12 },
  kk: { ee: 0.18, aa: 0.14 },
  CH: { ou: 0.22, ih: 0.15 },
  SS: { ih: 0.25, ee: 0.06 },
  nn: { ih: 0.14, ee: 0.1 },
  RR: { ou: 0.22, oh: 0.12 },
  sil: {},
};
const VOWEL_OF = { aa: "aa", ih: "ih", ou: "ou", ee: "E", oh: "oh" };
const CLOSING = new Set(["PP", "FF", "sil"]);
const IS_VOWEL = new Set(["aa", "E", "ih", "oh", "ou"]);
const HA_PARAMS = { vadGateActiveDb: -45, vadGateInactiveDb: -55, speakerMeanHz: 150, silSensitivity: 1.2 };
const WORKLET = "/static/headaudio/headworklet.min.mjs";
const MODEL = "/static/headaudio/model-en-mixed.bin";

function clamp(v) {
  return Math.min(1, Math.max(0, v));
}

function bands(mag, binHz) {
  const e = BANDS.map(([lo, hi]) => {
    let s = 0;
    for (let i = Math.ceil(lo / binHz); i <= Math.min(mag.length - 1, Math.floor(hi / binHz)); i++) s += mag[i] * mag[i];
    return s;
  });
  const tot = e.reduce((a, b) => a + b, 0) || 1;
  return e.map((v) => v / tot);
}

export function vowelScores(r) {
  const [b1, b2, b3, b4, b5] = r;
  const s = {
    aa: 2.2 * b2 + 0.6 * b3 - 0.4 * b1,
    oh: 1.3 * b1 + 0.9 * b2 - 1.0 * b4,
    ou: 1.9 * b1 - 0.7 * b2 - 0.5 * b3,
    ee: 2.2 * b4 + 0.4 * b3 - 0.8 * b2,
    ih: 1.4 * b3 + 0.6 * b4 + 0.3 * b5 - 0.3 * b1,
  };
  const m = Math.max(...Object.values(s));
  let z = 0;
  for (const k in s) z += s[k] = Math.exp((s[k] - m) * 9);
  for (const k in s) s[k] /= z;
  return s;
}

function featuresFrom(timeDomain, mag, binHz) {
  let sq = 0;
  for (let i = 0; i < timeDomain.length; i++) sq += timeDomain[i] * timeDomain[i];
  const db = 10 * Math.log10(sq / timeDomain.length + 1e-12);
  return { amp: clamp((db + 40) / 20), db, vowels: vowelScores(bands(mag, binHz)) };
}

function visemeProbs(distances, visemeOf, out) {
  out.fill(Infinity);
  for (let i = 0; i < distances.length; i++) {
    const d = distances[i];
    if (d < out[visemeOf[i]]) out[visemeOf[i]] = d;
  }
  let m = Infinity;
  for (let v = 0; v < 15; v++) m = Math.min(m, out[v]);
  let z = 0;
  for (let v = 0; v < 15; v++) z += out[v] = Number.isFinite(out[v]) ? Math.exp((m - out[v]) / 3) : 0;
  for (let v = 0; v < 15; v++) out[v] /= z || 1;
  return out;
}

export class MouthInput {
  constructor() {
    this.energy = null;
    this.visemes = null;
    this.ready = null;
  }

  connect(ctx, source, side) {
    if (this.energy) return;
    const node = ctx.createAnalyser();
    node.fftSize = 1024;
    node.smoothingTimeConstant = 0;
    source.connect(node);
    this.energy = {
      node,
      td: new Float32Array(node.fftSize),
      fd: new Float32Array(node.frequencyBinCount),
      binHz: ctx.sampleRate / node.fftSize,
    };
    if (!side) return;
    const tap = ctx.createMediaStreamDestination();
    source.connect(tap);
    this.tap = tap;
    this.ready = this.#visemes(side, tap.stream);
  }

  close() {
    this.energy = null;
    this.visemes = null;
    this.ready = null;
    try { this.tap && this.tap.disconnect(); } catch (err) { /* the context may already be closed */ }
    this.tap = null;
  }

  async #visemes(side, stream) {
    try {
      await side.resume();
      await side.audioWorklet.addModule(WORKLET);
      const sideSrc = side.createMediaStreamSource(stream);
      const node = new HeadAudio(side, {
        processorOptions: { visemeEventsEnabled: true },
        parameterData: HA_PARAMS,
      });
      const training = new Training();
      const { model, buffer } = await training.loadModel(MODEL);
      const visemeOf = Uint8Array.from(model, (p) => p.viseme);
      node.port.postMessage({ event: "model", model }, [buffer]);
      const current = { p: null, at: 0 };
      const scratch = new Float32Array(15);
      node.onviseme = (data) => {
        if (!data?.distances?.length) return;
        visemeProbs(data.distances, visemeOf, scratch);
        current.p = Float32Array.from(scratch);
        current.at = performance.now();
      };
      node.onended = () => {
        current.p = null;
      };
      sideSrc.connect(node);
      this.visemes = current;
    } catch (err) {
      console.warn("visemes unavailable, using vowel bands", err);
    }
  }

  sample() {
    const e = this.energy;
    if (!e) return null;
    e.node.getFloatTimeDomainData(e.td);
    e.node.getFloatFrequencyData(e.fd);
    const mag = new Float32Array(e.fd.length);
    for (let i = 0; i < e.fd.length; i++) mag[i] = Math.pow(10, e.fd[i] / 20);
    const f = featuresFrom(e.td, mag, e.binHz);
    const v = this.visemes;
    if (v && v.p && performance.now() - v.at < 60) f.visemes = { p: v.p };
    return f;
  }
}

export class MouthRig {
  constructor() {
    this.w = Object.fromEntries(VOWELS.map((v) => [v, 0]));
    this.x = { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0, close: 0 };
    this.pool = new Float32Array(15);
    this.pooled = false;
    this.viseme = "sil";
  }

  update(f, dt) {
    const voiced = !!f && f.amp > 0.04;
    if (!voiced) this.pooled = false;
    const target = { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0, close: 0 };
    let top = "sil";
    if (voiced) {
      let r1 = "sil";
      let p1 = 0;
      let r2 = null;
      let p2 = 0;
      const consider = (v, p) => {
        if (p > p1) {
          r2 = r1;
          p2 = p1;
          r1 = v;
          p1 = p;
        } else if (p > p2) {
          r2 = v;
          p2 = p;
        }
      };
      if (f.visemes?.p) {
        const k = this.pooled ? 1 - Math.exp(-dt / 0.03) : 1;
        for (let i = 0; i < 15; i++) {
          const bias = i < 5 ? 1 + f.amp : 1;
          this.pool[i] += (f.visemes.p[i] * bias - this.pool[i]) * k;
        }
        this.pooled = true;
        VISEMES.forEach((v, i) => consider(v, this.pool[i]));
        if (r1 !== "PP" && this.pool[5] >= 0.5 * p1) {
          r2 = r1;
          p2 = p1;
          r1 = "PP";
          p1 = this.pool[5];
        }
      } else {
        for (const v of VOWELS) consider(VOWEL_OF[v], f.vowels[v]);
      }
      top = r1;
      const loud = 0.45 + 0.55 * clamp((f.amp - 0.04) / 0.96);
      const add = (v, share) => {
        const scale = IS_VOWEL.has(v) ? loud : 0.7 + 0.3 * loud;
        for (const ch in POSE[v]) target[ch] += POSE[v][ch] * share * scale;
      };
      add(r1, 1);
      if (r2 && !CLOSING.has(r1) && p1 > 0) add(r2, 0.35 * (p2 / p1));
      if (r1 === "PP") target.close = 1;
    }
    const closing = CLOSING.has(top);
    let sum = 0;
    for (const ch of ["aa", "ih", "ou", "ee", "oh", "close"]) {
      const tau = target[ch] > this.x[ch] ? 0.025 : closing ? 0.018 : 0.07;
      this.x[ch] += (target[ch] - this.x[ch]) * (1 - Math.exp(-dt / tau));
      if (ch !== "close") sum += this.x[ch];
    }
    const norm = sum > 1 ? 1 / sum : 1;
    for (const v of VOWELS) this.w[v] = clamp(this.x[v] * norm);
    this.viseme = top;
    return this.w;
  }
}
