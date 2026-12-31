"""Uniform-grid spatial index for rectangle sets and a numpy union-find."""
from __future__ import division

import numpy as np

try:  # optional acceleration
    from scipy.sparse import coo_matrix as _coo
    from scipy.sparse.csgraph import connected_components as _cc
except Exception:  # pragma: no cover - numpy-only path
    _coo = None
    _cc = None

_BIG_CELLS = 4096
MOST = 5000000                # candidate pairs worked on at once (about 100 bytes each)


def _expand(c0x, c0y, c1x, c1y):
    """Expand cell ranges into (item, cx, cy) triples."""
    nx = c1x - c0x + 1
    ny = c1y - c0y + 1
    cnt = nx * ny
    total = int(cnt.sum())
    item = np.repeat(np.arange(len(cnt)), cnt)
    k = np.arange(total) - np.repeat(np.cumsum(cnt) - cnt, cnt)
    nyr = np.repeat(ny, cnt)
    cx = np.repeat(c0x, cnt) + k // nyr
    cy = np.repeat(c0y, cnt) + k % nyr
    return item, cx, cy


class GridIndex(object):
    """Static grid over rectangles; queries return candidate indices (bbox overlap
    with a tolerance) that callers filter exactly."""

    def __init__(self, rects, cell=None):
        self.rects = np.asarray(rects, dtype=float).reshape(-1, 4)
        n = len(self.rects)
        self.n = n
        if n == 0:
            self.cell = 1.0
            self.keys = np.zeros(0, dtype=np.int64)
            self.starts = np.zeros(1, dtype=np.int64)
            self.items = np.zeros(0, dtype=np.int64)
            self.big = np.zeros(0, dtype=np.int64)
            self.ox = self.oy = 0.0
            return
        r = self.rects
        if cell is None:
            # cell from the typical *small* dimension (long thin fingers must not
            # make the cells huge) and from the mean density, whichever is larger
            small = np.minimum(r[:, 2] - r[:, 0], r[:, 3] - r[:, 1])
            ext = max(r[:, 2].max() - r[:, 0].min(), r[:, 3].max() - r[:, 1].min(), 1e-3)
            density = ext / max(1.0, np.sqrt(n))
            cell = max(float(np.median(small)) * 4.0, density * 0.5, 1e-3)
        self.cell = float(cell)
        self.ox, self.oy = float(r[:, 0].min()), float(r[:, 1].min())
        c0x, c0y, c1x, c1y = self._cells(r)
        ncell = (c1x - c0x + 1) * (c1y - c0y + 1)
        bigmask = ncell > _BIG_CELLS
        self.big = np.nonzero(bigmask)[0]
        small = np.nonzero(~bigmask)[0]
        item, cx, cy = _expand(c0x[small], c0y[small], c1x[small], c1y[small])
        item = small[item]
        key = cx.astype(np.int64) * 2000003 + cy.astype(np.int64)
        order = np.argsort(key, kind='mergesort')
        key, item = key[order], item[order]
        uniq, start = np.unique(key, return_index=True)
        self.keys = uniq
        self.starts = np.append(start, len(key)).astype(np.int64)
        self.items = item.astype(np.int64)
        self.cell_key = key
        self.cell_item = item

    def _cells(self, r, pad=0.0):
        c0x = np.floor((r[:, 0] - pad - self.ox) / self.cell).astype(np.int64)
        c0y = np.floor((r[:, 1] - pad - self.oy) / self.cell).astype(np.int64)
        c1x = np.floor((r[:, 2] + pad - self.ox) / self.cell).astype(np.int64)
        c1y = np.floor((r[:, 3] + pad - self.oy) / self.cell).astype(np.int64)
        return c0x, c0y, c1x, c1y

    def query_pairs(self, boxes, pad=1e-6):
        """Candidate pairs (q, i) for query boxes. Large queries fall back to a scan."""
        boxes = np.asarray(boxes, dtype=float).reshape(-1, 4)
        if self.n == 0 or len(boxes) == 0:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        c0x, c0y, c1x, c1y = self._cells(boxes, pad)
        ncell = (c1x - c0x + 1) * (c1y - c0y + 1)
        q_out, i_out = [], []
        heavy = np.nonzero(ncell > max(_BIG_CELLS, len(self.keys)))[0]
        light = np.nonzero(ncell <= max(_BIG_CELLS, len(self.keys)))[0]
        if len(boxes) > 1 and int(ncell[light].sum()) + len(heavy) * self.n + len(boxes) * len(self.big) > MOST:
            return self._in_halves(boxes, pad)
        if len(light):
            qi, cx, cy = _expand(c0x[light], c0y[light], c1x[light], c1y[light])
            qi = light[qi]
            key = cx * 2000003 + cy
            pos = np.searchsorted(self.keys, key)
            pos = np.minimum(pos, len(self.keys) - 1)
            hit = self.keys[pos] == key
            qi, pos = qi[hit], pos[hit]
            cnt = self.starts[pos + 1] - self.starts[pos]
            total = int(cnt.sum())
            if total > MOST and len(boxes) > 1:
                return self._in_halves(boxes, pad)
            if total:
                rep_q = np.repeat(qi, cnt)
                k = np.arange(total) - np.repeat(np.cumsum(cnt) - cnt, cnt)
                rep_i = self.items[np.repeat(self.starts[pos], cnt) + k]
                q_out.append(rep_q)
                i_out.append(rep_i)
        for q in heavy:
            q_out.append(np.full(self.n, q, dtype=np.int64))
            i_out.append(np.arange(self.n, dtype=np.int64))
        if len(self.big):
            q_out.append(np.repeat(np.arange(len(boxes)), len(self.big)))
            i_out.append(np.tile(self.big, len(boxes)))
        if not q_out:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        q = np.concatenate(q_out)
        i = np.concatenate(i_out)
        # most candidates share a cell and nothing else: those go first, one direction after the other
        for lo, hi in ((0, 2), (1, 3)):
            ok = np.minimum(boxes[q, hi], self.rects[i, hi]) - np.maximum(boxes[q, lo], self.rects[i, lo]) >= -pad
            q, i = q[ok], i[ok]
        code = unique_sorted(q.astype(np.int64) * (self.n + 1) + i)          # met in several cells
        return code // (self.n + 1), code % (self.n + 1)

    def _in_halves(self, boxes, pad):
        """One part after the other: candidates are many times as many as pairs, and all of them at once may not fit."""
        half = len(boxes) // 2
        (a, i), (b, j) = self.query_pairs(boxes[:half], pad), self.query_pairs(boxes[half:], pad)
        return np.concatenate([a, b + half]), np.concatenate([i, j])

    def query(self, box, pad=1e-6):
        q, i = self.query_pairs(np.asarray(box, dtype=float).reshape(1, 4), pad)
        return i

    def self_pairs(self, pad=1e-6):
        """Candidate pairs (i < j) of indexed rectangles sharing a grid cell."""
        if self.n < 2:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        key, item = self.cell_key, self.cell_item
        out_i, out_j = [], []
        if len(key) > 1:
            gstart = self.starts[:-1]
            gsize = np.diff(self.starts)
            pos_in_group = np.arange(len(key)) - np.repeat(gstart, gsize)
            cnt = np.repeat(gsize, gsize) - 1 - pos_in_group      # partners after me in my cell
            total = int(cnt.sum())
            if total:
                first = np.repeat(np.arange(len(key)), cnt)
                step = np.arange(total) - np.repeat(np.cumsum(cnt) - cnt, cnt) + 1
                out_i.append(item[first])
                out_j.append(item[first + step])
        if len(self.big):
            for b in self.big:
                out_i.append(np.full(self.n, b, dtype=np.int64))
                out_j.append(np.arange(self.n, dtype=np.int64))
        if not out_i:
            return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int64)
        i = np.concatenate(out_i)
        j = np.concatenate(out_j)
        lo, hi = np.minimum(i, j), np.maximum(i, j)
        keep = lo != hi
        code = unique_sorted(lo[keep] * (self.n + 1) + hi[keep])
        lo, hi = code // (self.n + 1), code % (self.n + 1)
        a, b = self.rects[lo], self.rects[hi]
        ok = ((np.minimum(a[:, 2], b[:, 2]) - np.maximum(a[:, 0], b[:, 0]) >= -pad)
              & (np.minimum(a[:, 3], b[:, 3]) - np.maximum(a[:, 1], b[:, 1]) >= -pad))
        return lo[ok], hi[ok]


