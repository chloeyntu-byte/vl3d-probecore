"""Session index: rectangles per layer, spatial grids, connectivity and net names.

Connectivity follows the VL3D physical-trace contract: same-layer conductors
connect when they overlap or share an edge (corner-only contact excluded);
different layers connect only through a cut (via/contact) with positive-area
overlap on both declared endpoint layers. Net names come from the layout's
own net fields, pins and text labels (shallowest hierarchy wins; a name
from below the top cell that occurs on several nets carries its occurrence path); unnamed
components get a stable ``_s<first shape index>`` name (``_s<index>_2`` ... for further ones that begin with the same shape).
"""
from __future__ import division

import collections
import copy
import threading
import time

import numpy as np

from . import fill, geom, progress as told
from .apart import find as find_apart
from .errors import ProbeError
from .layout import NON_CONDUCTIVE_PURPOSES
from .spatial import Coverage, GridIndex, by_first, components, unique_sorted

TOL = 1e-6
MAX_EDITED = 0.2       # an edit of more shapes than this is indexed from scratch
DEVICE_KINDS = ('mos', 'bipolar', 'diode', 'capacitor', 'resistor', 'inductor', 'unknown-device')


def _ancestor_in(path, roots):
    while path:
        if path in roots:
            return True
        cut = path.rfind('/')
        if cut < 0:
            return False
        path = path[:cut]
    return False


class Rects(object):
    """Parallel arrays of rectangles: box, shape, layer id, stair-step widening, gate flag."""

    def __init__(self, R, shape, layer, grow=None, gate=None):
        self.R = np.asarray(R, dtype=float).reshape(-1, 4)
        self.shape = np.asarray(shape, dtype=np.int64)
        self.layer = np.asarray(layer, dtype=np.int64)
        self.grow = np.zeros((len(self.R), 2)) if grow is None else grow
        self.gate = np.zeros(len(self.R), dtype=bool) if gate is None else gate
        self.inexact = []

    @classmethod
    def join(cls, parts):
        return cls(*[np.concatenate([getattr(p, k) for p in parts]) for k in ('R', 'shape', 'layer', 'grow', 'gate')])

    def take(self, ids):
        return Rects(self.R[ids], self.shape[ids], self.layer[ids], self.grow[ids], self.gate[ids])

    def without(self, ids):
        keep = np.ones(len(self.R), dtype=bool)
        keep[ids] = False
        return self.take(np.nonzero(keep)[0])

    def by_shape(self):
        return self.take(np.argsort(self.shape, kind='mergesort'))

    def exchanged(self, gone, now, fresh):
        """``(rectangles, number here of each)``, all sorted by shape: these without the ones flagged ``gone``, their shapes
        numbered ``now[shape]``, and the ``fresh`` ones (number -1) of other shapes. Columns that stay the same are shared."""
        at = np.nonzero(gone)[0]
        if np.array_equal(self.shape[at], fresh.shape) and (now[self.shape] == self.shape)[~gone].all():
            columns = {}
            for name in ('R', 'shape', 'layer', 'grow', 'gate'):
                columns[name], new = getattr(self, name), getattr(fresh, name)
                if not np.array_equal(columns[name][at], new):
                    columns[name] = columns[name].copy()
                    columns[name][at] = new
            origin = np.arange(len(gone))
            origin[at] = -1
            return Rects(**columns), origin
        stay = np.nonzero(~gone)[0]
        kept = self.take(stay)
        kept.shape = now[kept.shape]
        both = Rects.join([kept, fresh])
        order = np.argsort(both.shape, kind='mergesort')
        return both.take(order), np.concatenate([stay, np.full(len(fresh.R), -1, dtype=np.int64)])[order]

    def has(self, lid):
        return bool((self.layer == lid).any())


class Edit(object):
    """What became of the index of an earlier version of the layout.

    ``shape_src``  base number of every shape, -1 = new;  ``shape_map``  number of every base shape, -1 = gone
    ``rect_map``   number of every base rectangle, -1 = gone or made anew
    ``rects``      the rectangles that came or went (``Rects``: base numbers for the gone ones, so use boxes and layers)
    """

    def __init__(self, shape_src, shape_map, rect_map, rects):
        self.shape_src = shape_src
        self.shape_map = shape_map
        self.rect_map = rect_map
        self.rects = rects

    def components(self, old, new):
        """What became of the components of index ``old`` in ``new`` (both ``ix``, or both ``net_ix``)."""
        return Pieces(self, old, new)


