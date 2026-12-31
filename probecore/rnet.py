"""Sheet network: finite volumes on a non-uniform rectangular mesh, and terminals on it.

* Each conductor layer of the selection is reduced to a union of rectangles.
* Every rectangle gets a tensor mesh whose breakpoints include neighbour
  rectangle edges (so T-junctions land on nodes), via-group footprints,
  terminal boxes, and a geometric grading of a few cells near each breakpoint
  (current crowding at corners and junctions); long uniform stretches stay
  coarse because they carry uniform current.
* Neighbouring cells are joined by two-point-flux conductances
  ``sigma_t * shared_length / centre_distance``; sheet conductance may depend on
  line width (rho(width) tables).
* Via cuts are clustered into groups (arrays); a group of n cuts is a
  conductance n / R_cut split as two halves in series through a group node,
  distributed over the cells it lands on by overlap area.
* The SPD system is solved for unit current injections; the potential map is
  in volts per ampere (= ohms from the reference terminal).
"""
from __future__ import division

import math
import time

import numpy as np

from . import geom
from .errors import ProbeError
from .spatial import GridIndex, close_pairs, components

MU0 = 4e-7 * math.pi

# what every result based on this network assumes
APPROXIMATIONS = [
    'sheet-resistance network per layer (2-D current flow inside a layer; thickness via sheet resistance)',
    'via cuts clustered into arrays; each array = n parallel cuts of the per-cut resistance',
    'actual width, resistivity and thickness of a line over its width and spacing where the technology has tables of them; the density of '
    'the metal around only through the spacing; no temperature',
    'terminals are equipotential: a pin/box shorts its cells; a point is a cross-section cut line',
]

ACCURACY = {
    # grading factors (multiples of the transverse size) and long-cell limit
    'coarse': {'grade': (0.5, 1.5, 4.0), 'maxAspect': 12.0, 'minCells2D': 3, 'pointHalf': 0.25,
               'transverse': 2},
    'fine': {'grade': (0.25, 0.5, 1.0, 2.0, 4.0, 8.0), 'maxAspect': 3.0, 'minCells2D': 6, 'pointHalf': 0.12,
             'transverse': 4},
    # one cell across a wire; only for conductors that take long
    'quick': {'grade': (1.0,), 'maxAspect': 40.0, 'minCells2D': 3, 'pointHalf': 0.25, 'transverse': 1},
}
LARGE = 40000             # rectangles from which on ``quick`` differs from ``coarse``


def _graded(breaks, lo, hi, transverse, spec):
    """Insert graded points around each breakpoint inside [lo, hi]."""
    pts = set(breaks)
    base = sorted(b for b in breaks if lo - 1e-9 <= b <= hi + 1e-9)
    for a, b in zip(base, base[1:]):
        gap = b - a
        if gap <= 1e-9:
            continue
        for f in spec['grade']:
            d = f * transverse
            if 1e-4 < d < gap / 2:
                pts.add(a + d)
                pts.add(b - d)
        n_long = min(int(math.ceil(gap / (spec['maxAspect'] * max(transverse, 1e-6)))), 256)
        if n_long > 1:
            for k in range(1, n_long):
                pts.add(a + gap * k / n_long)
    out = np.array(sorted(p for p in pts if lo - 1e-9 <= p <= hi + 1e-9))
    if not len(out):
        return np.array([lo, hi])
    keep = np.ones(len(out), dtype=bool)
    keep[1:] = np.diff(out) > 1e-6
    out = out[keep]
    out[0], out[-1] = lo, hi
    if len(out) > 2 and out[-1] - out[-2] <= 1e-6:
        out = np.delete(out, -2)
    if len(out) < 2:
        return np.array([lo, hi])
    return out


def _snap(rects, tol):
    """Replace coordinates closer than ``tol`` by one value per cluster (x and y separately)."""
    out = np.array(rects, dtype=float, copy=True)
    for cols in ((0, 2), (1, 3)):
        vals = out[:, cols].ravel()
        if not len(vals):
            continue
        order = np.argsort(vals, kind='mergesort')
        sv = vals[order]
        start = np.concatenate([[True], np.diff(sv) > tol])
        rep = sv[start][np.cumsum(start) - 1]
        snapped = np.empty_like(vals)
        snapped[order] = rep
        out[:, cols] = snapped.reshape(-1, 2)
    return out


