"""Content digest of a layout: what the computation sees, not how the file was written.

The key of the table caches. Two files with the same shapes (layer, purpose, net, hierarchy path,
geometry in shape order), pins, text labels, instances and device scopes give the same digest whatever
their path, time stamps, key order, number formatting or unrelated metadata - so the copy a viewer
import writes hits the cache the original filled. Coordinates are compared at 0.01 nm.
"""
from __future__ import division

import hashlib
import json

import numpy as np

SCALE = 1e5          # um -> 0.01 nm integers
SEP = '\x1f'


def _q(values):
    arr = np.asarray(values, dtype=float)
    return np.round(arr * SCALE).astype(np.int64).tobytes()


def _canon(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), default=str)


def _ring_points(ring):
    out = []
    for p in ring:
        out.append(float(p[0]))
        out.append(float(p[1]))
    return out


def shape_digests(layout, base=None, src=None):
    """16 bytes per shape: layer, purpose, net, hierarchy path and geometry (a box by its bounding box: the drawing
    order of its corners carries no meaning). With ``base`` and ``src`` (``Layout.patched``) only new shapes are computed."""
    if layout.shape_digests is not None:
        return layout.shape_digests
    n = layout.n_shapes
    out = np.zeros(n, dtype='V16')
    todo = range(n)
    if base is not None and base.shape_digests is not None:
        keep = src >= 0
        out[keep] = base.shape_digests[src[keep]]
        todo = np.nonzero(~keep)[0].tolist()
    some = slice(None) if isinstance(todo, range) else todo
    boxes = np.round(np.nan_to_num(layout.shape_bbox[some]) * SCALE).astype(np.int64).tobytes()
    isbox = layout.shape_isbox
    head = {}
    digest = hashlib.blake2b
    for k, i in enumerate(todo):
        key = (layout.shape_layer[i], layout.shape_purpose[i], layout.shape_net[i], layout.shape_path[i])
        text = head.get(key)
        if text is None:
            text = head[key] = SEP.join(key).encode('utf-8') + b'\0'
        if isbox[i]:
            out[i] = digest(text + boxes[32 * k:32 * k + 32], digest_size=16).digest()
            continue
        sizes, coords = [], []
        for poly in layout.shape_rings[i]:
            sizes.append(-len(poly) - 1)
            for ring in poly:
                sizes.append(len(ring))
                coords.extend(_ring_points(ring))
        out[i] = digest(text + b'p' + np.asarray(sizes, dtype=np.int64).tobytes() + (_q(coords) if coords else b''),
                        digest_size=16).digest()
    layout.shape_digests = out
    return out


def layout_digest(layout):
    """Hex digest of a parsed ``Layout`` (cached on the object)."""
    cached = getattr(layout, '_content_digest', None)
    if cached:
        return cached
    h = hashlib.sha256()
    h.update(b'rcprobe-layout-digest-v2')
    h.update(str(layout.n_shapes).encode())
    h.update(shape_digests(layout).tobytes())
    side = getattr(layout, '_side_digest', None)
    if side is None:
        side = layout._side_digest = _side_digest(layout)
    h.update(side)
    digest = h.hexdigest()
    layout._content_digest = digest
    return digest


def _side_digest(layout):
    # connectivity-relevant side data, fields used by the engine only
    pins = []
    for p in layout.pins:
        if not isinstance(p, dict):
            continue
        box = p.get('worldBBox') or p.get('bbox') or {}
        pins.append([p.get('name'), p.get('net'), str(p.get('layer') or '').upper(), p.get('hierPath'),
                     [round(float(v) * SCALE) for pt in (p.get('points') or []) for v in pt[:2]],
                     [round(float(v) * SCALE) for v in (box.get('min') or []) + (box.get('max') or [])]
                     if isinstance(box, dict) else box])
    labels = [[l.get('text'), str(l.get('layer') or ''), round(float(l.get('x') or 0) * SCALE),
               round(float(l.get('y') or 0) * SCALE), l.get('hierPath') or '']
              for l in layout.labels if isinstance(l, dict)]
    insts = []
    for inst in layout.instances:
        if not isinstance(inst, dict):
            continue
        master = inst.get('master') or {}
        bb = inst.get('worldBBox') or inst.get('bbox') or {}
        insts.append([inst.get('hierPath'), master.get('cell') or inst.get('cell'),
                      [round(float(v) * SCALE) for v in (bb.get('min') or []) + (bb.get('max') or [])]
                      if isinstance(bb, dict) else None])
    scopes = layout.device_scopes
    if isinstance(scopes, list):
        scopes = sorted((_canon(s) for s in scopes))
    elif isinstance(scopes, dict):
        scopes = dict((k, (v or {}).get('kind') if isinstance(v, dict) else v) for k, v in scopes.items())
    return hashlib.sha256(_canon([pins, labels, insts, scopes]).encode('utf-8')).digest()