class Coverage(object):
    """Which boxes may have some of the rectangles in them: quick to ask for very many boxes, and never wrong about a no.
    ``square`` (um): squares of this size at its multiples, whatever else is there, so that what is ``full`` does not depend on
    metal far away (of twice the size, or four times, where the layout is very large)."""

    def __init__(self, rects, cells=1000, least=0.05, square=None):
        self.low = rects[:, :2].min(axis=0) if len(rects) else np.zeros(2)
        span = rects[:, 2:].max(axis=0) - self.low if len(rects) else np.zeros(2)
        self.step = max(float(span.max()) / cells, least)
        if square is not None:
            self.step = square * 2.0 ** max(np.ceil(np.log2(max(float(span.max()), square) / (square * 4000.0))), 0.0)
            self.low = np.floor(self.low / self.step) * self.step
            span = rects[:, 2:].max(axis=0) - self.low if len(rects) else span
        self.size = np.ceil(span / self.step).astype(np.int64) + 1
        grid = np.zeros(tuple(self.size + 1), dtype=np.int32)
        a, b = self._cells(rects[:, :2]), self._cells(rects[:, 2:]) + 1
        for x, y, sign in ((a[:, 0], a[:, 1], 1), (b[:, 0], b[:, 1], 1), (a[:, 0], b[:, 1], -1), (b[:, 0], a[:, 1], -1)):
            np.add.at(grid, (x, y), sign)
        full = grid.cumsum(axis=0).cumsum(axis=1)[:-1, :-1] > 0
        self.sum = np.zeros(tuple(self.size + 1), dtype=np.int32)
        self.sum[1:, 1:] = full.cumsum(axis=0).cumsum(axis=1)

    def _cells(self, points):
        return np.clip(np.floor((points - self.low) / self.step), 0, self.size - 1).astype(np.int64)

    def near(self, boxes, pad=1e-6):
        a, b = boxes[:, :2] - pad, boxes[:, 2:] + pad
        outside = (b < self.low).any(axis=1) | (a > self.low + self.size * self.step).any(axis=1)
        (x0, y0), (x1, y1) = self._cells(a).T, (self._cells(b) + 1).T
        return (self.sum[x1, y1] - self.sum[x0, y1] - self.sum[x1, y0] + self.sum[x0, y0] > 0) & ~outside

    def full(self, boxes):
        """Whether there is something in every square of a box."""
        outside = (boxes[:, :2] < self.low).any(axis=1) | (boxes[:, 2:] > self.low + self.size * self.step).any(axis=1)
        (x0, y0), (x1, y1) = self._cells(boxes[:, :2]).T, (self._cells(boxes[:, 2:]) + 1).T
        return (self.sum[x1, y1] - self.sum[x0, y1] - self.sum[x1, y0] + self.sum[x0, y0] == (x1 - x0) * (y1 - y0)) & ~outside


