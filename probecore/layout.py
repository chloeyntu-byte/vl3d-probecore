"""Schema-v2 layout JSON reader (flattened world coordinates, micrometres).

Only what RC estimation needs is kept: per-shape layer / net / hierarchy path /
geometry (as rectangles), pins, optional text labels, instances and device
scopes. Shape ordinals are preserved: ``shape index`` is the position in the
source ``shapes`` array, the same id VL3D uses everywhere.
"""
from __future__ import division

import bisect
import copy
import fnmatch
import hashlib
import json
import os
import re
import threading

import numpy as np

from . import geom, stream
from .errors import ProbeError
from .jsonutil import no_gc, parse_json, read_bytes, read_json_file

UM_UNITS = ('', 'um', 'µm', 'μm', 'micron', 'microns', 'micrometer', 'micrometers')
NON_CONDUCTIVE_PURPOSES = ('pin', 'label', 'boundary', 'blockage', 'annotation', 'text', 'marker')


def read_layout_json(source):
    if isinstance(source, dict):
        return source
    path = str(source)
    if not os.path.isfile(path):
        raise ProbeError('RCP-E1001', 'layout file not found: %s' % os.path.basename(path))
    try:
        return read_json_file(path)
    except (ValueError, OSError, EOFError) as error:
        raise ProbeError('RCP-E1002', 'layout is not valid JSON: %s' % error)


def _rings_of(shape):
    pts = shape.get('worldPoints') or shape.get('points')
    stype = str(shape.get('type') or '').lower()
    if stype in ('path', 'pathseg') and pts:
        width = float(shape.get('width') or 0.0)
        style = str(shape.get('pathStyle') or shape.get('endStyle') or 'flush').lower()
        style = {'truncate': 'flush', 'extend': 'extended', 'variable': 'flush'}.get(style, style)
        be = float(shape.get('beginExt') or 0.0)
        ee = float(shape.get('endExt') or 0.0)
        return [[ring] for ring in geom.path_to_rings(pts, width, be, ee, style)]
    if not pts:
        bbox = shape.get('worldBBox') or shape.get('bbox')
        if bbox and bbox.get('min') and bbox.get('max'):
            (x0, y0), (x1, y1) = bbox['min'][:2], bbox['max'][:2]
            return [[[(x0, y0), (x1, y0), (x1, y1), (x0, y1)]]]
        return []
    holes = shape.get('worldHoles') or shape.get('holes') or []
    return [[pts] + list(holes)]


def _read_shapes(shapes):
    """Columns of a list of shape objects: layer, net, path, purpose, rings (empty for a box), is-a-box, bounding box."""
    n = len(shapes)
    layers, nets, paths, purposes, all_rings = [], [], [], [], []
    isbox = np.zeros(n, dtype=bool)
    boxes = [None] * n
    nowhere = (np.nan,) * 4
    same = {}                                  # equal strings are one object
    for index, shape in enumerate(shapes):
        if not isinstance(shape, dict):
            shape = {}
        v = str(shape.get('layer') or '').strip().upper()
        layers.append(same.setdefault(v, v))
        v = str(shape.get('net') or '').strip()
        nets.append(same.setdefault(v, v))
        v = str(shape.get('hierPath') or '').strip()
        paths.append(same.setdefault(v, v))
        v = str(shape.get('purpose') or '').strip().lower()
        purposes.append(same.setdefault(v, v))
        box = _plain_box(shape)
        if box is not None:
            all_rings.append([])
            isbox[index] = True
            boxes[index] = box
            continue
        try:
            rings = _rings_of(shape)
        except (TypeError, ValueError, IndexError):
            rings = []
        if len(rings) == 1 and len(rings[0]) == 1 and len(rings[0][0]) in (4, 5):
            ring = rings[0][0]
            xs = set(p[0] for p in ring)
            ys = set(p[1] for p in ring)
            if len(xs) == 2 and len(ys) == 2 and (len(ring) == 4 or ring[0] == ring[-1]):
                ok = all((ring[k][0] == ring[k + 1][0]) != (ring[k][1] == ring[k + 1][1])
                         for k in range(3))
                if ok:
                    all_rings.append([])
                    isbox[index] = True
                    boxes[index] = (min(xs), min(ys), max(xs), max(ys))
                    continue
        all_rings.append(rings)
        pts = [p for poly in rings for ring in poly[:1] for p in ring]
        if pts:
            arr = np.asarray(pts, dtype=float)
            boxes[index] = (arr[:, 0].min(), arr[:, 1].min(), arr[:, 0].max(), arr[:, 1].max())
        else:
            boxes[index] = nowhere
    return layers, nets, paths, purposes, all_rings, isbox, np.array(boxes, dtype=float).reshape(-1, 4)