def _wires(ix, layer, lid, u, net):
    """Sheet resistance of the rectangles ``u`` of the nets ``net`` on a layer: resistivity and actual width depend on the width of a
    line and, where the technology says so, on how far away its neighbours are."""
    size = np.stack([u[:, 2] - u[:, 0], u[:, 3] - u[:, 1]], axis=1)
    width, length = size.min(axis=1), size.max(axis=1)
    tables = [t for t in (layer.bias, layer.rho_ws, layer.thick_ws) if t is not None]
    far = max([t.far for t in tables] + [0.0])
    space = np.full((2, len(u)), np.inf)
    if tables and len(u):
        upright = size[:, 0] <= size[:, 1]
        pad = np.where(upright, 1.0, 0.0) * max(far, 1e-3), np.where(upright, 0.0, 1.0) * max(far, 1e-3)
        others = np.concatenate([u, ix.grids[lid].rects])                    # the net itself as it is meshed, and everything drawn
        q, i = GridIndex(others).query_pairs(np.column_stack([u[:, 0] - pad[0], u[:, 1] - pad[1], u[:, 2] + pad[0], u[:, 3] + pad[1]]), pad=0.0)
        own = i >= len(u)
        own |= net[np.where(own, 0, i)] == net[q]                            # another net of the same mesh counts as it is drawn, like any other
        q, i = q[own], i[own]
        a, b, up = u[q], others[i], upright[q]
        lo, hi = np.where(up, 0, 1), np.where(up, 2, 3)
        row = np.arange(len(q))
        beside = np.minimum(a[row, 5 - hi], b[row, 5 - hi]) - np.maximum(a[row, 1 - lo], b[row, 1 - lo]) >= 0.5 * length[q]
        for side, gap in enumerate((a[row, lo] - b[row, hi], b[row, lo] - a[row, hi])):
            k = np.nonzero(beside & (gap > -1e-4))[0]
            np.minimum.at(space[side], q[k], np.maximum(gap[k], 0.0))
            space[side][space[side] < 1e-3] = 0.0
    return layer.wire_resistance(width, space)


def _overlapping(boxes, rects, owner, mine):
    """``{rect: the boxes that overlap it}``; only boxes with the ``owner`` that the rectangle has (``mine``), or with none (-1)."""
    if not len(boxes) or not len(rects):
        return {}
    q, i = GridIndex(boxes).query_pairs(rects)
    b, r = boxes[i], rects[q]
    hit = (b[:, 0] < r[:, 2]) & (b[:, 2] > r[:, 0]) & (b[:, 1] < r[:, 3]) & (b[:, 3] > r[:, 1]) & ((owner[i] < 0) | (owner[i] == mine[q]))
    q, i = q[hit], i[hit]
    order = np.lexsort((i, q))
    q, i = q[order], i[order]
    at = np.nonzero(np.diff(q))[0] + 1
    return dict(zip(q[np.concatenate([[0], at])].tolist(), np.split(boxes[i], at))) if len(q) else {}


