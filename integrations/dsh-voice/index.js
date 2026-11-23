import { execFile, spawn } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdirSync, realpathSync, rmSync, writeFileSync } from 'node:fs';
import http from 'node:http';
import net from 'node:net';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { fileURLToPath } from 'node:url';

export const name = 'duplexagent-dsh-voice';

/**
 * DuplexAgent inside DeepSeek Harness.
 *
 * The voice (a realtime speech model and the DuplexAgent harness) runs as a desktop pet that
 * this plugin starts. Its coding agent is DSH itself: every task the voice hands to an agent
 * window is a DSH conversation the user can see. Only the Host can create, prompt and cancel
 * a Session, so this plugin serves those operations to the voice process on a localhost
 * bridge, protected by a token it writes to ~/.duplexagent/dsh-bridge.json:
 *
 *   POST /run      {text, sessionId?, cwd?, requestId, mode: queue|steer, open}
 *   GET  /events   ?sessionId&requestId&after&wait_ms   (long poll)
 *   POST /cancel   {sessionId}
 *   GET  /sessions
 *   GET  /health   (no token)
 *
 * A run ends with the Turn that took its message (matched by the prompt's requestId, which
 * the Host echoes as the user message's source.rpcId). A steer joins the running Turn.
 */
export const inject = ['webServer', 'sessionController'];

const HOST = '127.0.0.1';
const BRIDGE_PORT = Number(process.env.DUPLEX_DSH_BRIDGE_PORT || 8791);
const PET_PORT = Number(process.env.DUPLEXAGENT_QDEMO_PORT || 8792);
// realpath: DSH loads the plugin through a node_modules symlink into the profile
const PLUGIN_DIR = dirname(realpathSync(fileURLToPath(import.meta.url)));
const REPO = process.env.DUPLEXAGENT_REPO || join(PLUGIN_DIR, '..', '..');
const BRIDGE_FILE = join(homedir(), '.duplexagent', 'dsh-bridge.json');
const MAX_EVENTS = 400;

function portOpen(port, host = HOST) {
  return new Promise((resolve) => {
    const socket = net.connect({ host, port });
    const done = (open) => {
      socket.destroy();
      resolve(open);
    };
    socket.setTimeout(400);
    socket.once('connect', () => done(true));
    socket.once('timeout', () => done(false));
    socket.once('error', () => done(false));
  });
}

function json(res, status, obj) {
  const body = JSON.stringify(obj);
  res.writeHead(status, { 'content-type': 'application/json; charset=utf-8', 'content-length': Buffer.byteLength(body) });
  res.end(body);
}

function readBody(req) {
  return new Promise((resolve, reject) => {
    const chunks = [];
    req.on('data', (c) => chunks.push(c));
    req.on('end', () => {
      const raw = Buffer.concat(chunks).toString('utf8');
      if (!raw.trim()) return resolve({});
      try {
        resolve(JSON.parse(raw));
      } catch {
        reject(new Error('invalid json body'));
      }
    });
    req.on('error', reject);
  });
}

function textOf(content) {
  if (typeof content === 'string') return content;
  if (!Array.isArray(content)) return '';
  return content
    .filter((b) => b && b.type === 'text' && typeof b.text === 'string')
    .map((b) => b.text)
    .join('');
}

