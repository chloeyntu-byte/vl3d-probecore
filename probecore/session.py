"""Session: one layout + technology, indexed once, queried many times.

The session knows nothing about the analyses. A feature pack keeps its per-session state and queries in a
``Feature`` that ``Session.feature`` builds once, so every pack works on the same index and result cache.
"""
from __future__ import division

import collections
import copy
import hashlib
import json
import threading
import time
import uuid

import numpy as np

from . import RESULT_SCHEMA, __version__
from .digest import shape_digests
from .errors import ProbeError
from .index import Index
from .jsonutil import plain
from .layout import Layout, load_layout, match
from .tech import load_tech, with_electrical


def content_key(obj):
    """Cache key of a JSON-like request."""
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode('utf-8')).hexdigest()


class Change(object):
    """How a session differs from the one it was derived from (``Session.reindex``).

    ``shape_map``  new number of every earlier shape, -1 = gone;  ``shape_src``  earlier number of every shape, -1 = new
    ``pieces``     what became of the components of ``session.ix`` (``probecore.index.Pieces``)
    ``nets``       the same for ``session.net_ix``
    ``same_tech``  the technology is the same, so results that are not near the edit still hold
    """

    def __init__(self, old, new):
        self.base_id = old.id
        self.edit = new.ix.edit
        self.shape_map, self.shape_src = self.edit.shape_map, self.edit.shape_src
        self.same_tech = old.tech is new.tech
        self.pieces = self.edit.components(old.ix, new.ix)
        self.nets = self.pieces if old.net_ix is old.ix and new.net_ix is new.ix else \
            self.edit.components(old.net_ix, new.net_ix)
        same = set(self.nets.same[self.nets.same >= 0].tolist())
        self.changed_nets = sorted(n for n, comps in new.net_ix.net_comps.items()
                                   if not all(c in same for c in comps) or sorted(comps) != sorted(
                                       int(self.nets.same[c]) for c in old.net_ix.net_comps.get(n, ())))
        self.gone_nets = sorted(n for n in old.net_ix.net_comps if n not in new.net_ix.net_comps)

    def shape_runs(self):
        """The shapes that stayed as ``[[first new number, first earlier number, how many], ...]``."""
        new = np.nonzero(self.shape_src >= 0)[0]
        old = self.shape_src[new]
        if not len(new):
            return []
        start = np.nonzero(np.concatenate([[True], (np.diff(new) != 1) | (np.diff(old) != 1)]))[0]
        return np.stack([new[start], old[start], np.diff(np.append(start, len(new)))], axis=1).tolist()

    def summary(self, max_runs=2000):
        runs = self.shape_runs()
        added = np.nonzero(self.shape_src < 0)[0].tolist()
        stayed = np.zeros(len(self.shape_map), dtype=bool)
        stayed[self.shape_src[self.shape_src >= 0]] = True
        return {'baseSessionId': self.base_id, 'sameTechnology': self.same_tech,
                'shapes': {'added': added, 'removed': np.nonzero(~stayed)[0].tolist(),
                           'runs': runs if max_runs is None or len(runs) <= max_runs else None},
                'nets': {'changed': self.changed_nets, 'gone': self.gone_nets}}


