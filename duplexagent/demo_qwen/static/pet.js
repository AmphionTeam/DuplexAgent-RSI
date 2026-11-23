/* Floating companion. Same session as the console: pose follows the harness,
   the mouth follows playback level, and face / gesture / energy come from stage events. */
(() => {
  const $ = (id) => document.getElementById(id);
  const fig = $("pet-figure");
  const cue = $("pet-cue");
  const line = $("pet-line");
  const mouth = $("pet-mouth");
  if (!fig || !mouth || !cue || !line) return;

  const FACES = ["neutral", "smile", "think", "surprise", "focused", "sorry"];
  const GESTURES = ["none", "nod", "shake", "wave", "point", "shrug"];
  const ENERGY = ["calm", "normal", "bright"];

  const state = {
    speaking: false,
    listening: false,
    working: false,
    live: false,
    outLevel: 0,
    caption: "",
    jevFace: "",
    jevGesture: "none",
    jevEnergy: "normal",
    recoilUntil: 0,
    pose: "idle",
  };

  function poseNow(now) {
    if (now < state.recoilUntil) return "recoil";
    if (state.speaking) return "speak";
    if (state.listening) return "listen";
    if (state.working) return "work";
    return "idle";
  }

  function paint(now) {
    const pose = poseNow(now);
    let face = state.jevFace || "neutral";
    let gesture = state.jevGesture || "none";
    const energy = ENERGY.includes(state.jevEnergy) ? state.jevEnergy : "normal";
    if (pose === "recoil") { face = "surprise"; gesture = "none"; }
    else if (pose === "work") { face = "think"; gesture = "none"; }
    else if (pose === "listen") { face = state.jevFace || "focused"; gesture = "none"; }
    else if (pose !== "speak") { gesture = "none"; }
    if (!FACES.includes(face)) face = "neutral";
    if (!GESTURES.includes(gesture)) gesture = "none";

    fig.dataset.pose = pose;
    fig.dataset.face = face;
    fig.dataset.energy = energy;
    if (fig.dataset.gesture !== gesture) {
      fig.dataset.gesture = "none";
      if (gesture !== "none") {
        void fig.getBoundingClientRect();
        fig.dataset.gesture = gesture;
      }
    }
    state.pose = pose;

    const open = pose === "speak" ? Math.min(16, 2.4 + state.outLevel * 95) : (face === "surprise" ? 7.5 : 2.2);
    mouth.setAttribute("ry", open.toFixed(2));
    fig.dataset.talking = open > 4.5 ? "1" : "0";

    const bits = [pose];
    if ((pose === "speak" || pose === "listen" || pose === "idle") && state.jevFace) bits.push(state.jevFace);
    if (pose === "speak" && gesture !== "none") bits.push(gesture);
    cue.textContent = bits.join(" · ");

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
    state.caption = s.caption || "";
    paint(performance.now());
  }

  function note(ev) {
    if (!ev) return;
    if (ev.type === "audio.clear" && (state.speaking || state.pose === "speak")) {
      state.recoilUntil = performance.now() + 420;
      state.jevGesture = "none";
    }
    if (ev.type === "stage") {
      if (FACES.includes(ev.face)) state.jevFace = ev.face;
      if (ev.kind === "listen") state.jevGesture = "none";
      else if (GESTURES.includes(ev.gesture)) state.jevGesture = ev.gesture;
      if (ENERGY.includes(ev.energy)) state.jevEnergy = ev.energy;
      if (state.jevGesture && state.jevGesture !== "none") fig.dataset.gesture = "none";
    }
    paint(performance.now());
  }

  paint(performance.now());
  window.DuplexPet = { sync, note };
})();