class RNetwork(object):
    """Mesh + conductance graph for a set of target rectangles."""

    def __init__(self, ix, target, accuracy='coarse', terminals_boxes=None, via_gap=None,
                 freq_hz=None, cancelled=None, report=None, nets=None):
        """``target`` may be the metal of many nets: ``nets`` then is the number of the net of every component of the index, and a terminal box
        ``(layer, box, number of its net)``. The mesh of each is the one it has alone."""
        t0 = time.time()
        self.ix = ix
        self.target = np.asarray(target, dtype=np.int64)
        if accuracy not in ACCURACY or accuracy == 'quick' and len(self.target) < LARGE:
            accuracy = 'coarse'
        self.spec, self.accuracy = dict(ACCURACY[accuracy]), accuracy
        R, rl = ix.R, ix.r_layer
        layers = ix.layers
        tl = rl[self.target]
        self.cond_layers = sorted(set(int(l) for l in tl if layers[l].is_conductor))
        self.cut_layers = sorted(set(int(l) for l in tl if layers[l].is_cut))
        terminals_boxes = terminals_boxes or []
        # ---------------------------------------------------------- unions
        self.unions, self.union_net = {}, {}
        for lid in self.cond_layers:
            ids = self.target[tl == lid]
            rr = R[ids].copy()
            g = getattr(ix, 'r_grow', None)
            if g is not None:
                rr[:, 0] -= g[ids, 0]
                rr[:, 2] += g[ids, 1]
            # snap near-equal coordinates (< 0.1 nm apart) together: slab edges computed for the two
            # stepped (slanted) sides of a shape can differ in the last digits, and the sliver or
            # missing interface between them would cut the mesh apart
            rr = _snap(rr, 1e-4)
            u = geom.union(rr)
            # drop numerical slivers (stepped slanted edges can leave nm-thin slabs)
            keep = (u[:, 2] - u[:, 0] > 1e-5) & (u[:, 3] - u[:, 1] > 1e-5)
            self.unions[lid] = u = u[keep]
            self.union_net[lid] = np.zeros(len(u), dtype=np.int64)
            if nets is not None:
                at = 0.5 * (u[:, :2] + u[:, 2:])
                q, i = GridIndex(R[ids]).query_pairs(np.concatenate([at, at], axis=1), pad=1e-4)
                self.union_net[lid][q] = nets[ix.comp[ids[i]]]
        # ---------------------------------------------------------- via groups
        groups = []
        for lid in self.cut_layers:
            layer = layers[lid]
            ids = self.target[tl == lid]
            rr = R[ids]
            size = np.maximum(rr[:, 2] - rr[:, 0], rr[:, 3] - rr[:, 1])
            gap = via_gap if via_gap is not None else float(np.median(size)) * 1.6 + 1e-6
            a, b = close_pairs(rr, gap)
            same = ix.comp[ids[a]] == ix.comp[ids[b]]                  # never across two nets
            lab = components(len(rr), a[same], b[same])
            order = np.argsort(lab, kind='mergesort')
            sorted_ = ids[order]
            at = np.concatenate([[0], np.nonzero(np.diff(lab[order]))[0] + 1]) if len(ids) else np.zeros(0, dtype=np.int64)
            box = R[sorted_]
            outer = np.column_stack([f.reduceat(box[:, c], at) for f, c in ((np.minimum, 0), (np.minimum, 1), (np.maximum, 2), (np.maximum, 3))]).tolist() \
                if len(at) else []
            r_cut = float(layer.r_cut or 0.0)
            for a, b, bbox in zip(at.tolist(), at[1:].tolist() + [len(ids)], outer):
                groups.append({'layer': lid, 'rects': sorted_[a:b], 'n': b - a, 'bbox': bbox, 'cutBoxes': box[a:b], 'rCut': r_cut})
        self.groups = groups
        # ------------------------------------------------- breakpoints/cells
        cells = []  # arrays per union rect
        self.rect_cells = {}
        node = 0
        ex, ey = [], []  # not used directly
        self.cell_x0, self.cell_x1, self.cell_y0, self.cell_y1 = [], [], [], []
        self.cell_layer, self.cell_g, self.cell_rect = [], [], []
        edges_i, edges_j, edges_g, edges_kind = [], [], [], []
        layer_groups = {}
        for gi, grp in enumerate(groups):
            for end in layers[grp['layer']].lower + layers[grp['layer']].upper:
                if end in ix.layer_id:
                    layer_groups.setdefault(ix.layer_id[end], []).append(gi)
        skin = self._skin_factor if freq_hz else None
        self.freq_hz = freq_hz
        slabs, ready = float(sum(len(self.unions[lid]) for lid in self.cond_layers)) or 1.0, 0
        for lid in self.cond_layers:
            u = self.unions[lid]
            if report is not None:                      # how much of the mesh is there, 0 .. 1
                report(ready / slabs)
            ready += len(u)
            layer = layers[lid]
            t = layer.thickness
            by_bot, by_top = {}, {}
            for k in range(len(u)):
                by_bot.setdefault(round(u[k, 1], 6), []).append(k)
                by_top.setdefault(round(u[k, 3], 6), []).append(k)
            mine = layer_groups.get(lid, [])
            gboxes = np.array([groups[g]['bbox'] for g in mine]).reshape(-1, 4)
            gnet = nets[ix.comp[[groups[g]['rects'][0] for g in mine]]] if nets is not None and mine else np.full(len(mine), -1)
            tboxes = np.array([b[1] for b in terminals_boxes if b[0] == lid or b[0] is None]).reshape(-1, 4)
            tnet = np.array([b[2] if len(b) > 2 else -1 for b in terminals_boxes if b[0] == lid or b[0] is None], dtype=np.int64)
            near = [_overlapping(boxes, u, of, self.union_net[lid]) for boxes, of in ((gboxes, gnet), (tboxes, tnet))]
            breaks = {}
            for k in range(len(u)):
                x0, y0, x1, y1 = u[k]
                w, h = x1 - x0, y1 - y0
                xb = [x0, x1]
                yb = [y0, y1]
                for other in by_bot.get(round(y1, 6), []) + by_top.get(round(y0, 6), []):
                    for v in (u[other, 0], u[other, 2]):
                        if x0 < v < x1:
                            xb.append(v)
                for found in near:
                    if k in found:
                        v = found[k][:, [0, 2]].ravel()
                        xb.extend(set(v[(v > x0) & (v < x1)].tolist()))
                        v = found[k][:, [1, 3]].ravel()
                        yb.extend(set(v[(v > y0) & (v < y1)].tolist()))
                if max(w, h) / max(min(w, h), 1e-9) < 3.0:
                    n2 = self.spec['minCells2D']
                    xb.extend(x0 + w * i / n2 for i in range(1, n2))
                    yb.extend(y0 + h * i / n2 for i in range(1, n2))
                else:
                    nt = self.spec['transverse']
                    if w >= h:
                        yb.extend(y0 + h * i / nt for i in range(1, nt))
                    else:
                        xb.extend(x0 + w * i / nt for i in range(1, nt))
                xs = _graded(xb, x0, x1, h, self.spec)
                ys = _graded(yb, y0, y1, w, self.spec)
                breaks[k] = [xs, ys]
            # Conforming x-breaks across horizontal interfaces: a long cell must not
            # touch several short cells of its neighbour (that would short the
            # neighbour along the interface).
            pairs = []
            for yk, lows in by_top.items():
                for a in lows:
                    for b in by_bot.get(yk, []):
                        if min(u[a, 2], u[b, 2]) - max(u[a, 0], u[b, 0]) > 1e-9:
                            pairs.append((a, b))
            for _ in range(3):
                changed = False
                for a, b in pairs + [(q, p) for p, q in pairs]:
                    xa, xbk = breaks[a][0], breaks[b][0]
                    lo, hi = max(xa[0], xbk[0]), min(xa[-1], xbk[-1])
                    add = xbk[(xbk > lo + 1e-6) & (xbk < hi - 1e-6)]
                    if not len(add):
                        continue
                    # imported breakpoints closer than half the thinner height to an
                    # existing one add nothing to conformity at that scale: skip them
                    dmin = 0.2 * min(u[a, 3] - u[a, 1], u[b, 3] - u[b, 1])
                    pos = np.searchsorted(xa, add)
                    left = np.abs(add - xa[np.clip(pos - 1, 0, len(xa) - 1)])
                    right = np.abs(xa[np.clip(pos, 0, len(xa) - 1)] - add)
                    add = add[np.minimum(left, right) > max(dmin, 1e-6)]
                    if not len(add):
                        continue
                    add = np.sort(add)
                    keep = np.ones(len(add), dtype=bool)
                    last = -np.inf
                    for i, v in enumerate(add):
                        if v - last < dmin:
                            keep[i] = False
                        else:
                            last = v
                    add = add[keep]
                    if len(add):
                        breaks[a][0] = np.union1d(xa, add)
                        changed = True
                if not changed:
                    break
            sheet = _wires(ix, layer, lid, u, self.union_net[lid])
            for k in range(len(u)):
                x0, y0, x1, y1 = u[k]
                w, h = x1 - x0, y1 - y0
                xs, ys = breaks[k]
                nx, ny = len(xs) - 1, len(ys) - 1
                ids = node + np.arange(nx * ny).reshape(ny, nx)
                node += nx * ny
                cx0, cy0 = np.meshgrid(xs[:-1], ys[:-1])
                cx1, cy1 = np.meshgrid(xs[1:], ys[1:])
                rs = float(sheet[k])
                if not rs > 0:
                    raise ProbeError('RCP-E1101', 'layer %s has no sheet resistance' % layer.name)
                if skin is not None:
                    rs = rs * skin(layer, min(w, h))
                gs = 1.0 / rs
                self.cell_x0.append(cx0.ravel()); self.cell_x1.append(cx1.ravel())
                self.cell_y0.append(cy0.ravel()); self.cell_y1.append(cy1.ravel())
                self.cell_layer.append(np.full(nx * ny, lid, dtype=np.int64))
                self.cell_g.append(np.full(nx * ny, gs))
                self.cell_rect.append(np.full(nx * ny, k, dtype=np.int64))
                self.rect_cells[(lid, k)] = (ids, xs, ys, gs)
                dx = np.diff(xs)
                dy = np.diff(ys)
                if nx > 1:
                    gx = gs * dy[:, None] / (0.5 * (dx[:-1] + dx[1:]))[None, :]
                    edges_i.append(ids[:, :-1].ravel()); edges_j.append(ids[:, 1:].ravel())
                    edges_g.append(gx.ravel())
                    edges_kind.append(np.full(gx.size, lid, dtype=np.int64))
                if ny > 1:
                    gy = gs * dx[None, :] / (0.5 * (dy[:-1] + dy[1:]))[:, None]
                    edges_i.append(ids[:-1, :].ravel()); edges_j.append(ids[1:, :].ravel())
                    edges_g.append(gy.ravel())
                    edges_kind.append(np.full(gy.size, lid, dtype=np.int64))
            # vertical adjacency between union rects of this layer
            for yk, lows in by_top.items():
                highs = by_bot.get(yk, [])
                if not highs:
                    continue
                for a in lows:
                    ida, xa, ya, ga = self.rect_cells[(lid, a)]
                    for b in highs:
                        idb, xb_, yb_, gb = self.rect_cells[(lid, b)]
                        lo, hi = max(xa[0], xb_[0]), min(xa[-1], xb_[-1])
                        if hi - lo <= 1e-9:
                            continue
                        ov = (np.minimum(xa[1:, None], xb_[None, 1:]) - np.maximum(xa[:-1, None], xb_[None, :-1]))
                        ia, ib = np.nonzero(ov > 1e-9)
                        da, db = ya[-1] - ya[-2], yb_[1] - yb_[0]
                        # series of two half cells with their own sheet conductances
                        gpair = ov[ia, ib] / (0.5 * da / ga + 0.5 * db / gb)
                        edges_i.append(ida[-1, ia]); edges_j.append(idb[0, ib])
                        edges_g.append(gpair)
                        edges_kind.append(np.full(len(ia), lid, dtype=np.int64))
        self.n_cells = node
        cat = lambda v, dt=float: np.concatenate(v) if v else np.zeros(0, dtype=dt)
        self.cx0, self.cx1 = cat(self.cell_x0), cat(self.cell_x1)
        self.cy0, self.cy1 = cat(self.cell_y0), cat(self.cell_y1)
        self.clayer = cat(self.cell_layer, np.int64)
        self.cg = cat(self.cell_g)
        self.crect = cat(self.cell_rect, np.int64)
        # ------------------------------------------------- via group edges
        self.group_node = np.full(len(groups), -1, dtype=np.int64)
        self.group_sides = []
        cell_grids = {}
        for lid in self.cond_layers:
            m = np.nonzero(self.clayer == lid)[0]
            cell_grids[lid] = (m, GridIndex(np.stack([self.cx0[m], self.cy0[m], self.cx1[m], self.cy1[m]], axis=1)))
        landings = [[None, None] for _ in groups]
        for lid in self.cut_layers:
            mine = [gi for gi, grp in enumerate(groups) if grp['layer'] == lid]
            cuts = np.concatenate([groups[gi]['cutBoxes'] for gi in mine])
            owner = np.repeat(mine, [groups[gi]['n'] for gi in mine])
            for side, ends in enumerate((layers[lid].lower, layers[lid].upper)):
                self._land(landings, side, cuts, owner, [cell_grids[ix.layer_id[n]] for n in ends if ix.layer_id.get(n) in cell_grids])
        for gi, grp in enumerate(groups):
            sides = landings[gi]
            self.group_sides.append(sides)
            if (sides[0] is None and sides[1] is None) or grp['rCut'] <= 0:
                continue
            lands = layers[grp['layer']]
            if lands.r_on and sides[0] is not None:
                grp['rCut'] = float(lands.cut_resistance(layers[int(self.clayer[sides[0][0][0]])].name) or grp['rCut'])
            gv = grp['n'] / grp['rCut']
            vnode = node
            node += 1
            self.group_node[gi] = vnode
            dangling = sides[0] is None or sides[1] is None
            grp['dangling'] = dangling   # lands on geometry outside the selection (device pin)
            for side in sides:
                if side is None:
                    continue
                uc, asum = side
                # full via conductance when only one side is in the selection
                gsplit = (1.0 if dangling else 2.0) * gv * asum / asum.sum()
                edges_i.append(uc); edges_j.append(np.full(len(uc), vnode, dtype=np.int64))
                edges_g.append(gsplit)
                edges_kind.append(np.full(len(uc), -1 - gi, dtype=np.int64))
        self.n_nodes = node
        self.ei = cat(edges_i, np.int64)
        self.ej = cat(edges_j, np.int64)
        self.eg = cat(edges_g)
        self.ekind = cat(edges_kind, np.int64)
        self.build_seconds = time.time() - t0

    def _land(self, landings, side, cuts, owner, grids):
        """The cells every group of cuts lands on and the area on each: ``landings[group][side] = (cells, areas)``."""
        where, area = [], []
        for m, grid in grids:
            q, c = grid.query_pairs(cuts, pad=0.0)
            b, c = cuts[q], m[c]
            dx = np.minimum(b[:, 2], self.cx1[c]) - np.maximum(b[:, 0], self.cx0[c])
            dy = np.minimum(b[:, 3], self.cy1[c]) - np.maximum(b[:, 1], self.cy0[c])
            ar = np.clip(dx, 0, None) * np.clip(dy, 0, None)
            ok = ar > 0
            where.append(owner[q[ok]] * self.n_cells + c[ok])
            area.append(ar[ok])
        if not where:
            return
        code, inv = np.unique(np.concatenate(where), return_inverse=True)
        area = np.bincount(np.ravel(inv), weights=np.concatenate(area), minlength=len(code))
        group, cell = code // self.n_cells, code % self.n_cells
        start = np.nonzero(np.concatenate([[True], group[1:] != group[:-1]]))[0] if len(code) else []
        for a, b in zip(start, np.append(start[1:], len(code)) if len(code) else []):
            landings[int(group[a])][side] = (cell[a:b], area[a:b])

    @staticmethod
    def _skin_factor_static(rs, t, width, freq):
        rho = rs * t * 1e-6  # ohm*m
        delta = math.sqrt(rho / (math.pi * freq * MU0)) * 1e6  # um
        full = width * t
        inner = max(width - 2 * delta, 0.0) * max(t - 2 * delta, 0.0)
        eff = full - inner
        return full / eff if eff > 0 else 1.0

    def _skin_factor(self, layer, width):
        rs = layer.sheet_resistance(width)
        return self._skin_factor_static(rs, layer.thickness, width, self.freq_hz)

    def cell_nets(self):
        """The number of the net every cell belongs to."""
        out = np.zeros(self.n_cells, dtype=np.int64)
        for lid in self.cond_layers:
            m = self.clayer == lid
            out[m] = self.union_net[lid][self.crect[m]]
        return out

    # ------------------------------------------------------------ terminals
    def cells_in_box(self, lid, box):
        m = self.clayer == lid if lid is not None else np.ones(self.n_cells, dtype=bool)
        x0, y0, x1, y1 = box
        if x1 - x0 < 1e-9 and y1 - y0 < 1e-9:
            inside = m & (self.cx0 <= x0 + 1e-9) & (self.cx1 >= x0 - 1e-9) & (self.cy0 <= y0 + 1e-9) & (self.cy1 >= y0 - 1e-9)
            return np.nonzero(inside)[0]
        ov = (np.minimum(self.cx1, x1) - np.maximum(self.cx0, x0) > 1e-9) & \
             (np.minimum(self.cy1, y1) - np.maximum(self.cy0, y0) > 1e-9)
        return np.nonzero(m & ov)[0]

    def nearest_cell(self, lid, x, y):
        m = np.nonzero(self.clayer == lid)[0] if lid is not None else np.arange(self.n_cells)
        if not len(m):
            return None, None
        dx = np.maximum(np.maximum(self.cx0[m] - x, x - self.cx1[m]), 0)
        dy = np.maximum(np.maximum(self.cy0[m] - y, y - self.cy1[m]), 0)
        d = np.hypot(dx, dy)
        k = int(np.argmin(d))
        return int(m[k]), float(d[k])


