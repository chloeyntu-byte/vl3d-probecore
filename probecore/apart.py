"""Nets that only a device's own metal joins.

A coil is one piece of metal: geometrically both ends of a tank are one conductor, in the circuit they are two nets.
``find`` takes such devices out of a component. It needs no device list and looks at no cell name; the layout has to say
two things itself:

* a cell gives two different net names to one piece of metal (OUTP and OUTN in the top cell), and
* the metal of one instance below that cell, whose own cell has two differently named terminals on it, joins them.

Inside such an instance the search goes on to the sub-instance that holds most of the metal and is enough to separate the
nets (the coil of a block of passives), so the block's wiring stays with the nets.

Two names on ordinary wiring (an alias, or a short) stay one net.
"""
from __future__ import division

import collections
import heapq

import numpy as np

from .spatial import by_first, components, numbered


def find(ix):
    """``(comp, device, report)``: components with the nets apart, which rectangles are the joining devices' metal, and
    ``[{'instance', 'nets'}]``; ``None`` when nothing has to be separated. Device metal goes with the end it is nearer to."""
    named = collections.defaultdict(lambda: collections.defaultdict(lambda: collections.defaultdict(list)))
    depth = {}
    for name, path, rects, _ in ix.places:         # component -> cell occurrence -> name -> rectangles
        for r in rects.tolist():
            named[int(ix.comp[r])][path][name].append(r)
        depth[path] = ix.depth(path)
    comp, device, report = None, None, []
    for c, cells in named.items():
        top = min(cells, key=lambda p: (depth[p], p))
        if len(cells[top]) < 2:
            continue
        below = [p for p, names in cells.items() if len(names) > 1 and depth[p] > depth[top] and _under(p, top, ix)]
        got = _split(ix, c, cells, top, below, depth) if below else None
        if got is None:
            continue
        if comp is None:
            comp, device = ix.comp.copy(), np.zeros(len(ix.R), dtype=bool)
        ids, label, metal, found = got
        comp[ids] = ix.n_comp + len(ix.R) * (1 + len(report)) + label
        device[ids[metal]] = True
        report.extend(found)
    if comp is None:
        return None
    comp = numbered(comp)[1] if comp.max() < 8 * len(comp) else np.unique(comp, return_inverse=True)[1].reshape(-1)
    return by_first(comp), device, report


def _under(path, cell, ix):
    return ix.depth(cell) == 0 or path.startswith(cell + '/')


