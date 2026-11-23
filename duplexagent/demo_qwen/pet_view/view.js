/* Desktop companion character.
   Vivi (CC0) plus the open-annie motion pack (CC0).
   Co-speech phrases land on syllable onsets, listening nods at the user's pauses,
   the mouth follows vowels and visemes in the playback, clip changes inertialise,
   and a body guard keeps the hands out of the skirt.
   Face and the named gestures come from stage events. */
import * as THREE from "three";
import { GLTFLoader } from "three/addons/loaders/GLTFLoader.js";
import { VRMLoaderPlugin, VRMUtils } from "@pixiv/three-vrm";
import { Inertializer, Pose } from "./inertia.js";
import { CollisionGuard } from "./body-collide.js";
import { GestureScheduler } from "./gestures.js";
import { MouthInput, MouthRig } from "./mouth.js";

const MODEL = "/static/avatars/vivi/model.vrm";
const PACK = "/static/motions/annie-blender/";

const PRESETS = ["happy", "angry", "sad", "relaxed", "surprised"];
const FACE_TIMING = {
  alert: { onset: 0.12, release: 0.3 },
  warm: { onset: 0.3, release: 0.42 },
  down: { onset: 0.45, release: 0.6 },
  hot: { onset: 0.25, release: 0.42 },
  calm: { onset: 0.25, release: 0.42 },
};
const FACES = {
  neutral: { w: {}, family: "calm" },
  happy: { w: { happy: 0.7 }, family: "warm" },
  joyful: { w: { happy: 1 }, family: "warm" },
  amused: { w: { happy: 0.5, relaxed: 0.3 }, family: "warm" },
  relieved: { w: { relaxed: 0.65, happy: 0.3 }, family: "warm" },
  proud: { w: { happy: 0.55, relaxed: 0.3 }, family: "warm" },
  tender: { w: { relaxed: 0.55, happy: 0.3 }, family: "warm" },
  playful: { w: { happy: 0.6, relaxed: 0.2 }, family: "warm" },
  sad: { w: { sad: 1 }, family: "down" },
  concerned: { w: { sad: 0.75, surprised: 0.15 }, family: "down" },
  hurt: { w: { sad: 0.7, angry: 0.15 }, family: "down" },
  angry: { w: { angry: 0.8 }, family: "hot" },
  annoyed: { w: { angry: 0.4, relaxed: 0.1 }, family: "hot" },
  skeptical: { w: { angry: 0.2, relaxed: 0.25 }, family: "hot" },
  surprised: { w: { surprised: 0.85 }, family: "alert" },
  shocked: { w: { surprised: 1, sad: 0.1 }, family: "alert" },
  afraid: { w: { surprised: 0.5, sad: 0.4 }, family: "alert" },
  curious: { w: { surprised: 0.25, happy: 0.15 }, family: "alert" },
  thinking: { w: { relaxed: 0.2 }, family: "calm" },
  embarrassed: { w: { happy: 0.35, sad: 0.2 }, family: "calm" },
  sleepy: { w: { relaxed: 0.8 }, family: "calm" },
  bored: { w: { relaxed: 0.4, sad: 0.15 }, family: "calm" },
};
const TALK = {
  gentle: ["talk_calm_1", "talk_calm_2", "talk_calm_3"],
  moderate: ["talk_animated_1", "talk_animated_2", "talk_animated_3"],
  high: ["talk_excited_1", "talk_excited_2"],
};
// Talk clips are Annie's absolute pose. On Vivi that hoists both hands in front
// of the chest for the whole utterance. Keep most of the idle body and take only
// a fraction of the arm pose. Fingers still follow Annie's hand shapes in full.
const TALK_BONE_W = {
  spine: 0.35,
  chest: 0.4,
  upperChest: 0.45,
  neck: 0.3,
  head: 0.25,
  arm: 0.16,
};
const HEADS = {
  nod: { d: 1.0, f: (t) => [9 * Math.sin(t * Math.PI * 4) * Math.sin((t * Math.PI) / 1.0), 0, 0] },
  shake: { d: 1.1, f: (t) => [0, 11 * Math.sin(t * Math.PI * 4.4) * Math.sin((t * Math.PI) / 1.1), 0] },
  tilt: { d: 2.2, f: (t) => [4 * Math.sin((t * Math.PI) / 2.2), 0, 9 * Math.sin((t * Math.PI) / 2.2)] },
  duck: { d: 1.6, f: (t) => [10 * Math.sin((t * Math.PI) / 1.6), 0, -5 * Math.sin((t * Math.PI) / 1.6)] },
  bnod: { d: 0.75, f: (t) => [4.5 * Math.sin((t * Math.PI) / 0.75) ** 2, 0, 0] },
  btilt: { d: 2.6, f: (t, s) => [1.5 * Math.sin((t * Math.PI) / 2.6), 1.2 * s * Math.sin((t * Math.PI) / 2.6), 5.5 * s * Math.sin((t * Math.PI) / 2.6)] },
};
const REACTION_HEAD = { agree: "nod", disagree: "shake", empathize: "tilt", ponder: "tilt", bashful: "duck", scoff: "shake" };
const IDLES = ["idle_a", "idle_b", "idle_c"];
// Frame of each idle whose hips sit nearest the clip's average stance.
// The idle loops are a full-body weight shift. That shift is what rocks her
// left and right through a long answer. While speaking, hold this frame.
const STEADY_FRAME = { idle_a: 13, idle_b: 64, idle_c: 166 };
const LISTENS = ["listen_a", "listen_b"];
const FIDGETS = ["fidget_hair", "fidget_glance", "fidget_rock", "fidget_clasp", "fidget_stretch", "fidget_sleeve", "fidget_hips"];
// Quieter beats between thinking poses while a tool is running.
const WORK_ASIDES = ["fidget_glance", "fidget_clasp", "fidget_sleeve", "fidget_hair"];

