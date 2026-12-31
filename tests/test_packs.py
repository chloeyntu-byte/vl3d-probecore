"""Which feature packs and plugins there are: installed distributions, checkouts, versions that do not go together."""
import json
import os
import shutil
import subprocess
import sys
import tempfile

import probecore
from probecore import dists, packs, paths, service
from probecore.errors import ProbeError


class _Prefix(object):
    """A folder like an environment: packages with metadata in ``lib`` and plugins in ``share``."""

    def __enter__(self):
        self.root = os.path.realpath(tempfile.mkdtemp(prefix='probecore-env-'))
        self.lib = os.path.join(self.root, 'lib')
        os.makedirs(self.lib)
        sys.path.insert(0, self.lib)
        return self

    def __exit__(self, *_):
        sys.path.remove(self.lib)
        for name in list(sys.modules):
            if name.split('.')[0].startswith('fake_'):
                del sys.modules[name]
        shutil.rmtree(self.root, ignore_errors=True)

    def write(self, path, text):
        path = os.path.join(self.root, path)
        if not os.path.isdir(os.path.dirname(path)):
            os.makedirs(os.path.dirname(path))
        with open(path, 'w') as handle:
            handle.write(text)

    def pack(self, name, needs='', wheel=True):
        module = 'fake_' + name
        self.write('lib/%s/__init__.py' % module, '')
        self.write('lib/%s/routes.py' % module, 'def register(pack):\n    pack.route("GET", "/hello", lambda req: {"from": "%s"})\n' % name)
        folder = 'lib/dist_%s%s' % (name, '-2.0.dist-info' if wheel else '.egg-info')
        head = 'Metadata-Version: 2.1\nName: dist-%s\nVersion: 2.0\n' % name
        if wheel:
            head += 'Requires-Dist: numpy\n' + ('Requires-Dist: vl3d_probecore (%s)\n' % needs if needs else '')
        else:
            self.write(folder + '/requires.txt', 'numpy\n%s\n\n[fast]\nscipy\n' % ('vl3d-probecore' + needs))
        self.write(folder + ('/METADATA' if wheel else '/PKG-INFO'), head + '\nName: not this one\n')
        self.write(folder + '/entry_points.txt', '[console_scripts]\n%s = x:main\n\n[vl3d_probecore.packs]\n%s = %s.routes\n' % (name, name, module))


def test_installed_packs_are_found_by_their_entry_points():
    with _Prefix() as env:
        env.pack('alpha')
        env.pack('beta', wheel=False)
        got = packs.installed()
        assert got['alpha'] == 'fake_alpha.routes' and got['beta'] == 'fake_beta.routes'
        assert [(d.name, d.version) for d in dists.providers() if d.name.startswith('dist-')] == [('dist-alpha', '2.0'), ('dist-beta', '2.0')]
        httpd = service.Service(['alpha', 'beta'])
        assert [p.available for p in httpd.packs.values()] == [True, True]


def test_a_pack_for_another_core_is_refused_with_the_reason():
    now = probecore.__version__
    with _Prefix() as env:
        env.pack('gamma', '>=%s,<99' % now)
        env.pack('delta', '>=99.1')
        env.pack('omega', '<0.0.1', wheel=False)
        assert dists.mismatch('gamma', now) is None and dists.mismatch('nobody', now) is None
        state = packs.load_pack('delta').status()
        assert state['state'] == 'unavailable' and 'dist-delta 2.0 needs vl3d-probecore >=99.1, this is %s' % now in state['reason']
        assert not packs.load_pack('omega').available and packs.load_pack('gamma').available


def test_version_ranges():
    for spec, version, ok in (('>=1.0,<2', '1.0', True), ('>=1.0,<2', '1.12.3', True), ('>=1.0,<2', '2.0.0', False), ('>=1.2', '1.1.9', False),
                              ('==1.0', '1.0.0', True), ('', '3', True), ('>=1.0,<2', '1.0.0rc1', True)):
        assert dists.allows(spec, version) is ok, (spec, version)


def test_a_plugin_without_its_python_package_says_so():
    svc = service.Service([])
    try:
        svc.resolve('POST', '/iprobe/session', 'iprobe')
        raise AssertionError('expected RCP-E4010')
    except ProbeError as error:
        assert error.code == 'RCP-E4010' and 'pip install' in error.message and sys.executable in error.message


def test_plugins_are_found_in_a_checkout_and_in_the_shared_folder():
    code = 'import json; from probecore import paths; print(json.dumps([paths.plugin_paths(), paths.plugin_dir("rcprobe"), paths.plugin_dir("zeta")]))'
    source = os.path.dirname(os.path.abspath(probecore.__file__))
    with _Prefix() as env:
        shutil.copytree(source, os.path.join(env.lib, 'python', 'probecore'), ignore=shutil.ignore_patterns('__pycache__'))
        manifest = lambda name: json.dumps({'id': name, 'entry': 'web/plugin.js'})
        env.write('share/vl3d/plugins/rcprobe/vl3d-extension.json', manifest('rcprobe'))
        env.write('work/vl3d-zeta/vl3d-extension.json', manifest('zeta'))              # a repository that is a plugin and a package
        env.write('work/vl3d-zeta/zeta/__init__.py', '')
        env.write('work/vl3d-zeta/zeta/pack.py', 'def register(pack):\n    pass\n')
        env.write('work/vl3d-zeta/vl3d_zeta.egg-info/entry_points.txt', '[vl3d_probecore.packs]\nzeta = zeta.pack\n')
        path = os.pathsep.join([os.path.join(env.lib, 'python'), os.path.join(env.root, 'work', 'vl3d-zeta')])
        run = dict(os.environ, PYTHONPATH=path, PYTHONDONTWRITEBYTECODE='1')
        run.pop('PROBECORE_PLUGINS_DIR', None)
        got, shared, own = json.loads(subprocess.check_output([sys.executable, '-c', code], env=run, cwd=env.root).decode())
        folder, zeta = os.path.join(env.root, 'share', 'vl3d', 'plugins'), os.path.join(env.root, 'work', 'vl3d-zeta')
        assert zeta in got and folder in got and own == zeta
        assert shared == os.path.join(folder, 'rcprobe') or paths.plugin_dir('rcprobe') == shared