def _plain_box(shape):
    """Bounding box of a shape given as the four corners of a rectangle (almost all of them), else ``None``."""
    pts = shape.get('worldPoints') or shape.get('points')
    if not pts or len(pts) != 4 or shape.get('worldHoles') or shape.get('holes') or \
            str(shape.get('type') or '').lower() in ('path', 'pathseg'):
        return None
    try:
        (ax, ay), (bx, by), (cx, cy), (dx, dy) = pts
        if ax == cx or ay == cy or not (ax == bx and by == cy and cx == dx and dy == ay or
                                        ay == by and bx == cx and cy == dy and dx == ax):
            return None
        return (ax if ax < cx else cx, ay if ay < cy else cy, cx if ax < cx else ax, cy if ay < cy else ay)
    except (TypeError, ValueError):
        return None


class Layout(object):
    """Parsed layout: shapes -> rectangles, pins, labels, instances."""

    def __init__(self, payload, source_path=None):
        units = str(payload.get('units') if payload.get('units') is not None else '').strip().lower()
        if 'units' in payload and units not in UM_UNITS[1:]:
            raise ProbeError('RCP-E1002', 'layout units must be micrometres (got %r)' % payload.get('units'))
        self.source_path = source_path
        self.cell = payload.get('cell') or ''
        self.library = payload.get('library') or ''
        self.layers_info = payload.get('layers') or []
        self.instances = payload.get('instances') or []
        self.device_scopes = payload.get('deviceScopes') or {}
        self.pins = payload.get('pins') or []
        self.labels = list(payload.get('labels') or payload.get('texts') or [])
        self.technology = payload.get('technology') or {}
        self.export_id = payload.get('exportId')          # of the exporter: names this state of the design
        with no_gc():
            self._take(_read_shapes(payload.get('shapes') or []))
        self.added_labels = []         # not from the layout file itself
        self.file_digest = None        # SHA-256 of that file's uncompressed bytes
        self.text = None               # see fingerprint()
        self._reading = None
        self.shape_digests = None      # see digest.py

    def _take(self, columns):
        (self.shape_layer, self.shape_net, self.shape_path, self.shape_purpose, self.shape_rings, self.shape_isbox,
         self.shape_bbox) = columns
        self.n_shapes = len(self.shape_layer)
        self._codes, self._paths, self._excluded = {}, None, {}

    def codes(self, field):
        """``(values, code per shape)`` of ``layer`` / ``net`` / ``path`` / ``purpose``."""
        if field not in self._codes:
            table = {}
            code = np.fromiter((table.setdefault(v, len(table)) for v in getattr(self, 'shape_' + field)),
                               dtype=np.int64, count=self.n_shapes)
            self._codes[field] = (list(table), code)
        return self._codes[field]

    def flag(self, field, test):
        """``test(value)`` per shape, called once per distinct value."""
        values, code = self.codes(field)
        return np.array([bool(test(v)) for v in values] or [False], dtype=bool)[code]

    def below(self, cell):
        """Flag per shape: drawn in the cell occurrence ``cell`` or in one inside it."""
        values, code = self.codes('path')
        if self._paths is None:
            order = sorted(range(len(values)), key=lambda k: values[k])
            self._paths = [values[k] for k in order], np.array(order, dtype=np.int64)
        names, order = self._paths
        inside = np.zeros(max(len(values), 1), dtype=bool)
        for first, last in ((cell, cell + '\0'), (cell + '/', cell + chr(ord('/') + 1))):
            inside[order[bisect.bisect_left(names, first):bisect.bisect_left(names, last)]] = True
        return inside[code]

    def remember(self, raw):
        """Take the fingerprint of the file's text in the background; ``fingerprint()`` waits for it."""
        def run():
            text = LayoutText.of(raw, self.n_shapes)
            self.text = text.forget_text() if text is not None else None
        self._reading = threading.Thread(target=run)
        self._reading.daemon = True
        self._reading.start()

    def fingerprint(self):
        """``LayoutText`` of the file this came from, or ``None``."""
        reading = self._reading
        if reading is not None:
            reading.join()
            self._reading = None
        return self.text

    def carry_text(self, base, src, same_head):
        """The fingerprint of an edited version of ``base`` made without its file; later, when that of ``base`` is still coming."""
        def run():
            text = base.fingerprint()
            self.text = text.carried(src, same_head) if text is not None else None
        if base._reading is None:
            return run()
        self._reading = threading.Thread(target=run)
        self._reading.daemon = True
        self._reading.start()

    def patched(self, src, shapes, payload=None):
        """This layout with other shapes: shape ``i`` is the present shape ``src[i]``, or the next of ``shapes`` (JSON
        objects) where ``src[i]`` is -1. ``payload`` replaces everything that is not a shape."""
        out = copy.copy(self)
        if payload is not None:
            out.__init__(dict(payload, shapes=[]), self.source_path)
            out.add_labels(self.added_labels)
        src = np.asarray(src, dtype=np.int64)
        fresh = np.nonzero(src < 0)[0].tolist()
        cut = (np.diff(src) != 1) | (src[1:] < 0) | (src[:-1] < 0)                 # a new shape (-1) before shape 0 is no run either
        starts = np.concatenate([[0], np.nonzero(cut)[0] + 1]) if len(src) else np.zeros(0, dtype=np.int64)
        runs = [(a, a + n) if a >= 0 else (0, 0) for a, n in zip(src[starts].tolist(), np.diff(np.append(starts, len(src))).tolist())]
        # every shape where it was, the new ones in place of old ones: what they do not change is shared with the present layout
        in_place = len(src) == self.n_shapes and len(fresh) < len(src) and (src[src >= 0] == np.nonzero(src >= 0)[0]).all()
        with no_gc():
            new = _read_shapes(shapes)
            columns = []
            for old, add in zip((self.shape_layer, self.shape_net, self.shape_path, self.shape_purpose,
                                 self.shape_rings), new):
                if in_place and all(old[i] == v for i, v in zip(fresh, add)):
                    columns.append(old)
                    continue
                col = old[:] if in_place else []
                if not in_place:
                    at = 0
                    for (a, b), start in zip(runs, starts.tolist()):
                        col.extend([None] * (start - at))
                        col.extend(old[a:b])
                        at = start + b - a
                    col.extend([None] * (len(src) - at))
                for i, v in zip(fresh, add):
                    col[i] = v
                columns.append(col)
            for old, add in ((self.shape_isbox, new[5]), (self.shape_bbox, new[6])):
                if in_place and np.array_equal(old[fresh], add):
                    columns.append(old)
                    continue
                col = (old.copy() if in_place else old[src]) if len(old) else np.zeros((len(src),) + old.shape[1:], dtype=old.dtype)
                col[fresh] = add
                columns.append(col)
        out._take(columns)
        for field, (values, code) in self._codes.items():
            col, table = getattr(out, 'shape_' + field), None
            if in_place and col is getattr(self, 'shape_' + field):
                out._codes[field] = (values, code)
                continue
            table = dict((v, k) for k, v in enumerate(values))
            code = code[src] if len(code) else np.zeros(len(src), dtype=np.int64)
            for i in fresh:
                code[i] = table.setdefault(col[i], len(table))
            out._codes[field] = (list(table) if len(table) > len(values) else values, code)
        if payload is None:
            out._excluded = self._excluded                      # the same instances
        out.text = out._reading = out.file_digest = out.shape_digests = None
        out.__dict__.pop('_content_digest', None)
        if payload is not None:
            out.__dict__.pop('_side_digest', None)
        return out

    def add_labels(self, labels):
        more = [item for item in labels or [] if isinstance(item, dict) and item.get('text') is not None]
        self.labels = self.labels + more
        self.added_labels = self.added_labels + more

    def excluded_paths(self, cell_patterns=None, device_kinds=None):
        """Instance paths whose interiors are excluded (ideal devices / black boxes)."""
        key = (tuple(cell_patterns or ()), tuple(sorted(device_kinds or ())))
        if key not in self._excluded:
            self._excluded[key] = self._find_excluded(cell_patterns, device_kinds)
        return set(self._excluded[key])

    def _find_excluded(self, cell_patterns, device_kinds):
        paths = set()
        pats = [p.lower() for p in (cell_patterns or [])]
        if pats:
            import re
            rx = re.compile('|'.join('(?:%s)' % fnmatch.translate(p) for p in pats))
            for inst in self.instances:
                master = inst.get('master') or {}
                cell = str(master.get('cell') or inst.get('cell') or '').lower()
                if cell and rx.match(cell):
                    if inst.get('hierPath'):
                        paths.add(inst['hierPath'])
        if device_kinds:
            kinds = set(k.lower() for k in device_kinds)
            scopes = self.device_scopes
            if isinstance(scopes, list):
                scopes = dict((s.get('hierPath', ''), s) for s in scopes if isinstance(s, dict))
            for path, info in (scopes or {}).items():
                if isinstance(info, dict) and str(info.get('kind') or '').lower() in kinds:
                    paths.add(path)
        return paths


