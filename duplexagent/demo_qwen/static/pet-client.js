/* Desktop companion client. One websocket, same audio path as the dashboard.
   The native window (not this page) is what floats over the desktop. */
(() => {
  let IN_RATE = 16000, IN_FRAME = 320;
  let OUT_RATE = 24000;
  const configReady = fetch("/api/config").then((r) => r.json()).then((c) => {
    const fe = c.frontend || {};
    if (fe.in_rate) { IN_RATE = fe.in_rate; IN_FRAME = Math.round(fe.in_rate * 0.02); }
    if (fe.out_rate) OUT_RATE = fe.out_rate;
  }).catch(() => {});
  const $ = (id) => document.getElementById(id);
  const plain = (s) => String(s ?? "").replace(/\*\*|__|`+|^#+\s*/gm, "").replace(/\*(\S)/g, "$1").trim();
  const shell = new URLSearchParams(location.search).get("shell") === "1";
  const micBtn = $("pet-mic");
  const closeBtn = $("pet-close");

  const S = {
    ws: null, ctx: null, worklet: null, player: null, micStream: null, live: false,
    buffered: 0, outLevel: 0, inLevel: 0, agentSpeaking: false, userSpeaking: false,
    caption: "", tools: 0, tasks: new Map(),
  };
  const playbackActive = () => S.buffered > 0.02;
  const working = () => S.tools > 0 || [...S.tasks.values()].some((s) => s === "running" || s === "accepted");

  function sync() {
    if (!window.DuplexPet) return;
    const speaking = S.agentSpeaking || playbackActive();
    DuplexPet.sync({
      speaking,
      listening: S.userSpeaking && !speaking,
      working: working() && !speaking,
      live: S.live,
      outLevel: S.outLevel,
      inLevel: S.inLevel,
      userSpeaking: S.userSpeaking,
      caption: S.caption,
    });
  }
  function frame() {
    if (!playbackActive()) S.outLevel *= 0.9;
    sync();
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);

  function post(msg) {
    const h = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers.pet;
    if (h) h.postMessage(msg);
  }

  const drag = $("pet-drag");
  if (shell && drag) {
    drag.addEventListener("mousedown", (e) => {
      if (e.button !== 0 || e.target.closest("button")) return;
      const x0 = e.screenX, y0 = e.screenY;
      let x = x0, y = y0;
      const move = (ev) => {
        post({ op: "nudge", dx: ev.screenX - x, dy: ev.screenY - y });
        x = ev.screenX;
        y = ev.screenY;
      };
      const up = (ev) => {
        window.removeEventListener("mousemove", move);
        window.removeEventListener("mouseup", up);
        post({ op: "save" });
        // a click on the character (not a drag) starts or stops listening
        const dx = ev.screenX - x0, dy = ev.screenY - y0;
        if (dx * dx + dy * dy <= 36) toggleMic();
      };
      window.addEventListener("mousemove", move);
      window.addEventListener("mouseup", up);
    });
  }

  async function startAudio() {
    if (S.ctx) return;
    if (configReady) await configReady;
    try {
    S.ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: OUT_RATE, latencyHint: "interactive" });
    S.side = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: OUT_RATE, latencyHint: "playback" });
    await S.ctx.audioWorklet.addModule("/static/worklet.js?v=3");
    S.micStream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }, video: false });
    const src = S.ctx.createMediaStreamSource(S.micStream);
    S.worklet = new AudioWorkletNode(S.ctx, "mic-capture", { processorOptions: { targetRate: IN_RATE, frame: IN_FRAME } });
    S.worklet.port.onmessage = (e) => {
      S.inLevel = 0.7 * S.inLevel + 0.3 * e.data.rms;
      if (!(S.ws && S.ws.readyState === 1 && S.live)) return;
      let pcm = e.data.pcm;
      if (S.buffered > 0.05 && S.inLevel < 0.05) pcm = new ArrayBuffer(pcm.byteLength);
      S.ws.send(pcm);
    };
    S.player = new AudioWorkletNode(S.ctx, "pcm-player");
    S.playGen = 0;
    S.player.port.onmessage = (e) => {
      if (e.data.rms != null) S.outLevel = 0.55 * S.outLevel + 0.45 * e.data.rms;
      if (e.data.buffered != null) S.buffered = e.data.buffered;
    };
    const sink = S.ctx.createGain();
    sink.gain.value = 0;
    S.outGain = S.ctx.createGain();
    src.connect(S.worklet).connect(sink).connect(S.ctx.destination);
    S.player.connect(S.outGain).connect(S.ctx.destination);
    if (window.DuplexPet && DuplexPet.attachAudio) DuplexPet.attachAudio(S.ctx, S.outGain, S.side);
    } catch (err) {
      if (window.DuplexPet && DuplexPet.detachAudio) DuplexPet.detachAudio();
      if (S.micStream) { S.micStream.getTracks().forEach((t) => t.stop()); S.micStream = null; }
      if (S.side) { S.side.close(); S.side = null; }
      if (S.ctx) { S.ctx.close(); S.ctx = null; S.worklet = null; S.player = null; }
      throw err;
    }
  }
  function stopAudio() {
    if (window.DuplexPet && DuplexPet.detachAudio) DuplexPet.detachAudio();
    if (S.player) S.player.port.postMessage({ clear: true });
    if (S.micStream) { S.micStream.getTracks().forEach((t) => t.stop()); S.micStream = null; }
    if (S.side) { S.side.close(); S.side = null; }
    if (S.ctx) { S.ctx.close(); S.ctx = null; S.worklet = null; S.player = null; }
    S.buffered = 0;
    S.outLevel = 0;
  }
  function clearPlayback() {
    // Keep the same player. A new worklet drops the packets posted while it
    // is still starting, which silenced the whole next line. Clear the ring
    // in place and leave the fader open.
    if (S.outGain) S.outGain.gain.value = 1;
    if (S.player) S.player.port.postMessage({ clear: true });
    S.buffered = 0;
    S.outLevel = 0;
  }
  let tailGen = 0;
  function armTailCut() {
    // The server has already finished the sentence. If the user is still talking
    // once the barge-in debounce has passed, the remaining speaker buffer is just
    // a tail: stop it here, and ask the server to drop whatever it has not sent.
    // A reply that is still being generated stays with barge-in, which flinches.
    const gen = ++tailGen;
    setTimeout(() => {
      if (gen !== tailGen) return;
      if (!S.userSpeaking || S.agentSpeaking || !playbackActive()) return;
      clearPlayback();
      S.agentSpeaking = false;
      sendJson({ type: "flush_playback" });
      sync();
    }, 350);
  }
  function playPcm(buf) {
    if (!S.player) return;
    if (S.outGain) S.outGain.gain.value = 1;
    S.player.port.postMessage({ pcm: buf }, [buf]);
  }
  let avatarQueue = [];
  function sendJson(o) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); }
  function flushAvatar() {
    if (!S.ws || S.ws.readyState !== 1 || !avatarQueue.length) return;
    const rows = avatarQueue.splice(0);
    for (const row of rows) sendJson({ type: "avatar", ...row });
  }
  window.DuplexPetReport = (row) => {
    if (S.ws && S.ws.readyState === 1) sendJson({ type: "avatar", ...row });
    else {
      avatarQueue.push(row);
      if (avatarQueue.length > 24) avatarQueue.shift();
    }
  };

  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws?surface=pet`);
    ws.binaryType = "arraybuffer";
    S.ws = ws;
    ws.onclose = () => {
      S.ws = null;
      if (S.live) setTimeout(() => { if (S.live && !S.ws) connect(); }, 1500);
    };
    ws.onerror = () => {};
    ws.onmessage = (e) => {
      if (S.ws !== ws) return;
      if (e.data instanceof ArrayBuffer) { playPcm(e.data); return; }
      let ev; try { ev = JSON.parse(e.data); } catch { return; }
      handle(ev);
    };
  }

  function handle(ev) {
    if (window.DuplexPet) DuplexPet.note(ev);
    if (ev.type === "session.ready") { flushAvatar(); sendJson({ type: "view", mode: "pet" }); }
    else if (ev.type === "audio.clear") { clearPlayback(); S.agentSpeaking = false; }
    else if (ev.type === "session.error") S.caption = ev.error || "speech frontend unavailable";
    else if (ev.type === "tool.started") S.tools++;
    else if (ev.type === "tool.finished") S.tools = Math.max(0, S.tools - 1);
    else if (ev.type === "trace") onTrace(ev);
    sync();
  }
  function onTrace(r) {
    const { stream, kind } = r;
    if (stream === "frontend") {
      if (kind === "user_speech_started") { S.userSpeaking = true; armTailCut(); }
      else if (kind === "user_speech_stopped") { S.userSpeaking = false; tailGen += 1; }
      else if (kind === "agent_speech_started") S.agentSpeaking = true;
      else if (kind === "agent_speech_stopped") {
        S.agentSpeaking = false;
        S.caption = "";
      }
      else if (kind === "agent_transcript" && r.text) {
        const text = plain(r.text);
        S.caption = text.length > 80 ? "…" + text.slice(-80) : text;
      }
    } else if (stream === "task" && r.task_id) {
      const terminal = kind === "delivered" || kind === "cancelled" || kind === "failed" || kind === "delivery_abandoned" || kind === "dropped_result" || kind === "delivery_refused" || (kind === "transition" && (r.to === "cancelled" || r.to === "superseded"));
      if (kind === "accepted" || kind === "running") S.tasks.set(r.task_id, kind === "accepted" ? "accepted" : "running");
      else if (terminal) S.tasks.set(r.task_id, "done");
      if (terminal && ![...S.tasks.values()].some((s) => s === "running" || s === "accepted")) S.tools = 0;
    }
  }

  async function toggleMic() {
    if (!S.live) {
      try { await startAudio(); } catch (e) { S.caption = `microphone unavailable: ${e.message || e}`; sync(); return; }
      if (S.ctx.state === "suspended") await S.ctx.resume();
      S.live = true;
      micBtn.classList.add("live");
      micBtn.textContent = "Stop";
      if (!S.ws) connect();
    } else {
      S.live = false;
      micBtn.classList.remove("live");
      micBtn.textContent = "Mic";
      stopAudio();
      if (S.ws) { S.ws.close(); S.ws = null; }
      S.agentSpeaking = false;
      S.userSpeaking = false;
      S.caption = "";
    }
    sync();
  }
  micBtn.onclick = () => { toggleMic(); };
  closeBtn.onclick = () => { post({ op: "quit" }); };
  setInterval(() => { if (S.ws && !playbackActive()) sendJson({ type: "ping", t: Date.now() }); }, 3000);
})();
