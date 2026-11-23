/* Duplex Agent demo client, Qwen-Audio-Realtime line:
   mic (PCM16 16 kHz) -> ws -> DashScope Qwen realtime / harness -> ws -> speaker (PCM16 24 kHz),
   plus a live rendering of the harness trace (conversation, tasks, tools, pipeline, orchestration). */
(() => {
  let IN_RATE = 16000, IN_FRAME = 320;       // 20 ms frames; Qwen takes 16 kHz, GPT Realtime takes 24 kHz
  let OUT_RATE = 24000;                      // model output rate; the AudioContext runs at it
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
  const plain = (s) => String(s ?? "").replace(/\*\*|__|`+|^#+\s*/gm, "").replace(/\*(\S)/g, "$1").trim(); // the realtime model sometimes emits markdown in its transcript
  const el = {
    chipPool: $("chip-pool"),
    pill: $("status-pill"), statusText: $("status-text"), refreshBtn: $("refresh-btn"), micBtn: $("mic-btn"), micLabel: $("mic-label"),
    messages: $("messages"), convMeta: $("conv-meta"), suggestions: $("suggestions"), textForm: $("text-form"), textInput: $("text-input"),
    orbState: $("orb-state"), caption: $("live-caption"), viviFace: $("vivi-face"), viviEnergy: $("vivi-energy"), viviStatus: $("vivi-status"), pipeline: $("pipeline"),
    tasks: $("tasks"), tasksEmpty: $("tasks-empty"), taskMeta: $("task-meta"),
    appEmpty: $("app-empty"), appFrame: $("app-frame"), appBar: $("app-bar"), appTitle: $("app-title"), appOpen: $("app-open"), appReload: $("app-reload"), appMeta: $("app-meta"),
    agentLog: $("agent-log"), agentLogLines: $("agent-log-lines"), agentLogMeta: $("agent-log-meta"),
    trace: $("trace"), traceVerbose: $("trace-verbose"), footLeft: $("foot-left"), footRight: $("foot-right"),
  };

  // ------------------------------------------------------------------ state
  const S = {
    ws: null, ctx: null, worklet: null, player: null, micStream: null, live: false,
    buffered: 0, outLevel: 0, inLevel: 0, agentSpeaking: false, userSpeaking: false,
    userPartial: null, agentPartial: null, pendingResult: false, pendingNudge: false, lastAgentFinal: "",
    tasks: new Map(), taskOrder: [], toolsByCall: new Map(),
    stats: { in: 0, out: 0, clears: 0 }, lastTraceT: 0, lastTraceWall: performance.now(), currentJob: null,
    sessionId: null, generation: 0, renewals: 0, sessionStart: 0, fatal: false, lastDeliverAt: -1e9,
  };
  const playbackActive = () => S.buffered > 0.02;
  const taskBusy = () => [...S.tasks.values()].some((t) => t.status === "running" || t.status === "accepted");
  const workingNow = () => taskBusy() || [...S.toolsByCall.values()].some((r) => r.tool && r.tool.status === "running");

  // ------------------------------------------------------------------ status
  function setStatus(kind, text) { el.pill.className = `pill pill-${kind}`; el.statusText.textContent = text; }
  function refreshState() {
    const working = workingNow();
    const speaking = S.agentSpeaking || playbackActive();
    if (S.fatal) { setStatus("error", "speech frontend unavailable"); setViviPose("Offline", "idle"); return; }
    if (!S.live && !S.ws) { setStatus("ready", "ready · press Start"); setViviPose("idle", "idle"); return; }
    if (S.live && !S.ws) { setStatus("idle", "opening speech session…"); setViviPose("Connecting", "idle"); return; }
    if (speaking) setStatus("speak", "speaking");
    else if (S.userSpeaking) setStatus("listen", "listening");
    else if (working) setStatus("work", "delegated work");
    else if (S.live) setStatus("ready", "ready · say something");
    else setStatus("ready", "connected · press Start");
    document.querySelector(".chip-fe").classList.toggle("active", S.live || speaking);
    document.querySelector(".chip-be").classList.toggle("active", working);
  }
  setInterval(refreshState, 250); // playback state changes without an event

  // ------------------------------------------------------------------ audio
  async function startAudio() {
    if (S.ctx) return;
    if (configReady) await configReady;
    S.ctx = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: OUT_RATE, latencyHint: "interactive" });
    await S.ctx.audioWorklet.addModule("/static/worklet.js?v=3");
    S.micStream = await navigator.mediaDevices.getUserMedia({ audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true, autoGainControl: true }, video: false });
    const src = S.ctx.createMediaStreamSource(S.micStream);
    S.worklet = new AudioWorkletNode(S.ctx, "mic-capture", { processorOptions: { targetRate: IN_RATE, frame: IN_FRAME } });
    S.worklet.port.onmessage = (e) => {
      S.inLevel = 0.7 * S.inLevel + 0.3 * e.data.rms;
      if (!(S.ws && S.ws.readyState === 1 && S.live)) return;
      // While the agent is playing, don't upload quiet frames (speaker echo). Echo was
      // being heard as the user talking: the model cancelled itself mid-sentence, and
      // turn-end waited on the leftover playback. Loud frames still go through (real barge-in).
      let pcm = e.data.pcm;
      if (S.buffered > 0.05 && S.inLevel < 0.05) {
        pcm = new ArrayBuffer(pcm.byteLength);
      }
      S.ws.send(pcm); S.stats.in++;
    };
    S.player = new AudioWorkletNode(S.ctx, "pcm-player");
    S.player.port.onmessage = (e) => {
      if (e.data.rms != null) S.outLevel = 0.55 * S.outLevel + 0.45 * e.data.rms;
      if (e.data.buffered != null) S.buffered = e.data.buffered;
    };
    const sink = S.ctx.createGain(); sink.gain.value = 0;
    S.outGain = S.ctx.createGain();
    S.side = new (window.AudioContext || window.webkitAudioContext)({ sampleRate: OUT_RATE, latencyHint: "playback" });
    src.connect(S.worklet).connect(sink).connect(S.ctx.destination);
    S.player.connect(S.outGain).connect(S.ctx.destination);
    if (window.DuplexPet && DuplexPet.attachAudio) DuplexPet.attachAudio(S.ctx, S.outGain, S.side);
  }
  function stopAudio() {
    clearPlayback();
    if (window.DuplexPet && DuplexPet.detachAudio) DuplexPet.detachAudio();
    if (S.micStream) { S.micStream.getTracks().forEach((t) => t.stop()); S.micStream = null; }
    if (S.side) { S.side.close(); S.side = null; }
    if (S.ctx) { S.ctx.close(); S.ctx = null; S.worklet = null; S.player = null; S.outGain = null; S.buffered = 0; }
  }
  let tailGen = 0;
  function playPcm(buf) {
    if (!S.player) return;
    if (S.outGain) S.outGain.gain.value = 1;
    S.player.port.postMessage({ pcm: buf }, [buf]);
    S.stats.out++;
  }
  function clearPlayback() {
    // Keep the same player. Replacing it drops every packet posted before the
    // new worklet is running, so the next line never starts. Clear its ring
    // and leave the fader open.
    if (S.outGain) S.outGain.gain.value = 1;
    if (S.player) S.player.port.postMessage({ clear: true });
    S.buffered = 0;
    S.outLevel = 0;
  }
  function armTailCut() {
    // The server often finishes a reply before the speaker has played it out.
    // A sustained interruption of that tail must drop it; a live reply is left
    // to the server barge-in, which already sends audio.clear.
    const gen = ++tailGen;
    setTimeout(() => {
      if (gen !== tailGen) return;
      if (!S.userSpeaking || S.agentSpeaking || !(S.buffered > 0.02)) return;
      clearPlayback();
      S.agentSpeaking = false;
      sendJson({ type: "flush_playback" });
      refreshState();
    }, 350);
  }

  // ------------------------------------------------------------------ websocket
  function connect() {
    const proto = location.protocol === "https:" ? "wss" : "ws";
    const ws = new WebSocket(`${proto}://${location.host}/ws?surface=pet`);
    ws.binaryType = "arraybuffer";
    S.ws = ws;
    ws.onopen = () => { setStatus("idle", "session starting…"); };
    ws.onclose = () => {
      S.ws = null;
      if (S.live && !S.fatal) { setStatus("error", "connection lost · reconnecting"); setTimeout(() => { if (S.live && !S.ws) connect(); }, 1500); }
      else if (!S.fatal) { setStatus("idle", "press Start"); }
    };
    ws.onerror = () => {};
    ws.onmessage = (e) => {
      if (e.data instanceof ArrayBuffer) { playPcm(e.data); return; }
      let ev; try { ev = JSON.parse(e.data); } catch { return; }
      handle(ev);
    };
  }
  function sendJson(o) { if (S.ws && S.ws.readyState === 1) S.ws.send(JSON.stringify(o)); }

  // ------------------------------------------------------------------ events
  function handle(ev) {
    if (window.DuplexPet) DuplexPet.note(ev);
    switch (ev.type) {
      case "session.ready":
        S.sessionId = ev.session_id; S.generation = ev.generation || 1; S.sessionStart = performance.now(); S.fatal = false;
        if (S.generation === 1) addSystem(`session ${ev.session_id} · harness ${ev.genome} · Qwen-Realtime`);
        sendJson({ type: "view", mode: "pet" });
        refreshState(); break;
      case "session.renewing":
        addSystem(ev.reason === "idle_preempt" ? "quiet for a while — swapping the speech session before the provider's 180 s idle limit; the harness keeps the conversation" : ev.reason === "requested" ? "speech session renewal requested — reopening" : `speech session closed by the provider (${humanClose(ev.reason)}) — reopening; the harness keeps the conversation`, "renew"); break;
      case "session.renewed":
        S.sessionId = ev.session_id; S.generation = ev.generation; S.renewals = ev.generation - 1; S.sessionStart = performance.now(); S.userPartial = null; finaliseAgent(); S.lastAgentFinal = "";
        addSystem(`speech session renewed (#${ev.generation}) · ${ev.recovered_turns} turns re-injected from Memory — the frontend's memory restarted, the screen and the harness kept everything`, "renew"); light("memory"); break;
      case "session.error":
        if (ev.fatal) S.fatal = true;
        setStatus("error", "frontend unavailable"); addSystem(`${ev.error}${ev.hint ? " — " + ev.hint : ""}`); refreshState(); break;
      case "audio.clear": clearPlayback(); S.agentSpeaking = false; S.stats.clears++; if (S.agentPartial) markInterrupted(); refreshState(); break;
      case "trace": onTrace(ev); break;
      case "tool.started": onToolStart(ev); break;
      case "tool.progress": onToolProgress(ev); break;
      case "tool.finished": onToolFinish(ev); break;
      case "tool.deduped": addTraceRaw({ t_ms: ev.t_ms, stream: "demo", kind: "tool_deduped", text: ev.name }); break;
      case "app.ready": onAppReady(ev); break;
      case "session.status": S.connected = ev.connected; S.renewals = ev.renewals || S.renewals; break;
      case "pong": S.connected = ev.connected; break;
      default: break;
    }
  }
  function humanClose(r) {
    r = String(r || "");
    if (/no response was generated|idle_timeout/i.test(r)) return "idle timeout: no response for 180 s";
    if (/audio_send_failed/.test(r)) return "socket dropped while sending audio";
    if (/ConnectionClosed/i.test(r)) return "connection closed";
    return r.slice(0, 80) || "closed";
  }

  function onTrace(r) {
    S.lastTraceT = r.t_ms; S.lastTraceWall = performance.now();
    addTrace(r);
    const { stream, kind } = r;
    if (stream === "frontend") {
      if (kind !== "agent_handoff_partial") light("policy");
      if (kind === "user_speech_started") { S.userSpeaking = true; armTailCut(); if (!S.userPartial) userText("…", false); refreshState(); }
      else if (kind === "user_speech_stopped") { S.userSpeaking = false; tailGen += 1; refreshState(); }
      else if (kind === "user_transcript") userText(r.text, r.final);
      else if (kind === "agent_speech_started") { S.agentSpeaking = true; markSpoken(r.t_ms); refreshState(); }
      else if (kind === "agent_speech_stopped") { S.agentSpeaking = false; if (r.reason === "interrupted") markInterrupted(); if (S.agentPartial) finaliseAgent(); el.caption.textContent = ""; refreshState(); }
      else if (kind === "agent_transcript") agentText(r.text, r.final, r.t_ms);
      else if (kind === "agent_handoff") {
        light("policy"); S.pendingResult = false; const h = r.handoff || {};
        if (r.assisted || h.assisted) addSystem(`↳ delegated · ${h.name}${argsPreview(h.arguments)}`);
        else addSystem(`↳ delegated · ${h.name}${argsPreview(h.arguments)}`);
      }
      else if (kind === "agent_handoff_partial") light("policy");
      else if (kind === "session_error") { if (!/deferred/.test(r.text || "")) addSystem(`frontend error: ${errText(r.text)}`); }
    } else if (stream === "module") {
      if (r.module) light(r.module);
      if (r.module === "policy" && kind === "session_params_rejected") addSystem(`session params rejected by the adapter: ${(r.keys || []).join(", ")}`);
      if (r.module === "intake" && kind === "decision" && r.spec) {
        const rel = r.spec.relation || {};
        const id = rel.kind === "refine" && rel.target_task_id ? rel.target_task_id : r.spec.task_id;
        const t = ensureTask(id); t.kind = r.spec.kind; t.objective = r.spec.objective; t.relation = rel.kind || t.relation; t.call_id = r.call_id; renderTask(t);
      }
      if (r.module === "intake" && kind === "decision" && r.control && r.control !== "delegate") addSystem(`↳ ${r.control}${r.target ? " · task " + String(r.target).slice(0, 6) : ""}${r.valid === false ? " (invalid: " + r.reason + ")" : ""}`);
      if (r.module === "hold" && kind === "receipt") { const t = S.tasks.get(r.task_id); if (t) { t.receipt_ms = r.t_ms; renderTask(t); } }
      if (r.module === "hold" && kind === "progress") { const t = S.tasks.get(r.task_id); if (t) { t.wait = "progress update sent to the frontend"; renderTask(t); } }
      if (r.module === "deliver" && kind === "wait") { const t = S.tasks.get(r.task_id); if (t) { t.wait = `holding: ${humanReason(r.reason)}`; renderTask(t); } }
      if (r.module === "deliver" && kind === "deliver") { const t = S.tasks.get(r.task_id); if (t) { t.wait = r.waited_ms > 300 ? `delivered after waiting ${(r.waited_ms / 1000).toFixed(1)} s (${humanReason(r.reason)})` : ""; t.channel = r.channel; renderTask(t); } }
      if (r.module === "deliver" && kind === "failure") { const t = S.tasks.get(r.task_id); if (t) { t.status = "failed"; renderTask(t); } }
      if (r.module === "conductor" && kind === "delivery_silent") { const t = S.tasks.get(r.task_id); if (t) { t.wait = `result not voiced after ${(r.silent_ms / 1000).toFixed(1)} s → Conductor nudges the frontend`; renderTask(t); } addSystem(`conductor · result met with silence for ${(r.silent_ms / 1000).toFixed(1)} s — nudging`); }
      if (r.module === "assist" && kind === "assist_completed") addSystem(`assist · ${r.form}: “${r.objective || ""}”`);
    } else if (stream === "task") {
      const t = ensureTask(r.task_id);
      if (kind === "accepted") { t.objective = r.objective || t.objective; t.status = "accepted"; t.accepted_ms = r.t_ms; t.stopped_ms = 0; t.relation = r.relation || t.relation; t.assisted = r.assisted; }
      else if (kind === "running") { t.status = "running"; t.running_ms = r.t_ms; light("worker"); }
      else if (kind === "delivered") { t.status = "done"; t.delivered_ms = r.t_ms; S.lastDeliverAt = r.t_ms; S.awaitingSpoken = t.id; }
      else if (kind === "cancelled" || (kind === "delivery_abandoned" && r.reason !== "user_correction")) { t.status = "cancelled"; t.wait = ""; if (!t.stopped_ms) t.stopped_ms = r.t_ms; }
      else if (kind === "commit" && r.verdict && r.verdict !== "committed") { t.status = r.verdict === "failed" ? "failed" : t.status; }
      else if (kind === "transition" && (r.to === "cancelled" || r.to === "superseded")) { t.status = "cancelled"; t.wait = ""; if (!t.stopped_ms) t.stopped_ms = r.t_ms; }
      renderTask(t); refreshState();
    } else if (stream === "worker") {
      light("worker");
      const t = S.tasks.get(r.task_id);
      if (!t) return;
      if (kind === "request") { t.tools_planned = r.tools || []; t.model = r.model; }
      else if (kind === "partial") { t.progress = r.text; }
      else if (kind === "result") { t.answer = r.spoken_answer; t.error = r.error; t.latency = r.latency_ms; t.result_ms = r.t_ms; if (r.status !== "ok" && !t.answer) t.status = "failed"; }
      renderTask(t);
    } else if (stream === "command") {
      if (kind === "inject_context" && r.origin === "deliver") { light("deliver"); S.lastDeliverAt = r.t_ms; S.pendingResult = true; }
      if (kind === "inject_context" && r.origin === "conductor") { light("conductor"); S.pendingResult = true; S.pendingNudge = true; }
      if (kind === "inject_context" && r.origin === "memory") light("memory");
      if (kind === "inject_context" && r.origin === "hold") light("hold");
      if (kind === "request_response") light(r.origin === "conductor" ? "conductor" : r.origin === "hold" ? "hold" : "deliver");
      if (kind === "handoff_result") light(r.origin === "hold" ? "hold" : r.origin === "intake" ? "intake" : "deliver");
      if (kind === "configure") light("policy");
    } else if (stream === "conductor") {
      light("conductor");
      if (kind === "hook_error") addSystem(`conductor hook error: ${r.hook} ${r.error}`);
    } else if (stream === "demo") {
      if (kind === "barge_in") addSystem("⟲ interrupted");
      if (kind === "interrupt") addSystem("■ stopped");
      if (kind === "recovery_injected") light("memory");
      if (kind === "greeting") light("frontend");
    } else if (stream === "guard") {
      addSystem(`guard: ${r.error}`);
    }
  }
  function errText(t) { try { const o = JSON.parse(t); return o.message || t; } catch { return t; } }

  // ------------------------------------------------------------------ conversation
  function addSystem(text, cls) {
    const d = document.createElement("div"); d.className = `msg system${cls ? " " + cls : ""}`; d.textContent = text; el.messages.appendChild(d); scrollMsgs();
  }
  function userText(text, final) {
    if (!S.userPartial) { S.userPartial = document.createElement("div"); S.userPartial.className = "msg user partial"; S.userPartial.innerHTML = `<span class="tag">you</span><span class="body"></span>`; el.messages.appendChild(S.userPartial); }
    S.userPartial.querySelector(".body").textContent = text;
    if (final) { S.userPartial.classList.remove("partial"); S.userPartial = null; }
    el.convMeta.textContent = `${el.messages.querySelectorAll(".msg.user").length} turns`;
    scrollMsgs();
  }
  function agentText(text, final, t_ms) {
    text = plain(text);
    if (final && text === S.lastAgentFinal) return;
    if (!S.agentPartial) {
      S.agentPartial = document.createElement("div"); S.agentPartial.className = "msg agent partial";
      const tag = S.pendingNudge ? "nudge" : S.pendingResult ? "result" : "direct";
      const label = S.pendingNudge ? "result · nudged" : S.pendingResult ? "task result" : "agent";
      S.agentPartial.innerHTML = `<span class="tag ${tag}">${label}</span><span class="body"></span>`;
      el.messages.appendChild(S.agentPartial);
    }
    S.agentPartial.querySelector(".body").textContent = text;
    el.caption.textContent = text.length > 90 ? "…" + text.slice(-90) : text;
    if (final) { S.lastAgentFinal = text; finaliseAgent(); S.pendingResult = false; S.pendingNudge = false; }
    scrollMsgs();
  }
  function finaliseAgent() { if (S.agentPartial) { S.agentPartial.classList.remove("partial"); S.agentPartial = null; } }
  function markInterrupted() { const last = el.messages.querySelector(".msg.agent:last-of-type"); if (last && !last.classList.contains("interrupted") && (S.agentPartial === last || playbackActive())) last.classList.add("interrupted"); }
  function markSpoken(t_ms) { if (S.awaitingSpoken) { const t = S.tasks.get(S.awaitingSpoken); if (t && t.delivered_ms && !t.spoken_ms && t_ms >= t.delivered_ms) { t.spoken_ms = t_ms; renderTask(t); } S.awaitingSpoken = null; } }
  function scrollMsgs() { el.messages.scrollTop = el.messages.scrollHeight; }
  function argsPreview(a) { try { const o = typeof a === "string" ? JSON.parse(a) : a || {}; const v = o.objective || o.task_id || ""; return v ? ` · “${String(v).slice(0, 80)}”` : ""; } catch { return ""; } }

  // ------------------------------------------------------------------ pipeline
  const litTimers = {};
  function light(m) {
    if (!el.pipeline) return;
    const node = el.pipeline.querySelector(`[data-m="${m}"]`); if (!node) return;
    node.classList.add("lit"); clearTimeout(litTimers[m]); litTimers[m] = setTimeout(() => node.classList.remove("lit"), m === "worker" ? 1400 : 900);
  }

  // ------------------------------------------------------------------ tasks
  function ensureTask(id) {
    if (!S.tasks.has(id)) { S.tasks.set(id, { id, status: "accepted", objective: "", kind: "", tools: [], accepted_ms: S.lastTraceT }); S.taskOrder.unshift(id); }
    return S.tasks.get(id);
  }
  function humanReason(r) { return ({ agent_speaking: "the agent is speaking", user_speaking: "you are speaking", user_speaking_after_max_wait: "you are still speaking", quiet: "a quiet moment", max_wait: "waited long enough", immediate: "immediately" })[r] || r || ""; }
  const fmtS = (ms) => `${(ms / 1000).toFixed(1)} s`;
  function renderTask(t) {
    el.tasksEmpty.hidden = true;
    let card = document.getElementById(`task-${t.id}`);
    if (!card) { card = document.createElement("div"); card.id = `task-${t.id}`; el.tasks.prepend(card); }
    card.className = `task ${t.status === "done" ? "done" : t.status === "failed" ? "failed" : t.status === "cancelled" ? "cancelled" : ""}`;
    const steps = ["accepted", "running", "answer", "spoken"];
    const idx = t.status === "cancelled" ? 0 : t.spoken_ms ? 4 : t.status === "done" ? 3.5 : t.answer ? 3 : t.status === "running" ? 2 : 1;
    const stepHtml = steps.map((s, i) => `<div class="step ${i < idx ? "on" : ""} ${i === 1 ? "worker" : ""}"></div>`).join("");
    const toolsHtml = t.tools.map(renderTool).join("");
    const lat = [];
    if (t.receipt_ms && t.accepted_ms) lat.push(`receipt <b>${fmtS(t.receipt_ms - t.accepted_ms)}</b>`);
    if (t.latency != null) lat.push(`worker <b>${fmtS(t.latency)}</b>`);
    if (t.delivered_ms && t.result_ms) lat.push(`delivered <b>+${fmtS(t.delivered_ms - t.result_ms)}</b>${t.channel ? ` via ${t.channel.replace("_", " ")}` : ""}`);
    if (t.spoken_ms && t.delivered_ms) lat.push(`voiced <b>+${fmtS(t.spoken_ms - t.delivered_ms)}</b>`);
    const badges = t.status === "cancelled"
      ? `<span class="task-flag">cancelled</span>`
      : [t.kind ? `<span class="task-kind">${esc(t.kind)}</span>` : "", t.relation && t.relation !== "new" ? `<span class="task-kind">${esc(t.relation)}</span>` : ""].join("");
    const until = t.status === "cancelled" ? (t.stopped_ms || "") : (t.spoken_ms || t.delivered_ms || "");
    card.innerHTML = `
      <div class="task-top"><span class="spinner"></span><span class="task-obj">${esc(t.objective || "…")}</span>${badges}<span class="task-time" data-since="${t.accepted_ms}" data-until="${until}"></span></div>
      <div class="task-steps">${stepHtml}</div>
      <div class="step-labels"><span>handoff</span><span>worker</span><span>answer</span><span>spoken</span></div>
      ${toolsHtml ? `<div class="tools">${toolsHtml}</div>` : ""}
      ${t.answer && t.status !== "cancelled" ? `<div class="task-answer"><small>${t.spoken_ms ? "spoken to the user" : t.status === "done" ? "delivered through Qwen-Realtime" : "current result · waiting for a speaking window"}</small>${esc(t.answer)}</div>` : ""}
      ${t.error && !t.answer ? `<div class="task-answer" style="border-color:var(--danger)"><small>failed</small>${esc(t.error)}</div>` : ""}
      ${t.wait && t.status !== "done" ? `<div class="task-wait">${esc(t.wait)}</div>` : ""}
      ${t.wait && t.status === "done" ? `<div class="task-wait">${esc(t.wait)}</div>` : ""}
      ${lat.length ? `<div class="task-lat">${lat.join("<span>·</span>")}</div>` : ""}`;
    const n = [...S.tasks.values()]; const running = n.filter((x) => x.status === "running" || x.status === "accepted").length;
    el.taskMeta.textContent = `${n.length} task${n.length === 1 ? "" : "s"}${running ? ` · ${running} running` : ""}`;
    tickTimers();
  }
  function currentRunningTask() { for (const id of S.taskOrder) { const t = S.tasks.get(id); if (t && (t.status === "running" || t.status === "accepted")) return t; } return null; }
  function onToolStart(ev) {
    const t = currentRunningTask();
    const tool = { call_id: ev.call_id, name: ev.name, args: ev.arguments, status: "running", started: ev.t_ms };
    S.toolsByCall.set(ev.call_id, { tool, task: t });
    if (t) { t.tools.push(tool); renderTask(t); }
    if (ev.name === "code_agent") { el.chipPool.classList.add("active", "coding"); showAgentLog(ev.arguments && ev.arguments.title); }
    light("worker");
  }
  function onToolProgress(ev) {
    if (ev.name === "code_agent") {
      showAgentLog(ev.title);
      const ln = document.createElement("div"); ln.className = `ln ${ev.phase || ""}`;
      ln.innerHTML = `<span class="ph">${esc(ev.phase || "")}</span><span>${esc(ev.text || "")}</span>`;
      el.agentLogLines.appendChild(ln); el.agentLogLines.scrollTop = el.agentLogLines.scrollHeight;
      el.agentLogMeta.textContent = ev.elapsed_s ? `${ev.elapsed_s}s` : "";
      const rec = S.toolsByCall.get(ev.call_id); if (rec) { rec.tool.progress = ev.text; if (rec.task) renderTask(rec.task); }
    }
  }
  function onToolFinish(ev) {
    const rec = S.toolsByCall.get(ev.call_id);
    if (rec) { rec.tool.status = ev.ok ? "ok" : "error"; rec.tool.ms = ev.ms; rec.tool.result = ev.result; if (rec.task) renderTask(rec.task); }
    if (ev.name === "code_agent") { el.chipPool.classList.remove("coding"); el.agentLogMeta.textContent = `${(ev.ms / 1000).toFixed(0)}s · ${ev.ok ? "done" : "failed"}`; }
  }
  function renderTool(tool) {
    const cls = tool.name === "code_agent" ? "code" : "";
    const ms = tool.ms != null ? `${tool.ms >= 1000 ? (tool.ms / 1000).toFixed(1) + " s" : tool.ms + " ms"}` : `<span class="spinner" style="display:inline-block;width:10px;height:10px;border-width:2px"></span>`;
    const args = tool.args ? Object.values(tool.args).map(String).join(" · ") : "";
    return `<div class="tool"><div class="tool-head"><span class="tool-name ${cls}">${esc(tool.name)}</span><span class="tool-args" title="${esc(args)}">${esc(args)}</span><span class="tool-ms">${ms}</span></div>${renderToolBody(tool)}</div>`;
  }
  function renderToolBody(tool) {
    const r = tool.result;
    if (!r) return tool.progress ? `<div class="tool-body" style="color:var(--text-3);font-size:12px">${esc(tool.progress)}</div>` : "";
    if (r.error) return `<div class="tool-body" style="color:var(--danger)">${esc(r.error)}</div>`;
    if (tool.name === "calculate") return `<div class="tool-body"><span class="big">${esc(String(r.result))}</span> <span style="color:var(--text-3)">= ${esc(r.expression || "")}</span></div>`;
    if (tool.name === "get_weather") {
      const f = r.forecast || {}, now = r.now;
      const rng = f.temp_max_c != null ? `${Math.round(f.temp_max_c)}° / ${Math.round(f.temp_min_c)}°` : "–";
      const headline = now && now.temp_c != null ? `${Math.round(now.temp_c)}°C` : rng;
      const sub = `${esc(r.city || "")}${r.country ? ", " + esc(r.country) : ""} · ${esc((now && now.condition) || f.condition || "")}`;
      const day = `<div class="wx-day"><b>${rng}</b>${esc(r.requested_day || "")}${r.date ? " · " + esc(String(r.date).slice(5)) : ""}${f.precipitation_probability_pct != null ? ` · ☂ ${f.precipitation_probability_pct}%` : ""}</div>`;
      return `<div class="tool-body wx"><div><div class="wx-temp">${headline}</div><div style="color:var(--text-3);font-size:12px">${sub}</div></div><div class="wx-days">${day}</div></div>`;
    }
    if (tool.name === "web_search" || tool.name === "get_news") {
      const items = (r.results || []).slice(0, 4).map((x) => `<div class="res"><span class="res-title">${esc(x.title || "")}</span><span class="res-site">${esc(x.site || "")}${x.published ? " · " + esc(x.published.slice(0, 10)) : ""}</span>${x.summary ? `<span class="res-sum">${esc(x.summary)}</span>` : ""}</div>`).join("");
      return `<div class="tool-body results">${items || "<span style='color:var(--text-3)'>no results</span>"}</div>`;
    }
    if (tool.name === "code_agent") return `<div class="tool-body">${esc(r.title || "")} · ${(r.files || []).length} file(s) · ${r.elapsed_s || ""}s ${r.summary ? `<div style="color:var(--text-3);font-size:12px;margin-top:3px">${esc(r.summary)}</div>` : ""}</div>`;
    return `<div class="tool-body" style="font-family:var(--mono);font-size:11.5px;color:var(--text-3)">${esc(JSON.stringify(r).slice(0, 240))}</div>`;
  }
  function tickTimers() {
    document.querySelectorAll(".task-time").forEach((n) => {
      const since = +n.dataset.since;
      const until = n.dataset.until ? +n.dataset.until : S.lastTraceT + (performance.now() - S.lastTraceWall);
      n.textContent = since ? `${Math.max(0, (until - since) / 1000).toFixed(1)} s` : "";
    });
  }
  setInterval(tickTimers, 200);

  // ------------------------------------------------------------------ apps (code agent)
  function showAgentLog(title) { el.agentLog.hidden = false; if (title) el.appMeta.textContent = `building “${title}”…`; el.chipPool.classList.add("active", "coding"); }
  function onAppReady(app) {
    S.currentJob = app.job;
    el.appEmpty.hidden = true; el.appFrame.hidden = false; el.appFrame.src = app.url + `?v=${Date.now()}`;
    el.appBar.hidden = false; el.appTitle.textContent = app.title; el.appOpen.href = app.url; el.appMeta.textContent = `${app.title} · ${app.elapsed_s}s · ${app.files.length} file(s)`;
    addSystem(`▦ built “${app.title}” in ${app.elapsed_s}s — shown on the right`);
    setTimeout(() => { try { el.appFrame.contentWindow.focus(); } catch {} }, 800);
  }
  el.appReload.onclick = () => { if (el.appFrame.src) el.appFrame.src = el.appFrame.src.split("?")[0] + `?v=${Date.now()}`; };

  // ------------------------------------------------------------------ trace panel
  const QUIET = new Set(["user_transcript", "agent_transcript", "transition", "agent_handoff_partial", "assist_skipped"]);
  let lastWaitKey = "";
  function addTrace(r) {
    if (!el.trace || !el.traceVerbose) return;
    if (!el.traceVerbose.checked) {
      if (QUIET.has(r.kind) || (r.stream === "frontend" && !r.final)) return;
      if (r.kind === "session_error" && /deferred/.test(r.text || "")) return;
    }
    if (r.kind === "wait") { const k = `${r.task_id}:${r.reason}`; if (k === lastWaitKey) return; lastWaitKey = k; } else if (r.stream !== "frontend") lastWaitKey = "";
    addTraceRaw(r);
  }
  function addTraceRaw(r) {
    if (!el.trace) return;
    const d = document.createElement("div"); d.className = `tr s-${r.stream}`;
    const detail = traceDetail(r);
    d.innerHTML = `<span class="t">${(r.t_ms / 1000).toFixed(1)}s</span><span class="s">${esc(r.stream === "module" ? r.module : r.stream)}</span><span class="d" title="${esc(detail)}">${esc(r.kind)}${detail ? " · " + esc(detail) : ""}</span>`;
    el.trace.appendChild(d);
    while (el.trace.children.length > 400) el.trace.removeChild(el.trace.firstChild);
    el.trace.scrollTop = el.trace.scrollHeight;
  }
  function traceDetail(r) {
    if (r.kind === "agent_handoff") { const h = r.handoff || {}; return `${h.name}${argsPreview(h.arguments)}${r.assisted ? " (assist: " + r.assisted + ")" : ""}`; }
    if (r.kind === "agent_handoff_partial") { const h = r.handoff || {}; return `${h.name || ""} ${String(h.arguments || "").slice(-40)}`.trim(); }
    if (r.kind === "decision") return `${r.control || ""} ${r.valid === false ? "(invalid) " : ""}${r.reason || ""}`.trim();
    if (r.kind === "wait" || r.kind === "deliver") return `${r.reason || ""} ${r.waited_ms ? r.waited_ms + " ms" : ""} ${r.channel || ""}`.trim();
    if (r.kind === "result") return `${r.status} ${r.latency_ms ? r.latency_ms + " ms" : ""} ${r.error || ""}`.trim();
    if (r.kind === "request") return `${r.model || ""} tools=[${(r.tools || []).join(",")}]`;
    if (r.kind === "partial") return r.text || "";
    if (r.kind === "accepted") return `${r.relation && r.relation !== "new" ? r.relation + " · " : ""}${r.objective || ""}`;
    if (r.kind === "delivered") return r.waited_ms != null ? `after ${r.waited_ms} ms` : "";
    if (r.kind === "commit") return r.verdict || "";
    if (r.kind === "receipt") return (r.receipt && r.receipt.status) || "";
    if (r.kind === "handoff_result") return `${r.origin || ""} ${(r.payload && r.payload.status) || ""}`.trim();
    if (r.kind === "inject_context") return `${r.origin || ""} · ${String(r.text || "").slice(0, 80)}`;
    if (r.kind === "request_response") return `${r.origin || ""} · ${String(r.instructions || "").slice(0, 80)}`;
    if (r.kind === "configure") return `${r.n_tools} tools · ${r.instructions_chars} chars`;
    if (r.kind === "session_params") return (r.keys || []).join(", ");
    if (r.kind === "session_params_rejected") return "rejected: " + (r.keys || []).join(", ");
    if (r.kind === "agent_speech_stopped" || r.kind === "agent_response_done") return r.reason || "";
    if (r.kind === "delivery_silent") return `${r.silent_ms} ms`;
    if (r.kind === "assist_completed") return `${r.form} · ${r.objective || ""}`;
    if (r.kind === "assist_skipped") return `${r.form} · ${r.reason}`;
    if (r.kind === "frontend_closed") return r.reason || "";
    if (r.kind === "barge_in") return r.cancelled_response ? "response cancelled" : "";
    if (r.stream === "avatar" && r.kind === "state") return `pose ${r.pose || "-"} · ${r.overlayKind || "none"} ${r.overlay || ""} · face ${r.face || "-"}`.trim();
    if (r.stream === "avatar" && r.kind === "motion") return `${r.source || ""} ${r.name || ""} ${r.adopted ? "adopted" : "dropped"} ${r.reason || ""}`.trim();
    if (r.stream === "jev" && r.kind === "stage") return r.summary || "";
    if (r.stream === "jev" && (r.kind === "decision" || r.kind === "call")) return `${r.decision || r.name || ""} -> ${r.value ?? ""} [${r.source || ""}] ${r.kept ? "" : "model " + (r.choice ?? "-") + " not kept "}${r.confidence ?? ""} ${r.reason || ""}`.replace(/\s+/g, " ").trim();
    if (r.kind === "perform") return `${r.action || "?"} ${r.sent ? "sent " + (r.clip || "") : "not sent"}`.trim();
    if (r.kind === "session_error") return errText(r.text);
    if (r.text) return String(r.text);
    return "";
  }
  if (el.traceVerbose && el.trace) el.traceVerbose.onchange = () => { el.trace.innerHTML = ""; };

  function poseWord(name) { return String(name || "").replace(/_/g, " "); }
  function setViviPose(label, pose) {
    el.orbState.textContent = label;
    if (el.viviStatus) el.viviStatus.dataset.pose = pose || "idle";
  }
  function paintVivi(row) {
    if (!row || row.kind !== "state") return;
    setViviPose(row.pose || "idle", row.pose || "idle");
    el.viviFace.textContent = row.face ? poseWord(row.face) : "—";
    el.viviEnergy.textContent = row.energy || "—";
  }

  function syncPet() {
    if (!window.DuplexPet) return;
    const working = workingNow();
    const speaking = S.agentSpeaking || playbackActive();
    DuplexPet.sync({
      speaking,
      listening: S.userSpeaking && !speaking,
      working: working && !speaking,
      live: S.live,
      outLevel: S.outLevel,
      inLevel: S.inLevel,
      userSpeaking: S.userSpeaking,
      caption: el.caption.textContent || "",
    });
  }
  function frame() {
    if (!playbackActive()) S.outLevel *= 0.9;
    syncPet();
    requestAnimationFrame(frame);
  }
  requestAnimationFrame(frame);
  window.DuplexPetReport = (row) => { paintVivi(row); sendJson({ type: "avatar", ...row }); };

  // ------------------------------------------------------------------ controls
  function clearSurface() {
    S.tasks.clear(); S.taskOrder = []; S.toolsByCall.clear();
    S.userPartial = null; S.agentPartial = null; S.lastAgentFinal = ""; S.pendingResult = false; S.pendingNudge = false;
    S.agentSpeaking = false; S.userSpeaking = false; S.currentJob = null;
    S.sessionId = null; S.generation = 0; S.renewals = 0; S.stats.in = 0; S.stats.out = 0; S.stats.clears = 0;
    S.inLevel = 0; S.outLevel = 0; S.lastDeliverAt = -1e9; S.fatal = false;
    el.messages.replaceChildren();
    if (el.trace) el.trace.replaceChildren();
    el.agentLogLines.replaceChildren();
    el.tasks.querySelectorAll(".task").forEach((n) => n.remove());
    el.tasksEmpty.hidden = false;
    el.convMeta.textContent = "say hello to begin";
    el.taskMeta.textContent = "none yet";
    el.appMeta.textContent = "no app yet";
    el.caption.textContent = "";
    el.viviFace.textContent = "—";
    el.viviEnergy.textContent = "—";
    setViviPose("idle", "idle");
    el.agentLog.hidden = true;
    el.agentLogMeta.textContent = "";
    el.appBar.hidden = true;
    el.appTitle.textContent = "";
    el.appOpen.removeAttribute("href");
    el.appFrame.removeAttribute("src");
    el.appFrame.hidden = true;
    el.appEmpty.hidden = false;
    el.chipPool.classList.remove("active", "coding");
    document.querySelector(".chip-fe").classList.remove("active");
    if (el.pipeline) el.pipeline.querySelectorAll(".lit").forEach((n) => n.classList.remove("lit"));
    Object.keys(litTimers).forEach((m) => { clearTimeout(litTimers[m]); delete litTimers[m]; });
    el.footRight.textContent = "";
    lastWaitKey = "";
  }
  function resetConversation() {
    S.live = false;
    el.micBtn.classList.remove("live");
    el.micLabel.textContent = "Start";
    stopAudio();
    const ws = S.ws;
    S.ws = null;
    if (ws) { ws.onmessage = null; ws.onclose = null; ws.onerror = null; ws.close(); }
    clearSurface();
    setStatus("ready", "ready · press Start");
    refreshState();
  }
  el.refreshBtn.onclick = () => resetConversation();
  el.micBtn.onclick = async () => {
    if (!S.live) {
      try { await startAudio(); } catch (e) { addSystem(`microphone unavailable: ${e.message}`); return; }
      if (S.ctx.state === "suspended") await S.ctx.resume();
      S.live = true; S.fatal = false; el.micBtn.classList.add("live"); el.micLabel.textContent = "Stop";
      addSystem("microphone live — speak naturally in English or Chinese, interrupt any time");
      if (!S.ws) connect();
    } else {
      S.live = false; el.micBtn.classList.remove("live"); el.micLabel.textContent = "Start"; stopAudio();
      if (S.ws) { S.ws.close(); S.ws = null; }
      S.agentSpeaking = false; S.userSpeaking = false; addSystem("microphone off · session ended");
    }
    refreshState();
  };
  el.textForm.onsubmit = (e) => {
    e.preventDefault(); const t = el.textInput.value.trim(); if (!t) return;
    if (!S.ws) { addSystem("press Start first — the speech session opens with the microphone"); return; }
    sendJson({ type: "text", text: t }); userText(t, true); el.textInput.value = "";
  };
  el.suggestions.onclick = (e) => { const b = e.target.closest("button"); if (!b) return; el.textInput.value = b.dataset.say; el.textInput.focus(); };
  setInterval(() => {
    const feName = (S.config && S.config.frontend && S.config.frontend.name) || "realtime";
    el.footLeft.textContent = `DuplexAgent · ${feName} · audio in ${S.stats.in} / out ${S.stats.out} frames`;
    if (S.sessionId && S.ws) {
      const secs = Math.floor((performance.now() - S.sessionStart) / 1000);
      el.footRight.textContent = `speech session ${S.sessionId} · #${S.generation}${S.renewals ? ` (${S.renewals} renewal${S.renewals === 1 ? "" : "s"})` : ""} · ${Math.floor(secs / 60)}:${String(secs % 60).padStart(2, "0")}${S.connected === false ? " · reconnecting" : ""}`;
    } else el.footRight.textContent = "";
  }, 1000);
  setInterval(() => { if (S.sessionId && S.ws && !playbackActive()) sendJson({ type: "ping", t: Date.now() }); }, 3000);

  const configReady = fetch("/api/config").then((r) => r.json()).then((c) => {
    S.config = c;
    const fe = c.frontend || {};
    if (fe.in_rate) { IN_RATE = fe.in_rate; IN_FRAME = Math.round(fe.in_rate * 0.02); }
    if (fe.out_rate) OUT_RATE = fe.out_rate;
  }).catch(() => {});
  fetch("/api/health").then((r) => r.json()).then((h) => {
    const fe = h.frontend || {};
    const label = fe.name === "openai" ? "GPT Realtime" : "Qwen Realtime";
    if (fe.ok) { setStatus("ready", "ready · press Start"); addSystem(`${label} reachable · ${fe.model} · session handshake ${fe.ms} ms`); }
    else { setStatus("error", "speech frontend offline"); addSystem(`${label} not reachable: ${fe.error || "unknown"}`); }
  }).catch(() => setStatus("error", "server unreachable"));
})();