EXPORT_ID = re.compile(br'"exportId":\s?"([0-9A-Za-z_-]+)"')


class LayoutText(object):
    """Fingerprint of a layout file's text: one hash per shape object and one for everything else.

    A layout that was edited and exported again is mostly the same text. Comparing the hashes finds the shapes that
    are new without decoding the others (``edited``). Only compact JSON whose shapes have no nested lists of objects is
    supported (what the exporters write); ``of`` returns ``None`` for anything else.
    """
    SHAPES = re.compile(br'"shapes":\s?\[\{')
    ID = b'"id":'                              # the ordinal of a shape: moves with every insertion before it
    # top-level fields that change with every export and are read by nothing here
    VOLATILE = [(b'"%s":' % k, re.compile(br'"%s":\s?("[^"]*"|\d+|\{[^{}]*\})' % k))
                for k in (b'generatedAt', b'exportId', b'sourceTsv', b'sourceFile', b'source', b'shapeCount', b'sourceShapeCount', b'bbox',
                          b'exportStatus')]

    def __init__(self, raw):
        start = self.SHAPES.search(raw)
        if start is None:
            raise ValueError('no shapes')
        end = raw.find(b'}]', start.end())
        if end < 0:
            raise ValueError('no end of the shapes')
        self.tail = raw[end + 1:]
        self.head = raw[:start.end() - 1] + self.tail               # the file with an empty shapes list
        between = b'}, {' if b' ' in start.group() else b'},{'
        before = raw.count(between, 0, start.end())                 # the whole file is split: that saves a copy of the shapes
        parts = raw.split(between)
        after = len(parts) - raw.count(between, end)
        parts = self.parts = parts[before:after]
        parts[0] = parts[0][parts[0].index(start.group()) + len(start.group()):]
        parts[-1] = parts[-1][:parts[-1].index(b'}]')]              # the first one of them is the end of the list
        self.exact = np.fromiter(map(hash, parts), dtype=np.int64, count=len(parts))      # the text as it is
        self._hashes = None
        self.head_hash = hash(self._lasting(self.head.rstrip()))

    @property
    def hashes(self):
        """A hash per shape without its ordinal."""
        if self._hashes is None:
            self._hashes = self._numberless(range(len(self.parts)))
        return self._hashes

    def _numberless(self, which):
        parts = self.parts
        return np.fromiter((hash((a, c.lstrip(b'0123456789 '))) for a, _, c in (parts[i].partition(self.ID) for i in which)),
                           dtype=np.int64, count=len(which))

    def learn(self, other):
        """Take the hashes of shapes that are the same text, number included, in an earlier file: most of them, as a rule."""
        if self._hashes is None:
            src = match(other.exact, self.exact)
            got = np.where(src >= 0, other.hashes[src], 0) if len(other.exact) else np.zeros(len(src), dtype=np.int64)
            new = np.nonzero(src < 0)[0].tolist()
            got[new] = self._numberless(new)
            self._hashes = got
        return self

    @staticmethod
    def _first(head, key, pattern):
        at = head.find(key)
        while at >= 0:
            m = pattern.match(head, at)
            if m:
                return m
            at = head.find(key, at + 1)
        return None

    def _lasting(self, head):
        """``head`` without the volatile fields of its top level."""
        found = sorted(m.span() for m in (self._first(head, *v) for v in self.VOLATILE) if m)
        kept, at, braces, brackets = [], 0, 0, 0
        for a, b in found:
            if a < at:                                             # inside the one before
                continue
            piece = head[at:a]
            codes = np.frombuffer(piece, dtype=np.uint8)
            braces += np.count_nonzero(codes == 123) - np.count_nonzero(codes == 125)
            brackets += np.count_nonzero(codes == 91) - np.count_nonzero(codes == 93)
            kept.append(piece)
            if braces != 1 or brackets:                        # inside another object
                kept.append(head[a:b])
                braces += kept[-1].count(b'{') - kept[-1].count(b'}')
                brackets += kept[-1].count(b'[') - kept[-1].count(b']')
            at = b
        return b''.join(kept + [head[at:]])

    @classmethod
    def of(cls, raw, n_shapes=None):
        """The fingerprint, or ``None`` when the text cannot be taken apart (``n_shapes``: how many it must have)."""
        try:
            got = cls(raw)
        except ValueError:
            return None
        if n_shapes is not None:       # the end of the list was guessed: what follows must be the rest of the object
            try:
                json.loads('{"shapes":[' + got.tail.decode('utf-8'))
            except ValueError:
                return None
            if len(got.parts) != n_shapes:
                return None
        return got

    def carried(self, src, same_head):
        """The fingerprint of an edited layout whose text nobody has seen: new shapes have none."""
        out = copy.copy(self)
        out.exact, out._hashes = (np.where(src >= 0, v[src], 0) for v in (self.exact, self.hashes))
        out.head_hash = self.head_hash if same_head else None
        return out

    def forget_text(self):
        """Keep the hashes only."""
        self.hashes
        self.head = self.tail = self.parts = None
        return self

    def close_to(self, other):
        """Most shapes of the two files are the same text."""
        same = (match(other.hashes, self.hashes) >= 0).sum()
        return same > 0.8 * max(len(self.hashes), len(other.hashes))

    def edited(self, base):
        """``(layout, src)``: this file read as an edit of layout ``base`` (``src``: base index per shape, -1 = new),
        or ``None`` when it has to be read in full."""
        earlier = base.fingerprint()
        if earlier is None:
            return None
        src = match(earlier.hashes, self.hashes)
        try:
            shapes = json.loads('[%s]' % ','.join('{%s}' % self.parts[i].decode('utf-8')
                                                  for i in np.nonzero(src < 0)[0].tolist()))
            payload = None
            if self.head_hash != earlier.head_hash:
                with no_gc():
                    payload = json.loads(self.head.decode('utf-8'))
                if not isinstance(payload, dict) or payload.get('shapes') != []:
                    return None
        except ValueError:
            return None
        if len(shapes) != int((src < 0).sum()) or not all(isinstance(s, dict) for s in shapes):
            return None
        out = base.patched(src, shapes, payload)
        found = EXPORT_ID.search(self.head)
        out.export_id = found.group(1).decode('ascii') if found else None
        return out, src


