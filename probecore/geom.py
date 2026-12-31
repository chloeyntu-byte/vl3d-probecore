"""Planar geometry on axis-aligned rectangle sets (numpy only).

Every conductor is reduced to rectangles ``[x0, y0, x1, y1]`` (um). Manhattan
polygons decompose exactly; slanted edges are approximated by horizontal slabs
whose x-interval is taken at the slab mid-line, which preserves the area of
each trapezoid exactly. The slab height follows the polygon's mean width
(2 * area / perimeter) so that a 45-degree strip is resolved by >= 4 steps.

``slab_boolean`` is the single boolean engine: union, intersection and
difference of rectangle sets, returned as non-overlapping rectangles merged
vertically (so different output rectangles never touch along a vertical edge).
"""
from __future__ import division

import math

import numpy as np

EPS = 1e-7  # um; geometry tolerance (0.1 nm)


def empty_rects():
    return np.zeros((0, 4), dtype=float)


def ring_area(ring):
    x = np.asarray([p[0] for p in ring], dtype=float)
    y = np.asarray([p[1] for p in ring], dtype=float)
    return 0.5 * float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1)))


def ring_perimeter(ring):
    a = np.asarray(ring, dtype=float)
    d = np.roll(a, -1, axis=0) - a
    return float(np.hypot(d[:, 0], d[:, 1]).sum())


def _is_rect_ring(ring):
    if len(ring) != 4:
        return False
    xs = sorted(set(round(p[0], 9) for p in ring))
    ys = sorted(set(round(p[1], 9) for p in ring))
    if len(xs) != 2 or len(ys) != 2:
        return False
    for i in range(4):
        a, b = ring[i], ring[(i + 1) % 4]
        if abs(a[0] - b[0]) > 1e-9 and abs(a[1] - b[1]) > 1e-9:
            return False
    return True


def clean_ring(points):
    ring = []
    for p in points:
        q = (float(p[0]), float(p[1]))
        if not ring or abs(ring[-1][0] - q[0]) > 1e-12 or abs(ring[-1][1] - q[1]) > 1e-12:
            ring.append(q)
    if len(ring) > 1 and abs(ring[0][0] - ring[-1][0]) < 1e-12 and abs(ring[0][1] - ring[-1][1]) < 1e-12:
        ring.pop()
    return ring


STAIR_K = 0.26  # see polygon_to_rects_ex


def polygon_to_rects(rings, min_step=0.005, max_slabs=20000):
    """Even-odd fill of ``rings`` (outer + holes) -> (k, 4) rectangles.

    Returns (rects, exact) where exact is False when slanted edges were stepped.
    """
    rects, exact, _ = polygon_to_rects_ex(rings, min_step, max_slabs)
    return rects, exact