const state = {
  speaking: false,
  listening: false,
  working: false,
  live: false,
  outLevel: 0,
  inLevel: 0,
  userSpeaking: false,
  said: "",
  caption: "",
  jevFace: "",
  shownFace: "",
  faceIntensity: 1,
  faceDirty: false,
  jevEnergy: "moderate",
  cue: null,
  recoilUntil: 0,
  performing: false,
  pose: "idle",
};

const $ = (id) => document.getElementById(id);

function poseNow(now) {
  if (now < state.recoilUntil) return "recoil";
  if (state.speaking) return "speak";
  if (state.listening) return "listen";
  if (state.working) return "work";
  return "idle";
}

function paintCue(now) {
  const cue = $("pet-cue");
  const line = $("pet-line");
  const pose = poseNow(now);
  state.pose = pose;
  if (cue) {
    const bits = [pose];
    if (state.shownFace) bits.push(state.shownFace);
    if (state.jevEnergy && state.jevEnergy !== "moderate") bits.push(state.jevEnergy);
    cue.textContent = bits.join(" · ");
  }
  if (!line || line.dataset.lock === "1") return;
  if (state.caption) line.textContent = state.caption;
  else if (!state.live) line.textContent = "Click the mic, then talk. Drag the character anywhere.";
  else if (pose === "listen") line.textContent = "Listening";
  else if (pose === "work") line.textContent = "Working on it";
  else if (pose === "recoil") line.textContent = "…";
  else line.textContent = "Ready";
}

function sync(s) {
  state.speaking = !!s.speaking;
  state.listening = !!s.listening;
  state.working = !!s.working;
  state.live = !!s.live;
  state.outLevel = s.outLevel || 0;
  state.inLevel = s.inLevel || 0;
  state.userSpeaking = !!s.userSpeaking;
  state.caption = s.caption || "";
  paintCue(performance.now());
}

const mouthInput = new MouthInput();
let stageGestures = null;

function note(ev) {
  if (!ev) return;
  if (ev.type === "trace" && ev.stream === "frontend" && ev.kind === "agent_transcript" && ev.text) {
    state.said = String(ev.text);
    stageGestures?.transcript(state.said, performance.now() / 1000);
  } else if (ev.type === "trace" && ev.stream === "frontend" && ev.kind === "agent_speech_stopped") {
    state.said = "";
  }
  if (ev.type === "audio.clear") {
    const reason = ev.reason || "";
    // perform: she was asked to act, so drop a flinch that already started.
    // tail: the sentence had already finished and only the speaker buffer was left.
    // response_*: the receipt for a reply that is already over. Once an action is
    // playing, that receipt must not put the flinch back on.
    const bookkeeping = reason === "tail" || (reason.startsWith("response_") && state.performing);
    if (reason === "perform") state.recoilUntil = 0;
    else if (!bookkeeping && (state.speaking || state.pose === "speak" || state.performing)) state.recoilUntil = performance.now() + 1500;
  }
  if (ev.type === "stage") {
    if (FACES[ev.face]) {
      state.jevFace = ev.face;
      state.faceIntensity = typeof ev.intensity === "number" ? ev.intensity : 1;
      state.faceDirty = true;
    }
    if (TALK[ev.energy] || ev.energy === "calm" || ev.energy === "normal" || ev.energy === "bright") state.jevEnergy = ev.energy;
    if (ev.clip || ev.reaction) state.cue = { clip: ev.clip || "", reaction: ev.reaction || "", perform: !!ev.perform };
  }
  paintCue(performance.now());
}

function attachAudio(ctx, node, side) {
  mouthInput.connect(ctx, node, side);
}

function detachAudio() {
  mouthInput.close();
}

window.DuplexPet = { sync, note, attachAudio, detachAudio };
paintCue(performance.now());

const canvas = $("pet-canvas");
if (!canvas) throw new Error("pet canvas missing");

const renderer = new THREE.WebGLRenderer({ canvas, alpha: true, antialias: true });
renderer.setClearColor(0x000000, 0);
renderer.outputColorSpace = THREE.SRGBColorSpace;
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));

const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(26, 1, 0.05, 20);
scene.add(new THREE.HemisphereLight(0xfff7f2, 0xb9c0c8, 0.95));
const key = new THREE.DirectionalLight(0xfff5ee, 1.15);
key.position.set(0.7, 1.8, 1.4);
scene.add(key);
const rim = new THREE.DirectionalLight(0xd7e4ff, 0.45);
rim.position.set(-1.4, 1.2, -0.8);
scene.add(rim);

function resize() {
  const w = canvas.clientWidth || 280;
  const h = canvas.clientHeight || 320;
  if (canvas.width !== Math.floor(w * renderer.getPixelRatio()) || canvas.height !== Math.floor(h * renderer.getPixelRatio())) {
    renderer.setSize(w, h, false);
  }
  camera.aspect = w / Math.max(1, h);
  camera.updateProjectionMatrix();
}
resize();
new ResizeObserver(resize).observe(canvas.parentElement || canvas);

function latinShare(text) {
  let cjk = 0;
  let lat = 0;
  for (const ch of text || "") {
    if (/[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]/.test(ch)) cjk++;
    else if (/[A-Za-z]/.test(ch)) lat++;
  }
  if (!cjk && !lat) return 0;
  return lat / (cjk + lat);
}
function isFinger(bone) {
  return /(Thumb|Index|Middle|Ring|Little)/.test(bone);
}
function isGestureArm(bone) {
  return /^(left|right)(Shoulder|UpperArm|LowerArm|Hand|Thumb|Index|Middle|Ring|Little)/.test(bone);
}
function pick(list, prev) {
  const pool = list.filter((n) => n !== prev);
  const src = pool.length ? pool : list;
  return src[Math.floor(Math.random() * src.length)];
}