export function apply(ctx) {
  const token = randomUUID();
  /** sessionId -> {events: [{seq, ...}], running} for the Sessions the voice touched */
  const sessions = new Map();
  /** requestId -> {sessionId, text, claimed, done, result, lastText} */
  const runs = new Map();
  const waiters = new Set();
  const pending = [];
  const diag = [];
  let seq = 0;

  function track(sessionId) {
    if (!sessions.has(sessionId)) sessions.set(sessionId, { events: [], running: false });
    return sessions.get(sessionId);
  }

  function wake() {
    for (const w of waiters) w();
    waiters.clear();
  }

  function push(sessionId, ev) {
    const s = track(sessionId);
    s.events.push({ seq: ++seq, ...ev });
    if (s.events.length > MAX_EVENTS) s.events.splice(0, s.events.length - MAX_EVENTS);
  }

  function finish(sessionId, reason) {
    for (const run of runs.values()) {
      if (run.sessionId !== sessionId || run.done || !run.claimed) continue;
      run.done = true;
      run.result = { reason, text: run.lastText };
    }
  }

  ctx.on('session/event', (session, event) => {
    try {
      const sessionId = String(session?.id || '');
      if (!sessionId || !event || !sessions.has(sessionId)) return;
      const s = sessions.get(sessionId);
      const data = event.data || {};
      const type = event.type;
      if (diag.length > 40) diag.shift();
      diag.push({ type, keys: Object.keys(data).slice(0, 8) });
      if (type === 'turn/start') {
        s.running = true;
        // a prompt sent to an idle conversation starts this Turn, even if user/message lacks rpcId
        for (const r of runs.values()) if (r.sessionId === sessionId && !r.claimed && !r.queuedBehind) r.claimed = true;
      } else if (type === 'user/message') {
        const msg = data.message || data;
        const rpc = msg?.source?.rpcId || data?.source?.rpcId || '';
        const run = rpc ? runs.get(rpc) : [...runs.values()].find((r) => r.sessionId === sessionId && !r.claimed && r.text === textOf(msg?.content).trim());
        if (run && run.sessionId === sessionId) run.claimed = true;
      } else if (type === 'assistant/message') {
        const content = data.message?.content || data.content || [];
        const text = textOf(content).trim();
        if (text) {
          push(sessionId, { type: 'text', text: text.slice(0, 4000) });
          for (const run of runs.values()) if (run.sessionId === sessionId && run.claimed && !run.done) run.lastText = text;
        }
        for (const b of Array.isArray(content) ? content : []) {
          if (b && b.type === 'tool-call' && b.name) push(sessionId, { type: 'tool', name: String(b.name), arguments: b.arguments ?? {} });
        }
      } else if (type === 'tool/result') {
        const m = data.message || {};
        if (m.isError || data.isError) push(sessionId, { type: 'tool_result', error: textOf(m.content).slice(0, 300) || 'tool failed' });
      } else if (type === 'turn/end') {
        s.running = false;
        const reason = String(data.reason?.kind || 'completed');
        push(sessionId, { type: 'turn_end', reason });
        finish(sessionId, reason);
        for (const r of runs.values()) if (r.sessionId === sessionId && !r.claimed) r.queuedBehind = false;
      } else {
        return;
      }
      wake();
    } catch (error) {
      diag.push({ error: String(error?.message || error) });
    }
  });

  async function run(body) {
    const text = String(body.text ?? '').trim();
    if (!text) throw Object.assign(new Error('text is required'), { status: 400 });
    const requestId = String(body.requestId || randomUUID());
    const mode = body.mode === 'steer' ? 'steer' : 'queue';
    let sessionId = String(body.sessionId || '');
    if (mode === 'steer') {
      if (!sessionId || !sessions.get(sessionId)?.running) return { sessionId, steered: false };
    }
    if (!sessionId) {
      const created = await ctx.sessionController.create(body.cwd ? { cwd: String(body.cwd) } : {});
      sessionId = created.sessionId;
    }
    const s = track(sessionId);
    if (mode === 'queue') runs.set(requestId, { sessionId, text, claimed: false, queuedBehind: s.running, done: false, result: null, lastText: '', at: Date.now() });
    try {
      await ctx.sessionController.prompt(
        { requestId, sessionId, mode, content: [{ type: 'text', text }], clientTimeZone: Intl.DateTimeFormat().resolvedOptions().timeZone },
        new AbortController().signal,
      );
    } catch (error) {
      runs.delete(requestId);
      throw error;
    }
    if (body.open !== false) pending.push({ sessionId, at: Date.now() });
    for (const [id, r] of runs) if (r.done && Date.now() - r.at > 3600_000) runs.delete(id);
    return { sessionId, requestId, steered: mode === 'steer' };
  }

  async function events(params) {
    const sessionId = params.get('sessionId') || '';
    const requestId = params.get('requestId') || '';
    const after = Number(params.get('after') || 0);
    const waitMs = Math.min(Number(params.get('wait_ms') || 20000), 60000);
    const deadline = Date.now() + waitMs;
    for (;;) {
      const s = sessions.get(sessionId);
      const r = runs.get(requestId);
      const fresh = s ? s.events.filter((e) => e.seq > after) : [];
      const done = Boolean(r?.done);
      if (fresh.length || done || Date.now() >= deadline || !s) {
        return { events: fresh, cursor: fresh.length ? fresh[fresh.length - 1].seq : after, done, result: r?.result ?? null, known: Boolean(r) };
      }
      await new Promise((resolve) => {
        const t = setTimeout(resolve, Math.max(0, deadline - Date.now()));
        waiters.add(() => {
          clearTimeout(t);
          resolve();
        });
      });
    }
  }

  async function listSessions() {
    const out = await ctx.sessionController.list({}, new AbortController().signal);
    return (out?.items || []).slice(0, 40).map((it) => ({
      sessionId: it.sessionId || it.id || '',
      title: it.title || it.summary?.title || '',
      cwd: it.cwd || it.directory || '',
      running: Boolean(it.running),
      updatedAt: it.updatedAt || it.lastActivityAt || null,
    }));
  }

  // ------------------------------------------------------------------ the voice pet
  const pet = { child: null, stopping: false, crashes: 0, logs: [] };

  function petLog(chunk) {
    for (const line of String(chunk).split('\n')) {
      const text = line.trimEnd();
      if (text) pet.logs.push(text);
    }
    if (pet.logs.length > 120) pet.logs.splice(0, pet.logs.length - 120);
  }

  async function launchPet() {
    if (pet.stopping || process.env.DUPLEX_DSH_PET_AUTOSTART === '0') return;
    if (pet.child && pet.child.exitCode === null) return;
    if (await portOpen(PET_PORT)) {
      petLog(`[duplexagent-dsh-voice] port ${PET_PORT} is in use, voice not started`);
      return;
    }
    const env = { ...process.env, DUPLEXAGENT_QDEMO_PORT: String(PET_PORT), DUPLEX_DSH_BRIDGE: `http://${HOST}:${BRIDGE_PORT}`, DUPLEX_DSH_TOKEN: token };
    // the host's Electron and proxy variables are not the voice's; it takes DUPLEXAGENT_PROXY from ~/.duplexagent/dsh-voice.env
    for (const k of ['ALL_PROXY', 'all_proxy', 'ELECTRON_RUN_AS_NODE', 'NODE_OPTIONS']) delete env[k];
    const python = process.env.DUPLEXAGENT_PYTHON || join(REPO, '.venv', 'bin', 'python');
    petLog(`[duplexagent-dsh-voice] starting voice: ${python} -m duplexagent.integrations.dsh_voice (port ${PET_PORT})`);
    const child = spawn(python, ['-m', 'duplexagent.integrations.dsh_voice', '--port', String(PET_PORT)], { cwd: REPO, env, stdio: ['ignore', 'pipe', 'pipe'] });
    pet.child = child;
    child.stdout.on('data', petLog);
    child.stderr.on('data', petLog);
    child.on('error', (error) => petLog(`[duplexagent-dsh-voice] ${error?.message ?? error}`));
    child.on('exit', (code, signal) => {
      pet.child = null;
      petLog(`[duplexagent-dsh-voice] voice exited code=${code} signal=${signal}`);
      if (pet.stopping || code === 0 || code === null) return;
      if (pet.crashes >= 2) return;
      pet.crashes += 1;
      setTimeout(launchPet, 2000);
    });
  }

  ctx.effect(() => {
    pet.stopping = false;
    const bridge = http.createServer(async (req, res) => {
      try {
        const url = new URL(req.url || '/', `http://${HOST}`);
        if (req.method === 'GET' && url.pathname === '/health') {
          return json(res, 200, {
            ok: true,
            version: '0.2.0',
            repo: REPO,
            sessions: sessions.size,
            runs: [...runs.values()].filter((r) => !r.done).length,
            pet: { running: pet.child !== null && pet.child.exitCode === null, port: PET_PORT, logs: pet.logs.slice(-30) },
            events: diag.slice(-10),
          });
        }
        if ((req.headers.authorization || '') !== `Bearer ${token}`) return json(res, 401, { ok: false, error: 'bad token' });
        if (req.method === 'POST' && url.pathname === '/run') return json(res, 200, { ok: true, ...(await run(await readBody(req))) });
        if (req.method === 'GET' && url.pathname === '/events') return json(res, 200, { ok: true, ...(await events(url.searchParams)) });
        if (req.method === 'POST' && url.pathname === '/cancel') {
          const body = await readBody(req);
          const sessionId = String(body.sessionId || '');
          try {
            await ctx.sessionController.cancel({ sessionId });
          } catch (error) {
            if (!/not found/i.test(String(error?.message))) throw error;
          }
          finish(sessionId, 'aborted');
          wake();
          return json(res, 200, { ok: true });
        }
        if (req.method === 'GET' && url.pathname === '/sessions') return json(res, 200, { ok: true, sessions: await listSessions() });
        return json(res, 404, { ok: false, error: 'not found' });
      } catch (error) {
        if (!res.headersSent) json(res, error?.status || 500, { ok: false, error: error?.message ?? String(error) });
      }
    });
    bridge.on('error', (error) => petLog('[duplexagent-dsh-voice] bridge ' + (error?.message ?? error)));
    bridge.listen(BRIDGE_PORT, HOST, () => {
      try {
        mkdirSync(dirname(BRIDGE_FILE), { recursive: true });
        writeFileSync(BRIDGE_FILE, JSON.stringify({ url: `http://${HOST}:${BRIDGE_PORT}`, token, pid: process.pid }), { mode: 0o600 });
      } catch (error) {
        petLog('[duplexagent-dsh-voice] bridge file ' + (error?.message ?? error));
      }
      launchPet().catch((error) => petLog('[duplexagent-dsh-voice] voice ' + (error?.message ?? error)));
    });

    const registered = ctx.webServer.register({
      kind: 'prefix',
      path: '/duplex-dsh',
      handler: async (req, res) => {
        const path = (req.url || '/').split('?')[0];
        const rest = path.replace(/^\/duplex-dsh\/?/, '');
        if (req.method === 'GET' && (rest === 'focus' || rest === '')) return json(res, 200, { ok: true, sessions: pending.splice(0, pending.length) });
        return json(res, 404, { ok: false, error: 'not found' });
      },
    });
    return () => {
      pet.stopping = true;
      execFile('/usr/bin/osascript', ['-e', 'tell application id "com.duplexagent.pet" to quit'], () => {});
      if (pet.child && pet.child.exitCode === null) pet.child.kill('SIGTERM');
      bridge.close();
      wake();
      try {
        rmSync(BRIDGE_FILE, { force: true });
      } catch {
        /* already gone */
      }
      if (typeof registered === 'function') registered();
    };
  }, 'duplexagent-dsh-voice');
}