# ====================================================================== terminals
def _target_layer_rects(ix, target, lid):
    ids = target[ix.r_layer[target] == lid]
    return ids, ix.R[ids]


def resolve_terminal(ix, target, spec):
    """Terminal spec -> geometric description before meshing.

    Returns dict(kind, label, items=[(lid, box)], group_rects=array|None, mode).
    """
    if isinstance(spec, str):
        spec = {'pin': spec}
    if not isinstance(spec, dict):
        raise ProbeError('RCP-E4001', 'terminal must be an object, got %r' % (spec,))
    tset = set(int(c) for c in np.unique(ix.comp[target]))
    if 'pin' in spec:
        name = str(spec['pin'])
        want_path = spec.get('hierPath')
        found = []
        for c in tset:
            for p in ix.pins_by_comp.get(c, []):
                if p['name'] != name:
                    continue
                path = p.get('hierPath') or ''
                if want_path is not None and path != want_path:
                    continue
                found.append((path.count('/'), p))
        # same-named pins of sub-cells are different terminals: keep the shallowest level
        if found:
            top = min(d for d, _ in found)
            found = [p for d, p in found if d == top]
        items = []
        for p in found:
            lid = ix.layer_id.get(p['layer'])
            items.append((lid, p['bbox'], 'point' if p['bbox'][2] - p['bbox'][0] < 1e-9 else 'box'))
        if not items:
            raise ProbeError('RCP-E2002', 'pin %s is not on the selected conductor' % name)
        return {'kind': 'pin', 'label': name, 'items': items}
    if 'shape' in spec:
        idx = int(spec['shape'])
        rid = target[ix.r_shape[target] == idx]
        if not len(rid):
            raise ProbeError('RCP-E2002', 'shape %d is not part of the selected conductor' % idx)
        lid = int(ix.r_layer[rid[0]])
        if ix.layers[lid].is_cut:
            return {'kind': 'via', 'label': 'shape %d' % idx, 'items': [], 'cut_rects': rid}
        return {'kind': 'shape', 'label': 'shape %d' % idx,
                'items': [(lid, list(ix.R[r]), 'box') for r in rid]}
    if 'point' in spec:
        x, y = [float(v) for v in spec['point'][:2]]
        lname = spec.get('layer')
        if lname:
            lay = ix.tech.layer(lname)
            if lay is None or lay.name not in ix.layer_id:
                raise ProbeError('RCP-E2002', 'unknown layer %s' % lname)
            lids = [ix.layer_id[lay.name]]
        else:
            lids = sorted(set(int(l) for l in ix.r_layer[target] if ix.layers[l].is_conductor),
                          key=lambda l: ix.layers[l].zb)
        tol = float(spec.get('tolerance', 0.5))
        best = None
        for lid in lids:
            ids, rr = _target_layer_rects(ix, target, lid)
            if not len(rr):
                continue
            dx = np.maximum(np.maximum(rr[:, 0] - x, x - rr[:, 2]), 0)
            dy = np.maximum(np.maximum(rr[:, 1] - y, y - rr[:, 3]), 0)
            d = float(np.hypot(dx, dy).min())
            if d <= 1e-9:
                best = (lid, 0.0)
                break
            if d <= tol and (best is None or d < best[1]):
                best = (lid, d)
        if best is None:
            raise ProbeError('RCP-E2002', 'point (%.3f, %.3f) is not on the selected conductor' % (x, y))
        return {'kind': 'point', 'label': spec.get('label') or '(%.3f, %.3f)' % (x, y),
                'items': [(best[0], [x, y, x, y], 'point')], 'snap': best[1]}
    if 'device' in spec:
        return _device_terminal(ix, target, spec)
    if 'box' in spec:
        box = [float(v) for v in spec['box'][:4]]
        lname = spec.get('layer')
        lid = None
        if lname:
            lay = ix.tech.layer(lname)
            lid = ix.layer_id.get(lay.name) if lay else None
        return {'kind': 'box', 'label': spec.get('label') or 'box', 'items': [(lid, box, 'box')]}
    raise ProbeError('RCP-E4001', 'terminal needs one of pin / shape / point / box')


