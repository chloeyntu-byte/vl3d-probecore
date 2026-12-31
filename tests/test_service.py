"""The shared service: packs, one layout session for all of them, old entry points."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import probecore
from probecore import service, session as core_session

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAYOUT = os.path.join(HERE, 'examples', 'demo-layout.json')
TECH = os.path.join(HERE, 'examples', 'generic.tech.json')
SESSION = {'layoutPath': LAYOUT, 'techPath': TECH, 'options': {'deviceMode': 'ideal'}}

# a second pack with a feature of its own, one route name RC Probe has too, and a slow job
PACK = '''
from probecore.errors import ProbeError
from probecore.session import Feature

class Demo(Feature):
    built = 0
    def __init__(self, session):
        Feature.__init__(self, session)
        Demo.built += 1
    def rects(self, net):
        return {'net': net, 'rects': int(len(self.target(net)[0])), 'index': id(self.ix), 'built': Demo.built}

def register(pack):
    pack.feature(Demo)
    pack.route('POST', '/rects', lambda req: req.feature().rects(req.body.get('net')))
    pack.route('POST', '/table', lambda req: {'mine': True})
    pack.route('POST', '/slow', lambda req: req.job('slow', lambda job: {'done': 1}))
    def refuse(req):
        raise ProbeError('DMO-E4004', 'no such thing')
    pack.route('GET', '/things/*', refuse)
'''


def _call(httpd, method, path, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    req = Request('http://127.0.0.1:%d%s' % (httpd.server_address[1], path), data=data, method=method,
                  headers=dict({'Content-Type': 'application/json'}, **(headers or {})))
    try:
        with urlopen(req, timeout=60) as r:
            raw = r.read().decode()
            return r.status, json.loads(raw) if 'json' in r.headers.get('Content-Type', '') else raw
    except HTTPError as error:
        return error.code, json.loads(error.read().decode())


class _Running(object):
    """A service with the given packs; ``demo_pack`` is importable, ``broken_pack`` fails to import."""

    def __init__(self, packs, name='probe-core'):
        self.packs, self.name = packs, name

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix='probecore-packs-')
        for name, text in (('demo_pack', PACK), ('broken_pack', 'raise ValueError("bad table")\n')):
            os.makedirs(os.path.join(self.tmp, name))
            open(os.path.join(self.tmp, name, '__init__.py'), 'w').close()
            with open(os.path.join(self.tmp, name, 'pack.py'), 'w') as handle:
                handle.write(text)
        sys.path.insert(0, self.tmp)
        err, sys.stderr = sys.stderr, open(os.devnull, 'w')      # the broken pack's traceback
        try:
            self.httpd = service.make_server('127.0.0.1', 0, self.packs, self.name)
        finally:
            sys.stderr.close()
            sys.stderr = err
        th = threading.Thread(target=self.httpd.serve_forever)
        th.daemon = True
        th.start()
        return self.httpd

    def __exit__(self, *_):
        self.httpd.shutdown()
        self.httpd.server_close()
        sys.path.remove(self.tmp)
        for name in list(sys.modules):
            if name.split('.')[0] in ('demo_pack', 'broken_pack'):
                del sys.modules[name]
        shutil.rmtree(self.tmp, ignore_errors=True)


def test_two_packs_share_one_session_and_one_index():
    import rcprobe  # noqa: F401  the pack this test mounts
    built = []
    real = core_session.Index

    def counting(*args, **kwargs):
        built.append(1)
        return real(*args, **kwargs)
    core_session.Index = counting
    try:
        with _Running('rcprobe,demo_pack') as httpd:
            # both plugins open the layout at the same moment, each through its own prefix
            got = {}

            def open_as(prefix):
                got[prefix] = _call(httpd, 'POST', prefix + '/session', SESSION)
            threads = [threading.Thread(target=open_as, args=(p,)) for p in ('/rcprobe', '/demo_pack', '')]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            assert [st for st, _ in got.values()] == [200] * 3
            assert len(set(info['sessionId'] for _, info in got.values())) == 1
            assert sorted(info['reused'] for _, info in got.values()) == [False, True, True]
            assert len(built) == 1
            sid = got[''][1]['sessionId']
            ask = {'sessionId': sid, 'net': 'OUT'}
            assert _call(httpd, 'POST', '/rcprobe/c', ask)[1]['C_total'] > 0
            a = _call(httpd, 'POST', '/demo_pack/rects', ask)[1]
            b = _call(httpd, 'POST', '/demo_pack/rects', ask)[1]
            assert a['rects'] > 0 and a == b and a['built'] == 1       # one feature object per session
            assert a['index'] == id(httpd.service.session(sid).ix)
            assert len(built) == 1
            health = _call(httpd, 'GET', '/health')[1]
            assert health['indexBuilds'] == 1 and health['sessions'] == 1
    finally:
        core_session.Index = real


def test_inline_layouts_are_shared_by_content():
    with open(LAYOUT) as handle:
        doc = json.load(handle)
    with _Running('rcprobe') as httpd:
        first = _call(httpd, 'POST', '/session', {'layout': doc, 'techPath': TECH})[1]
        again = _call(httpd, 'POST', '/rcprobe/session', {'layout': doc, 'techPath': TECH})[1]
        assert again['sessionId'] == first['sessionId'] and again['reused']
        doc['shapes'] = doc['shapes'][:-1]
        other = _call(httpd, 'POST', '/session', {'layout': doc, 'techPath': TECH})[1]
        assert other['sessionId'] != first['sessionId']


def test_a_changed_technology_file_opens_a_new_session():
    tmp = tempfile.mkdtemp(prefix='probecore-tech-')
    try:
        tech = os.path.join(tmp, 't.json')
        shutil.copy(TECH, tech)
        with _Running('rcprobe') as httpd:
            one = _call(httpd, 'POST', '/session', {'layoutPath': LAYOUT, 'techPath': tech})[1]
            with open(tech, 'a') as handle:
                handle.write('\n')
            two = _call(httpd, 'POST', '/session', {'layoutPath': LAYOUT, 'techPath': tech})[1]
            assert two['sessionId'] != one['sessionId']
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_routes_prefix_header_and_root():
    import rcprobe  # noqa: F401  the pack this test mounts
    with _Running('rcprobe,demo_pack') as httpd:
        sid = _call(httpd, 'POST', '/session', SESSION)[1]['sessionId']
        ask = {'sessionId': sid, 'kind': 'nets'}
        as_demo, as_rc = {'X-VL3D-Extension': 'demo_pack'}, {'X-VL3D-Extension': 'rcprobe'}
        assert _call(httpd, 'POST', '/demo_pack/table', ask)[1] == {'mine': True}
        assert _call(httpd, 'POST', '/table', ask, as_demo)[1] == {'mine': True}       # proxy without a prefix
        for path, headers in (('/table', None), ('/rcprobe/table', None), ('/table', as_rc), ('/rcprobe/table', as_demo),
                              ('/table', {'X-VL3D-Extension': 'rc-probe'})):
            assert _call(httpd, 'POST', path, ask, headers)[1]['schema'] == 'rcprobe.table.v1', (path, headers)
        assert _call(httpd, 'POST', '/rects', ask)[0] == 404                            # no root alias unless asked
        assert _call(httpd, 'GET', '/demo_pack/nets?session=' + sid)[1]['nets']
        assert _call(httpd, 'GET', '/demo_pack/session/' + sid)[1]['sessionId'] == sid
        st, job = _call(httpd, 'POST', '/demo_pack/slow', ask)
        assert st == 202 and _call(httpd, 'GET', '/demo_pack/jobs/' + job['jobId'])[0] == 200
        assert _call(httpd, 'GET', '/demo_pack/things/7') == (404, {'error': {'code': 'DMO-E4004', 'message': 'no such thing'}})
        assert _call(httpd, 'DELETE', '/session/' + sid)[1] == {'ok': True}
        assert _call(httpd, 'POST', '/rcprobe/table', ask)[0] == 404


def test_missing_and_broken_packs_are_reported_not_fatal():
    import rcprobe  # noqa: F401  the pack this test mounts
    with _Running('rcprobe,no_such_pack,broken_pack') as httpd:
        health = _call(httpd, 'GET', '/health')[1]
        assert health['ok'] and health['service'] == 'probe-core' and health['version'] == probecore.__version__
        assert health['packs']['rcprobe'] == {'state': 'ready'}
        assert health['packs']['no_such_pack']['state'] == 'unavailable' and 'no_such_pack' in health['packs']['no_such_pack']['reason']
        assert health['packs']['broken_pack'] == {'state': 'unavailable', 'reason': 'ValueError: bad table'}
        st, sess = _call(httpd, 'POST', '/broken_pack/session', SESSION)                # the shared routes still work
        assert st == 200
        st, err = _call(httpd, 'POST', '/broken_pack/table', {'sessionId': sess['sessionId']})
        assert st == 503 and err['error']['code'] == 'RCP-E4010' and 'bad table' in err['error']['message']
        assert _call(httpd, 'POST', '/rcprobe/table', {'sessionId': sess['sessionId']})[0] == 200


def test_errors_keep_the_connection_usable():
    import http.client
    with _Running('rcprobe') as httpd:
        conn = http.client.HTTPConnection('127.0.0.1', httpd.server_address[1], timeout=30)
        try:
            for path, body, want in (('/nowhere', b'{"a": 1}', 404), ('/session', b'not json', 400), ('/session', b'[1]', 400),
                                     ('/session', b'{}', 400)):
                conn.request('POST', path, body=body)
                r = conn.getresponse()
                assert r.status == want and 'error' in json.loads(r.read().decode()), path
            conn.request('GET', '/health', headers={'Origin': 'http://localhost.example'})
            r = conn.getresponse()
            assert r.status == 200 and r.getheader('Access-Control-Allow-Origin') is None
            r.read()
            conn.request('GET', '/health', headers={'Origin': 'http://localhost:8765'})
            r = conn.getresponse()
            assert r.getheader('Access-Control-Allow-Origin') == 'http://localhost:8765' and r.read()
        finally:
            conn.close()


def _start(argv):
    p = subprocess.Popen([sys.executable, '-m'] + argv + ['--port', '0'], cwd=HERE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, universal_newlines=True)
    for line in p.stdout:
        if line.startswith('PROBECORE_READY '):
            return p, json.loads(line.split(' ', 1)[1])
    raise AssertionError('service did not start: %s' % argv)


def test_entry_points():
    import rcprobe  # noqa: F401  the pack this test mounts
    for argv, name in ((['probecore.serve', '--packs', 'rcprobe,no_such_pack'], 'probe-core'),
                       (['probecore', 'serve', '--packs', 'rcprobe'], 'probe-core'), (['rcprobe', 'serve'], 'rcprobe')):
        p, ready = _start(argv)
        try:
            assert ready['packs'] == ['rcprobe'], argv
            with urlopen('http://127.0.0.1:%d/health' % ready['port'], timeout=30) as r:
                h = json.loads(r.read().decode())
            assert h['ok'] and h['service'] == name and h['packs']['rcprobe']['state'] == 'ready'
        finally:
            p.terminate()
            p.wait(30)
            p.stdout.close()
    out = subprocess.check_output([sys.executable, '-m', 'probecore', 'doctor', '--json', '--packs', 'rcprobe,no_such_pack'],
                                  cwd=HERE)
    rep = json.loads(out.decode())
    status = dict((i['check'], i['status']) for i in rep['items'])
    assert rep['schema'] == 'probecore.doctor.v1' and rep['ok']
    found = dict((i['check'], i) for i in rep['items'])
    for name, module, status_without in (('scipy', 'scipy', 'ok'), ('GDS and tracing', 'gdstk', 'warn')):       # what is missing is named, with the command that adds it
        assert importlib.util.find_spec(module) or found[name]['status'] == status_without and 'not installed' in found[name]['found'] and '-m pip install --only-binary :all:' in found[name]['impact']
    assert status['RC self-test'] == 'ok' and status['self-test'] == 'ok' and status['pack no_such_pack'] == 'warn'


def test_old_module_paths_are_the_new_modules():
    import importlib
    for name in ('jsonutil', 'layout', 'geom', 'spatial', 'index', 'digest', 'tech', 'solver', 'jobs', 'errors', 'techio',
                 'techio.check', 'techio.mapping', 'techio.stack', 'techio.vl3d', 'techio.emx'):
        assert importlib.import_module('rcprobe.' + name) is importlib.import_module('probecore.' + name), name
    from probecore import rnet as core
    from rcprobe import rnet, session, terminals
    from rcprobe.errors import Cancelled, RcProbeError
    assert rnet.RNetwork is core.RNetwork and rnet._terminal_nodes is core._terminal_nodes and callable(rnet.resistance)
    assert issubclass(Cancelled, RcProbeError) and RcProbeError is probecore.errors.ProbeError
    assert issubclass(session.Session, core_session.Session) and callable(terminals.net_devices)


def test_core_does_not_import_a_feature_pack():
    code = 'import sys, pkgutil, importlib, probecore\n' \
           'for m in pkgutil.walk_packages(probecore.__path__, "probecore."):\n' \
           '    if not m.name.endswith("__main__"): importlib.import_module(m.name)\n' \
           'bad = [m for m in sys.modules if m.split(".")[0] in ("rcprobe", "iprobe")]\n' \
           'assert not bad, bad\n'
    subprocess.check_call([sys.executable, '-c', code], cwd=HERE)


def test_rewritten_layout_file_keeps_its_session_and_a_changed_one_does_not():
    tmp = tempfile.mkdtemp(prefix='probecore-layout-')
    try:
        path = os.path.join(tmp, 'top.json')
        with open(LAYOUT) as handle:
            doc = json.load(handle)

        def write(document, **kw):
            with open(path, 'w') as handle:
                json.dump(document, handle, **kw)
        ask = dict(SESSION, layoutPath=path)
        with _Running('rcprobe') as httpd:
            write(doc)
            one = _call(httpd, 'POST', '/session', ask)[1]
            write(dict(doc, exportedAt='later'), indent=1)              # another size and time, the same content
            two = _call(httpd, 'POST', '/session', ask)[1]
            assert two['sessionId'] == one['sessionId'] and two['reused']
            assert _call(httpd, 'GET', '/health')[1]['indexBuilds'] == 1
            assert _call(httpd, 'POST', '/session', dict(ask, options={'deviceMode': 'exclude'}))[1]['sessionId'] != one['sessionId']
            layers = [dict(l) for l in doc.get('layers') or []]
            if layers:                                                  # the layer table inside the file counts, too
                layers[0]['conductivitySPerM'] = 1.0e7
                write(dict(doc, layers=layers))
                assert _call(httpd, 'POST', '/session', ask)[1]['sessionId'] != one['sessionId']
            write(dict(doc, shapes=doc['shapes'][:-1]))
            three = _call(httpd, 'POST', '/session', ask)[1]
            assert three['sessionId'] != one['sessionId'] and not three['reused']
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