def match(old, new):
    """For every element of ``new`` the index of an equal element of ``old`` (the k-th equal one for the k-th), or -1."""
    old, new = np.asarray(old), np.asarray(new)
    if not len(old) or not len(new):
        return np.full(len(new), -1, dtype=np.int64)
    # an edited layout is the same at both ends: only what lies between has to be looked up
    n = min(len(old), len(new))
    differ = np.nonzero(old[:n] != new[:n])[0]
    head = int(differ[0]) if len(differ) else n
    differ = np.nonzero(old[len(old) - n + head:] != new[len(new) - n + head:])[0]
    tail = n - head - (int(differ[-1]) + 1 if len(differ) else 0)
    if head + tail:
        src = np.full(len(new), -1, dtype=np.int64)
        src[:head] = np.arange(head)
        src[len(new) - tail:] = np.arange(len(old) - tail, len(old))
        inner = match(old[head:len(old) - tail], new[head:len(new) - tail])
        src[head:len(new) - tail] = np.where(inner >= 0, inner + head, -1)
        return src
    a, b = np.argsort(old, kind='mergesort'), np.argsort(new, kind='mergesort')
    va, vb = old[a], new[b]
    run = np.nonzero(np.concatenate([[True], vb[1:] != vb[:-1]]))[0]
    nth = np.arange(len(vb)) - np.repeat(run, np.diff(np.append(run, len(vb))))
    at = np.searchsorted(va, vb) + nth
    ok = at < len(va)
    ok[ok] = va[at[ok]] == vb[ok]
    src = np.full(len(new), -1, dtype=np.int64)
    src[b[ok]] = a[at[ok]]
    return src


