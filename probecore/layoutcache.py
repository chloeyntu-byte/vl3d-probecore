"""Decoded layouts on disk, so that opening the same file again (another process, a restarted service) skips the
decoding of its JSON.

One file per layout content under ``<cache dir>/layouts``, written in the background after a large layout was read.
``RCPROBE_LAYOUT_CACHE=0`` turns it off. The files are Python ``marshal`` data: private to this user and this Python
version, never a format to exchange, and any file that does not read cleanly is ignored.
"""
from __future__ import division

import marshal
import os
import sys
import threading

import numpy as np

from .layout import Layout

FORMAT = 2
MIN_SHAPES = 20000
MAX_FILES = 12
MAX_BYTES = 1 << 30
SETTLED = 60.0             # seconds without another edit after which an edited layout is worth writing
_waiting, _lock = None, threading.Lock()
PLAIN = ('cell', 'library', 'layers_info', 'instances', 'device_scopes', 'pins', 'labels', 'technology', 'export_id')
FIELDS = ('layer', 'net', 'path', 'purpose')


def _dir():
    from .doctor import cache_dir
    return None if os.environ.get('RCPROBE_LAYOUT_CACHE') == '0' else os.path.join(cache_dir(), 'layouts')


def _path(digest):
    base = _dir()
    return os.path.join(base, '%s-%d-py%d%d.bin' % ((digest[:32], FORMAT) + sys.version_info[:2])) if base else None


def load(digest, source_path=None):
    """The layout whose uncompressed JSON has this SHA-256, or ``None``."""
    path = _path(digest)
    try:
        with open(path, 'rb') as handle:
            doc = marshal.load(handle)
        os.utime(path, None)
        layout = Layout({'shapes': []}, source_path)
        for name in PLAIN:
            setattr(layout, name, doc[name])
        n = doc['n']
        columns = []
        codes = {}
        for field in FIELDS:
            values, code = doc[field]
            code = np.frombuffer(code, dtype=np.int32).astype(np.int64)
            if len(code) != n:
                return None
            codes[field] = (values, code)
            columns.append([values[k] for k in code.tolist()])
        rings = [[]] * n
        for i, r in doc['rings']:
            rings[i] = r
        layout._take((columns[0], columns[1], columns[2], columns[3], rings, np.frombuffer(doc['isbox'], dtype=bool).copy(),
                      np.frombuffer(doc['bbox'], dtype=float).reshape(n, 4).copy()))
        layout._codes = codes
        layout.shape_digests = np.frombuffer(doc['digests'], dtype='V16')
        layout._side_digest = doc['side']
        return layout
    except (TypeError, OSError, EOFError, ValueError, KeyError, IndexError):      # no cache, no file, another content
        return None


def save(digest, layout, wait=0):
    """Write it in the background, ``wait`` seconds from now unless another one is to be written by then; does nothing for
    small layouts, without a writable cache, or when it is there."""
    global _waiting
    path = _path(digest)
    if path is None or layout.n_shapes < MIN_SHAPES or layout.shape_digests is None or layout.added_labels or \
            os.path.isfile(path):
        return None
    thread = threading.Timer(wait, _write, args=(path, layout))
    thread.daemon = True
    with _lock:
        if _waiting is not None:
            _waiting.cancel()
        _waiting = thread if wait else None
    thread.start()
    return thread


def _write(path, layout):
    try:
        doc = dict((name, getattr(layout, name)) for name in PLAIN)
        doc.update({'n': layout.n_shapes, 'isbox': layout.shape_isbox.tobytes(), 'bbox': layout.shape_bbox.tobytes(),
                    'rings': [(i, layout.shape_rings[i]) for i in np.nonzero(~layout.shape_isbox)[0].tolist()],
                    'digests': layout.shape_digests.tobytes(), 'side': layout._side_digest})
        for field in FIELDS:
            values, code = layout.codes(field)
            doc[field] = (values, code.astype(np.int32).tobytes())
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = '%s.%d.tmp' % (path, os.getpid())
        with open(tmp, 'wb') as handle:
            marshal.dump(doc, handle)
        os.replace(tmp, path)
        _prune(os.path.dirname(path))
    except (OSError, ValueError, TypeError):
        pass


def _prune(base):
    rows = []
    for name in os.listdir(base):
        path = os.path.join(base, name)
        try:
            st = os.stat(path)
            rows.append((st.st_mtime, st.st_size, path))
        except OSError:
            continue
    total = 0
    for k, (_, size, path) in enumerate(sorted(rows, reverse=True)):
        total += size
        if k >= MAX_FILES or (k and total > MAX_BYTES):
            os.remove(path)