def _device_terminal(ix, target, spec):
    """Where the selection meets a device interior (ideal/black-box instance).

    ``device`` is an instance hierPath or an (x, y) point inside the device. The
    terminal is every selection cell overlapping the device's own geometry of the
    same net, plus every selection via that lands on it.
    """
    dev = spec['device']
    roots = getattr(ix, 'ideal_roots', None) or ()
    if isinstance(dev, (list, tuple)):
        bboxes, inside = {}, set(roots)
        for inst in ix.layout.instances:
            p = inst.get('hierPath')
            if p in inside:
                bb = inst.get('worldBBox') or inst.get('bbox') or {}
                if bb.get('min') and bb.get('max'):
                    bboxes[p] = list(bb['min'][:2]) + list(bb['max'][:2])
        x, y = float(dev[0]), float(dev[1])
        tol = float(spec.get('tolerance', 0.05))
        cands = [(abs((b[2] - b[0]) * (b[3] - b[1])), p) for p, b in bboxes.items()
                 if b[0] - tol <= x <= b[2] + tol and b[1] - tol <= y <= b[3] + tol]
        if not cands:
            raise ProbeError('RCP-E2002', 'no ideal device instance at (%.3f, %.3f)' % (x, y))
        root = min(cands)[1]
    else:
        root = str(dev)
        if root not in roots:
            raise ProbeError('RCP-E2002', 'instance %s is not an ideal device' % root)
    comps = np.unique(ix.comp[target])
    own = np.sort(ix.comp_rects(comps, include_ideal=True))
    own = own[ix.r_ideal[own]]
    mine = own[ix.layout.below(root)[ix.r_shape[own]]]
    if not len(mine):
        raise ProbeError('RCP-E2002', 'device %s has no geometry on the selected net' % root)
    items = [(lid, box, 'box') for lid, box in zip(ix.r_layer[mine].tolist(), ix.R[mine].tolist()) if ix.layers[lid].is_conductor]
    return {'kind': 'device', 'label': spec.get('label') or root, 'items': items,
            'device_boxes': ix.R[mine], 'device_root': root}