class Session(object):
    def __init__(self, layout, tech=None, labels=None, options=None, progress=None, base=None, src=None):
        t0 = time.time()
        self.id = uuid.uuid4().hex[:12]
        self.options = dict(options or {})
        self.tech_source = tech
        self.layout = layout if isinstance(layout, Layout) else load_layout(layout, labels=labels)
        t1 = time.time()
        self.tech = load_tech(tech, self.layout.layers_info, layer_map=self.options.get('layerMap'),
                              layout=self.layout)
        if base is not None and self.tech.to_dict() == base.tech.to_dict():
            self.tech = base.tech
        self.ix = Index(self.layout, self.tech, self.options, progress=progress, base=base.ix if base else None, src=src)
        t2 = time.time()
        self.timing = {'loadSeconds': round(t1 - t0, 3), 'indexSeconds': round(t2 - t1, 3)}
        self.created = time.time()
        self._cache = collections.OrderedDict()
        self._lock = threading.Lock()
        self._features = {}
        self._feature_lock = threading.RLock()
        self.source = self.layout.source_path or '(inline)'
        self._views = collections.OrderedDict()
        self._net_ix = None
        self.change = None                 # Change, when this session was derived from an earlier one
        self.lineage = base.lineage if base is not None else self.id           # the first of its versions
        self.asked = False                 # a client knows it; else a service made it ahead (follow.py)
        self.from_changes = False          # made from a list of changes; the layout file has not been read for it
        self._earlier = {}                 # features of that session, until this one has its own
        self._earlier_views = {}
        if self.ix.edit is not None:
            self.change = Change(base, self)
            self._earlier, self._earlier_views = dict(base._features), dict(base._views)
            base._earlier, base._earlier_views = {}, {}

    @property
    def net_ix(self):
        """The index with circuit nets: ``ix``, with nets apart that only a coil's metal joins, and with fill as one net
        (``Index.circuit``).

        ``ix`` is about metal, for currents and connectivity; names, tables and capacitances use ``net_ix``."""
        with self._feature_lock:
            if self._net_ix is None:
                self._net_ix = self.ix.circuit()
            return self._net_ix

    def reindex(self, layout, src=None, labels=None):
        """A session for an edited version of this layout with the same technology and options, re-using what the edit did
        not touch: a new ``Session`` whose ``change`` says what happened, and whose features take over the results of
        this one's (``Feature.adopt``). ``src``: earlier number of every shape of ``layout``, -1 = new; without it shapes are
        matched by content. An edit that is too large gives an ordinary session (``change`` is ``None``)."""
        if not isinstance(layout, Layout):
            layout = load_layout(layout, labels=labels)
        if src is None:
            src = match(shape_digests(self.layout), shape_digests(layout))
        return type(self)(layout, tech=self.tech_source, options=self.options, base=self, src=src)

    def with_electrical(self, doc):
        """This session with the values of ``doc`` (``vl3d.tech.v1``, the viewer's Technology table) laid over its technology:
        conductivity, sheet resistance, resistance per cut, and the thicknesses and heights the user edited. What is drawn
        and what is connected are untouched, so the index is shared and nothing is indexed again; results that depend on
        heights are worked out anew for the edited stack. Returns ``self`` when the document changes nothing; see
        :func:`probecore.tech.with_electrical` for which value wins."""
        if not doc:
            return self
        key = content_key(doc)
        with self._lock:
            if key in self._views:
                self._views.move_to_end(key)
                return self._views[key]
        tech = with_electrical(self.tech, doc)
        view = self
        if tech is not self.tech:
            view = copy.copy(self)
            view.tech = tech
            view.ix = self.ix.with_tech(tech)
            view._cache = collections.OrderedDict()
            view._lock = threading.Lock()
            view._features = {}
            view._feature_lock = threading.RLock()
            view._views = collections.OrderedDict()
            view._earlier_views = {}
            before = self._earlier_views.pop(key, None)
            view._earlier = dict(before._features) if before is not None else {}
            nets = self.net_ix
            view._net_ix = view.ix
            if nets is not self.ix:
                view._net_ix = nets.with_tech(tech)
        with self._lock:
            self._views[key] = view
            while len(self._views) > 4:
                self._views.popitem(last=False)
        return view

    # ------------------------------------------------------------ info
    def info(self):
        ix = self.net_ix
        return plain({
            'schema': RESULT_SCHEMA, 'kind': 'session', 'sessionId': self.id, 'version': __version__,
            'cell': self.layout.cell, 'shapeCount': self.layout.n_shapes,
            'indexedRects': int(len(ix.R)), 'nets': len(ix.net_comps), 'components': ix.n_comp,
            'layers': self.tech.summary(), 'technology': {'name': self.tech.name, 'source': self.tech.source,
                                                          'assumed': self.tech.assumed},
            'excludedInstanceRoots': len(ix.excluded_roots), 'stats': ix.stats,
            'layerMapping': self.tech.mapped, 'unusedLayoutLayers': self._unused_layers(),
            'geometryExact': bool(ix.geometry_exact), 'timing': self.timing, 'fromChanges': self.from_changes,
            'warnings': ix.warnings + ([{'code': 'net-name-conflict', 'items': ix.conflicts[:20]}]
                                       if ix.conflicts else []),
        })

    def _unused_layers(self):
        """Layout layers with shapes that the analysis does not use (not in the technology, or ignored)."""
        counts = collections.Counter(self.layout.shape_layer)
        used = set(self.ix.layer_names)
        return [{'layer': n, 'shapes': c} for n, c in sorted(counts.items())
                if self.tech.canonical(n) not in used]

    def nets(self, named_only=False):
        rows = self.net_ix.net_summary()
        if named_only:
            rows = [r for r in rows if r['named']]
        return rows

    def net_shapes(self, net):
        """Shape indices of a net (device interiors in ideal/exclude mode left out)."""
        ids = self.net_ix.comp_rects(self._comps(net))
        return sorted(set(int(v) for v in self.ix.r_shape[ids]))

    def pins(self, net):
        comps = self._comps(net)
        out = []
        for c in comps:
            out.extend(self.net_ix.pins_by_comp.get(c, []))
        return out

    # ------------------------------------------------------------ selection
    def _comps(self, net):
        comps = self.net_ix.net_comps.get(str(net))
        if not comps:
            raise ProbeError('RCP-E2001', 'unknown net %s' % net)
        return comps

    def target(self, net=None, indices=None):
        if indices is not None and len(indices):
            ids = self.net_ix.rects_of_shapes(indices)
            if not len(ids):
                raise ProbeError('RCP-E2001', 'selected shapes have no conductor geometry known to the technology')
            return ids, {'selection': 'shapes', 'shapeCount': int(len(set(int(i) for i in indices)))}
        if net is None:
            raise ProbeError('RCP-E2001', 'give a net name or shape indices')
        comps = self._comps(net)
        return self.net_ix.comp_rects(comps), {'selection': 'net', 'net': str(net), 'components': len(comps)}

    def _cached(self, key, fn):
        with self._lock:
            if key in self._cache:
                self._cache.move_to_end(key)
                res = dict(self._cache[key])
                res['cached'] = True
                return res
        res = fn()
        with self._lock:
            self._cache[key] = res
            while len(self._cache) > 64:
                self._cache.popitem(last=False)
        out = dict(res)
        out['cached'] = False
        return out

    def _envelope(self, kind, sel, body, approx, t0):
        res = {'schema': RESULT_SCHEMA, 'kind': kind, 'sessionId': self.id}
        res.update(sel)
        res.update(body)
        res['approximations'] = approx + ['technology: %s' % s for s in self.tech.assumed] + \
            ['layer %s: assumed %s' % (l.name, ', '.join(l.assumed)) for l in self.tech.layers.values()
             if l.assumed and l.name in self.ix.layer_id]
        res.setdefault('timing', {})['wallSeconds'] = round(time.time() - t0, 4)
        res['devices'] = {'mode': self.ix.device_mode, 'instances': self.ix.device_roots,
                          'ideal': len(self.ix.ideal_roots), 'excluded': len(self.ix.excluded_roots)}
        res['disclaimer'] = 'engineering estimate for layout exploration - not sign-off extraction'
        return plain(res)

    def close(self):
        """Let go of everything worked out here. Who still holds the session can go on with it; nobody else keeps it alive."""
        with self._feature_lock:
            gone = list(self._features.values())
            views, self._views = list(self._views.values()), collections.OrderedDict()
            self._features, self._earlier, self._earlier_views = {}, {}, {}
        with self._lock:
            self._cache.clear()
        for ix in (self.ix, self._net_ix):
            if ix is not None:
                ix.cap_models.clear()
                ix.cap_earlier.clear()
        for feature in gone:
            if hasattr(feature, 'close'):
                feature.close()
        for view in views:
            view.close()

    # ------------------------------------------------------------ public names for feature packs
    comps = _comps
    cached = _cached
    envelope = _envelope

    def terminals(self, net):
        """Pins / labels and ideal-device contacts of a net (end-point candidates)."""
        from .terminals import net_terminals
        return plain(net_terminals(self, net))

    def had_feature(self, name):
        """The session this one was made from has the feature, and it has not been taken over yet."""
        return name in self._earlier

    def feature(self, name, factory):
        """The ``Feature`` of pack ``name`` on this session, built with ``factory(session)`` on first use."""
        with self._feature_lock:
            if name not in self._features:
                made = factory(self)
                before = self._earlier.pop(name, None)
                if before is not None and self.change is not None and hasattr(made, 'adopt'):
                    made.adopt(before, self.change)
                self._features[name] = made
            return self._features[name]


class Feature(object):
    """Queries of one feature pack on a session. Everything the session has (``ix``, ``layout``, ``tech``,
    ``target``, ``pins``, ``cached``, ``envelope``, ...) is reachable on the feature itself.

    A feature may define ``adopt(earlier, change)``: called once, before the first query, when the session was derived
    from an earlier one on which the same feature was in use. It takes over the results that still hold
    (``probecore.session.Change`` says which) and must not keep a reference to ``earlier``. A feature that keeps other
    sessions' things alive all the same may define ``close()``: the service has dropped the session."""

    def __init__(self, session):
        self.session = session

    def __getattr__(self, name):          # only for names the feature does not define
        if name == 'session':
            raise AttributeError(name)
        return getattr(self.session, name)


def open_layout(path, tech=None, labels=None, options=None, progress=None):
    return Session(path, tech=tech, labels=labels, options=options, progress=progress)
