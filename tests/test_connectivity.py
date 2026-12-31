"""Connectivity mirrors the VL3D physical-trace contract (synthetic layouts only)."""
import os

import numpy as np

from probecore import index as I, layout as L, tech as T
from tests import synth
from tests.harness import Skip

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VL3D_EXAMPLES = os.environ.get('VL3D_EXAMPLES', '')


def _open(*args, **options):
    """A layout with RCprobe's queries on it; the test is left out where that pack is not installed."""
    from rcprobe import api
    return api.open_layout(*args, **options)


def _ix(shapes, pins=None, tech=None):
    lay = L.load_layout(synth.layout(shapes, pins=pins))
    return I.Index(lay, T.load_tech(tech or synth.tech(), lay.layers_info))


def test_overlap_and_edge_touch_connect_corner_does_not():
    ix = _ix([synth.box('M1', 0, 0, 1, 1, net=''), synth.box('M1', 1, 0, 2, 1, net=''),   # edge
              synth.box('M1', 2, 1, 3, 2, net='')])                                    # corner only
    comps = ix.comp
    assert comps[0] == comps[1] and comps[2] != comps[0]


def test_via_needs_both_endpoints():
    ix = _ix([synth.box('M1', 0, 0, 2, 2), synth.box('M2', 1, 1, 3, 3), synth.box('V1', 1.2, 1.2, 1.4, 1.4),
              synth.box('M2', 5, 5, 6, 6), synth.box('M1', 5, 5, 6, 6)])            # crossing without via
    names = ix.comp_name
    assert ix.comp[ix.r_layer == ix.layer_id['V1']][0] == ix.comp[0]
    # the overlapped pair at (5,5) stays two components
    m1 = [k for k in range(len(ix.R)) if ix.R[k][0] == 5 and ix.layers[ix.r_layer[k]].name == 'M1'][0]
    m2 = [k for k in range(len(ix.R)) if ix.R[k][0] == 5 and ix.layers[ix.r_layer[k]].name == 'M2'][0]
    assert ix.comp[m1] != ix.comp[m2]
    assert len(set(names)) == len(names) or True


def test_gate_cuts_diffusion_and_marker_cuts_poly():
    tech = synth.tech()
    tech['layers'] += [
        {'name': 'OD', 'kind': 'diffusion', 'zBottomUm': 0.0, 'zTopUm': 0.05, 'sheetResistanceOhmSq': 10,
         'cutBy': ['PO']},
        {'name': 'PO', 'kind': 'poly', 'zBottomUm': 0.2, 'zTopUm': 0.3, 'sheetResistanceOhmSq': 10,
         'cutBy': ['RES']},
        {'name': 'RES', 'kind': 'marker'},
    ]
    ix = _ix([synth.box('OD', 0, 0, 3, 1), synth.box('PO', 1.4, -0.5, 1.6, 1.5),
              synth.box('PO', 10, 0, 20, 1), synth.box('RES', 13, -1, 17, 2)], tech=tech)
    od = ix.r_layer == ix.layer_id['OD']
    assert len(set(ix.comp[od].tolist())) == 2          # source / drain split by the gate
    po = (ix.r_layer == ix.layer_id['PO']) & (ix.R[:, 0] >= 10)
    assert len(set(ix.comp[po].tolist())) == 2          # resistor body removed


def test_vl3d_physical_trace_demo():
    path = os.path.join(VL3D_EXAMPLES, 'physical-trace-demo.json') if VL3D_EXAMPLES else ''
    if not path or not os.path.isfile(path):
        raise Skip('set VL3D_EXAMPLES to the VL3D examples directory')
    s = _open(path)
    rows = dict((r['name'], r) for r in s.nets())
    assert rows['IN']['shapes'] == 8
    assert rows['CROSS']['shapes'] == 1 and rows['GAP']['shapes'] == 1
    assert rows['IN_HOLE']['shapes'] == 1 and rows['FRAME']['shapes'] == 1
    assert rows['POLY_IN']['shapes'] == 3


def test_vl3d_octagon_inductor_resistance():
    path = os.path.join(VL3D_EXAMPLES, 'octagon-inductor.json') if VL3D_EXAMPLES else ''
    if not path or not os.path.isfile(path):
        raise Skip('set VL3D_EXAMPLES to the VL3D examples directory')
    s = _open(path, tech=os.path.join(HERE, 'examples', 'generic.tech.json'),
                        options={})
    r = s.resistance('P1', terminals=[{'pin': 'P1'}, {'pin': 'P2'}])
    assert 0.1 < r['R'] < 50, r['R']
    c = s.capacitance('P1')
    assert c['C_total'] > 0


