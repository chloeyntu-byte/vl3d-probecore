"""``probecore doctor``: what this Python environment can do, and what is missing.

Every check reports a status (``ok`` / ``warn`` / ``fail``), what was found and the impact.
Only ``fail`` items stop the probes from working; ``warn`` items make them slower or less
convenient. Paths come from arguments or environment variables (``RCPROBE_TMPDIR``,
``RCPROBE_CACHE_DIR``, ``RCPROBE_PORT``, ``VL3D_HOME``), never from built-in locations.
Feature packs add their own checks (``pack.doctor(fn)``).
"""
from __future__ import division, print_function

import json
import locale
import os
import platform
import socket
import sys
import tempfile
import time

from . import __version__

MIN_PY = (3, 6)
MIN_NUMPY = (1, 19)


def _ver(text):
    out = []
    for part in str(text).split('.')[:3]:
        digits = ''.join(ch for ch in part if ch.isdigit())
        out.append(int(digits) if digits else 0)
    return tuple(out)


def item(name, status, found, impact=''):
    return {'check': name, 'status': status, 'found': found, 'impact': impact}


def _there(name):
    """Whether a package can be imported here."""
    try:
        __import__(name)
        return True
    except ImportError:
        return False


def cache_dir():
    base = os.environ.get('RCPROBE_CACHE_DIR')
    if base:
        return base
    xdg = os.environ.get('XDG_CACHE_HOME') or os.path.join(os.path.expanduser('~'), '.cache')
    return os.path.join(xdg, 'rcprobe')


def temp_dir():
    return os.environ.get('RCPROBE_TMPDIR') or tempfile.gettempdir()


def _writable(path):
    try:
        if not os.path.isdir(path):
            os.makedirs(path)
        fd, probe = tempfile.mkstemp(prefix='rcprobe-doctor-', dir=path)
        os.close(fd)
        os.remove(probe)
        return True, ''
    except (OSError, IOError) as error:
        return False, str(error)


def doctor(port=None, viewer=None, packs=(), schema='probecore.doctor.v1'):
    items = []
    py = sys.version_info
    items.append(item('python', 'ok' if py[:2] >= MIN_PY else 'fail',
                       '%s %d.%d.%d (%s)' % (platform.python_implementation(), py[0], py[1], py[2], sys.executable),
                       '' if py[:2] >= MIN_PY else 'Python >= %d.%d is required' % MIN_PY))
    items.append(item('platform', 'ok', '%s %s, %s' % (platform.system(), platform.release(), platform.machine())))
    enc = locale.getpreferredencoding(False)
    fsenc = sys.getfilesystemencoding()
    utf8 = 'utf' in (enc or '').lower()
    items.append(item('encoding', 'ok' if utf8 else 'warn', 'locale %s, file names %s' % (enc, fsenc),
                       '' if utf8 else 'the probes read their JSON as UTF-8 explicitly; other tools in the same shell '
                       'may mis-print non-ASCII names (set a UTF-8 locale, e.g. LANG=C.UTF-8)'))
    try:
        import numpy
        nv = _ver(numpy.__version__)
        items.append(item('numpy', 'ok' if nv[:2] >= MIN_NUMPY else 'warn', numpy.__version__,
                           '' if nv[:2] >= MIN_NUMPY else 'tested from %d.%d; older versions are untested' % MIN_NUMPY))
    except ImportError:
        items.append(item('numpy', 'fail', 'not installed', 'required: %s -m pip install --only-binary :all: numpy' % sys.executable))
        numpy = None
    try:
        import scipy
        import scipy.sparse.linalg  # noqa: F401
        items.append(item('scipy', 'ok', '%s - sparse direct solver (SuperLU)' % scipy.__version__,
                           'fast path for resistance; also needed only to rebuild capacitance tables'))
    except ImportError:
        items.append(item('scipy', 'ok', 'not installed (optional)',
                           'the same results; large supply nets take a second or two longer, and the very largest (a resistance mesh of more than 120 000 cells) '
                           'get the reason instead of a resistance. '
                           'Add it with: %s -m pip install --only-binary :all: scipy' % sys.executable))
    absent = [name for name in ('gdstk', 'ijson') if not _there(name)]
    if absent:
        items.append(item('GDS and tracing', 'warn', '%s not installed' % ' and '.join(absent),
                           'needed by the probes only for giving such files to the command line. The viewer opens GDSII / OASIS files and traces connections with gdstk and ijson; '
                           'without them here it needs another Python for that (vl3d setup --native --install). Add them with: '
                           '%s -m pip install --only-binary :all: "gdstk<1" ijson' % sys.executable))
    else:
        items.append(item('GDS and tracing', 'ok', 'gdstk and ijson are there', 'for the viewer, which opens GDSII / OASIS files and traces connections with them'))
    for label, path in (('temp dir', temp_dir()), ('cache dir', cache_dir())):
        ok, err = _writable(path)
        items.append(item(label, 'ok' if ok else ('fail' if label == 'temp dir' else 'warn'), path + (
            '' if ok else ' (%s)' % err), '' if ok else 'set %s to a writable directory'
            % ('RCPROBE_TMPDIR' if label == 'temp dir' else 'RCPROBE_CACHE_DIR')))
    port = int(port or os.environ.get('RCPROBE_PORT') or 5188)
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', port))
        items.append(item('port', 'ok', '127.0.0.1:%d free' % port))
    except (OSError, socket.error) as error:
        items.append(item('port', 'warn', '127.0.0.1:%d busy (%s)' % (port, error),
                           'choose another with --port; the viewer picks a free port by itself'))
    finally:
        sock.close()
    if numpy is not None:
        try:
            from .solver import backend_name
            big = backend_name(200000)
            items.append(item('solver path', 'ok', 'up to %d unknowns: %s; larger: %s'
                               % (200, backend_name(150), big)))
        except Exception:
            pass
        t0 = time.time()
        try:
            _selftest()
            items.append(item('self-test', 'ok', 'sheet resistance of a built-in strip in %.2f s' % (time.time() - t0)))
        except Exception as error:  # pragma: no cover - reported, not raised
            items.append(item('self-test', 'fail', '%s: %s' % (type(error).__name__, error)))
    for name in packs:
        items.extend(_pack_items(name))
    items.append(_versions())
    viewer = viewer or os.environ.get('VL3D_HOME')
    if viewer:
        pkg = os.path.join(viewer, 'package.json')
        try:
            with open(pkg, 'rb') as handle:
                meta = json.loads(handle.read().decode('utf-8'))
            items.append(item('viewer', 'ok', '%s %s' % (meta.get('name', 'viewer'), meta.get('version', '?')),
                              'register the plugins once: vl3d plugins add "$(python -m probecore plugins)"'))
        except (OSError, IOError, ValueError):
            items.append(item('viewer', 'warn', 'no package.json under the given viewer directory'))
    else:
        items.append(item('viewer', 'ok', 'not checked (pass --viewer or set VL3D_HOME)',
                           'optional: the command lines, Python and HTTP interfaces run on their own'))
    items.append(item('browser automation', 'ok', 'not required', 'playwright is only used by the optional '
                       'browser integration test'))
    ok = not any(i['status'] == 'fail' for i in items)
    return {'schema': schema, 'version': __version__, 'ok': ok, 'items': items}