def _point_cells(net, lid, x, y):
    """Cells forming a cross-section 'cut line' through the point (equipotential node)."""
    inside = net.cells_in_box(lid, [x, y, x, y])
    if not len(inside):
        c, d = net.nearest_cell(lid, x, y)
        if c is None:
            return inside
        inside = np.array([c])
    c = int(inside[0])
    k = int(net.crect[c])
    ids, xs, ys, _ = net.rect_cells[(int(net.clayer[c]), k)]
    w, h = xs[-1] - xs[0], ys[-1] - ys[0]
    ratio = max(w, h) / max(min(w, h), 1e-9)
    j, i = np.argwhere(ids == c)[0]
    if ratio < 2.0:
        return np.array([c])
    if w >= h:
        return ids[:, i].ravel()   # column across a horizontal wire
    return ids[j, :].ravel()       # row across a vertical wire


def _terminal_breaks(ix, target, term, spec):
    out = []
    for lid, box, mode in term['items']:
        if mode == 'point':
            x, y = box[0], box[1]
            # local width around the point, for a small but finite node cell
            ids, rr = _target_layer_rects(ix, target, lid)
            inside = (rr[:, 0] <= x + 1e-9) & (rr[:, 2] >= x - 1e-9) & (rr[:, 1] <= y + 1e-9) & (rr[:, 3] >= y - 1e-9)
            if inside.any():
                r = rr[np.nonzero(inside)[0][0]]
                wmin = min(r[2] - r[0], r[3] - r[1])
            else:
                wmin = 0.1
            hh = max(0.005, spec['pointHalf'] * wmin)
            out.append((lid, [x - hh, y - hh, x + hh, y + hh]))
        else:
            x0, y0, x1, y1 = box
            eps = 1e-3
            if x1 - x0 < 1e-9:
                x0, x1 = x0 - eps, x1 + eps
            if y1 - y0 < 1e-9:
                y0, y1 = y0 - eps, y1 + eps
            out.append((lid, [x0, y0, x1, y1]))
    return out