class Sampler {
  constructor(vrm, data, fill) {
    const f = vrm.meta?.metaVersion === "1" ? 1 : -1;
    this.fps = data.fps;
    this.frames = data.frames ?? Math.round(data.duration * data.fps);
    this.loop = !!data.loop;
    this.duration = this.loop ? this.frames / this.fps : Math.max(0.01, (this.frames - 1) / this.fps);
    this.bones = {};
    for (const [b, a] of Object.entries(data.bones || {})) {
      const v = new Float32Array(a.length);
      for (let i = 0; i < a.length; i += 4) {
        v[i] = f * a[i];
        v[i + 1] = a[i + 1];
        v[i + 2] = f * a[i + 2];
        v[i + 3] = a[i + 3];
      }
      this.bones[b] = v;
    }
    this.fill = {};
    for (const [b, q] of Object.entries(fill || {})) {
      if (!this.bones[b]) this.fill[b] = q;
    }
    const hp = data.hips_position;
    const hips = vrm.humanoid.getNormalizedBoneNode("hips");
    if (hp && hips) {
      const r = hips.position;
      const v = new Float32Array(this.frames * 3);
      for (let i = 0; i < this.frames; i++) {
        v[i * 3] = r.x + f * hp[i * 3];
        v[i * 3 + 1] = r.y + hp[i * 3 + 1];
        v[i * 3 + 2] = r.z + f * hp[i * 3 + 2];
      }
      this.hips = v;
    }
    this._a = new THREE.Quaternion();
    this._b = new THREE.Quaternion();
  }

  frame(t) {
    let x = t * this.fps;
    const n = this.frames;
    if (this.loop) x = ((x % n) + n) % n;
    else x = Math.min(Math.max(x, 0), n - 1);
    const i0 = Math.floor(x);
    const i1 = this.loop ? (i0 + 1) % n : Math.min(i0 + 1, n - 1);
    return [i0, i1, x - i0];
  }

  sample(t, out) {
    const [i0, i1, u] = this.frame(t);
    for (const b in this.bones) {
      const v = this.bones[b];
      const q = out[b] || (out[b] = new THREE.Quaternion());
      this._a.fromArray(v, i0 * 4);
      this._b.fromArray(v, i1 * 4);
      q.slerpQuaternions(this._a, this._b, u);
    }
    for (const b in this.fill) (out[b] || (out[b] = new THREE.Quaternion())).copy(this.fill[b]);
    return out;
  }

  hipsAt(t, v) {
    if (!this.hips) return false;
    const [i0, i1, u] = this.frame(t);
    const h = this.hips;
    v.set(
      h[i0 * 3] + (h[i1 * 3] - h[i0 * 3]) * u,
      h[i0 * 3 + 1] + (h[i1 * 3 + 1] - h[i0 * 3 + 1]) * u,
      h[i0 * 3 + 2] + (h[i1 * 3 + 2] - h[i0 * 3 + 2]) * u,
    );
    return true;
  }
}

function handPose(vrm, hands) {
  const f = vrm.meta?.metaVersion === "1" ? 1 : -1;
  const out = {};
  for (const [b, a] of Object.entries(hands || {})) {
    out[b] = new THREE.Quaternion(f * a[0], a[1], f * a[2], a[3]);
  }
  return out;
}

function alias(em, name) {
  if (!em) return null;
  if (em.getExpression(name)) return name;
  const cap = name[0].toUpperCase() + name.slice(1);
  if (em.getExpression(cap)) return cap;
  return null;
}

function energyBucket(name) {
  if (name === "gentle" || name === "calm") return "gentle";
  if (name === "high" || name === "bright") return "high";
  return "moderate";
}

function clamp01(v) {
  return Math.min(1, Math.max(0, v));
}
function easeInOut(t) {
  const x = clamp01(t);
  return x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2;
}

class FaceDirector {
  constructor() {
    this.displayed = Object.fromEntries(PRESETS.map((k) => [k, 0]));
    this.from = { ...this.displayed };
    this.cur = null;
    this.pending = null;
    this.lastChange = -Infinity;
  }

  set(name, intensity, now) {
    const face = FACES[name];
    if (!face) return;
    if (this.cur && this.cur.name === name) {
      this.cur.holdUntil = Math.min(now + 4.5, this.cur.t0 + 13.5);
      this.cur.intensity = Math.max(this.cur.intensity, intensity);
      return;
    }
    const urgent = face.family === "alert";
    if (!urgent && now - this.lastChange < 1.1) {
      this.pending = { name, intensity };
      return;
    }
    this.#start(name, intensity, now);
  }

  #start(name, intensity, now) {
    this.from = { ...this.displayed };
    const timing = FACE_TIMING[FACES[name].family] || FACE_TIMING.calm;
    this.cur = {
      name,
      t0: now,
      timing,
      intensity,
      apexEnd: now + timing.onset + 0.6 + Math.random() * 0.6,
      sustain: 0.55 + Math.random() * 0.3,
      gain: 0.88 + Math.random() * 0.24,
      holdUntil: now + 4.5,
    };
    this.lastChange = now;
    this.pending = null;
  }

  release(name, now) {
    if (this.cur && this.cur.name === name) this.cur.holdUntil = now;
    if (this.pending && this.pending.name === name) this.pending = null;
  }

  update(now, dt, speaking) {
    if (this.pending && now - this.lastChange >= 1.1) this.#start(this.pending.name, this.pending.intensity, now);
    const target = Object.fromEntries(PRESETS.map((p) => [p, 0]));
    let blendFrom = 0;
    const c = this.cur;
    if (c) {
      const t = now - c.t0;
      let env = c.sustain;
      if (t < c.timing.onset) {
        env = 1;
        blendFrom = 1 - easeInOut(t / c.timing.onset);
      } else if (now < c.apexEnd) env = 1;
      else if (now < c.holdUntil) env = 1 + (c.sustain - 1) * easeInOut((now - c.apexEnd) / 0.5);
      else env = c.sustain * (1 - easeInOut((now - c.holdUntil) / c.timing.release));
      if (now > c.holdUntil + c.timing.release) this.cur = null;
      const w = FACES[c.name].w;
      for (const p in w) target[p] = clamp01(w[p] * env * c.gain * c.intensity * 0.85);
    }
    const scale = speaking ? 0.85 : 1;
    const k = 1 - Math.exp(-dt / 0.3);
    for (const p of PRESETS) {
      const mixed = (target[p] * (1 - blendFrom) + this.from[p] * blendFrom) * scale;
      this.displayed[p] += (mixed - this.displayed[p]) * k;
    }
    return this.displayed;
  }
}