def load_layout(source, labels=None, raw=None, top=None):
    """Read a layout: a path (layout JSON, or GDSII / OASIS, then of the cell ``top``) or a dict. ``raw``: the uncompressed bytes of the file, when they are at hand; the result
    then also knows the file's text (``Layout.text``), so that a later version of it can be read as an edit."""
    if isinstance(source, dict):
        layout = _of_payload(source)
    else:
        from . import layoutcache
        path = os.path.abspath(str(source))
        data = raw
        if data is None and os.path.isfile(path) and os.path.getsize(path) > 1 << 20:
            data = read_bytes(path)
        streamed = stream.is_stream(path)
        digest = hashlib.sha256(data + (b'cell ' + str(top).encode('utf-8') if streamed else b'')).hexdigest() if data is not None else None
        layout = layoutcache.load(digest, path) if digest else None
        if layout is None:
            try:
                layout = _of_payload(stream.read(path, top) if streamed else parse_json(data) if data is not None else read_layout_json(source), path)
            except ValueError as error:
                raise ProbeError('RCP-E1002', 'layout is not valid JSON: %s' % error)
        if raw is not None:
            layout.file_digest = digest
            layout.remember(raw)
    if labels:
        if isinstance(labels, str):
            labels = read_layout_json(labels)
            labels = labels.get('labels', labels) if isinstance(labels, dict) else labels
        layout.add_labels(labels)
    return layout


def _of_payload(payload, path=None):
    if not isinstance(payload, dict) or not isinstance(payload.get('shapes'), list):
        raise ProbeError('RCP-E1002', 'layout JSON has no shapes array (expected schema-v2)')
    return Layout(payload, path)
