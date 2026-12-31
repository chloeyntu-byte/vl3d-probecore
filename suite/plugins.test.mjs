// The plugins next to each other: manifests, what they register, self-contained files, the same questions to the backend.
import assert from 'node:assert/strict';
import { existsSync, readFileSync, readdirSync, statSync } from 'node:fs';
import { dirname, join, relative, resolve } from 'node:path';
import test from 'node:test';
import { manifest, pluginDir } from './repos.mjs';

const web = (id, path) => import(join(pluginDir(id), 'web', path));
const missing = ['rcprobe', 'iprobe'].filter((id) => !pluginDir(id)).map((id) => `no ${id} here: set VL3D_SUITE to the directory of the repositories`)[0] ?? false;
const files = (dir) => readdirSync(dir).flatMap((n) => { const p = join(dir, n); return statSync(p).isDirectory() ? files(p) : [p]; });

const MODES = { rcprobe: ['rc-quick', 'rc-parasitics', 'rc-coupling'], iprobe: ['iprobe'] };

test('each plugin declares its modes lazily on the one shared backend service', { skip: missing }, async () => {
  const backends = [];
  for (const [id, modes] of Object.entries(MODES)) {
    const man = manifest(pluginDir(id));
    assert.equal(man.id, id);                                  // the id is also the pack name of the service
    assert.equal(man.activation, 'lazy');
    assert.deepEqual(man.modes.map((m) => m.id), modes);
    for (const m of man.modes) assert.deepEqual(m.requires, { layout: true, backend: true });
    assert.equal(man.backend.service, 'probe-core');
    backends.push(man.backend);
    const plugin = await web(id, 'plugin.js');
    assert.equal(plugin.id, id);
    const registered = [];
    plugin.activate({ on: () => () => {}, modes: { register: (m) => registered.push(m) } });
    assert.deepEqual(registered.map((m) => m.id), modes);
    for (const m of registered) m.deactivate();
  }
  assert.deepEqual(backends[0], backends[1], 'whichever plugin comes first starts the same process');
  assert.ok(!backends[0].command.includes('--packs'), 'the service mounts every installed pack');
});