def _versions():
    from . import dists
    rows = ['%s %s' % (d.name, d.version) for d in dists.providers()]
    return item('installed packs', 'ok', ', '.join(rows) or 'none (running from sources)', 'with vl3d-probecore ' + __version__)


def _pack_items(name):
    from .packs import load_pack
    pack = load_pack(name)
    if not pack.available:
        return [item('pack ' + name, 'warn', pack.error, 'its plugin and routes are unavailable; the others work')]
    try:
        return pack.doctor_items() if pack.doctor_items else [item('pack ' + name, 'ok', 'loaded')]
    except Exception as error:  # reported, not raised
        return [item('pack ' + name, 'fail', '%s: %s' % (type(error).__name__, error))]


def _selftest():
    import numpy as np
    from .rnet import ACCURACY, RNetwork, _terminal_breaks, _terminal_nodes, resolve_terminal
    from .session import Session
    from .solver import pair_resistance, solve_ports
    s = Session(strip_layout())
    tgt, _ = s.target('A')
    ends = [resolve_terminal(s.ix, tgt, {'box': b}) for b in ([0, 0, 0, 1], [50, 0, 50, 1])]
    boxes = [b for t in ends for b in _terminal_breaks(s.ix, tgt, t, ACCURACY['coarse'])]
    net = RNetwork(s.ix, tgt, terminals_boxes=boxes)
    sol = solve_ports(net.n_nodes, net.ei, net.ej, net.eg, [_terminal_nodes(net, t) for t in ends])
    r = float(pair_resistance(np.asarray(sol['Z']))[0, 1])
    want = 50.0 * s.tech.layer('M1').sheet_resistance(1.0)
    if not abs(r / want - 1) < 0.01:
        raise RuntimeError('unexpected self-test result')


def strip_layout():
    """Two parallel 50 x 1 um strips on one metal: the layout of the self-tests."""
    shapes = [{'layer': 'M1', 'type': 'box', 'net': 'A', 'points': [[0, 0], [50, 0], [50, 1], [0, 1]]},
              {'layer': 'M1', 'type': 'box', 'net': 'B', 'points': [[0, 2], [50, 2], [50, 3], [0, 3]]}]
    return {'schemaVersion': 2, 'units': 'um', 'cell': 'selftest', 'shapes': shapes,
            'pins': [{'name': 'A', 'net': 'A', 'layer': 'M1', 'bbox': {'min': [0, 0], 'max': [0.5, 1]}},
                     {'name': 'A2', 'net': 'A', 'layer': 'M1', 'bbox': {'min': [49.5, 0], 'max': [50, 1]}}],
            'layers': [{'name': 'M1', 'kind': 'metal', 'zBottomUm': 1.0, 'zTopUm': 1.3}]}


def format_doctor(rep, name='probecore'):
    lines = ['%s %s environment: %s' % (name, rep['version'], 'OK' if rep['ok'] else 'NOT USABLE')]
    for i in rep['items']:
        lines.append('  [%-4s] %-19s %s' % (i['status'], i['check'], i['found']))
        if i['impact']:
            lines.append('  %26s %s' % ('', i['impact']))
    return '\n'.join(lines)
