"""Terminal candidates of a net: pins / labels and the places where it meets ideal-device instances."""
from __future__ import division

import collections

import numpy as np

from .errors import ProbeError


def _root_finder(roots):
    roots = set(roots or [])
    memo = {}

    def find(path):
        if path in memo:
            return memo[path]
        out = None
        if roots and path:
            parts = path.split('/')
            for i in range(1, len(parts) + 1):
                p = '/'.join(parts[:i])
                if p in roots:
                    out = p
                    break
        memo[path] = out
        return out
    return find


def net_devices(session, net):
    """Ideal device instances whose interior geometry belongs to ``net``.

    Returns ``[{path, cell, at: {x, y}, layer, rects}]`` (one per instance root). Empty when the
    session's device mode is not ``ideal`` or the layout marks no devices.
    """
    ix = getattr(session, 'net_ix', session.ix)
    roots = list(getattr(ix, 'ideal_roots', []) or [])
    if not roots:
        return []
    comps = ix.net_comps.get(str(net))
    if not comps:
        raise ProbeError('RCP-E2001', 'unknown net %s' % net)
    rects = ix.comp_rects(comps, include_ideal=True)
    rects = rects[ix.r_ideal[rects]]
    if not len(rects):
        return []
    find = _root_finder(roots)
    paths = ix.layout.shape_path
    by_root = collections.OrderedDict()
    for r in rects:
        root = find(paths[int(ix.r_shape[r])])
        if root is None:
            continue
        by_root.setdefault(root, []).append(int(r))
    cells = {}
    for inst in ix.layout.instances:
        p = inst.get('hierPath')
        if p in by_root:
            master = inst.get('master') or {}
            cells[p] = master.get('cell') or inst.get('cell') or ''
    out = []
    for root, ids in by_root.items():
        ids = np.asarray(ids, dtype=np.int64)
        cond = np.array([ix.layers[int(l)].is_conductor for l in ix.r_layer[ids]], dtype=bool)
        use = ids[cond] if cond.any() else ids
        R = ix.R[use]
        area = np.maximum((R[:, 2] - R[:, 0]) * (R[:, 3] - R[:, 1]), 1e-12)
        cx = float(((R[:, 0] + R[:, 2]) * 0.5 * area).sum() / area.sum())
        cy = float(((R[:, 1] + R[:, 3]) * 0.5 * area).sum() / area.sum())
        layer = collections.Counter(ix.layers[int(l)].name for l in ix.r_layer[use]).most_common(1)[0][0]
        out.append({'path': root, 'cell': cells.get(root, ''), 'at': {'x': cx, 'y': cy}, 'layer': layer,
                    'rects': int(len(ids))})
    return out


def net_terminals(session, net):
    """Everything the UI can offer as an R end point on ``net``: pins / labels and ideal-device contacts."""
    pins = []
    seen = set()
    for p in session.pins(net):
        if p['name'] in seen:
            continue
        seen.add(p['name'])
        b = p.get('bbox') or [0, 0, 0, 0]
        pins.append({'kind': 'pin', 'name': p['name'], 'layer': p.get('layer'), 'hierPath': p.get('hierPath', ''),
                     'source': p.get('source', 'pin'),
                     'at': {'x': 0.5 * (b[0] + b[2]), 'y': 0.5 * (b[1] + b[3])}, 'spec': {'pin': p['name']}})
    devices = [dict(d, kind='device', spec={'device': d['path']}) for d in net_devices(session, net)]
    notes = []
    if not devices:
        notes.append('no ideal device contacts on this net (device mode %s)' % session.ix.device_mode)
    return {'schema': 'rcprobe.result.v1', 'kind': 'terminals', 'net': str(net), 'pins': pins, 'devices': devices,
            'notes': notes}
