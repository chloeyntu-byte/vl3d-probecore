"""Metal that belongs to no net: the thousands of equal pieces a fill tool puts between the wires.

A piece of metal without a name that no cut lands on carries nothing and is connected to nothing. One of them may be a wire that
is being drawn, so it stays what it is, a net of its own; many of the same size on the same layer are fill. All of them together
make one net, ``NAME``. What the wires have to it counts; what the pieces have among themselves, and to the substrate, belongs to
nobody and is not worked out. Option ``floatingMetal: "separate"`` leaves every piece a net of its own.
"""
from __future__ import division

import collections

import numpy as np

from .spatial import GridIndex, by_first, components, unique_sorted

NAME = 'floating metal'      # a label with a space in it is an annotation, so no net of a layout is called so
LEAST = 50                   # pieces of one size on one layer
TOL = 1e-3                   # um: sizes that differ by less are equal


def find(ix):
    """Which components of the index are fill (flags), or ``None``."""
    n = ix.n_comp
    if n < LEAST:
        return None
    is_cut = np.array([l.is_cut for l in ix.layers], dtype=bool)[ix.r_layer]
    known = np.zeros(n, dtype=bool)
    for flags in (is_cut, ix.r_ideal & ~ix.r_gate, ix.r_joint):
        known[ix.comp[flags]] = True
    if ix.places:
        known[ix.comp[np.concatenate([rects for _, _, rects, _ in ix.places])]] = True
    known[~np.isin(np.arange(n), ix.comp)] = True
    if n - int(known.sum()) < LEAST:
        return None
    known = _with_neighbours(ix, known)
    # equal ones: layer and size of the box around each
    start, order = ix.comp_bounds[:-1], ix.comp_order
    low, high = (f.reduceat(ix.R[order][:, k], start, axis=0) for f, k in ((np.minimum, slice(0, 2)), (np.maximum, slice(2, 4))))
    size = np.sort(np.round((high - low) / TOL), axis=1).astype(np.int64)
    kind = np.column_stack([ix.r_layer[order[start]], size])[~known]
    if not len(kind):
        return None
    _, inverse, count = np.unique(kind, axis=0, return_inverse=True, return_counts=True)
    fill = np.zeros(n, dtype=bool)
    fill[np.nonzero(~known)[0]] = count[np.ravel(inverse)] >= LEAST
    return fill if fill.any() and not (fill | _only_cuts(ix, is_cut)).all() else None


def _only_cuts(ix, is_cut):
    out = np.ones(ix.n_comp, dtype=bool)
    out[ix.comp[~is_cut]] = False
    return out


def _with_neighbours(ix, known):
    """Diffusion beside a gate and the gate's poly make a transistor: when one of them is known, none of them is fill (the
    diffusion between two gates in series has no contact either)."""
    kinds = np.array([l.kind == 'diffusion' for l in ix.layers], dtype=bool)
    if not kinds.any():
        return known
    gates = np.nonzero(ix.r_gate)[0]
    if not len(gates):
        return known
    pairs = []
    grid = GridIndex(ix.R[gates])
    for lid in np.nonzero(kinds)[0].tolist():
        ids = ix.layer_rects[lid]
        q, i = grid.query_pairs(ix.R[ids], pad=1e-6)
        pairs.append((ix.comp[ids[q]], ix.comp[gates[i]]))
    a, b = (np.concatenate([p[k] for p in pairs]) for k in (0, 1))
    group = components(ix.n_comp, a, b)
    some = np.zeros(int(group.max()) + 1, dtype=bool)
    some[group[known]] = True
    return some[group]


def fold(ix, fill):
    """``(comp, flags)``: components with all the ``fill`` ones as one, and which rectangles are fill."""
    comp = np.where(fill, ix.n_comp, np.arange(ix.n_comp))[ix.comp]
    return by_first(comp), fill[ix.comp]


def describe(ix):
    """What the fill of an index consists of: ``{'pieces', 'kinds': [{'layer', 'sizeUm', 'pieces'}]}``, most first."""
    count = collections.Counter()
    ids = np.nonzero(ix.r_fill)[0]
    shapes = unique_sorted(ix.r_shape[ids])
    boxes, layers = ix.layout.shape_bbox[shapes], ix._shape_lids[shapes]
    for lid, w, h in np.column_stack([layers, np.round((boxes[:, 2:] - boxes[:, :2]) / TOL)]).astype(np.int64).tolist():
        count[(lid, w, h)] += 1
    kinds = [{'layer': ix.layers[lid].name, 'sizeUm': [w * TOL, h * TOL], 'pieces': k} for (lid, w, h), k in
             sorted(count.items(), key=lambda e: (-e[1], e[0]))]
    return {'pieces': int(len(shapes)), 'kinds': kinds}
