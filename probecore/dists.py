"""Installed distributions, as far as the service needs to know them: which feature packs there are (entry points of
the group ``vl3d_probecore.packs``) and whether a pack was made for this version of the core.

Reads the metadata folders on ``sys.path`` itself: ``importlib.metadata`` does not exist before Python 3.8 and
``pkg_resources`` is not always installed.
"""
from __future__ import division

import collections
import io
import os
import re
import sys

GROUP = 'vl3d_probecore.packs'
CORE = 'vl3d-probecore'

Dist = collections.namedtuple('Dist', 'name version requires packs')


def _read(folder, *names):
    for name in names:
        try:
            with io.open(os.path.join(folder, name), encoding='utf-8') as handle:
                return handle.read()
        except (OSError, IOError, UnicodeDecodeError):
            continue
    return ''


def _dist(folder, points):
    head = _read(folder, 'METADATA', 'PKG-INFO').split('\n\n')[0]
    name = re.search(r'^Name:\s*(\S+)', head, re.M)
    version = re.search(r'^Version:\s*(\S+)', head, re.M)
    lines = re.findall(r'^Requires-Dist:\s*(.+)$', head, re.M) or _read(folder, 'requires.txt').split('\n[')[0].splitlines()
    requires = dict((_key(m.group(1)), m.group(2).strip(' ()')) for m in
                    (re.match(r'\s*([A-Za-z0-9._-]+)\s*([^;]*)', line) for line in lines) if m)
    return Dist(name.group(1) if name else '', version.group(1) if version else '', requires, points)


def _key(name):
    return re.sub(r'[-_.]+', '-', name).lower()


def _packs(text):
    out, inside = collections.OrderedDict(), False
    for line in text.splitlines():
        line = line.split('#')[0].strip()
        if line.startswith('['):
            inside = line == '[%s]' % GROUP
        elif inside and '=' in line:
            name, module = [part.strip() for part in line.split('=', 1)]
            out[name] = module.split(':')[0].split('[')[0].strip()
    return out


def providers():
    """Distributions with feature packs, in the order of ``sys.path``; the first one with a pack name counts."""
    out, seen = [], set()
    for base in sys.path:
        base = base or os.getcwd()
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            if not name.endswith(('.dist-info', '.egg-info', 'EGG-INFO')):
                continue
            folder = os.path.join(base, name)
            packs = _packs(_read(folder, 'entry_points.txt'))
            if packs and not seen.issuperset(packs):
                out.append(_dist(folder, packs))
                seen.update(packs)
    return out


def _numbers(text):
    return tuple(int(n) for n in re.findall(r'\d+', re.split(r'[a-zA-Z+]', text)[0]))


def _padded(a, b):
    n = max(len(a), len(b))
    return a + (0,) * (n - len(a)), b + (0,) * (n - len(b))


def allows(spec, version):
    """Does ``'>=1.0,<2'`` allow ``version``? Only the comparisons our own packages use."""
    for op, want in re.findall(r'(>=|<=|==|<|>)\s*([0-9][0-9A-Za-z.]*)', spec or ''):
        a, b = _padded(_numbers(version), _numbers(want))
        if not {'>=': a >= b, '<=': a <= b, '==': a == b, '<': a < b, '>': a > b}[op]:
            return False
    return True


def mismatch(name, core_version):
    """Why the installed pack ``name`` does not go with this core, or ``None``."""
    for dist in providers():
        if name in dist.packs:
            spec = dist.requires.get(CORE)
            if spec and not allows(spec, core_version):
                return '%s %s needs %s %s, this is %s: install matching versions' % (dist.name, dist.version, CORE, spec, core_version)
            return None
    return None