test('a plugin imports and links only files of its own directory', { skip: missing }, () => {
  for (const id of Object.keys(MODES)) {
    const base = pluginDir(id);
    for (const f of files(join(base, 'web')).filter((p) => /\.(js|css|html)$/.test(p))) {
      const text = readFileSync(f, 'utf8').replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
      const refs = [...text.matchAll(/(?:from|import\()\s*'(\.[^']+)'/g), ...text.matchAll(/loadCss\('(\.[^']+)'/g),
        ...text.matchAll(/(?:href|src)="(\.[^"]+)"/g)].map((m) => m[1]);
      for (const ref of refs) {
        // the window's page is served at /ui/, which is web/
        const target = resolve(f.endsWith('.html') ? join(base, 'web') : dirname(f), ref);
        assert.ok(!relative(base, target).startsWith('..'), `${relative(base, f)} -> ${ref}`);
        assert.ok(existsSync(target), `${relative(base, f)} -> ${ref}`);
      }
    }
  }
});

test('every probe plugin asks for the same session: file or inline layout, profile or layer data, deep-link conventions', { skip: missing }, async () => {
  const rc = await web('rcprobe', 'modes/common.js');
  const ip = await web('iprobe', 'host.js');
  const layer = (name, semantic, more = {}) => ({ name, semantic, zBottomUm: 1, zTopUm: 1.5, electrical: { conductivitySPerM: 5e7 }, ...more });
  const viewer = (path, profile) => ({
    storage: { get: (_key, fallback) => fallback },
    layout: { info: () => ({ key: 'L/C/layout' }), data: () => ({ shapes: [] }), sourcePath: async () => path },
    stack: { layers: () => [layer('M1', 'metal'), layer('V1', 'via', { lowerLayer: 'M1', upperLayer: 'M2' }), layer('NW', 'substrate')], profileSource: async () => profile && { path: profile },
      dielectrics: () => [{ epsilonR: 4 }], substrate: () => ({ zTopUm: 0 }), extras: () => ({ textLayers: ['T'], aliases: { A: 'M1' } }) },
  });
  const cases = [[viewer('/a.json', '/p.json'), {}], [viewer(null, null), {}], [viewer('/a.json', '/p.json'), { tech: '/t.json', opts: '{"deviceMode":"exclude","devicePatterns":["nch*","pch*"],"accuracy":"fine"}' }],
    [viewer('/a.json', null), { opts: '{"deviceMode":"none","layerMap":"/m"}' }]];
  for (const [api, params] of cases) {
    rc.forgetLink(); rc.forgetSessions();
    let asked = null;
    await rc.ensureSession(api, { session: async (body) => { asked = body; return { sessionId: 's' }; } }, rc.modeSettings(api, params));
    const { body } = await ip.sessionRequest(api, ip.conventions(api));                 // the link RCprobe read holds for the page
    assert.deepEqual(body, asked, JSON.stringify(params));
    rc.forgetLink();
    assert.deepEqual((await ip.sessionRequest(api, ip.conventions(api, params))).body, asked, 'and the other way round');
  }
  // roles and connections of the Technology window: another index, the same for both
  const roles = viewer('/a.json', '/p.json');
  const user = { role: 'user' };
  roles.tech = { export: () => ({ layers: [{ name: 'M1', role: 'metal', zBottomUm: 1, zTopUm: 1.5, sources: {} }, { name: 'NW', role: 'metal', zBottomUm: 2, zTopUm: 2.5, limits: {}, sources: user }, { name: 'D9', role: 'metal', sameAs: 'M1', sources: user }],
    aliases: { D9: 'M1' }, dielectrics: [], defaultEpsilonR: 4 }) };
  rc.forgetLink(); rc.forgetSessions();
  let edited = null;
  await rc.ensureSession(roles, { session: async (body) => { edited = body; return { sessionId: 's' }; } }, rc.modeSettings(roles, {}));
  assert.deepEqual((await ip.sessionRequest(roles, ip.conventions(roles))).body, edited);
  assert.deepEqual([edited.techPath, edited.tech.layers.map((l) => l.name), edited.tech.aliases.D9], [undefined, ['M1', 'NW'], 'M1']);
  assert.notEqual(ip.sessionConventions(roles), ip.sessionConventions(viewer('/a.json', '/p.json')));
  // a technology file chosen in Iprobe holds for RCprobe, too
  const [api] = cases[0];
  rc.forgetLink();
  ip.useTechnology(api, '/mine.json');
  assert.equal(rc.modeSettings(api).tech, '/mine.json');
  ip.useTechnology(api, '');
  assert.equal(ip.conventions(api).tech, '');
  rc.forgetLink();
});

test('conventions a deep link brings hold for every probe plugin in the page; settings of the former plugin id still count', { skip: missing }, async () => {
  const rc = await web('rcprobe', 'modes/common.js');
  const api = (own = {}) => ({ layout: { info: () => ({ key: 'L/C/layout' }) }, storage: { get: (k, d) => (k in own ? own[k] : d) } });
  rc.modeSettings(api(), { tech: '/t.json', opts: '{"deviceMode":"exclude"}' });
  assert.deepEqual(globalThis[Symbol.for('vl3d.probes.page')].linked, { key: 'L/C/layout', tech: '/t.json', opts: '{"deviceMode":"exclude"}' });
  assert.equal(rc.modeSettings(api(), {}).deviceMode, 'exclude');
  rc.forgetLink();
  const store = { 'vl3d.ext.rc-probe.settings': '{"deviceMode":"conductor"}' };
  const had = Object.getOwnPropertyDescriptor(globalThis, 'localStorage');
  Object.defineProperty(globalThis, 'localStorage', { configurable: true, value: { getItem: (k) => (k in store ? store[k] : null) } });
  try {
    assert.equal(rc.modeSettings(api(), {}).deviceMode, 'conductor');
    assert.equal(rc.modeSettings(api({ settings: { deviceMode: 'ideal' } }), {}).deviceMode, 'ideal');
  } finally {
    if (had) Object.defineProperty(globalThis, 'localStorage', had); else delete globalThis.localStorage;
  }
});
