"""GDSII and OASIS files as layouts, read with ``gdstk``.

As much of the viewer's import (``tools/import_stream_layout.py``) as an analysis needs: every polygon and path of the hierarchy in place, text labels
and instances, with the same occurrence paths, so nets have the same names from either. Layers are called ``L<layer>_D<datatype>``; which layer of the technology
that is follows from the stream numbers the technology gives (``probecore.tech``) or from a layer map.
"""
from __future__ import division

import os
import re

import numpy as np

from .errors import ProbeError

SUFFIXES = ('.gds', '.gds2', '.gdsii', '.oas', '.oasis', '.gds.gz')
INSTALL = 'reading GDSII and OASIS needs gdstk: "python -m pip install --only-binary :all: gdstk" (for an old Linux: "gdstk<1"), or import the file with the viewer first'


def is_stream(path):
    return str(path).lower().endswith(SUFFIXES)


def _segment(text):
    return re.sub(r'[\\/\r\n\t ]+', '_', str(text or 'cell').strip()) or 'cell'


def _library(path):
    try:
        import gdstk
    except ImportError as error:
        raise ProbeError('RCP-E1001', '%s (%s)' % (INSTALL, error))
    if not os.path.isfile(path):
        raise ProbeError('RCP-E1001', 'layout file not found: %s' % os.path.basename(path))
    try:
        return gdstk.read_oas(path) if str(path).lower().endswith(('.oas', '.oasis')) else gdstk.read_gds(path)
    except Exception as error:                                          # gdstk raises its own kinds
        raise ProbeError('RCP-E1002', 'the stream file cannot be read: %s' % error)


def read(path, top=None):
    """The layout as the object a layout JSON holds. ``top``: the cell, when the file has several that are in no other."""
    library = _library(str(path))
    um = float(library.unit) * 1e6
    cells = dict((c.name, c) for c in library.cells)
    tops = sorted(c.name for c in library.top_level())
    if top is not None and top not in cells:
        raise ProbeError('RCP-E1002', 'no cell %s in the file; top cells: %s' % (top, ', '.join(tops[:12]) or 'none'))
    if top is None and len(tops) != 1:
        raise ProbeError('RCP-E1002', 'the file has %d top cells, say which one (--cell): %s' % (len(tops), ', '.join(tops[:12])))
    name = top or tops[0]
    own, shapes, labels, instances, serial, used = {}, [], [], [], {}, {}

    def figures(cell):
        """Polygons of a cell in its own frame: ``[(layer, datatype, points)]``."""
        if cell.name not in own:
            polygons = list(cell.polygons) + [p for path_ in cell.paths for p in path_.to_polygons()]
            own[cell.name] = [(int(p.layer), int(p.datatype), np.asarray(p.points, dtype=float)) for p in polygons if len(p.points) >= 3]
        return own[cell.name]

    def place(cell, path_, turn, shift, above):
        """``turn``: 2 x 2 matrix, ``shift``: where the origin is."""
        for layer, datatype, points in figures(cell):
            at = np.round((points.dot(turn.T) + shift) * um, 6)
            shapes.append({'layer': 'L%d_D%d' % (layer, datatype), 'layerNumber': layer, 'datatype': datatype, 'hierPath': path_, 'type': 'polygon', 'purpose': 'drawing',
                           'points': at.tolist()})
        for label in cell.labels:
            at = np.round((np.asarray(label.origin, dtype=float).dot(turn.T) + shift) * um, 6)
            labels.append({'text': str(label.text), 'layer': '%d/%d' % (label.layer, label.texttype), 'layerNumber': int(label.layer), 'datatype': int(label.texttype),
                           'x': float(at[0]), 'y': float(at[1]), 'hierPath': path_})
        for ref in cell.references:
            master = cells.get(ref.cell) if isinstance(ref.cell, str) else ref.cell
            if master is None:
                continue
            offsets = [(0.0, 0.0)] if ref.repetition is None else [tuple(o) for o in ref.repetition.get_offsets()] or [(0.0, 0.0)]
            serial[path_] = serial.get(path_, 0) + 1
            base = 'I%d_%s' % (serial[path_], _segment(master.name))
            c, s, m = np.cos(ref.rotation or 0.0), np.sin(ref.rotation or 0.0), float(ref.magnification or 1.0)
            local = m * np.array([[c, -s], [s, c]]).dot(np.diag([1.0, -1.0 if ref.x_reflection else 1.0]))
            box = master.bounding_box()
            for k, offset in enumerate(offsets):
                wanted = '%s[%d]' % (base, k) if len(offsets) > 1 else base
                names = used.setdefault(path_, {})
                names[wanted] = names.get(wanted, 0) + 1
                below = '%s/%s' % (path_, wanted if names[wanted] == 1 else '%s#%d' % (wanted, names[wanted]))
                whole = turn.dot(local)
                to = turn.dot(np.asarray(ref.origin, dtype=float) + offset) + shift
                record = {'hierPath': below, 'parentPath': path_, 'name': below.rsplit('/', 1)[1], 'master': {'library': 'STREAM', 'cell': master.name, 'view': 'layout'},
                          'transform': {'angle': round(float(np.degrees(np.arctan2(whole[1, 0], whole[0, 0]))), 6), 'magnification': round(float(np.hypot(whole[0, 0], whole[1, 0])), 6),
                                        'mirror': bool(np.linalg.det(whole) < 0), 'translation': np.round(to * um, 6).tolist()}}
                if box is not None:
                    (x0, y0), (x1, y1) = box
                    at = (np.array([(x0, y0), (x1, y0), (x1, y1), (x0, y1)]).dot(whole.T) + to) * um
                    record['bbox'] = {'min': np.round(at.min(axis=0), 6).tolist(), 'max': np.round(at.max(axis=0), 6).tolist()}
                instances.append(record)
                if master.name != cell.name and master.name not in above:
                    place(master, below, whole, to, above + (cell.name,))
    place(cells[name], _segment(name), np.eye(2), np.zeros(2), ())
    known = sorted(set((s['layerNumber'], s['datatype']) for s in shapes))
    return {'schemaVersion': 2, 'units': 'um', 'library': 'STREAM', 'cell': name, 'view': 'layout', 'sourceFile': os.path.basename(str(path)),
            'layers': [{'name': 'L%d_D%d' % key, 'layerNumber': key[0], 'datatype': key[1], 'stackIndex': k, 'geometryApproximate': True} for k, key in enumerate(known)],
            'shapes': shapes, 'instances': instances, 'labels': labels, 'pins': []}
