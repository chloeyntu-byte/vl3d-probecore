// All three plugins in a real Layout 3D Viewer server (no browser): they are mounted, the first request starts one probecore.serve for all, and a layout is indexed once.
//   VL3D_ROOT    viewer checkout, 1.3 or later (skipped without it)
//   VL3D_PYTHON  interpreter with numpy for the backend (default python3)
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { copyFileSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test from 'node:test';
import { pluginDir, root as here } from './repos.mjs';

const dirs = ['rcprobe', 'iprobe', 'emprobe'].map(pluginDir);
const viewer = process.env.VL3D_ROOT;

test('three plugins, one backend process, one index', { skip: (!viewer && 'set VL3D_ROOT to a viewer checkout') || (dirs.includes(null) && 'set VL3D_SUITE to the directory of the repositories'), timeout: 120000 }, async () => {
  const work = mkdtempSync(join(tmpdir(), 'vl3d-probes-service-'));
  const env = { ...process.env, VL3D_PYTHON: process.env.VL3D_PYTHON || 'python3', PYTHONDONTWRITEBYTECODE: '1', VL3D_CONFIG_DIR: join(work, 'config') };
  for (const name of ['VL3D_PLUGINS', 'VL3D_EXTENSIONS', 'PYTHONPATH']) delete env[name];
  const server = spawn(process.execPath, [join(viewer, 'tools/server.mjs'), '--root', viewer, '--host', '127.0.0.1', '--port', '0', ...dirs.flatMap((dir) => ['--plugins', dir]),
    '--data-dir', join(work, 'data'), '--state-dir', join(work, 'state')], { cwd: work, env, stdio: ['ignore', 'pipe', 'pipe'], detached: true });
  let log = '';
  for (const stream of [server.stdout, server.stderr]) stream.on('data', (chunk) => { log += chunk; });
  const pause = (ms) => new Promise((done) => { setTimeout(done, ms); });
  try {
    let port = 0;
    for (let i = 0; i < 1200 && !port; i += 1) {
      const line = log.split('\n').find((entry) => entry.startsWith('VL3D_READY '));
      if (line) ({ port } = JSON.parse(line.slice('VL3D_READY '.length))); else if (server.exitCode !== null) break; else await pause(25);
    }
    assert.ok(port, log);
    const call = async (path, body) => {
      const response = await fetch(`http://127.0.0.1:${port}${path}`, body ? { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {});
      return { status: response.status, body: await response.json() };
    };
    const mounted = (await call('/api/extensions')).body;
    assert.deepEqual(mounted.rejected.filter((entry) => dirs.some((dir) => (entry.path || entry.source || '').includes(dir))), []);
    const ours = Object.fromEntries(mounted.extensions.filter((entry) => ['rcprobe', 'iprobe', 'emprobe'].includes(entry.id)).map((entry) => [entry.id, entry.backend?.service ?? null]));
    assert.deepEqual(ours, { rcprobe: 'probe-core', iprobe: 'probe-core', emprobe: null });

    const layoutPath = join(work, 'top.json');
    copyFileSync(join(here, 'examples/demo-layout.json'), layoutPath);
    const ask = { layoutPath, techPath: join(here, 'examples/generic.tech.json'), options: { deviceMode: 'ideal' } };
    const opened = await Promise.all(['rcprobe', 'iprobe', 'rcprobe'].map((id) => call(`/api/ext/${id}/session`, ask)));
    assert.deepEqual(opened.map((entry) => entry.status), [200, 200, 200], JSON.stringify(opened));
    assert.equal(new Set(opened.map((entry) => entry.body.sessionId)).size, 1);
    const health = async (path) => (await call(path)).body;
    const [rc, ip, root] = await Promise.all([health('/api/ext/rcprobe/health'), health('/api/ext/iprobe/health'), health('/api/services/probe-core/health')]);
    assert.equal(new Set([rc.pid, ip.pid, root.pid]).size, 1);
    assert.deepEqual([root.indexBuilds, root.sessions, root.packs.rcprobe.state, root.packs.iprobe.state], [1, 1, 'ready', 'ready']);

    // edited electrical values: another answer from the same session and index
    const { sessionId, layers } = opened[0].body;
    const pins = { sessionId, net: 'OUT', terminals: [{ pin: 'OUT' }, { pin: 'G' }], maps: false };
    const tech = { schema: 'vl3d.tech.v1', layers: layers.filter((layer) => layer.sheetResistanceOhmSq).map((layer) => ({ name: layer.name, sheetResistanceOhmSq: 10 * layer.sheetResistanceOhmSq, sources: { sheetResistanceOhmSq: 'user' } })) };
    assert.ok((await call('/api/ext/rcprobe/r', { ...pins, tech })).body.R > 2 * (await call('/api/ext/rcprobe/r', pins)).body.R);
    // the layout file is written again without a change: still the same session
    writeFileSync(layoutPath, `${JSON.stringify(JSON.parse(readFileSync(layoutPath, 'utf8')), null, 1)}\n\n`);
    assert.equal((await call('/api/ext/iprobe/session', ask)).body.sessionId, sessionId);
    assert.equal((await health('/api/services/probe-core/health')).indexBuilds, 1);
  } finally {
    const ended = new Promise((done) => { server.once('exit', done); });
    try { process.kill(-server.pid, 'SIGTERM'); } catch { /* it is gone */ }
    if (server.exitCode === null) await Promise.race([ended, pause(5000)]);
    rmSync(work, { recursive: true, force: true });
  }
});