def close_pairs(rects, gap):
    """Pairs of small rectangles (the cuts of a via layer) with at most ``gap`` between them in x and in y."""
    size = max(float((rects[:, 2:] - rects[:, :2]).max()), 0.0) + gap if len(rects) else 1.0
    mid = 0.5 * (rects[:, :2] + rects[:, 2:])
    cell = np.floor((mid - mid.min(axis=0)) / (size * (1.0 + 1e-9))).astype(np.int64) + 1 if len(rects) else np.zeros((0, 2), dtype=np.int64)
    wide = int(cell[:, 1].max()) + 2 if len(rects) else 1
    key = cell[:, 0] * wide + cell[:, 1]
    order = np.argsort(key, kind='mergesort')
    key = key[order]
    here = np.arange(len(key))
    out_i, out_j = [], []
    for step in (0, 1, wide - 1, wide, wide + 1):              # this square of the grid and half of those around it
        a = here + 1 if step == 0 else np.searchsorted(key, key + step, side='left')
        n = np.maximum(np.searchsorted(key, key + step, side='right') - a, 0)
        i = np.repeat(here, n)
        out_i.append(order[i])
        out_j.append(order[np.repeat(a, n) + np.arange(len(i)) - np.repeat(np.cumsum(n) - n, n)])
    i, j = np.concatenate(out_i), np.concatenate(out_j)
    a, b = rects[i], rects[j]
    ok = (np.maximum(a[:, :2], b[:, :2]) - np.minimum(a[:, 2:], b[:, 2:]) <= gap).all(axis=1)
    return i[ok], j[ok]