class Pieces(object):
    """``same[c]``     component that base component ``c`` is now, when it is the very same metal; else -1
    ``follows[c]``  component all that is left of ``c`` belongs to now (it may have grown, shrunk or merged), or -1 when it
                    is gone or fell apart
    """

    def __init__(self, edit, old, new):
        self._new = new
        kept = np.nonzero(edit.rect_map >= 0)[0]
        was, now = old.comp[kept], new.comp[edit.rect_map[kept]]
        low = np.full(old.n_comp, np.iinfo(np.int64).max, dtype=np.int64)
        high = np.full(old.n_comp, -1, dtype=np.int64)
        np.minimum.at(low, was, now)
        np.maximum.at(high, was, now)
        self.follows = np.where((high >= 0) & (low == high), high, -1)
        flags = lambda ix, ids: ix.r_fill[ids] * 8 + ix.r_ideal[ids] * 4 + ix.r_gate[ids] * 2 + ix.r_joint[ids]
        alike = flags(old, kept) == flags(new, edit.rect_map[kept])
        self._changed = np.concatenate([edit.rects.R, new.R[edit.rect_map[kept[~alike]]]])
        size_old, size_new = np.bincount(old.comp, minlength=old.n_comp), np.bincount(new.comp, minlength=new.n_comp)
        whole = np.bincount(was[alike], minlength=old.n_comp) == size_old
        self.same = np.where((self.follows >= 0) & whole & (size_old == size_new[self.follows]), self.follows, -1)

    def near(self, um):
        """The components (as numbered now) with metal within ``um`` of anything that came or went, or that became (or no
        longer is) part of a device, on any layer. Some that are a little farther away (a thousandth of the changed area) may be
        among them. (Not by pairs: around thousands of changed cuts they would be tens of millions.)"""
        if not len(self._changed):
            return set()
        there = Coverage(self._changed).near(self._new.R, pad=um)
        return set(np.unique(self._new.comp[there]).tolist())


def _grouped(q, i):
    """Candidate pairs, sorted by query, as [(query, [candidates])]."""
    if not len(q):
        return []
    start = np.nonzero(np.concatenate([[True], q[1:] != q[:-1]]))[0]
    return [(int(q[a]), i[a:b]) for a, b in zip(start, np.append(start[1:], len(q)))]


def _overlap(a, b):
    return (np.minimum(a[:, 2], b[:, 2]) - np.maximum(a[:, 0], b[:, 0]),
            np.minimum(a[:, 3], b[:, 3]) - np.maximum(a[:, 1], b[:, 1]))


def _runs(ascending):
    """``np.unique(ascending, return_index=True)`` of numbers in ascending order."""
    first = np.nonzero(np.concatenate([[True], ascending[1:] != ascending[:-1]]))[0] if len(ascending) else np.zeros(0, dtype=np.int64)
    return ascending[first], first


def _join_pairs(pairs):
    if not pairs:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
    return np.concatenate([p[0] for p in pairs]), np.concatenate([p[1] for p in pairs])