def _terminal_nodes(net, term):
    nodes = []
    if term['kind'] == 'via':
        gset = set(int(r) for r in term['cut_rects'])
        for gi, grp in enumerate(net.groups):
            if gset.intersection(int(r) for r in grp['rects']) and net.group_node[gi] >= 0:
                nodes.append(np.array([net.group_node[gi]]))
    if term['kind'] == 'device':
        db = term['device_boxes']
        for gi, grp in enumerate(net.groups):
            if net.group_node[gi] < 0 or not grp.get('dangling'):
                continue
            cb = grp['cutBoxes']
            ov = (np.minimum(cb[:, None, 2], db[None, :, 2]) - np.maximum(cb[:, None, 0], db[None, :, 0]) > 1e-9) & \
                 (np.minimum(cb[:, None, 3], db[None, :, 3]) - np.maximum(cb[:, None, 1], db[None, :, 1]) > 1e-9)
            if ov.any():
                nodes.append(np.array([net.group_node[gi]]))
    for lid, box, mode in term['items']:
        if mode == 'point':
            nodes.append(_point_cells(net, lid, box[0], box[1]))
        else:
            x0, y0, x1, y1 = box
            eps = 1e-3
            if x1 - x0 < 1e-9:
                x0, x1 = x0 - eps, x1 + eps
            if y1 - y0 < 1e-9:
                y0, y1 = y0 - eps, y1 + eps
            nodes.append(net.cells_in_box(lid, [x0, y0, x1, y1]))
    nodes = np.unique(np.concatenate(nodes)) if nodes else np.zeros(0, dtype=np.int64)
    return nodes