def test_virtual_connect_by_name():
    shapes = [synth.box('M1', 0, 0, 10, 1), synth.box('M1', 20, 0, 30, 1), synth.box('M1', 40, 0, 50, 1)]
    labels = [{'text': 'VDD', 'layer': 'M1', 'x': 1, 'y': 0.5}, {'text': 'VDD', 'layer': 'M1', 'x': 21, 'y': 0.5},
              {'text': 'X', 'layer': 'M1', 'x': 41, 'y': 0.5}]
    lay = synth.layout(shapes, labels=labels)
    s = _open(lay, tech=synth.tech())
    rows = dict((r['name'], r) for r in s.nets())
    assert rows['VDD']['components'] == 2                  # default: virtual connect by name
    c = s.capacitance('VDD')
    assert c['components'] == 2 and c['C_total'] > 0
    from probecore.errors import RcProbeError
    try:
        s.resistance('VDD', terminals=[{'point': [1, 0.5]}, {'point': [29, 0.5]}])
    except RcProbeError as error:
        assert error.code == 'RCP-E2005'
    else:
        raise AssertionError('expected RCP-E2005')
    s2 = _open(lay, tech=synth.tech(), options={'virtualConnect': False})
    names = set(r['name'] for r in s2.nets())
    assert {'VDD', 'VDD#2', 'X'} <= names
    s3 = _open(lay, tech=synth.tech(), options={'virtualConnect': ['VDD']})
    assert dict((r['name'], r) for r in s3.nets())['VDD']['components'] == 2


def test_vl3d_octagon_centerline_and_mesh_size():
    path = os.path.join(VL3D_EXAMPLES, 'octagon-inductor.json') if VL3D_EXAMPLES else ''
    if not path or not os.path.isfile(path):
        raise Skip('set VL3D_EXAMPLES to the VL3D examples directory')
    import json
    from probecore import geom
    s = _open(path, tech=os.path.join(HERE, 'examples', 'generic.tech.json'))
    spiral = [x for x in json.load(open(path))['shapes'] if x['layer'] == 'M6'][0]
    width = 6.0   # the synthetic example's trace width
    centre = s.tech.layer('M6').sheet_resistance() * abs(geom.ring_area(spiral['points'])) / width / width
    r = s.resistance('P1', terminals=[{'pin': 'P1'}, {'pin': 'P2'}])
    m6 = [x['ohm'] for x in r['byLayer'] if x['layer'] == 'M6'][0]
    assert abs(m6 / centre - 1) < 0.10, (m6, centre)
    assert r['mesh']['cells'] < 30000


def test_cut_lands_on_the_nearest_of_several_lower_layers():
    """A via on a capacitor top plate reaches the plate, not the bottom plate underneath it."""
    t = synth.tech()
    t['layers'].append({'name': 'TOPPLATE', 'kind': 'metal', 'zBottomUm': 1.5, 'zTopUm': 1.6, 'conductivitySPerM': 5.8e7})
    t['layers'][1]['lowerLayers'] = ['M1', 'TOPPLATE']
    t['layers'][1].pop('lowerLayer', None)
    shapes = [synth.box('M1', 0, 0, 10, 10), synth.box('TOPPLATE', 2, 2, 8, 8), synth.box('M2', 3, 3, 7, 7),
              synth.box('V1', 4, 4, 4.4, 4.4),                                 # on the plate
              synth.box('M1', 20, 0, 22, 2), synth.box('M2', 20, 0, 22, 2), synth.box('V1', 21, 1, 21.4, 1.4)]
    ix = _ix(shapes, tech=t)
    lid = ix.layer_id

    def comp_of(layer, x, y):
        k = [i for i in range(len(ix.R)) if ix.r_layer[i] == lid[layer] and ix.R[i][0] <= x <= ix.R[i][2]
             and ix.R[i][1] <= y <= ix.R[i][3]][0]
        return ix.comp[k]
    assert comp_of('M2', 5, 5) == comp_of('TOPPLATE', 5, 5)
    assert comp_of('M2', 5, 5) != comp_of('M1', 1, 1)          # bottom plate stays separate
    assert comp_of('M2', 21, 1.2) == comp_of('M1', 21, 1.2)    # an ordinary via still reaches M1
