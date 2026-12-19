// Runs the real background.js against a fake browser. argv[2] = scenario JSON:
// { frames: [{count}|...], audible } — one tab with those frames.
import { readFileSync } from 'node:fs';
const [, , file, scenarioJson] = process.argv;
const sc = JSON.parse(scenarioJson);
let onNative; let reply; const actions = [];
const ev = { addListener() {} };
const frames = sc.frames.map((f) => (m) => {
  actions.push(m.action);
  if (m.action === 'query-media') return f.playing;
  if (m.action === 'pause-media') return { count: f.playing ? 1 : 0, total: f.playing ? 1 : 0, skipped: [], host: f.host, frame: f.host };
  return { attempted: f.playing ? 1 : 0, played: f.playing ? 1 : 0 };
});
globalThis.chrome = {
  runtime: {
    connectNative: () => ({ onMessage: { addListener: (f) => { onNative = f; } }, onDisconnect: ev, postMessage: (p) => { reply = p; } }),
    onMessage: ev, onStartup: ev, onInstalled: ev,
  },
  storage: { local: { get: async () => ({}), set: async () => {} } },
  alarms: { create() {}, onAlarm: ev },
  action: { setBadgeText() {}, setBadgeBackgroundColor() {} },
  tabs: {
    onRemoved: ev, onUpdated: ev,
    query: async () => [{ id: 1, url: 'https://example.com/', title: 't', audible: sc.audible }],
    update: async () => {},
    sendMessage: async (_id, m) => frames[0](m), // first reply wins
  },
  scripting: {
    executeScript: async ({ func, args }) => {
      if (sc.noScripting) throw new Error('unsupported');
      return frames.map((f, i) => { globalThis.__hushHandleMedia = f; return { frameId: i, result: func(...args) }; });
    },
  },
};
console.log = console.warn = () => {};
await import('data:text/javascript;base64,' + readFileSync(file).toString('base64'));
const out = [];
for (const action of ['pause', 'resume']) { await onNative({ action, id: action }); out.push(reply); }
process.stdout.write(JSON.stringify(out) + '\n');
process.exit(0);
