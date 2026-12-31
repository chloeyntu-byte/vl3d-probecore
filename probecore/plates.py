"""Plates of capacitors on layers nobody has given a role.

The top plate of a metal-insulator-metal capacitor lies on its bottom plate, and the vias from the metal above end on it. When neither
the technology nor the layout says what its layer is, the same vias seem to reach the bottom plate: both terminals of the
capacitor become one net. What a layer is, is read from how it is drawn: its shapes are inside capacitors (the layout says which
instances are) and on the metal below, with cuts of one via layer in them. Without devices in the layout it is a guess that is only told."""
from __future__ import division

import numpy as np

from .spatial import GridIndex

GAP = 0.35, 0.5          # where in the space between the two metals a plate without a height is put
SHARE = 0.9              # of the shapes with cuts in them


def find(tech, layout):
    """``[{'layer', 'cut', 'below', 'above', 'sure'}]``; at most one layer for a via layer and the metal below it. When the layer that fits
    best was told to be ignored, there is none: another one drawn around the same capacitors is no better."""
    names, code = layout.codes('layer')
    unknown = [n for n in names if n and tech.canonical(n) not in tech.layers and n not in tech.text_layers and tech.text_layer(n) not in tech.layers]
    cuts = [l for l in tech.layers.values() if l.kind == 'via' and l.lower and l.upper]
    if not unknown or not cuts:
        return []
    of = {}
    for k, n in enumerate(names):
        layer = tech.layer(n) if n else None
        if layer is not None:
            of.setdefault(layer.name, []).append(k)
    drawn = np.isfinite(layout.shape_bbox).all(axis=1) & ~layout.flag('purpose', lambda p: p in ('pin', 'label', 'text', 'net', 'boundary'))
    numbers = lambda *layers: np.nonzero(np.isin(code, [k for name in layers for k in of.get(name, [])]) & drawn)[0]
    box, inside, found = layout.shape_bbox, None, {}

    def within(a, b):
        """Pairs (number in ``a``, number in ``b``) of shapes with the box of the first inside that of the second."""
        grid = GridIndex(box[b])
        q, i = grid.query_pairs(box[a], pad=0.0)
        p, r = box[a][q], box[b][i]
        ok = (p[:, 0] >= r[:, 0] - 1e-6) & (p[:, 1] >= r[:, 1] - 1e-6) & (p[:, 2] <= r[:, 2] + 1e-6) & (p[:, 3] <= r[:, 3] + 1e-6)
        return q[ok], i[ok]
    ids = dict((cut.name, numbers(cut.name)) for cut in cuts)
    for name in unknown:
        mine = np.nonzero((code == names.index(name)) & drawn)[0]
        if not len(mine):
            continue
        hits = {}
        for cut in cuts:
            q, i = within(ids[cut.name], mine) if len(ids[cut.name]) else (np.zeros(0, dtype=np.int64),) * 2
            if len(q):
                hits[cut.name] = np.unique(i), np.unique(q)
        if not hits:
            continue
        cut = max(cuts, key=lambda c: len(hits.get(c.name, ((), ()))[1]))
        plates, landing = hits[cut.name]
        if any(len(h[1]) > 0.2 * len(landing) for n, h in hits.items() if n != cut.name):
            continue                                       # cuts of several layers: it marks a region
        plates, landing = mine[plates], ids[cut.name][landing]
        for below in (n for n in cut.lower if n in tech.layers):
            higher = [n for n in cut.lower if n != below and n in tech.layers and (tech.layers[n].zb or 0.0) > (tech.layers[below].zb or 0.0)]
            if higher and len(np.unique(within(landing, numbers(*higher))[0])) >= SHARE * len(landing):
                continue                                   # they end on a plate that is known
            metal = numbers(below)
            on = np.unique(within(plates, metal)[0]) if len(metal) else []
            if len(on) < SHARE * len(plates):
                continue
            if inside is None:
                inside = np.zeros(layout.n_shapes, dtype=bool)
                for path in layout.excluded_paths(None, ('capacitor',)):
                    inside |= layout.below(path)
            area = float(((box[plates, 2] - box[plates, 0]) * (box[plates, 3] - box[plates, 1])).sum())
            row = {'layer': name, 'cut': cut.name, 'below': below, 'above': cut.upper[0], 'sure': bool(inside[plates].mean() >= SHARE)}
            best = found.get((cut.name, below))
            if best is None or (not row['sure'], area) < (not best[1]['sure'], best[0]):
                found[(cut.name, below)] = area, row            # of layers drawn on each other the tightest one is the plate
    return [row for _, row in found.values() if not tech.canonical(row['layer']).startswith('__IGNORED__')]


def add(tech, layout):
    """Gives ``tech`` the plate layers that are sure, between their two metals, and notes the others (``tech.hints``)."""
    from .tech import DEFAULTS, Layer
    for row in find(tech, layout):
        low, high = tech.layers[row['below']], tech.layers.get(row['above'])
        between = low.zt is not None and high is not None and high.zb is not None and high.zb > low.zt
        if not row['sure'] or not between:
            tech.hints.append({'code': 'capacitor-plate-not-known', 'layer': row['layer'], 'between': [row['below'], row['above']], 'cut': row['cut'],
                               'message': '%s looks like the top plate of capacitors between %s and %s. While it has no role, the two plates count as one '
                                          'net: make it a metal that %s lands on.' % (row['layer'], row['below'], row['above'], row['cut'])})
            continue
        layer = Layer(tech.canonical(row['layer']), 'metal')
        layer.source, layer.sigma = 'drawing', DEFAULTS['metalConductivitySPerM']
        layer.zb, layer.zt = (round(low.zt + part * (high.zb - low.zt), 6) for part in GAP)
        layer.assumed = ['z', 'conductivity', 'kind metal (the top plate of capacitors on %s, by the way it is drawn)' % row['below']]
        tech.layers[layer.name] = layer
        cut = tech.layers[row['cut']]
        cut.lower = sorted(set(cut.lower) | {layer.name})
        tech.hints.append({'code': 'capacitor-plate-assumed', 'layer': layer.name, 'between': [row['below'], row['above']], 'cut': row['cut'],
                           'message': '%s has no role: taken for the top plate of the capacitors on %s, connected by %s. Its height is assumed.'
                                      % (row['layer'], row['below'], row['cut'])})
