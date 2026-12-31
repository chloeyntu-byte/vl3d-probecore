"""GDSII and OASIS files read directly."""
import os
import shutil
import sys
import tempfile

import numpy as np

from probecore import stream
from probecore.errors import ProbeError
from probecore.layout import load_layout
from tests.harness import Skip


def _gdstk():
    try:
        import gdstk
        return gdstk
    except ImportError:
        raise Skip('gdstk is not installed')


def _file(folder, name='t.gds', second=False):
    g = _gdstk()
    lib = g.Library(unit=1e-6, precision=1e-9)
    leaf = lib.new_cell('leaf')
    leaf.add(g.rectangle((0, 0), (2, 1), layer=1), g.Label('A', (0.5, 0.5), layer=1, texttype=5))
    top = lib.new_cell('top')
    top.add(g.FlexPath([(0, -5), (10, -5)], 0.4, layer=2, datatype=3))
    top.add(g.Reference(leaf, (10, 20), rotation=np.pi / 2), g.Reference(leaf, (30, 0), x_reflection=True, columns=2, rows=1, spacing=(5, 5)))
    if second:
        lib.new_cell('other').add(g.rectangle((0, 0), (1, 1), layer=1))
    path = os.path.join(folder, name)
    (lib.write_oas if name.endswith('.oas') else lib.write_gds)(path)
    return path


def _error(run):
    try:
        run()
    except ProbeError as error:
        return error
    raise AssertionError('no error')


def test_shapes_labels_and_instances_are_in_place():
    folder = tempfile.mkdtemp(prefix='rcprobe-stream-')
    try:
        for name in ('t.gds', 't.oas'):
            path = _file(folder, name)
            lay = load_layout(path)
            assert lay.cell == 'top' and lay.n_shapes == 4
            boxes = sorted((s['layer'], s['hierPath'], round(min(p[0] for p in s['points']), 6), round(min(p[1] for p in s['points']), 6)) for s in stream.read(path)['shapes'])
            assert boxes == [('L1_D0', 'top/I1_leaf', 9.0, 20.0), ('L1_D0', 'top/I2_leaf[0]', 30.0, -1.0), ('L1_D0', 'top/I2_leaf[1]', 35.0, -1.0), ('L2_D3', 'top', 0.0, -5.2)], boxes
            assert sorted((l['text'], l['x'], l['y']) for l in lay.labels) == [('A', 9.5, 20.5), ('A', 30.5, -0.5), ('A', 35.5, -0.5)]
            assert [i['master']['cell'] for i in lay.instances] == ['leaf'] * 3
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_which_cell_and_what_cannot_be_read():
    folder = tempfile.mkdtemp(prefix='rcprobe-stream-')
    try:
        path = _file(folder, second=True)
        assert '--cell' in str(_error(lambda: load_layout(path))) and 'other, top' in str(_error(lambda: load_layout(path)))
        assert load_layout(path, top='other').n_shapes == 1 and load_layout(path, top='top').n_shapes == 4
        assert 'no cell x' in str(_error(lambda: load_layout(path, top='x')))
        assert _error(lambda: load_layout(os.path.join(folder, 'none.gds'))).code == 'RCP-E1001'
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_without_gdstk_it_says_how_to_get_it():
    before = sys.modules.get('gdstk')
    sys.modules['gdstk'] = None
    try:
        error = _error(lambda: stream.read('x.gds'))
        assert error.code == 'RCP-E1001' and 'pip install' in str(error)
    finally:
        sys.modules.pop('gdstk')
        if before is not None:
            sys.modules['gdstk'] = before