def unique_sorted(values):
    """np.unique for 1-D int arrays via sort (some numpy builds hash slowly)."""
    v = np.sort(np.asarray(values), kind='quicksort')
    if len(v) < 2:
        return v
    keep = np.empty(len(v), dtype=bool)
    keep[0] = True
    np.not_equal(v[1:], v[:-1], out=keep[1:])
    return v[keep]


def present(values):
    """``np.unique`` of numbers from 0 to not very much."""
    return np.nonzero(np.bincount(values))[0]


def numbered(values):
    """``np.unique(values, return_inverse=True)`` of numbers from 0 to not very much."""
    there = np.bincount(values) > 0
    return np.nonzero(there)[0], (np.cumsum(there) - 1)[values]


def by_first(label):
    """Labels numbered 0, 1, ... in the order they first appear."""
    if not len(label):
        return label
    first = np.full(int(label.max()) + 1, len(label), dtype=np.int64)
    first[label[::-1]] = np.arange(len(label) - 1, -1, -1)
    used = np.nonzero(first < len(label))[0]
    rank = np.empty(len(first), dtype=np.int64)
    rank[used[np.argsort(first[used], kind='mergesort')]] = np.arange(len(used))
    return rank[label]


def components(n, i, j):
    """Connected-component labels for n nodes and undirected edges (i, j)."""
    i = np.asarray(i, dtype=np.int64)
    j = np.asarray(j, dtype=np.int64)
    if n == 0:
        return np.zeros(0, dtype=np.int64)
    if _cc is not None and len(i):
        graph = _coo((np.ones(len(i), dtype=np.int8), (i, j)), shape=(n, n))
        _, labels = _cc(graph, directed=False)
        return labels.astype(np.int64)
    label = np.full(n, -1, dtype=np.int64)
    if not len(i):
        return np.arange(n, dtype=np.int64)
    # CSR adjacency + iterative BFS (predictable O(n + m); pure numpy/python)
    a = np.concatenate([i, j])
    b = np.concatenate([j, i])
    order = np.argsort(a, kind='mergesort')
    a, b = a[order], b[order]
    start = np.searchsorted(a, np.arange(n + 1)).tolist()
    nbr = b.tolist()
    lab = [-1] * n
    cur = 0
    for s0 in range(n):
        if lab[s0] >= 0:
            continue
        lab[s0] = cur
        stack = [s0]
        while stack:
            v = stack.pop()
            for k in range(start[v], start[v + 1]):
                w = nbr[k]
                if lab[w] < 0:
                    lab[w] = cur
                    stack.append(w)
        cur += 1
    return np.asarray(lab, dtype=np.int64)