async function boot() {
  const line = $("pet-line");
  if (line) {
    line.dataset.lock = "1";
    line.textContent = "Loading character…";
  }
  const loader = new GLTFLoader();
  loader.register((parser) => new VRMLoaderPlugin(parser));
  let gltf;
  let pack;
  try {
    [gltf, pack] = await Promise.all([
      loader.loadAsync(MODEL),
      fetch(PACK + "pack.json").then((r) => {
        if (!r.ok) throw new Error("motion pack " + r.status);
        return r.json();
      }),
    ]);
  } catch (err) {
    if (line) line.textContent = "Character failed to load";
    console.error(err);
    return;
  }
  const wanted = Object.keys(pack.clips);
  const files = await Promise.all(wanted.map((name) => fetch(PACK + pack.clips[name].file).then((r) => r.json())));
  const vrm = gltf.userData.vrm;
  VRMUtils.removeUnnecessaryVertices(gltf.scene);
  VRMUtils.rotateVRM0(vrm);
  vrm.scene.traverse((o) => {
    if (o.isMesh) o.frustumCulled = false;
  });
  if (vrm.lookAt) vrm.lookAt.autoUpdate = false;
  scene.add(vrm.scene);
  vrm.update(0);
  let guard = null;
  try {
    guard = new CollisionGuard(vrm);
  } catch (err) {
    console.error("body guard unavailable", err);
  }

  const em = vrm.expressionManager;
  const names = {};
  for (const n of ["happy", "angry", "sad", "relaxed", "surprised", "aa", "ee", "ih", "oh", "ou", "blink"]) {
    names[n] = alias(em, n);
    const expr = names[n] && em.getExpression(names[n]);
    if (expr && (n === "happy" || n === "angry" || n === "sad" || n === "relaxed" || n === "surprised")) expr.overrideMouth = "none";
  }
  const hands = handPose(vrm, pack.hands);
  const clips = {};
  wanted.forEach((name, i) => {
    clips[name] = new Sampler(vrm, files[i], hands);
  });

  const nodes = {};
  const goal = {};
  const talkGoal = {};
  const hipsNode = vrm.humanoid.getNormalizedBoneNode("hips");
  const hipsRest = hipsNode ? hipsNode.position.clone() : new THREE.Vector3();
  const hipsGoal = hipsRest.clone();
  const boneNames = new Set(Object.keys(hands));
  for (const c of Object.values(clips)) for (const b of Object.keys(c.bones)) boneNames.add(b);
  for (const b of boneNames) {
    const node = vrm.humanoid.getNormalizedBoneNode(b);
    if (!node) continue;
    nodes[b] = node;
    goal[b] = node.quaternion.clone();
  }
  const boneList = Object.keys(nodes);
  const inert = new Inertializer(boneList.length);
  const poseQ = new Pose(boneList.length);
  const prevQ = new Pose(boneList.length);
  const phrases = [];
  for (const [name, meta] of Object.entries(pack.clips)) {
    if (meta.layer !== "gesture" || !clips[name]) continue;
    phrases.push({
      name,
      duration: clips[name].duration,
      prep_end: meta.prep_end ?? 0.3,
      stroke: meta.stroke ?? meta.prep_end ?? 0.5,
      strokes: meta.strokes,
      kind: meta.kind || "beat",
      energy: meta.energy,
      hands: meta.hands,
      rest: meta.rest,
      when: meta.when || "",
      contact: !!meta.contact,
    });
  }
  const gestures = new GestureScheduler(phrases);
  stageGestures = gestures;
  const mouth = new MouthRig();
  // Annie's open-hand finger pose (both hands) and the wave's closed/open right hand.
  // Used so speaking fingers are not stuck on one idle curl, and each wave flap flexes them.
  const openFingers = {};
  const waveClosed = {};
  const waveOpen = {};
  const fingerScratch = {};
  if (clips.g_open_both) {
    clips.g_open_both.sample(20 / (clips.g_open_both.fps || 30), fingerScratch);
    for (const b in fingerScratch) if (isFinger(b)) openFingers[b] = fingerScratch[b].clone();
  }
  if (clips.wave) {
    const fps = clips.wave.fps || 30;
    clips.wave.sample(8 / fps, fingerScratch);
    for (const b in fingerScratch) if (b.startsWith("right") && isFinger(b)) waveClosed[b] = fingerScratch[b].clone();
    clips.wave.sample(28 / fps, fingerScratch);
    for (const b in fingerScratch) if (b.startsWith("right") && isFinger(b)) waveOpen[b] = fingerScratch[b].clone();
  }
  let backchannel = null;

  let baseName = "idle_a";
  let baseT = 0;
  let speakT = null;
  let talkName = "";
  let talkT = 0;
  let overName = "";
  let overT = 0;
  let overKind = "";
  let nextFidget = 6 + Math.random() * 5;
  let calmFor = 0;
  // While a tool runs, think once and linger in the crossed-arms pose, then
  // stand normally for a while before the next beat. Looping think immediately
  // reads as the same gesture restarting.
  let workRestUntil = 0;
  let workHoldLeft = 0;
  let workPreferThink = true;
  let workFace = false;
  let recoilFace = false;
  let headGesture = null;
  const faces = new FaceDirector();
  const flip = vrm.meta?.metaVersion === "1" ? 1 : -1;
  const headEuler = new THREE.Euler();
  const headQuat = new THREE.Quaternion();
  let blinkT = -1;
  let nextBlink = 1.6;
  let last = performance.now();

  function sourceKey() {
    return baseName + "|" + talkName + "|" + overName;
  }
  let key = sourceKey();

  let motionStamp = "";
  let shownPhrase = "";

  function report(row) {
    const fn = window.DuplexPetReport;
    if (typeof fn === "function") fn(row);
  }

  function motionSource(kind) {
    if (kind === "jev" || kind === "perform") return kind;
    return "rule";
  }

  function motionRequest(source, name, adopted, reason, pose) {
    report({
      kind: "motion",
      source: source || "rule",
      name: name || "",
      adopted: !!adopted,
      reason: reason || "",
      pose: pose || "",
      overlay: overName,
      overlayKind: overKind,
    });
  }

  function beginOverlay(name, kind) {
    if (!clips[name]) return false;
    overName = name;
    overT = 0;
    overKind = kind;
    return true;
  }

  function frameCamera() {
    const head = vrm.humanoid.getRawBoneNode("head");
    if (!head) return;
    vrm.scene.updateWorldMatrix(true, true);
    const p = new THREE.Vector3();
    head.getWorldPosition(p);
    const look = new THREE.Vector3(p.x, p.y - 0.22, p.z);
    camera.position.set(look.x, look.y + 0.02, look.z + 1.85);
    camera.lookAt(look);
    camera.updateProjectionMatrix();
  }

  function tick(now) {
    const dt = Math.min(0.05, (now - last) / 1000);
    last = now;
    const pose = poseNow(now);
    const energy = energyBucket(state.jevEnergy);
    const tSec = now / 1000;
    // A requested dance is not "still thinking", even while the task keeps running.
    // Surprised is set once per flinch; refreshing it every frame held the face for
    // seconds after she had already gone back to work.
    if (pose === "recoil") {
      if (!recoilFace) faces.set("surprised", 1, tSec);
      recoilFace = true;
    } else {
      if (recoilFace) {
        faces.release("surprised", tSec);
        recoilFace = false;
      }
      if (pose === "work" && overKind !== "perform") {
        if (!workFace) faces.set("thinking", 1, tSec);
        workFace = true;
      } else {
        if (workFace) faces.release("thinking", tSec);
        workFace = false;
        if (state.faceDirty && FACES[state.jevFace]) {
          faces.set(state.jevFace, state.faceIntensity || 1, tSec);
          state.faceDirty = false;
        }
      }
    }
    // A requested action cancels a flinch and plays at once. A plain interrupt
    // still flinches, and that flinch beats jev and the work pose.
    // perform > recoil > work (only while a task is in flight) > jev (only while
    // she is speaking) > idle fidgets. None of these wait on the audio clock.
    if (pose !== "work" && overKind === "work") {
      motionRequest("rule", overName, false, "not_working", pose);
      overName = "";
      overKind = "";
      overT = 0;
      workHoldLeft = 0;
    }
    if (pose !== "work") {
      workRestUntil = 0;
      workHoldLeft = 0;
      workPreferThink = true;
    }
    if (state.cue) {
      const cue = state.cue;
      state.cue = null;
      if (cue.perform && cue.clip) {
        state.recoilUntil = 0;
        if (overName) motionRequest(motionSource(overKind), overName, false, "replaced", pose);
        const ok = beginOverlay(cue.clip, "perform");
        motionRequest("perform", cue.clip, ok, ok ? "" : "missing_clip", pose);
      } else if (pose === "recoil") {
        if (cue.clip) motionRequest("jev", cue.clip, false, "recoil", pose);
        if (cue.reaction) motionRequest("jev", cue.reaction, false, "recoil", pose);
      } else if (overKind !== "perform" && pose === "speak" && cue.clip) {
        if (overName) motionRequest(motionSource(overKind), overName, false, "replaced", pose);
        const ok = beginOverlay(cue.clip, "jev");
        motionRequest("jev", cue.clip, ok, ok ? "" : "missing_clip", pose);
        if (cue.reaction) motionRequest("jev", cue.reaction, false, "clip_wins", pose);
      } else if (overKind !== "perform" && pose === "speak") {
        const head = REACTION_HEAD[cue.reaction];
        if (head) {
          headGesture = { name: head, t0: tSec };
          motionRequest("jev", cue.reaction, true, "head", pose);
        } else if (cue.reaction === "celebrate" && !cue.clip) {
          const ok = beginOverlay("clap", "jev");
          motionRequest("jev", "clap", ok, ok ? "celebrate" : "missing_clip", pose);
        } else if (cue.reaction === "recoil" && !cue.clip && overKind !== "recoil") {
          const ok = beginOverlay("surprised_recoil", "jev");
          motionRequest("jev", "surprised_recoil", ok, ok ? "recoil" : "missing_clip", pose);
        } else if (cue.reaction) {
          motionRequest("jev", cue.reaction, false, "no_motion", pose);
        }
      } else if (overKind !== "perform") {
        if (cue.clip) motionRequest("jev", cue.clip, false, "not_speaking", pose);
        if (cue.reaction) motionRequest("jev", cue.reaction, false, "not_speaking", pose);
      } else if (cue.clip) {
        motionRequest("jev", cue.clip, false, "perform_busy", pose);
        if (cue.reaction) motionRequest("jev", cue.reaction, false, "perform_busy", pose);
      } else if (cue.reaction) {
        motionRequest("jev", cue.reaction, false, "perform_busy", pose);
      }
    }

    const wantListen = pose === "listen";
    const pool = wantListen ? LISTENS : IDLES;
    if (!pool.includes(baseName)) {
      baseName = pick(pool, baseName);
      baseT = Math.random() * (clips[baseName]?.duration || 1) * 0.4;
      speakT = null;
    }
    let sampleT = baseT;
    if (pose === "speak") {
      const base = clips[baseName];
      const dur = base?.duration || 1;
      const fps = base?.fps || 30;
      const hold = (((STEADY_FRAME[baseName] ?? 0) / fps) % dur + dur) % dur;
      if (speakT == null) speakT = ((baseT % dur) + dur) % dur;
      let delta = hold - speakT;
      if (delta > dur / 2) delta -= dur;
      if (delta < -dur / 2) delta += dur;
      speakT = ((speakT + delta * (1 - Math.exp(-dt / 0.4))) % dur + dur) % dur;
      sampleT = speakT;
    } else {
      if (speakT != null) baseT = speakT;
      speakT = null;
      baseT += dt;
      sampleT = baseT;
    }

    if (pose === "speak") {
      const bucket = TALK[energy] || TALK.moderate;
      if (!bucket.includes(talkName)) {
        talkName = pick(bucket, talkName);
        talkT = 0;
      } else talkT += dt;
    } else {
      talkName = "";
      talkT = 0;
    }

    if (pose === "recoil" && overKind !== "recoil" && overKind !== "perform") {
      if (overName) motionRequest(motionSource(overKind), overName, false, "recoil", pose);
      const ok = beginOverlay("surprised_recoil", "recoil");
      motionRequest("rule", "surprised_recoil", ok, ok ? "recoil" : "missing_clip", pose);
    } else if (pose === "work" && overKind !== "perform" && !overName && tSec >= workRestUntil) {
      const asides = WORK_ASIDES.filter((n) => clips[n]);
      const name = workPreferThink && clips.think ? "think" : pick(asides.length ? asides : ["think"], "");
      const ok = beginOverlay(name, "work");
      if (ok) motionRequest("rule", name, true, name === "think" ? "think" : "aside", pose);
      // The clip only holds the crossed-arms pose for about a second. Stretch that part.
      workHoldLeft = name === "think" ? 4.5 + Math.random() * 2.5 : 0;
    }

    if (overName && overKind !== "phrase") {
      const linger = pose === "work" && overKind === "work" && overName === "think" && workHoldLeft > 0 && overT >= 1.05 && overT <= 2.05;
      if (linger) {
        workHoldLeft -= dt;
        const next = overT + dt * 0.22;
        overT = next > 2.02 ? 1.15 : next;
      } else overT += dt;
      const done = overT >= (clips[overName]?.duration || 0);
      const drop = (overKind === "fidget" && pose !== "idle") || (overKind === "work" && pose !== "work") || (overKind === "jev" && pose !== "speak");
      if (done || drop) {
        if (drop) {
          const why = overKind === "fidget" ? "not_idle" : overKind === "work" ? "not_working" : "speech_ended";
          motionRequest(motionSource(overKind), overName, false, why, pose);
        }
        const finishedWork = pose === "work" && overKind === "work" && done;
        const wasThink = overName === "think";
        overName = "";
        overKind = "";
        overT = 0;
        if (finishedWork) {
          workHoldLeft = 0;
          workPreferThink = !wasThink;
          workRestUntil = tSec + (wasThink ? 5.5 + Math.random() * 3.5 : 3.5 + Math.random() * 2);
        }
      }
    } else if (!overName && pose === "idle") {
      calmFor += dt;
      if (calmFor > nextFidget) {
        const name = pick(FIDGETS, "");
        const ok = beginOverlay(name, "fidget");
        if (ok) motionRequest("rule", name, true, "fidget", pose);
        calmFor = 0;
        nextFidget = 7 + Math.random() * 6;
      }
    } else if (!overName) {
      calmFor = 0;
    }

    const feat = mouthInput.sample();
    state.performing = overKind === "perform";
    gestures.hear(feat && feat.amp > 0.04 ? feat.db : null, tSec);
    const semantic = overKind === "jev" || overKind === "recoil" || overKind === "work" || overKind === "perform";
    if (pose !== "speak" || semantic) {
      const pending = gestures.phrase;
      if (pending) {
        motionRequest("rule", pending.name, false, semantic ? "blocked" : "not_speaking", pose);
        shownPhrase = "";
        gestures.cancel(tSec);
      }
      if (overKind === "phrase") {
        if (!pending || pending.name !== overName) motionRequest("rule", overName, false, semantic ? "blocked" : "not_speaking", pose);
        shownPhrase = "";
        overName = "";
        overKind = "";
        overT = 0;
      }
    } else {
      const shownG = gestures.update(tSec, dt, { allowed: true, energy, rest: pack.clips[talkName]?.rest || "" });
      if (shownG && clips[shownG.phrase.name]) {
        if (shownG.phrase.name !== shownPhrase) {
          shownPhrase = shownG.phrase.name;
          motionRequest("rule", shownG.phrase.name, true, "phrase", pose);
        }
        overName = shownG.phrase.name;
        overT = shownG.t;
        overKind = "phrase";
      } else if (overKind === "phrase") {
        shownPhrase = "";
        overName = "";
        overKind = "";
        overT = 0;
      }
    }

    function compose(back) {
      const base = clips[baseName];
      if (base) {
        base.sample(sampleT - back, goal);
        if (!base.hipsAt(sampleT - back, hipsGoal)) hipsGoal.copy(hipsRest);
      }
      if (talkName && clips[talkName]) {
        const talk = clips[talkName];
        talk.sample(Math.max(0, talkT - back), talkGoal);
        const weights = TALK_BONE_W;
        for (const b in talk.bones) {
          if (!goal[b] || !talkGoal[b]) continue;
          const w = weights[b] ?? weights.arm;
          if (w > 0) goal[b].slerp(talkGoal[b], w);
        }
      }
      if (overName && clips[overName]) {
        const t = Math.max(0, overT - back);
        const clip = clips[overName];
        // Phrases are baked as a whole pose, and their hip height is the rig rest.
        // The speaking stance sits a little lower, so taking the whole clip lifts
        // her body in time with the hand. Keep the stance and move only the arms.
        if (overKind === "phrase") {
          clip.sample(t, talkGoal);
          for (const b in clip.bones) {
            if (isGestureArm(b) && goal[b] && talkGoal[b]) goal[b].copy(talkGoal[b]);
          }
        } else {
          clip.sample(t, goal);
          clip.hipsAt(t, hipsGoal);
          if (overName === "wave" && t > 0.7 && t < 1.9) {
            const s = 0.5 + 0.5 * Math.sin((t - 0.75) * Math.PI * 2 * 3.6);
            const u = 0.2 + 0.8 * s;
            for (const b in waveOpen) {
              if (goal[b] && waveClosed[b]) goal[b].slerpQuaternions(waveClosed[b], waveOpen[b], u);
            }
          }
        }
      }
      if (pose === "speak" && !overName) {
        const level = feat && feat.amp > 0.04 ? Math.min(1, feat.amp) : 0.15;
        const wobble = 0.5 + 0.5 * Math.sin(tSec * 4.2);
        const amt = 0.18 + 0.28 * (0.35 + 0.65 * level) * wobble;
        for (const b in openFingers) if (goal[b]) goal[b].slerp(openFingers[b], amt);
      }
    }
    function take(into) {
      for (let i = 0; i < boneList.length; i++) into.q[i].copy(goal[boneList[i]]);
      into.hips.copy(hipsGoal);
    }
    compose(0);
    take(poseQ);
    const nextKey = sourceKey();
    if (nextKey !== key && dt > 0) {
      compose(dt);
      take(prevQ);
      compose(0);
      inert.transition(prevQ, poseQ, dt);
      key = nextKey;
    }
    inert.apply(poseQ, dt);
    for (let i = 0; i < boneList.length; i++) nodes[boneList[i]].quaternion.copy(poseQ.q[i]);
    if (hipsNode) hipsNode.position.copy(poseQ.hips);

    if (pose === "speak" || pose === "recoil") backchannel = null;
    else if (state.userSpeaking || (backchannel && tSec - backchannel.loud < 1.5)) {
      const bc = (backchannel ??= { runStart: null, loud: -Infinity, lastNod: -Infinity, tiltAt: tSec + 1.5 + 2 * Math.random() });
      const owned = headGesture && !headGesture.back;
      if (state.userSpeaking && state.inLevel > 0.04) {
        bc.loud = tSec;
        bc.runStart ??= tSec;
      } else if (bc.runStart != null && tSec - bc.loud > 0.22) {
        if (!owned && bc.loud - bc.runStart > 0.9 && tSec - bc.lastNod > 2.2 && Math.random() < 0.8) {
          headGesture = { name: "bnod", t0: tSec, side: 1, back: true };
          bc.lastNod = tSec;
        }
        bc.runStart = null;
      }
      if (!owned && tSec > bc.tiltAt && state.userSpeaking) {
        headGesture = { name: "btilt", t0: tSec, side: Math.random() < 0.5 ? -1 : 1, back: true };
        bc.tiltAt = tSec + 5 + 4 * Math.random();
      }
    } else backchannel = null;

    if (headGesture) {
      const spec = HEADS[headGesture.name];
      const age = tSec - headGesture.t0;
      if (!spec || age >= spec.d) headGesture = null;
      else {
        const [hx, hy, hz] = spec.f(age, headGesture.side || 1);
        const bend = (bone, scale) => {
          const node = nodes[bone];
          if (!node) return;
          headQuat.setFromEuler(headEuler.set(flip * hx * scale * Math.PI / 180, hy * scale * Math.PI / 180, flip * hz * scale * Math.PI / 180));
          node.quaternion.multiply(headQuat);
        };
        bend("head", 0.7);
        bend("neck", 0.3);
      }
    }
    if (guard) guard.update(dt);
    retargetContact();

    const shownFace = faces.update(tSec, dt, pose === "speak");
    const faceName = faces.cur ? faces.cur.name : "";
    state.shownFace = faceName;
    paintCue(now);
    const tone = state.jevEnergy || "moderate";
    const stamp = [pose, overName, overKind, baseName, talkName, faceName, tone].join("|");
    if (stamp !== motionStamp) {
      motionStamp = stamp;
      report({ kind: "state", pose, overlay: overName, overlayKind: overKind, base: baseName, talk: talkName, face: faceName, energy: tone });
    }
    for (const n of PRESETS) if (names[n]) em.setValue(names[n], shownFace[n] || 0);
    let mouthFeat = pose === "speak" ? feat : null;
    if (mouthFeat && latinShare(state.said) < 0.5) mouthFeat = { ...mouthFeat, visemes: null };
    const weights = mouth.update(mouthFeat, dt);
    for (const v of ["aa", "ee", "ih", "oh", "ou"]) if (names[v]) em.setValue(names[v], weights[v] || 0);
    if (pose !== "speak" && (shownFace.surprised || 0) > 0.45 && (weights.aa || 0) < 0.05 && names.aa) em.setValue(names.aa, 0.28);

    if (blinkT < 0 && now / 1000 >= nextBlink && (shownFace.surprised || 0) < 0.45) blinkT = now / 1000;
    let blink = 0;
    if (blinkT >= 0) {
      const t = now / 1000 - blinkT;
      blink = t < 0.05 ? t / 0.05 : t < 0.09 ? 1 : t < 0.18 ? 1 - (t - 0.09) / 0.09 : 0;
      if (t >= 0.18) {
        blinkT = -1;
        nextBlink = now / 1000 + (pose === "speak" ? 2.4 + Math.random() * 3.2 : 1.8 + Math.random() * 3.4);
      }
    }
    if (names.blink) em.setValue(names.blink, blink * ((shownFace.happy || 0) > 0.45 ? 0.65 : 1));

    vrm.update(dt);
    if (!camera.userData.set) {
      frameCamera();
      camera.userData.set = true;
    }
    resize();
    renderer.render(scene, camera);
  }

  if (line) {
    line.dataset.lock = "";
    paintCue(performance.now());
  }
  const swingO = new THREE.Vector3();
  const swingE = new THREE.Vector3();
  const swingT = new THREE.Vector3();
  const swingQ = new THREE.Quaternion();
  const swingP = new THREE.Quaternion();
  const swingI = new THREE.Quaternion();
  function swingToward(bone, endNode, target, maxAng) {
    bone.getWorldPosition(swingO);
    endNode.getWorldPosition(swingE);
    swingE.sub(swingO);
    swingT.copy(target).sub(swingO);
    if (swingE.lengthSq() < 1e-8 || swingT.lengthSq() < 1e-8) return;
    swingE.normalize();
    swingT.normalize();
    swingQ.setFromUnitVectors(swingE, swingT);
    const ang = 2 * Math.acos(Math.min(1, Math.abs(swingQ.w)));
    if (!Number.isFinite(ang) || ang < 1e-3) return;
    if (ang > maxAng) {
      swingI.identity().slerp(swingQ, maxAng / ang);
      swingQ.copy(swingI);
    }
    bone.parent.getWorldQuaternion(swingP);
    swingP.invert();
    swingQ.premultiply(swingP).multiply(swingP.invert());
    bone.quaternion.premultiply(swingQ);
    bone.updateWorldMatrix(true, true);
  }
  function yawUpper(side, axis, radians) {
    const upper = nodes[side + "UpperArm"];
    if (!upper) return;
    swingQ.setFromAxisAngle(axis, radians);
    upper.parent.getWorldQuaternion(swingP);
    swingP.invert();
    swingQ.premultiply(swingP).multiply(swingP.invert());
    upper.quaternion.premultiply(swingQ);
    upper.updateWorldMatrix(true, true);
  }
  function pullWrist(side, wristTarget) {
    const upper = nodes[side + "UpperArm"];
    const lower = nodes[side + "LowerArm"];
    const hand = nodes[side + "Hand"];
    if (!upper || !lower || !hand) return;
    for (let i = 0; i < 4; i++) {
      swingToward(lower, hand, wristTarget, 0.55);
      swingToward(upper, hand, wristTarget, 0.4);
    }
  }
  function worldOf(name, out) {
    const n = nodes[name] || vrm.humanoid.getNormalizedBoneNode(name);
    n.getWorldPosition(out);
    return out;
  }
  // Annie's clips store joint angles, not where the hands land. Vivi's arms are a
  // different length, so a clap stays apart and hands-on-hips sit on the ribs.
  // Pull the wrists onto targets measured on her body. Phrases are left alone.
  function retargetContact() {
    if (overName !== "clap" && overName !== "fidget_hips") return;
    vrm.scene.updateMatrixWorld(true);
    const hip = worldOf("hips", new THREE.Vector3());
    const chest = worldOf("chest", new THREE.Vector3());
    const up = chest.clone().sub(hip);
    if (up.lengthSq() < 1e-6) return;
    up.normalize();
    const chestQ = new THREE.Quaternion();
    vrm.humanoid.getNormalizedBoneNode("chest").getWorldQuaternion(chestQ);
    const toCam = camera.getWorldPosition(new THREE.Vector3()).sub(chest);
    const fwd = new THREE.Vector3(0, 0, 1).applyQuaternion(chestQ);
    if (fwd.dot(toCam) < 0) fwd.negate();
    const palm = {};
    const wrist = {};
    for (const side of ["left", "right"]) {
      palm[side] = worldOf(side + "MiddleProximal", new THREE.Vector3());
      wrist[side] = worldOf(side + "Hand", new THREE.Vector3());
    }
    if (overName === "clap") {
      const aheadL = palm.left.clone().sub(chest).dot(fwd);
      const aheadR = palm.right.clone().sub(chest).dot(fwd);
      const raised = palm.left.y > chest.y - 0.02 && palm.right.y > chest.y - 0.02;
      if (!raised || aheadL < 0.12 || aheadR < 0.12) return;
      const gap = palm.left.distanceTo(palm.right);
      // Only the beats where her hands are already nearly together. The open
      // part of the clap stays open, or the gesture becomes one held press.
      const w = Math.min(1, Math.max(0, (0.178 - gap) / 0.02));
      if (w < 0.05) return;
      const axis = new THREE.Vector3(0, 1, 0);
      const side = worldOf("leftUpperArm", new THREE.Vector3()).sub(worldOf("rightUpperArm", new THREE.Vector3()));
      side.y = 0;
      if (side.lengthSq() < 1e-6) return;
      side.normalize();
      const coord = (p) => p.dot(side);
      const mid = (coord(palm.left) + coord(palm.right)) * 0.5;
      // Keep each palm on its own side of the chest, about 2 cm short of the centre,
      // so the hands meet without the wrists crossing.
      for (const name of ["left", "right"]) {
        const own = coord(palm[name]) - mid;
        if (Math.abs(own) < 0.02) continue;
        const upper = nodes[name + "UpperArm"];
        const saved = upper.quaternion.clone();
        let best = 0;
        let bestMiss = Math.abs(Math.abs(own) - 0.02);
        for (const ang of [0.1, 0.18, 0.26, 0.34, -0.1, -0.18, -0.26, -0.34]) {
          upper.quaternion.copy(saved);
          upper.updateWorldMatrix(true, false);
          yawUpper(name, axis, ang);
          const p = worldOf(name + "MiddleProximal", new THREE.Vector3());
          const d = coord(p) - mid;
          if (d * own < 0) continue;
          const miss = Math.abs(Math.abs(d) - 0.02);
          if (miss < bestMiss) { bestMiss = miss; best = ang; }
        }
        upper.quaternion.copy(saved);
        upper.updateWorldMatrix(true, true);
        if (best) yawUpper(name, axis, best * w);
      }
      return;
    }
    for (const side of ["left", "right"]) {
      const shoulder = worldOf(side + "UpperArm", new THREE.Vector3());
      const raised = (palm[side].y - hip.y - 0.04) / 0.09;
      const w = Math.min(1, Math.max(0, raised));
      if (w < 0.04) continue;
      const sideDir = shoulder.clone().sub(hip);
      sideDir.addScaledVector(up, -sideDir.dot(up));
      if (sideDir.lengthSq() < 1e-6) continue;
      sideDir.normalize();
      const waist = hip.clone().addScaledVector(up, 0.055).addScaledVector(sideDir, 0.10).addScaledVector(fwd, 0.025);
      const goalPalm = palm[side].clone().lerp(waist, w);
      pullWrist(side, wrist[side].clone().add(goalPalm.sub(palm[side])));
    }
  }
  // Pose once so the first camera frame is the idle stance, not the bind pose.
  if (clips[baseName]) {
    clips[baseName].sample(0, goal);
    for (const b in nodes) if (goal[b]) nodes[b].quaternion.copy(goal[b]);
    vrm.update(0);
  }
  // WKWebView can pause requestAnimationFrame on a borderless window.
  setInterval(() => {
    try { tick(performance.now()); }
    catch (err) {
      const el = $("pet-line");
      if (el) el.textContent = String(err && err.message || err);
    }
  }, 1000 / 30);
}

boot();