class Index(object):
    """``Index(layout, tech, options)`` builds everything; ``base`` (an index of an earlier version of the layout) with
    ``src`` (the earlier number of every shape, -1 = new) rebuilds only what the edit touches. The result is the same,
    array for array."""

    def __init__(self, layout, tech, options=None, progress=None, base=None, src=None):
        t0 = time.time()
        options = dict(options or {})
        self.layout = layout
        self.tech = tech
        self.cap_models = {}                           # accuracy -> evaluated capacitance contributions (rcprobe.cap)
        self.cap_earlier = {}                          # those of the layout before an edit, until they are looked at
        self.cap_lock = threading.Lock()
        self.options = options
        self.stats = {}
        self.warnings = list(tech.hints)
        self.edit = None               # Edit: what became of the rectangles of ``base``
        told.stage('shapes')
        self._conventions()
        self._layer_table()
        self._inside_of = {}
        keep, self.shape_ideal = self._shape_flags(base)
        self.stats['excludedShapes'] = int((self._shape_lids >= 0).sum() - keep.sum())
        if base is not None and not self._can_patch(base, src):
            base = None
        if base is None:
            self._raw = self._gather(np.nonzero(keep)[0])
            if not len(self._raw.R):
                raise ProbeError('RCP-E1002', 'no conductor geometry on layers known to the technology')
            rects = self._finish(self._raw, self._raw)
            touched = ()
        else:
            rects, old_rect = self._patch_rects(base, src, keep)
            touched = set(self.edit.rects.layer.tolist())
        self._set_rects(rects)
        self._make_grids(base, touched)
        t1 = time.time()
        told.stage('connect')
        if progress:
            progress({'phase': 'index', 'done': 1, 'total': 3})
        if base is None:
            self.edges = self._all_edges()
            self.comp = components(len(self.R), *self.edges)
        else:
            kept, fresh = self._patch_edges(base, old_rect)
            self.edges = _join_pairs([kept] + fresh)
            self.comp = self._patch_components(base, old_rect, *_join_pairs(fresh))
        self.n_comp = int(self.comp.max()) + 1 if len(self.comp) else 0
        t2 = time.time()
        told.stage('names')
        if progress:
            progress({'phase': 'index', 'done': 2, 'total': 3})
        self.places = self._find_places()
        self._name_components()
        self.stats.update({'components': self.n_comp, 'nets': len(self.net_comps),
                           'indexSeconds': round(t1 - t0, 3), 'connectSeconds': round(t2 - t1, 3),
                           'nameSeconds': round(time.time() - t2, 3),
                           'excludedInstanceRoots': len(self.excluded_roots),
                           'idealInstanceRoots': len(self.ideal_roots),
                           'deviceMode': self.device_mode, 'deviceInstances': self.device_roots,
                           'idealRects': int(self.r_ideal.sum())})
        cut = dict((self.layers[d].name, [self.layers[c].name for c in cs]) for d, cs in self._cut_by.items()
                   if self._raw.has(d) and any(self._raw.has(c) for c in cs))
        if cut:
            self.stats['cutLayers'] = cut

    # ------------------------------------------------------------ what counts as what
    def _conventions(self):
        """Device convention: 'ideal' (default) | 'exclude' | 'conductor'. Device scopes come from the layout's
        deviceScopes (OA exports) and/or instance-master globs."""
        layout, options = self.layout, self.options
        excluded = layout.excluded_paths(options.get('excludeCells'), options.get('excludeDeviceKinds'))
        ideal = layout.excluded_paths(options.get('idealCells'), options.get('idealDeviceKinds'))
        mode = str(options.get('deviceMode') or 'ideal').lower()
        if mode not in ('ideal', 'exclude', 'conductor'):
            raise ProbeError('RCP-E4001', 'deviceMode must be ideal, exclude or conductor')
        devices = layout.excluded_paths(options.get('devicePatterns'), DEVICE_KINDS)
        if mode == 'ideal':
            ideal |= devices
        elif mode == 'exclude':
            excluded |= devices
        self.device_mode = mode
        # the film of a resistor is no wire between its two ends, whether or not a marker layer says where it is
        self.film_roots = sorted(p for p in layout.excluded_paths(None, ('resistor',)) if p in ideal) if mode == 'ideal' else []
        self.device_roots = len(devices)
        self.excluded_roots = sorted(excluded)
        self.ideal_roots = sorted(ideal)

    def _layer_table(self):
        """``layers`` (used by the layout and known to the technology), marker layers and what cuts what."""
        layout, tech = self.layout, self.tech
        names = []
        markers = set()
        for layer in tech.layers.values():
            if layer.is_conductor:
                markers.update(n for n in layer.cut_by if n in tech.layers and not tech.layers[n].is_conductor)
        drawn, code = layout.codes('layer')
        lid_of = {}
        for lname in sorted(drawn):
            layer = tech.layer(lname) if lname else None
            if layer is None or not (layer.name in markers or layer.is_conductor or layer.is_cut):
                continue
            if layer.name not in markers and layer.is_conductor and (layer.zb is None or layer.zt is None):
                self.warnings.append({'code': 'layer-no-z', 'layer': layer.name})
                continue
            if layer.name not in names:
                names.append(layer.name)
            lid_of[lname] = names.index(layer.name)
        self.layer_names = names
        self.layer_id = dict((n, i) for i, n in enumerate(names))
        self.layers = [tech.layers[n] for n in names]
        self._shape_lids = np.array([lid_of.get(n, -1) for n in drawn] or [-1], dtype=np.int64)[code]
        self._markers = sorted(self.layer_id[n] for n in markers if n in self.layer_id)
        self._cut_by = collections.OrderedDict()       # conductor layer -> layers that cut it
        for lid, layer in enumerate(self.layers):
            if layer.is_conductor and layer.cut_by:
                cutters = [self.layer_id[n] for n in layer.cut_by if n in self.layer_id]
                if cutters:
                    self._cut_by[lid] = cutters

    def _shape_flags(self, base=None):
        """Per shape: takes part at all; is the interior of an ideal device."""
        keep = (self._shape_lids >= 0) & ~self.layout.flag('purpose', lambda p: p in NON_CONDUCTIVE_PURPOSES)
        if self.film_roots:
            film = np.array([l.kind in ('poly', 'diffusion') for l in self.layers] + [False], dtype=bool)[self._shape_lids]
            keep &= ~(film & self._inside(self.film_roots, base))
        return keep & ~self._inside(self.excluded_roots, base), self._inside(self.ideal_roots, base)

    @property
    def drawn(self):
        """All rectangles as drawn, markers and what they cut away as well: ``R``, ``layer``, ``shape``."""
        return self._raw

    @property
    def cut_by(self):
        """``{conductor layer: [layers that cut it]}``."""
        return self._cut_by

    def _inside(self, roots, base):
        """Per shape: drawn in one of the cell occurrences ``roots`` or below. ``base`` knows the paths it has, too."""
        if not roots:
            return np.zeros(self.layout.n_shapes, dtype=bool)
        key, (paths, code) = tuple(roots), self.layout.codes('path')
        known, flags = base._inside_of.get(key, ([], [])) if base is not None else ([], [])
        if known is not paths:
            if known != paths[:len(known)]:
                known, flags = [], []
            among = set(roots)
            flags = np.concatenate([flags, [_ancestor_in(p, among) for p in paths[len(known):]]]).astype(bool)
        self._inside_of[key] = (paths, flags)
        return flags[code]

    # ------------------------------------------------------------ rectangles
    def _gather(self, shapes):
        """Rectangles of these shapes as drawn, sorted by shape."""
        layout, lids = self.layout, self._shape_lids
        shapes = np.asarray(shapes, dtype=np.int64)
        box = layout.shape_isbox[shapes]
        boxes = shapes[box]
        out = [Rects(layout.shape_bbox[boxes], boxes, lids[boxes])]
        inexact = []
        for i in shapes[~box].tolist():
            for poly in layout.shape_rings[i]:
                r, ok, grow = geom.polygon_to_rects_ex(poly)
                if not ok:
                    inexact.append(i)
                if len(r):
                    out.append(Rects(r, np.full(len(r), i, dtype=np.int64), np.full(len(r), lids[i], dtype=np.int64), grow))
        got = Rects.join(out).by_shape()
        got.inexact = inexact
        return got

    def _finish(self, rects, raw):
        """``rects`` as drawn -> as used: cut layers (gate poly cuts diffusion, a resistor marker cuts poly), gate
        regions flagged, marker layers dropped. ``raw``: all rectangles as drawn."""
        for lid, cutters in self._cut_by.items():
            mine = np.nonzero(rects.layer == lid)[0]
            by = raw.R[np.isin(raw.layer, cutters)]
            if not len(mine) or not len(by):
                continue
            hits = _grouped(*GridIndex(by).query_pairs(rects.R[mine], pad=0.0))
            add = []
            for q, cl in hits:
                k = mine[q]
                pieces = geom.slab_boolean(rects.R[k:k + 1], by[cl], 'not')
                add.append(Rects(pieces, np.full(len(pieces), rects.shape[k]), np.full(len(pieces), lid)))
            if add:
                rects = Rects.join([rects.without(mine[[q for q, _ in hits]])] + add)
        # where a conductor cuts a diffusion layer (poly over the channel) that piece is the MOS gate - a device
        # region. Default: kept for connectivity and resistance but, like an ideal device interior, never part of a
        # measured conductor's C/R.
        if str(self.options.get('gateRegions') or 'ideal').lower() == 'ideal':
            for lid, cutters in self._cut_by.items():
                rects = self._split_gates(rects, raw.R[raw.layer == lid], cutters)
        if self._markers:
            rects = rects.take(np.nonzero(~np.isin(rects.layer, self._markers))[0])
        return rects.by_shape()

    @staticmethod
    def _split_gates(rects, under, cutters):
        """Split cutter rectangles at the original outline of the diffusion they cut; flag the inside."""
        if not len(under):
            return rects
        grid = GridIndex(under)
        for cid in cutters:
            mine = np.nonzero((rects.layer == cid) & ~rects.gate)[0]
            if not len(mine):
                continue
            drop, add = [], []
            for q, dl in _grouped(*grid.query_pairs(rects.R[mine], pad=0.0)):
                k = mine[q]
                inside = geom.slab_boolean(rects.R[k:k + 1], under[dl], 'and')
                if not len(inside):
                    continue
                drop.append(k)
                for part, flag in ((inside, True), (geom.slab_boolean(rects.R[k:k + 1], under[dl], 'not'), False)):
                    add.append(Rects(part, np.full(len(part), rects.shape[k]), np.full(len(part), cid),
                                     gate=np.full(len(part), flag)))
            if drop:
                rects = Rects.join([rects.without(drop)] + add)
        return rects

    def _set_rects(self, rects):
        self.R, self.r_shape, self.r_layer = rects.R, rects.shape, rects.layer
        self.r_grow = rects.grow       # stair-step widening (left, right) for the resistance mesh only
        self.r_gate = rects.gate
        self.r_ideal = self.shape_ideal[self.r_shape] | self.r_gate
        self.r_joint = np.zeros(len(self.R), dtype=bool)      # metal of a device that joins two nets, see apart()
        self.r_fill, self.r_piece = self.r_joint, None        # metal of the net ``fill.NAME``, and which piece of it, see folded()
        self.geometry_exact = not self._raw.inexact
        self.stats['gateRects'] = int(self.r_gate.sum())
        self.stats['rects'] = int(len(self.R))

    def _make_grids(self, base=None, touched=()):
        self.layer_rects = []
        self.grids = []
        for lid in range(len(self.layers)):
            shared = base is not None and self.r_layer is base.r_layer
            ids = base.layer_rects[lid] if shared else np.nonzero(self.r_layer == lid)[0]
            if shared and lid not in touched:
                self.layer_rects.append(ids)
                self.grids.append(base.grids[lid])
                continue
            R = self.R[ids]
            self.layer_rects.append(ids)
            same = base is not None and np.array_equal(base.grids[lid].rects, R)
            self.grids.append(base.grids[lid] if same else GridIndex(R))

    # ------------------------------------------------------------ connectivity
    def _all_edges(self):
        out = []
        for lid, layer in enumerate(self.layers):
            ids = self.layer_rects[lid]
            if not len(ids):
                continue
            if layer.is_conductor:
                a, b = self.grids[lid].self_pairs(pad=TOL)
                out.append(self._touching(ids[a], ids[b]))
            else:
                out.extend(self._cut_edges(lid, ids))
        return _join_pairs(out)

    def _touching(self, a, b):
        """The pairs of same-layer rectangles that overlap or share an edge."""
        dx, dy = _overlap(self.R[a], self.R[b])
        ok = (dx >= -TOL) & (dy >= -TOL) & ((dx > TOL) | (dy > TOL))
        return a[ok], b[ok]

    def _cut_edges(self, lid, ids):
        """Connections of the cuts ``ids`` (layer ``lid``) to the conductors below and above them."""
        out = []
        layer = self.layers[lid]
        for side, upward in ((layer.lower, False), (layer.upper, True)):
            hits = []
            for end in side:
                eid = self.layer_id.get(end)
                if eid is None or not self.layers[eid].is_conductor:
                    continue
                q, k = self.grids[eid].query_pairs(self.R[ids], pad=TOL)
                if not len(q):
                    continue
                a, b = ids[q], self.layer_rects[eid][k]
                dx, dy = _overlap(self.R[a], self.R[b])
                ok = (dx > TOL) & (dy > TOL)
                hits.append((a[ok], b[ok], self.layers[eid].zb if upward else self.layers[eid].zt))
            if len(hits) > 1 and all(h[2] is not None for h in hits):
                # a cut lands on the nearest of its endpoint layers under (over) it: a via
                # on a capacitor top plate does not also reach the bottom plate below it
                sign = 1.0 if upward else -1.0
                best = np.full(len(self.R), np.inf)
                for a, _, z in hits:
                    best[a] = np.minimum(best[a], sign * z)
                hits = [(a[m], b[m], z) for a, b, z, m in
                        ((a, b, z, sign * z <= best[a] + 1e-9) for a, b, z in hits)]
            out.extend((a, b) for a, b, _ in hits)
        return out

    # ------------------------------------------------------------ an edited layout
    def _can_patch(self, base, src):
        """The edit leaves the layer table alone and most of the shapes."""
        def table(ix):
            return [(l.name, l.kind, l.zb, l.zt, l.lower, l.upper) for l in ix.layers], ix._cut_by, ix._markers
        return base.options == self.options and table(base) == table(self) and \
            int((src < 0).sum()) + base.layout.n_shapes - int((src >= 0).sum()) < MAX_EDITED * max(len(src), 1)

    def _patch_rects(self, base, src, keep):
        """Rectangles of the edited layout: those of ``base`` that the edit cannot have changed, renumbered, and the
        rest made anew. Returns them with the base number of each (-1 = made anew)."""
        n_old = base.layout.n_shapes
        now = np.full(n_old, -1, dtype=np.int64)       # base shape -> shape
        there = np.nonzero(src >= 0)[0]
        now[src[there]] = there
        was = np.zeros(n_old, dtype=bool)              # took part in base
        was[base._raw.shape] = True
        same = np.zeros(len(src), dtype=bool)
        same[there] = was[src[there]] & keep[there]
        fresh = np.nonzero(keep & ~same)[0]
        gone = was.copy()
        gone[src[same]] = False
        now[gone] = -1
        raw_new = self._gather(fresh)
        raw = base._raw
        lost = now[raw.shape] < 0
        self._raw = raw.exchanged(lost, now, raw_new)[0]
        self._raw.inexact = sorted([int(now[i]) for i in raw.inexact if now[i] >= 0] + raw_new.inexact)
        # drawn geometry that came or went, and the shapes it cuts or used to cut
        moved = Rects.join([raw.take(np.nonzero(lost)[0]), raw_new])
        redo = np.zeros(len(src), dtype=bool)
        redo[fresh] = True
        for lid, cutters in self._cut_by.items():
            for one, others in [(lid, cutters)] + [(c, [lid]) for c in cutters]:
                boxes = moved.R[np.isin(moved.layer, others)]
                mine = np.nonzero((raw.layer == one) & ~lost)[0] if len(boxes) else boxes
                if len(mine):
                    _, i = GridIndex(raw.R[mine]).query_pairs(boxes, pad=TOL)
                    redo[now[raw.shape[mine[i]]]] = True
        again = self._finish(self._raw.take(np.nonzero(redo[self._raw.shape])[0]), self._raw).by_shape()
        old = Rects(base.R, base.r_shape, base.r_layer, base.r_grow, base.r_gate)
        number = now[old.shape]
        rects, origin = old.exchanged((number < 0) | redo[number], now, again)
        now_rect = np.full(len(base.R), -1, dtype=np.int64)
        kept = np.nonzero(origin >= 0)[0]
        now_rect[origin[kept]] = kept
        self.edit = Edit(src, now, now_rect, Rects.join([old.take(np.nonzero(now_rect < 0)[0]), again]))
        return rects, origin

    def _patch_edges(self, base, origin):
        """Connections among kept rectangles stay; those of new ones, and of cuts whose landing changed, are found again:
        ``(kept pairs, [new pairs])``."""
        new = origin < 0
        moved = self.edit.rects
        redo = new.copy()
        for lid, layer in enumerate(self.layers):
            if layer.is_conductor or not len(self.layer_rects[lid]):
                continue
            ends = [self.layer_id[n] for n in list(layer.lower) + list(layer.upper) if n in self.layer_id]
            boxes = moved.R[np.isin(moved.layer, ends)]
            if len(boxes):
                _, i = self.grids[lid].query_pairs(boxes, pad=TOL)
                redo[self.layer_rects[lid][i]] = True
        a, b = self.edit.rect_map[base.edges[0]], self.edit.rect_map[base.edges[1]]
        ok = (a >= 0) & (b >= 0)
        a, b = a[ok], b[ok]
        cut = np.array([l.is_cut for l in self.layers], dtype=bool)[self.r_layer]
        ok = ~((redo & cut)[a] | (redo & cut)[b])
        kept, out = (a[ok], b[ok]), []
        self._loose = a[~ok]                              # what these pairs held together may have come apart
        for lid, layer in enumerate(self.layers):
            ids = self.layer_rects[lid][redo[self.layer_rects[lid]]]
            if not len(ids):
                continue
            if layer.is_conductor:
                q, k = self.grids[lid].query_pairs(self.R[ids], pad=TOL)
                a, b = ids[q], self.layer_rects[lid][k]
                out.append(self._touching(a[a != b], b[a != b]))
            else:
                out.extend(self._cut_edges(lid, ids))
        return kept, out

    def _patch_components(self, base, origin, a, b):
        """Only what the edit took from, or connects (new pairs ``a``, ``b``), is looked at again."""
        comp = np.where(origin >= 0, base.comp[origin], -1)
        again = np.zeros(base.n_comp + 1, dtype=bool)
        again[base.comp[self.edit.rect_map < 0]] = True
        for ends in (a, b, self._loose):
            again[comp[ends]] = True
        again[-1] = True                                  # the new rectangles
        mine = again[comp]
        ids = np.nonzero(mine)[0]
        local = np.full(len(comp), -1, dtype=np.int64)
        local[ids] = np.arange(len(ids))
        i, j = self.edges
        pick = mine[i]
        del self._loose
        comp[ids] = base.n_comp + components(len(ids), local[i[pick]], local[j[pick]])
        return by_first(comp)

    # ------------------------------------------------------------ naming
    def depth(self, path):
        """Levels below the top cell of an occurrence path."""
        path, top = str(path or ''), self.layout.cell
        if not path or path == top:
            return 0
        return path.count('/') + (0 if path.startswith(top + '/') or not top else 1)

    def _qualified(self, name, path):
        """The occurrence path tells equal local names apart, so they never join different nets."""
        top = self.layout.cell
        return (path[len(top) + 1:] if top and path.startswith(top + '/') else path) + '/' + name

    def _located(self, wanted):
        """For every ``(layer name | None, box)`` the conductor rectangles of that layer it overlaps (a point: touches)."""
        out = [np.zeros(0, dtype=np.int64)] * len(wanted)
        by_layer, conductor = collections.defaultdict(list), {None: None}
        for k, (name, _) in enumerate(wanted):
            if name not in conductor:
                layer = self.tech.layer(name) if name else None
                lid = self.layer_id.get(layer.name) if layer is not None else None
                conductor[name] = lid if lid is not None and self.layers[lid].is_conductor else None
            if conductor[name] is not None:
                by_layer[conductor[name]].append(k)
        for lid, ks in by_layer.items():
            boxes = np.array([wanted[k][1] for k in ks], dtype=float)
            q, i = self.grids[lid].query_pairs(boxes, pad=TOL)
            dx, dy = _overlap(self.grids[lid].rects[i], boxes[q])
            point = ((boxes[:, 2] - boxes[:, 0] < TOL) & (boxes[:, 3] - boxes[:, 1] < TOL))[q]
            ok = np.where(point, (dx >= -TOL) & (dy >= -TOL), (dx > TOL) & (dy > TOL))
            for j, found in _grouped(q[ok], i[ok]):
                out[ks[j]] = self.layer_rects[lid][found]
        return out

    def _find_places(self):
        """Everything that names metal: ``[(net name, occurrence path of the cell it is drawn in, rectangles, pin
        record | None)]`` from the shapes' own net fields, pins and text labels."""
        layout = self.layout
        places = []
        # the net of a shape is the net of the cell it is drawn in, so the name is as local as the path
        shapes, first = _runs(self.r_shape)
        named = layout.flag('net', bool)[shapes]
        for s, r in zip(shapes[named].tolist(), first[named].tolist()):
            places.append((layout.shape_net[s], layout.shape_path[s], np.array([r], dtype=np.int64), None))
        wanted, recs, names = [], [], {}
        for pin in layout.pins:
            if not isinstance(pin, dict):
                continue
            name = str(pin.get('net') or pin.get('name') or pin.get('terminal') or '').strip()
            pname = str(pin.get('name') or pin.get('terminal') or name).strip()
            pts = pin.get('worldPoints') or pin.get('points')
            bbox = pin.get('worldBBox') or pin.get('bbox')
            if pts:
                xs, ys = [float(p[0]) for p in pts], [float(p[1]) for p in pts]
                box = [min(xs), min(ys), max(xs), max(ys)]
            elif bbox:
                box = [float(v) for v in list(bbox['min'][:2]) + list(bbox['max'][:2])]
            else:
                continue
            layer = str(pin.get('layer') or '')
            if layer not in names:
                names[layer] = self.tech.canonical(layer)
            wanted.append((layer, box))
            recs.append({'name': pname, 'net': name, 'layer': names[layer], 'bbox': box,
                         'hierPath': pin.get('hierPath') or '', 'source': 'pin'})
        n_pins = len(recs)
        for lab in layout.labels:
            name = str(lab.get('text') or '').strip()
            if not name or any(ch.isspace() for ch in name):
                continue   # annotations ("& Distributor ...", notes) are not net names
            x, y = float(lab.get('x', 0.0)), float(lab.get('y', 0.0))
            layer = self.tech.text_layer(lab.get('layer'))
            wanted.append((layer, [x, y, x, y]))
            recs.append({'name': name, 'layer': layer, 'bbox': [x, y, x, y], 'hierPath': lab.get('hierPath') or '',
                         'source': 'label'})
        found = self._located(wanted)
        # a label on an unmapped text layer belongs to the topmost conductor under it - unless the same text of the same cell
        # has its place already: then this one repeats it, and what lies under it may be fill
        known = set((r.get('net') or r['name'], r['hierPath']) for r, h in zip(recs, found) if len(h))
        lost = [k for k in range(n_pins, len(recs)) if not len(found[k]) and (recs[k]['name'], recs[k]['hierPath']) not in known
                and (wanted[k][0] is None or self.tech.layer(wanted[k][0]) is None)]
        for lid in sorted((l for l in range(len(self.layers)) if self.layers[l].is_conductor),
                          key=lambda l: -self.layers[l].zt):
            hits = self._located([(self.layers[lid].name, wanted[k][1]) for k in lost])
            for k, h in zip(lost, hits):
                if len(h):
                    found[k] = h
                    recs[k]['layer'] = self.layers[lid].name
            lost = [k for k, h in zip(lost, hits) if not len(h)]
        for k, (rec, rects) in enumerate(zip(recs, found)):
            if len(rects):
                if k >= n_pins:
                    rec['layer'] = self.tech.canonical(rec['layer'])
                places.append((rec['net'] if k < n_pins else rec['name'], str(rec['hierPath']), rects, rec))
        return places

    def _name_components(self):
        layout = self.layout
        cand = collections.defaultdict(collections.Counter)   # comp -> Counter(name)
        place_of = {}                                         # (comp, name) -> (depth, path) of its shallowest use
        self.pins_by_comp = collections.defaultdict(list)
        self.shape_comp = np.full(layout.n_shapes, -1, dtype=np.int64)
        shapes, first = _runs(self.r_shape)
        self.shape_comp[shapes] = self.comp[first]
        for name, path, rects, rec in self.places:
            for c in np.unique(self.comp[rects]).tolist() if len(rects) > 1 else self.comp[rects].tolist():
                if rec is not None:
                    self.pins_by_comp[c].append(rec)
                if name:
                    cand[c][name] += 1
                    place = (self.depth(path), path)
                    if place < place_of.get((c, name), (99, '')):
                        place_of[(c, name)] = place
        names = {}
        self.conflicts = []
        uses = collections.Counter(n for counter in cand.values() for n in counter)
        for c, counter in cand.items():
            best = sorted(counter, key=lambda n: (place_of[(c, n)][0], -counter[n], n))
            d, path = place_of[(c, best[0])]
            # below the top level a name is local to its cell; when it occurs on other nets too, it says where
            names[c] = self._qualified(best[0], path) if d and uses[best[0]] > 1 else best[0]
            shallow = [n for n in best if place_of[(c, n)][0] == d]
            if len(shallow) > 1:
                self.conflicts.append({'component': int(c), 'names': shallow})
        # unnamed components: stable name from the lowest shape index
        min_shape = np.full(self.n_comp, np.iinfo(np.int64).max, dtype=np.int64)
        np.minimum.at(min_shape, self.comp, self.r_shape)
        self.comp_name = []
        again = collections.Counter()             # a shape cut in two (an active area by its gate) begins several of them
        pieces = np.nonzero(self.r_fill)[0]
        if len(pieces):
            names[int(self.comp[pieces[0]])] = fill.NAME
        for c in range(self.n_comp):
            name = names.get(c)
            if name is None:
                name = '_s%d' % int(min_shape[c])
                again[name] += 1
                name += '_%d' % again[name] if again[name] > 1 else ''
            self.comp_name.append(name)
        # Virtual connect: same-named components form one net (default, like an
        # extractor's virtual-connect-by-name). False / a list restricts that; other
        # separate pieces get suffixed names NAME#2, NAME#3 ... (ordered by first shape).
        vc = self.options.get('virtualConnect', True)
        self.virtual_connect = vc
        if vc is not True:
            allowed = set() if not vc else set(str(v) for v in vc)
            groups = collections.defaultdict(list)
            for c, n in enumerate(self.comp_name):
                if not n.startswith('_s'):
                    groups[n].append(c)
            for n, comps in groups.items():
                if len(comps) < 2 or n in allowed:
                    continue
                for k, c in enumerate(sorted(comps, key=lambda c: int(min_shape[c]))):
                    if k:
                        self.comp_name[c] = '%s#%d' % (n, k + 1)
        self.net_comps = collections.defaultdict(list)
        for c, n in enumerate(self.comp_name):
            self.net_comps[n].append(c)
        # rect lists per component (sorted by comp)
        order = np.argsort(self.comp, kind='mergesort')
        bounds = np.searchsorted(self.comp[order], np.arange(self.n_comp + 1))
        self.comp_order = order
        self.comp_bounds = bounds

    # ------------------------------------------------------------ queries
    def with_tech(self, tech):
        """This index with other electrical values or heights of the same layers: everything drawn and connected is shared, and
        so are the capacitances unless the stack is another one."""
        out = copy.copy(self)
        out.tech, out.layers = tech, [tech.layers[layer.name] for layer in self.layers]
        stack = lambda t, layers: ([(l.zb, l.zt) for l in layers], [d[:3] for d in t.dielectrics], t.default_eps, t.background_eps,
                                   t.substrate_top())
        if stack(tech, out.layers) != stack(self.tech, self.layers):
            out.cap_models, out.cap_earlier, out.cap_lock = {}, {}, threading.Lock()
        return out

    def circuit(self):
        """This index with nets as a circuit has them: ``apart`` and ``folded``."""
        return self.apart().folded()

    def folded(self):
        """This index with all the fill as one net (``probecore.fill``); the index itself when there is none, or with the option
        ``floatingMetal: "separate"``. Rectangle numbers are the same."""
        mode = str(self.options.get('floatingMetal') or 'together').lower()
        if mode not in ('together', 'separate'):
            raise ProbeError('RCP-E4001', 'floatingMetal must be together or separate')
        pieces = fill.find(self) if mode == 'together' else None
        if pieces is None:
            return self
        out = copy.copy(self)
        out.comp, out.r_fill = fill.fold(self, pieces)
        out.r_piece = self.comp
        out.n_comp = int(out.comp.max()) + 1
        out.cap_models, out.cap_earlier, out.cap_lock = {}, {}, threading.Lock()
        out._name_components()
        out.stats = dict(self.stats, components=out.n_comp, nets=len(out.net_comps), floatingPieces=int(pieces.sum()))
        return out

    def apart(self):
        """This index with nets apart that only a device's own metal (a coil) joins; the index itself when there are none.

        The joining metal becomes the interior of an ideal device: each half stays connected to the net of its end,
        shields and is coupled to, and is not part of a measured conductor. Rectangle numbers are the same. With
        ``deviceMode`` other than ``ideal``, or the option ``joinedNets: "together"``, metal decides alone."""
        if self.device_mode != 'ideal' or self.options.get('joinedNets') == 'together':
            return self
        got = find_apart(self)
        if got is None:
            return self
        out = copy.copy(self)
        out.comp, out.r_joint, report = got
        out.n_comp = int(out.comp.max()) + 1
        out.r_ideal = self.r_ideal | out.r_joint
        out.cap_models, out.cap_earlier, out.cap_lock = {}, {}, threading.Lock()
        out._name_components()
        out.warnings = self.warnings + [{'code': 'nets-joined-by-device', 'items': report}]
        out.stats = dict(self.stats, components=out.n_comp, nets=len(out.net_comps), idealRects=int(out.r_ideal.sum()))
        return out

    def comp_rects(self, comps, include_ideal=False):
        comps = np.atleast_1d(np.asarray(comps, dtype=np.int64))
        parts = [self.comp_order[self.comp_bounds[c]:self.comp_bounds[c + 1]] for c in comps]
        ids = np.concatenate(parts) if parts else np.zeros(0, dtype=np.int64)
        if not include_ideal:
            ids = ids[~self.r_ideal[ids]]
        return ids

    def rects_of_shapes(self, indices):
        """The measured rectangles of these shapes. The metal of a device that joins two nets (``apart``) counts when it
        is asked for by its shapes."""
        indices = np.asarray(sorted(set(int(i) for i in indices)), dtype=np.int64)
        mask = np.isin(self.r_shape, indices) & (~self.r_ideal | self.r_joint)
        return np.nonzero(mask)[0]

    def net_summary(self):
        rows = []
        counts = np.bincount(self.comp, minlength=self.n_comp)
        n = max(self.layout.n_shapes, 1)
        shapes_per = np.bincount(unique_sorted(self.comp * n + self.r_shape) // n, minlength=self.n_comp)
        for name, comps in self.net_comps.items():
            rows.append({'name': name, 'components': len(comps),
                         'rects': int(sum(counts[c] for c in comps)),
                         'shapes': int(sum(shapes_per[c] for c in comps)),
                         'pins': sorted(set(p['name'] for c in comps for p in self.pins_by_comp.get(c, []))),
                         'named': not name.startswith('_s') and name != fill.NAME})
        rows.sort(key=lambda r: (not r['named'], -r['rects'], r['name']))
        return rows

    def comps_at(self, points, tol=1e-6, include_ideal=False):
        """For each (x, y): list of (component, layer name) of conductors containing it."""
        pts = np.asarray(points, dtype=float).reshape(-1, 2)
        out = [[] for _ in range(len(pts))]
        boxes = np.stack([pts[:, 0], pts[:, 1], pts[:, 0], pts[:, 1]], axis=1)
        for lid, layer in enumerate(self.layers):
            if not layer.is_conductor or not len(self.layer_rects[lid]):
                continue
            q, k = self.grids[lid].query_pairs(boxes, pad=tol)
            if not len(q):
                continue
            rid = self.layer_rects[lid][k]
            rr = self.R[rid]
            ok = (rr[:, 0] <= pts[q, 0] + tol) & (rr[:, 2] >= pts[q, 0] - tol) & \
                 (rr[:, 1] <= pts[q, 1] + tol) & (rr[:, 3] >= pts[q, 1] - tol)
            if not include_ideal:
                ok &= ~self.r_ideal[rid]
            for qi, r in zip(q[ok], rid[ok]):
                out[int(qi)].append((int(self.comp[r]), layer.name))
        return out