def polygon_to_rects_ex(rings, min_step=0.005, max_slabs=20000):
    """Like polygon_to_rects, plus per-rectangle (left, right) widening for resistance.

    A stair-stepped slanted edge conducts worse than the true edge: the step
    corners are dead zones. A straight strip at 45 degrees stepped at height h
    behaves as if each stepped side were narrower by about 0.22 h (calibrated
    against the step -> 0 limit, see tests). The returned widening
    ``STAIR_K * h * |sin 2 theta|`` per stepped side (theta = edge angle) is
    applied to the resistance mesh only; areas used for capacitance are exact.
    """
    rings = [clean_ring(r) for r in rings]
    rings = [r for r in rings if len(r) >= 3]
    if not rings:
        return empty_rects(), True, np.zeros((0, 2))
    if len(rings) == 1 and _is_rect_ring(rings[0]):
        r = rings[0]
        xs = [p[0] for p in r]
        ys = [p[1] for p in r]
        return np.array([[min(xs), min(ys), max(xs), max(ys)]]), True, np.zeros((1, 2))
    xa, ya, xb, yb = [], [], [], []
    for ring in rings:
        n = len(ring)
        for i in range(n):
            p, q = ring[i], ring[(i + 1) % n]
            if abs(p[1] - q[1]) <= 1e-12:
                continue
            xa.append(p[0]); ya.append(p[1]); xb.append(q[0]); yb.append(q[1])
    if not xa:
        return empty_rects(), True, np.zeros((0, 2))
    xa, ya, xb, yb = (np.asarray(v, dtype=float) for v in (xa, ya, xb, yb))
    ylo_e, yhi_e = np.minimum(ya, yb), np.maximum(ya, yb)
    slanted_e = np.abs(xa - xb) > 1e-12
    ys = np.unique(np.concatenate([ya, yb]))
    exact = not bool(slanted_e.any())
    if exact:
        lo, hi = ys[:-1], ys[1:]
    else:
        area = abs(ring_area(rings[0])) - sum(abs(ring_area(r)) for r in rings[1:])
        perim = sum(ring_perimeter(r) for r in rings)
        width = 2.0 * area / perim if perim > 0 else min_step
        step = max(width / 4.0, min_step)
        span = ys[-1] - ys[0]
        if span / step > max_slabs:
            step = span / max_slabs
        mids0 = 0.5 * (ys[:-1] + ys[1:])
        spanning = (ylo_e[None, :] < mids0[:, None]) & (yhi_e[None, :] > mids0[:, None])
        has_slant = (spanning & slanted_e[None, :]).any(axis=1)
        counts = np.where(has_slant, np.maximum(1, np.ceil((ys[1:] - ys[:-1]) / step).astype(int)), 1)
        base = np.repeat(ys[:-1], counts)
        height = np.repeat((ys[1:] - ys[:-1]) / counts, counts)
        k = np.arange(counts.sum()) - np.repeat(np.cumsum(counts) - counts, counts)
        lo = base + k * height
        hi = lo + height
        hi[np.cumsum(counts) - 1] = ys[1:]
    mids = 0.5 * (lo + hi)
    slope = np.abs((xb - xa) / (yb - ya))
    sin2 = 2.0 * slope / (1.0 + slope * slope)          # |sin 2 theta| of each edge
    out = []
    grow = []
    chunk = max(1, int(2000000 // max(1, len(xa))))
    for s in range(0, len(mids), chunk):
        m = mids[s:s + chunk]
        span = (ylo_e[None, :] < m[:, None]) & (yhi_e[None, :] > m[:, None])
        with np.errstate(divide='ignore', invalid='ignore'):
            x = xa[None, :] + (m[:, None] - ya[None, :]) * ((xb - xa) / (yb - ya))[None, :]
        x = np.where(span, x, np.inf)
        order = np.argsort(x, axis=1, kind='mergesort')
        x = np.take_along_axis(x, order, axis=1)
        esin = sin2[order]
        cnt = span.sum(axis=1)
        maxc = int(cnt.max()) if len(cnt) else 0
        for j in range(0, maxc - 1, 2):
            rows = np.nonzero(cnt >= j + 2)[0]
            if not len(rows):
                break
            x0, x1 = x[rows, j], x[rows, j + 1]
            keep = x1 - x0 > EPS
            rows = rows[keep]
            out.append(np.stack([x0[keep], lo[s + rows], x1[keep], hi[s + rows]], axis=1))
            h = (hi[s + rows] - lo[s + rows]) * (0.0 if exact else STAIR_K)
            grow.append(np.stack([h * esin[rows, j], h * esin[rows, j + 1]], axis=1))
    if not out:
        return empty_rects(), exact, np.zeros((0, 2))
    return np.concatenate(out), exact, np.concatenate(grow)


def path_to_rings(points, width, begin_ext=0.0, end_ext=0.0, style='flush'):
    """Path centre-line -> list of polygons (one quad per segment, joints overlap).

    Manhattan joints are filled by extending each interior segment end by w/2,
    which reproduces the miter join exactly for 90-degree corners.
    """
    pts = [(float(p[0]), float(p[1])) for p in points]
    pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
    half = 0.5 * float(width)
    if len(pts) < 2 or half <= 0:
        return []
    if style == 'extended':
        begin_ext = end_ext = half
    elif style == 'round':
        begin_ext = end_ext = half  # square approximation of round caps
    polys = []
    n = len(pts)
    for i in range(n - 1):
        (x0, y0), (x1, y1) = pts[i], pts[i + 1]
        dx, dy = x1 - x0, y1 - y0
        length = math.hypot(dx, dy)
        if length <= 0:
            continue
        ux, uy = dx / length, dy / length
        e0 = begin_ext if i == 0 else half
        e1 = end_ext if i == n - 2 else half
        ax, ay = x0 - ux * e0, y0 - uy * e0
        bx, by = x1 + ux * e1, y1 + uy * e1
        nx, ny = -uy * half, ux * half
        polys.append([(ax + nx, ay + ny), (bx + nx, by + ny), (bx - nx, by - ny), (ax - nx, ay - ny)])
    return polys


# ------------------------------------------------------------------ booleans
def slab_boolean(a, b=None, op='or'):
    """Boolean of rectangle sets. op: 'or' (union of a and b), 'and', 'not' (a - b).

    Output: non-overlapping rectangles, each slab interval merged, then merged
    vertically when x-intervals are identical.
    """
    a = np.asarray(a, dtype=float).reshape(-1, 4)
    b = empty_rects() if b is None else np.asarray(b, dtype=float).reshape(-1, 4)
    a = a[(a[:, 2] - a[:, 0] > EPS) & (a[:, 3] - a[:, 1] > EPS)]
    b = b[(b[:, 2] - b[:, 0] > EPS) & (b[:, 3] - b[:, 1] > EPS)]
    if op == 'and' and (not len(a) or not len(b)):
        return empty_rects()
    if op == 'not' and not len(b):
        op = 'or'
    if not len(a) and op != 'or':
        return empty_rects()
    if not len(a) and not len(b):
        return empty_rects()
    allr = np.concatenate([a, b])
    src = np.concatenate([np.zeros(len(a), dtype=np.int8), np.ones(len(b), dtype=np.int8)])
    ys = np.unique(np.concatenate([allr[:, 1], allr[:, 3]]))
    if len(ys) < 2:
        return empty_rects()
    k0 = np.searchsorted(ys, allr[:, 1], side='left')
    k1 = np.searchsorted(ys, allr[:, 3], side='left')
    counts = np.maximum(k1 - k0, 0)
    total = int(counts.sum())
    if total == 0:
        return empty_rects()
    rid = np.repeat(np.arange(len(allr)), counts)
    slab = np.repeat(k0, counts) + (np.arange(total) - np.repeat(np.cumsum(counts) - counts, counts))
    # events: +1 at x0, -1 at x1 per (slab, rect)
    xs0 = allr[rid, 0]
    xs1 = allr[rid, 2]
    isb = src[rid].astype(bool)
    ev_slab = np.concatenate([slab, slab])
    ev_x = np.concatenate([xs0, xs1])
    ev_da = np.concatenate([np.where(isb, 0, 1), np.where(isb, 0, -1)])
    ev_db = np.concatenate([np.where(isb, 1, 0), np.where(isb, -1, 0)])
    order = np.lexsort((ev_x, ev_slab))
    ev_slab, ev_x, ev_da, ev_db = ev_slab[order], ev_x[order], ev_da[order], ev_db[order]
    ca = np.cumsum(ev_da)
    cb = np.cumsum(ev_db)
    # coverage counts reset per slab automatically (each slab's events sum to zero)
    same = ev_slab[:-1] == ev_slab[1:]
    seg_x0, seg_x1 = ev_x[:-1], ev_x[1:]
    a_in, b_in = ca[:-1] > 0, cb[:-1] > 0
    if op == 'or':
        keep = a_in | b_in
    elif op == 'and':
        keep = a_in & b_in
    else:
        keep = a_in & ~b_in
    keep &= same & (seg_x1 - seg_x0 > EPS * 0.01)
    idx = np.nonzero(keep)[0]
    if not len(idx):
        return empty_rects()
    s_slab, s_x0, s_x1 = ev_slab[idx], seg_x0[idx], seg_x1[idx]
    # merge touching segments in the same slab
    start = np.ones(len(idx), dtype=bool)
    start[1:] = ~((s_slab[1:] == s_slab[:-1]) & (np.abs(s_x0[1:] - s_x1[:-1]) <= EPS))
    gid = np.cumsum(start) - 1
    g_x0 = s_x0[start]
    g_x1 = np.full(int(gid[-1]) + 1, -np.inf)
    np.maximum.at(g_x1, gid, s_x1)
    g_slab = s_slab[start]
    rects = np.stack([g_x0, ys[g_slab], g_x1, ys[g_slab + 1]], axis=1)
    return merge_vertical(rects)


def merge_vertical(rects):
    """Merge rectangles with identical x-intervals that touch vertically."""
    if len(rects) < 2:
        return rects
    qx0 = np.round(rects[:, 0] / EPS).astype(np.int64)
    qx1 = np.round(rects[:, 2] / EPS).astype(np.int64)
    order = np.lexsort((rects[:, 1], qx1, qx0))
    r = rects[order]
    q0, q1 = qx0[order], qx1[order]
    cont = np.zeros(len(r), dtype=bool)
    cont[1:] = (q0[1:] == q0[:-1]) & (q1[1:] == q1[:-1]) & (np.abs(r[1:, 1] - r[:-1, 3]) <= EPS)
    start = ~cont
    gid = np.cumsum(start) - 1
    out = r[start].copy()
    top = np.full(int(gid[-1]) + 1, -np.inf)
    np.maximum.at(top, gid, r[:, 3])
    out[:, 3] = top
    return out


def union(rects):
    return slab_boolean(rects, None, 'or')


def area(rects):
    rects = np.asarray(rects).reshape(-1, 4)
    return float(((rects[:, 2] - rects[:, 0]) * (rects[:, 3] - rects[:, 1])).sum())


def overlap_matrix_area(a, b):
    """Pairwise overlap area (len(a), len(b))."""
    dx = np.minimum(a[:, None, 2], b[None, :, 2]) - np.maximum(a[:, None, 0], b[None, :, 0])
    dy = np.minimum(a[:, None, 3], b[None, :, 3]) - np.maximum(a[:, None, 1], b[None, :, 1])
    return np.clip(dx, 0, None) * np.clip(dy, 0, None)


def exposed_edges(u):
    """Perimeter segments of a union produced by ``slab_boolean``.

    Returns arrays (x0, y0, x1, y1, nx, ny, rect) of boundary segments with
    outward unit normal (nx, ny) and the index of the owning rectangle.
    Left/right sides are always exposed (no horizontal adjacency in a slab
    union); top/bottom sides are exposed where no rectangle continues.
    """
    u = np.asarray(u).reshape(-1, 4)
    segs = []
    n = len(u)
    idx = np.arange(n)
    segs.append(np.stack([u[:, 0], u[:, 1], u[:, 0], u[:, 3], -np.ones(n), np.zeros(n), idx], axis=1))
    segs.append(np.stack([u[:, 2], u[:, 1], u[:, 2], u[:, 3], np.ones(n), np.zeros(n), idx], axis=1))
    # horizontal sides: subtract intervals of rects touching across that y
    key_top = np.round(u[:, 3] / EPS).astype(np.int64)
    key_bot = np.round(u[:, 1] / EPS).astype(np.int64)
    bots = {}
    for i, k in enumerate(key_bot):
        bots.setdefault(int(k), []).append(i)
    tops = {}
    for i, k in enumerate(key_top):
        tops.setdefault(int(k), []).append(i)
    for side, keys, other, ny in (('top', key_top, bots, 1.0), ('bot', key_bot, tops, -1.0)):
        for i in range(n):
            x0, x1 = u[i, 0], u[i, 2]
            y = u[i, 3] if side == 'top' else u[i, 1]
            covers = other.get(int(keys[i]), ())
            ints = []
            for j in covers:
                a, b = max(x0, u[j, 0]), min(x1, u[j, 2])
                if b - a > EPS:
                    ints.append((a, b))
            if not ints:
                segs.append(np.array([[x0, y, x1, y, 0.0, ny, i]]))
                continue
            ints.sort()
            cur = x0
            for a, b in ints:
                if a - cur > EPS:
                    segs.append(np.array([[cur, y, a, y, 0.0, ny, i]]))
                cur = max(cur, b)
            if x1 - cur > EPS:
                segs.append(np.array([[cur, y, x1, y, 0.0, ny, i]]))
    return np.concatenate(segs) if segs else np.zeros((0, 7))