# ====================================================================== analysis
def _attribute(net, pot, ix):
    """Power split per edge kind (layer / via group) and per cell, for 1 A."""
    dv = pot[net.ei] - pot[net.ej]
    ok = np.isfinite(dv)
    p = np.where(ok, net.eg * dv * dv, 0.0)
    cur = np.where(ok, net.eg * dv, 0.0)
    cell_p = np.zeros(net.n_nodes)
    np.add.at(cell_p, net.ei, 0.5 * p)
    np.add.at(cell_p, net.ej, 0.5 * p)
    by_layer = {}
    by_group = {}
    for kind in np.unique(net.ekind):
        s = float(p[net.ekind == kind].sum())
        if kind >= 0:
            by_layer[ix.layers[int(kind)].name] = by_layer.get(ix.layers[int(kind)].name, 0.0) + s
        else:
            by_group[int(-1 - kind)] = s
    return p, cur, cell_p, by_layer, by_group


def _cell_shapes(net, ix):
    """Source shape index for every mesh cell (shape containing the cell centre)."""
    out = np.full(net.n_cells, -1, dtype=np.int64)
    cx = 0.5 * (net.cx0 + net.cx1)
    cy = 0.5 * (net.cy0 + net.cy1)
    for lid in net.cond_layers:
        m = np.nonzero(net.clayer == lid)[0]
        ids = net.target[ix.r_layer[net.target] == lid]
        grid = GridIndex(ix.R[ids])
        q, k = grid.query_pairs(np.stack([cx[m], cy[m], cx[m], cy[m]], axis=1), pad=1e-9)
        if len(q):
            # first hit per query
            order = np.argsort(q, kind='mergesort')
            q, k = q[order], k[order]
            first = np.ones(len(q), dtype=bool)
            first[1:] = q[1:] != q[:-1]
            out[m[q[first]]] = ix.r_shape[ids[k[first]]]
    return out
