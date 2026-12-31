"""Feature packs: how a Python package adds queries to the shared service.

A pack is an importable package ``<name>`` with a module ``<name>/pack.py`` that defines ``register(pack)``::

    from probecore.session import Feature

    class MyQueries(Feature):                      # one per layout session, built on first use
        def area(self, net): ...                   # self.ix, self.target(...), self.cached(...), self.envelope(...)

    def register(pack):
        pack.feature(MyQueries)
        pack.route('POST', '/area', lambda req: req.feature().area(req.body.get('net')))

The route is then ``POST /<name>/area``. Handlers take a ``Request`` (probecore/service.py) and return a
JSON-serialisable dict or a ``Reply``. A pack that is missing or fails to import never stops the service: it is
listed as unavailable, with the reason, in ``GET /health``.
"""
from __future__ import print_function

import collections
import importlib
import os
import re
import sys
import traceback

from . import __version__, dists
from .errors import ProbeError

NAME = re.compile(r'^[a-z][a-z0-9_]{0,63}$')


class Reply(object):
    """A response other than ``200`` JSON: a status, or raw bytes with a content type and headers."""

    def __init__(self, payload, status=200, content_type='application/json', headers=None):
        self.payload = payload
        self.status = status
        self.content_type = content_type
        self.headers = dict(headers or {})


class RouteTable(object):
    """(method, path) -> handler. A path ending in ``/*`` matches one or more further segments."""

    def __init__(self):
        self.exact = {}
        self.prefix = []

    def add(self, method, path, fn):
        if path.endswith('/*'):
            self.prefix.append((method.upper(), path[:-1], fn))
        else:
            self.exact[(method.upper(), path)] = fn

    def find(self, method, path):
        """``(handler, tail)`` or ``(None, '')``."""
        fn = self.exact.get((method, path))
        if fn is not None:
            return fn, ''
        for m, start, fn in self.prefix:
            if m in (method, '*') and path.startswith(start) and len(path) > len(start):
                return fn, path[len(start):]
        return None, ''


class Pack(object):
    """What ``register(pack)`` fills in."""

    def __init__(self, name, root=None):
        self.name = name
        self.error = None              # reason when unavailable
        self.routes = RouteTable()
        self.factory = None
        self.doctor_items = None
        self._root = root if root is not None else RouteTable()

    # ---------------------------------------------------------- for register()
    def feature(self, factory):
        """``factory(session)`` -> the pack's per-session object (``req.feature()``)."""
        self.factory = factory

    def route(self, method, path, fn, root=False):
        """Serve ``/<pack><path>``. ``root=True`` keeps an old route without the prefix alive."""
        def run(req):                  # as this pack, also from the root
            req.pack = self
            return fn(req)
        self.routes.add(method, path, run)
        if root:
            self._root.add(method, path, run)

    def doctor(self, fn):
        """``fn()`` -> list of ``probecore.doctor.item(...)`` for ``probecore doctor``."""
        self.doctor_items = fn

    # ---------------------------------------------------------- state
    @property
    def available(self):
        return self.error is None

    def status(self):
        return {'state': 'ready'} if self.available else {'state': 'unavailable', 'reason': self.error}


def installed():
    """``{pack: module}`` of every feature pack there is: those of installed distributions (entry points of the group
    ``vl3d_probecore.packs``) and, when this package runs from a checkout with ``plugins/``, those beside it."""
    out = collections.OrderedDict()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    beside = os.path.join(here, 'plugins')
    if os.path.isfile(os.path.join(here, 'pyproject.toml')) and os.path.isdir(beside):
        for name in sorted(os.listdir(beside)):
            if NAME.match(name) and os.path.isfile(os.path.join(here, name, 'pack.py')):
                out[name] = name + '.pack'
    for dist in dists.providers():
        for name, module in dist.packs.items():
            if NAME.match(name):
                out.setdefault(name, module)
    return out


def load_pack(name, root=None):
    """Import and register one pack; never raises for a broken pack, only for an invalid name."""
    if not NAME.match(name or ''):
        raise ProbeError('RCP-E4001', 'bad pack name %r' % (name,))
    own_root = RouteTable()            # merged into root only when registration went through
    pack = Pack(name, own_root)
    try:
        reason = dists.mismatch(name, __version__)
        if reason:
            raise ImportError(reason)
        importlib.import_module(installed().get(name, name + '.pack')).register(pack)
    except Exception as error:         # anything a pack does wrong at import is its own problem
        pack = Pack(name, RouteTable())
        pack.error = '%s: %s' % (type(error).__name__, error)
        if os.environ.get('RCPROBE_HTTP_LOG') or not isinstance(error, ImportError):
            traceback.print_exc(file=sys.stderr)
        return pack
    if root is not None:
        for key, fn in own_root.exact.items():
            root.exact.setdefault(key, fn)
        root.prefix.extend(own_root.prefix)
    return pack


def parse_names(text):
    """``'rcprobe,iprobe'`` -> ``['rcprobe', 'iprobe']`` (order kept, duplicates dropped)."""
    out = []
    for part in (text.split(',') if isinstance(text, str) else (text or [])):
        part = part.strip()
        if part and part not in out:
            out.append(part)
    return out