def _split(ix, c, cells, top, below, depth):
    names = cells[top]
    ids = ix.comp_order[ix.comp_bounds[c]:ix.comp_bounds[c + 1]]
    local = np.full(len(ix.R), -1, dtype=np.int64)
    local[ids] = np.arange(len(ids))
    a, b = local[ix.edges[0]], local[ix.edges[1]]
    mine = (a >= 0) & (b >= 0)
    a, b = a[mine], b[mine]
    # the deepest candidate instance every rectangle belongs to
    order = sorted(below, key=lambda p: (depth[p], p))
    number = dict((p, k) for k, p in enumerate(order))
    memo = {}

    def owner(path):
        if path not in memo:
            memo[path] = number[path] if path in number else owner(path[:path.rfind('/')]) if '/' in path else -1
        return memo[path]
    paths = ix.layout.shape_path
    names_, code = ix.layout.codes('path')
    code = code[ix.r_shape[ids]]
    used = np.nonzero(np.bincount(code))[0]
    own = np.full(used[-1] + 1, -1, dtype=np.int64)
    own[used] = [owner(names_[k]) for k in used.tolist()]
    own = own[code]
    # wiring alone, and every candidate alone: nodes of a small graph
    same = own[a] == own[b]
    node = components(len(ids), a[same], b[same])
    n = int(node.max()) + 1
    owner_of_node = np.full(n, -1, dtype=np.int64)
    owner_of_node[node] = own
    link = np.unique(np.stack([node[a[~same]], node[b[~same]]]), axis=1) if (~same).any() else np.zeros((2, 0), dtype=np.int64)
    ends = [(name, np.unique(node[local[rects]])) for name, rects in names.items()]
    ends = [(name, k[owner_of_node[k] < 0]) for name, k in ends]
    ends = [(name, k) for name, k in ends if len(k)]
    if len(ends) < 2:
        return None

    def joined(use):
        ok = use[link[0]] & use[link[1]]
        lab = components(n, link[0][ok], link[1][ok])
        return lab, [frozenset(lab[k].tolist()) for _, k in ends]

    def pairs(groups):
        return set((i, j) for i in range(len(groups)) for j in range(i) if groups[i] & groups[j])
    use = owner_of_node < 0
    lab, groups = joined(use)
    known = pairs(groups)                           # joined by wiring: one net with two names
    if len(known) == len(ends) * (len(ends) - 1) // 2:
        return None
    count = np.bincount(own[own >= 0], minlength=len(order))
    out, taken = [], []
    # shallow cells first, then large ones: what is left over is the deepest instance that makes the connection
    for k in sorted(range(len(order)), key=lambda k: (depth[order[k]], -count[k], order[k])):
        trial = use | (owner_of_node == k)
        lab, groups = joined(trial)
        now = pairs(groups)
        if now - known:
            out.append({'instance': order[k], 'nets': sorted(set(ends[i][0] for p in now - known for i in p))})
            taken.append(own == k)
            continue
        use = trial
    if not out:
        return None
    marks = [local[np.asarray(rects)] for _, rects in sorted((n, r) for n, r in names.items() if n in dict(ends))]
    allowed = _pairs_met(np.zeros(len(ids), dtype=bool) | np.any(taken, axis=0), a, b, marks)
    area = (ix.R[ids, 2] - ix.R[ids, 0]) * (ix.R[ids, 3] - ix.R[ids, 1])
    area[np.array([l.is_cut for l in ix.layers], dtype=bool)[ix.r_layer[ids]]] = 0.0
    for m, found in enumerate(out):                 # down to the sub-instance that does it
        while True:
            head = found['instance'] + '/'
            inside = np.nonzero(taken[m])[0]
            child = [paths[s][len(head):].split('/')[0] if paths[s].startswith(head) else ''
                     for s in ix.r_shape[ids[inside]].tolist()]
            share = collections.Counter()
            for name, v in zip(child, area[inside].tolist()):
                share[name] += v
            share.pop('', None)
            if not share:
                break
            name, v = max(share.items(), key=lambda kv: (kv[1], kv[0]))
            trial = np.zeros(len(ids), dtype=bool)
            trial[inside[[c == name for c in child]]] = True
            rest = [t for i, t in enumerate(taken) if i != m]
            if 3 * v < area[inside].sum() or _pairs_met(np.any(rest + [trial], axis=0), a, b, marks) - allowed:
                break
            taken[m] = trial
            found['instance'] = head + name
    metal = np.any(taken, axis=0)
    ok = ~(metal[a] | metal[b])
    label = components(len(ids), a[ok], b[ok])
    n = len(ids)
    # a piece nothing names, between parts of the device (a strap across a coil), is part of it
    has_name = np.zeros(n + 1, dtype=bool)
    for cell in cells.values():
        for rects in cell.values():
            has_name[label[local[np.asarray(rects)]]] = True
    metal = metal | ~has_name[label]
    label[metal] = -1
    _nearest_end(label, metal, a, b, 0.5 * (ix.R[ids, :2] + ix.R[ids, 2:]))
    label[label < 0] = n                            # metal of the device that touches nothing else
    return ids, label, metal, out


def _pairs_met(gone, a, b, marks):
    """Which of the marked groups of rectangles are connected when ``gone`` is taken out."""
    ok = ~(gone[a] | gone[b])
    lab = components(len(gone), a[ok], b[ok])
    sets = [set(lab[m[~gone[m]]].tolist()) for m in marks]
    return set((i, j) for i in range(len(sets)) for j in range(i) if sets[i] & sets[j])


def _nearest_end(label, metal, a, b, centre):
    """Label the ``metal`` rectangles like the piece they are closest to along the metal (centre to centre)."""
    near = metal[a] | metal[b]
    a, b = a[near], b[near]
    far = np.abs(centre[a] - centre[b]).sum(axis=1).tolist()
    links = collections.defaultdict(list)
    for i, j, d in zip(a.tolist(), b.tolist(), far):
        links[i].append((d, j))
        links[j].append((d, i))
    todo = [(0.0, i, int(label[i])) for i in links if label[i] >= 0]
    heapq.heapify(todo)
    done = set()
    while todo:
        way, i, name = heapq.heappop(todo)
        if i in done:
            continue
        done.add(i)
        label[i] = name
        for d, j in links[i]:
            if label[j] < 0 and j not in done:
                heapq.heappush(todo, (way + d, j, name))
