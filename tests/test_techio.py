"""Technology importers, layer mapping, tech check and doctor (fictional sample files only)."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile

from probecore import tech as T
from probecore.layout import load_layout
from probecore.techio import convert, convert_one, detect_format, merge
from probecore.techio.check import check
from probecore.techio.deckfunction import DeckFunction
from probecore.techio.mapping import map_file, read_stream_map, suggest_map
from probecore.techio.vl3d import emit_profile
from tests import synth

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(HERE, 'tests', 'data')


def _layer(doc, name):
    for l in doc['layers']:
        if l['name'].upper() == name.upper():
            return l
    raise AssertionError('no layer %s in %s' % (name, [l['name'] for l in doc['layers']]))


def _close(a, b, tol=1e-6):
    assert abs(a - b) <= tol * max(1.0, abs(b)), (a, b)


def _open(*args, **options):
    """A layout with RCprobe's queries on it; the test is left out where that pack is not installed."""
    from rcprobe import api
    return api.open_layout(*args, **options)


def test_detect_formats():
    assert detect_format(os.path.join(DATA, 'fictional_emx.txt')) == 'emx'
    assert detect_format(os.path.join(DATA, 'fictional_itf.txt')) == 'itf'
    assert detect_format(os.path.join(DATA, 'fictional_ict.txt')) == 'ict'
    assert detect_format(os.path.join(DATA, 'fictional_xrc.txt')) == 'calibre'
    assert detect_format(os.path.join(HERE, 'examples', 'generic.tech.json')) == 'rcprobe'


def test_emx_stack_units_streams_and_merged_contacts():
    d = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    m1, m4, poly, diff = _layer(d, 'm1'), _layer(d, 'm4'), _layer(d, 'poly'), _layer(d, 'diff')
    # z measured from the top of the conductive substrate (200 um layer)
    _close(m1['zBottomUm'], 0.8)
    _close(m1['zTopUm'], 1.1)
    _close(poly['zBottomUm'], 0.15)          # "position 0.15" inside the 0.30 layer
    _close(m4['zTopUm'], 5.2)
    assert m1['conductivitySPerM'] == 5.8e7 and m4['sheetResistanceOhmSq'] == 0.0175
    assert m1['gds'] == '11/0' and diff['gds'] == '1/0' and 'L1T0*L5T0' in diff['gdsExpression']
    assert diff['kind'] == 'diffusion' and poly['kind'] == 'poly' and m1['kind'] == 'metal'
    _close(d['substrate']['resistivityOhmCm'], 10.0)
    # two via statements on one stream layer (cont*poly, cont*diff) are one cut layer
    cut = [l for l in d['layers'] if l.get('gds') == '3/0']
    assert len(cut) == 1 and set(cut[0]['lowerLayers']) == {'poly', 'diff'} and cut[0]['kind'] == 'contact'
    v1 = [l for l in d['layers'] if l.get('gds') == '31/0'][0]
    assert v1['resistancePerCutOhm'] == 2.0 and v1['lowerLayers'] == ['m1'] and v1['upperLayers'] == ['m2']
    _close(v1['zBottomUm'], 1.1)
    _close(v1['zTopUm'], 1.5)
    assert any('inferred' in a for a in d['assumed'])
    tech = T.load_tech(d)
    assert tech.layer('M1').sheet_resistance() > 0


def test_itf_conductor_embedded_in_dielectric_above():
    d = convert_one('itf', os.path.join(DATA, 'fictional_itf.txt'))
    poly, m1, m3, m4 = _layer(d, 'POLY'), _layer(d, 'METAL1'), _layer(d, 'METAL3'), _layer(d, 'METAL4')
    _close(poly['zBottomUm'], 0.30)   # on GOX (0.3)
    _close(m1['zBottomUm'], 1.10)     # GOX 0.3 + ILD0 0.5 + ILD1 0.3
    _close(m4['zBottomUm'], 3.20)
    _close(m4['zTopUm'], 5.20)
    assert m3['rhoVsWidth'] == [[0.2, 0.019], [1.0, 0.0175]]     # widest spacing column
    via1 = _layer(d, 'VIA1')
    assert via1['resistancePerCutOhm'] == 2.0 and via1['cutSizeUm'] == [0.2, 0.2]
    dcont = _layer(d, 'DCONT')
    assert _layer(d, dcont['lowerLayers'][0])['kind'] == 'diffusion'
    assert any('SUBSTRATE' in a for a in d['assumed'])
    d2 = convert_one('itf', os.path.join(DATA, 'fictional_itf.txt'), {'rhoSpacingUm': 0.2})
    assert _layer(d2, 'METAL3')['rhoVsWidth'] == [[0.2, 0.020], [1.0, 0.018]]


def test_ict_explicit_heights_and_resistivity_unit():
    d = convert_one('ict', os.path.join(DATA, 'fictional_ict.txt'))
    m1, m4 = _layer(d, 'M1'), _layer(d, 'M4')
    _close(m1['zBottomUm'], 0.8)
    _close(m4['zTopUm'], 5.2)
    _close(m1['conductivitySPerM'], 1e6 / 0.0174)
    assert m4['sheetResistanceOhmSq'] == 0.0175
    assert _layer(d, 'V3')['cutSizeUm'] == [0.4, 0.4]
    assert any('ohm*um' in a for a in d['assumed'])
    d2 = convert_one('ict', os.path.join(DATA, 'fictional_ict.txt'), {'ictResistivity': 'sheet'})
    assert _layer(d2, 'M1')['sheetResistanceOhmSq'] == 0.0174


def test_ict_without_heights_uses_via_order():
    text = '''
dielectric "TOPOX" { dielectric_constant 4.0 thickness 1.0 }
conductor "MB" { thickness 0.5 sheet_resistance 0.05 }
dielectric "MID" { dielectric_constant 3.9 thickness 0.6 }
conductor "MA" { thickness 0.3 sheet_resistance 0.08 }
dielectric "BOT" { dielectric_constant 3.9 thickness 0.4 }
via "VAB" { bottom_layer "MA" top_layer "MB" contact_resistance 1.0 }
'''
    from probecore.techio.ict import parse_ict
    d = parse_ict(text, 'x.ict').finish()
    _close(_layer(d, 'MA')['zBottomUm'], 0.4)
    _close(_layer(d, 'MB')['zBottomUm'], 1.0)
    assert any('top first' in a for a in d['assumed'])


def test_calibre_header_tables_and_area_resistance():
    d = convert_one('calibre', os.path.join(DATA, 'fictional_xrc.txt'))
    assert d['name'] == 'fictional_4m'
    m2, m4, nd = _layer(d, 'metal2'), _layer(d, 'metal4'), _layer(d, 'ndiff')
    _close(m4['zBottomUm'], 3.2)
    _close(m4['zTopUm'], 5.2)
    assert m2['rhoVsWidth'] == [[0.2, 0.019], [1.0, 0.0175]]
    _close(_layer(d, 'metal1')['conductivitySPerM'], 1e6 / 0.0174)
    assert nd['zBottomUm'] is None and nd['sheetResistanceOhmSq'] == 9.0
    via3 = _layer(d, 'via3')
    assert via3['cutSizeUm'] == [0.4, 0.4] and via3['resistanceAreaOhmUm2'] == 0.08
    assert any('encrypted' in n for n in d['notes'])
    tech = T.load_tech(d)
    _close(tech.layer('via3').r_cut, 0.08 / 0.16)          # area R / cut area
    assert tech.layer('ndiff').zb == 0.0 and 'z' in ' '.join(tech.layer('ndiff').assumed)


def test_calibre_width_bias_and_the_height_of_the_silicon():
    with open(os.path.join(DATA, 'fictional_xrc.txt')) as handle:
        text = handle.read()
    # the same stack over active silicon: no field oxide, every metal 0.3 lower; and lines that come out wider than drawn
    head, rest = text.split('RESISTANCE SHEET', 1)
    active = head[head.index('// Profile = field'):].replace('Profile = field', 'Profile = active')
    active = re.sub(r'---\s+(-?[\d.]+)\s', lambda m: '--- %.4f ' % (float(m.group(1)) - 0.3), active)
    table = 'PEX TABLE PIECEWISE DELTA_metal2\n[\n CORNERS(1) = { 0 }\n WIDTHS(2) = { 0.2 1.0 }\n SPACINGS(2) = { 0.2 1.0 }\n ' \
            'VALUE(4) = { 0.01 0.05 -0.02 -0.02 }\n]\n'
    folder = tempfile.mkdtemp(prefix='rcprobe-techio-')
    try:
        path = os.path.join(folder, 'rules.txt')
        with open(path, 'w') as handle:
            handle.write(head + active + 'RESISTANCE SHEET' + rest + table)
        d = convert_one('calibre', path)
    finally:
        shutil.rmtree(folder)
    nd = _layer(d, 'ndiff')
    assert (nd['zBottomUm'], nd['zTopUm']) == (0.0, 0.3)
    for doc in (d, emit_profile(d)):
        m2 = T.load_tech(doc).layer('metal2') or T.load_tech(doc).layer('M2')
        if m2 is not None:
            assert abs(float(m2.width_bias(0.2, 1.0)) - 0.05) < 1e-12 and abs(float(m2.width_bias(0.6, 0.2)) + 0.005) < 1e-12
            assert float(m2.width_bias(5.0, float('inf'))) == -0.02
    assert T.load_tech(d).layer('metal2').to_dict()['widthBiasUm']['values'] == [[0.01, 0.05], [-0.02, -0.02]]


def test_calibre_thickness_function_and_resistivity_over_spacing():
    with open(os.path.join(DATA, 'fictional_xrc.txt')) as handle:
        text = handle.read()
    text += """
PEX TABLE FUNCTION THICKNESS_metal2
[
  // CORNERS(1) = { typical }
  CORNERS(1) = { 0 }
  VALUE(1) = {
  {
    PROPERTY T
    TNOM = 0.5000
    Y=width()
    if(width()<=0.5){
    if(width()< 0.2)
    { Y = 0.2 }
    a=0*pow(Y,2)-1.0E-01
    }else{
    a = -0.2
    }
    X = density()
    if(Y<=0.5&&density()>=0.4){ X = 0.4 }
    T=TNOM*((a*pow(X,1))+1.05)
  }
  }
]
"""
    folder = tempfile.mkdtemp(prefix='rcprobe-techio-')
    try:
        path = os.path.join(folder, 'rules.txt')
        with open(path, 'w') as handle:
            handle.write(text)
        d = convert_one('calibre', path)
    finally:
        shutil.rmtree(folder)
    m2 = _layer(d, 'metal2')
    grid = m2['rhoVsWidthSpacing']
    layer = T.load_tech(d).layer('metal2')
    for w in grid['widthsUm']:
        for s in grid['spacingsUm']:
            density = w / (w + s)
            want = 1.05 - 0.1 * min(density, 0.4) if w <= 0.5 else 1.05 - 0.2 * density
            assert abs(float(layer.thick_ws(w, s)) - want) < 1e-12, (w, s)
    assert float(layer.rho_ws(0.2, 1e9)) == 0.019 and layer.rho_ws(0.2, 0.0) >= 0.019
    again = [l for l in emit_profile(d)['streamLayers'].values() if l['name'].lower() == 'metal2'] if any(l.get('gds') for l in d['layers']) else []
    assert all('thicknessVsWidthSpacing' in l['electrical'] for l in again)


def test_the_language_of_functions_in_a_deck():
    run = lambda text, **given: DeckFunction(text)(**given)
    assert run('a = 1 + 2*3 - 4/2; b = -a*(1-3)')['b'] == 10.0
    assert run('if (width() > 1 || density() == 0.5) { a = 1 } else if (width() < 0.1) a = 2 else { a = 3 }', width=0.05, density=0.1)['a'] == 2.0
    assert run('a=pow(2,0.5)*1.5E-1')['a'] == 2 ** 0.5 * 0.15
    for bad in ('a = __import__("os")', 'a = open(1)', 'a = (1', 'import os', 'a = b.c', '{ a = 1'):
        try:
            run(bad)
        except (ValueError, KeyError):
            continue
        raise AssertionError(bad)


def test_merge_first_file_wins_and_names_are_unified():
    emx = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    xrc = convert_one('calibre', os.path.join(DATA, 'fictional_xrc.txt'))
    d = merge(emx, xrc)
    m2 = _layer(d, 'm2')
    assert m2['conductivitySPerM'] == 5.8e7                 # kept from the first file
    assert m2['rhoVsWidth'] == [[0.2, 0.019], [1.0, 0.0175]]  # filled from the second
    assert d['aliases'].get('metal2') == 'm2'
    assert _layer(d, 'ndiff')['kind'] == 'diffusion'        # added
    assert len(d['importedFrom']) == 2
    both = convert([('emx', os.path.join(DATA, 'fictional_emx.txt')), ('auto', os.path.join(DATA, 'fictional_xrc.txt'))])
    assert both['layers'] == d['layers']


def test_vl3d_profile_roundtrip():
    d = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    prof = emit_profile(d)
    assert prof['schemaVersion'] == 1 and '11/0' in prof['streamLayers']
    assert prof['streamLayers']['31/0']['lowerLayer'] == 'M1'
    back = T.load_tech(prof)
    a, b = T.load_tech(d), back
    for name in ('M1', 'M2', 'M4', 'POLY'):
        _close(a.layer(name).zb, b.layer(name).zb)
        _close(a.layer(name).sheet_resistance(), b.layer(name).sheet_resistance())
    assert back.layer('L31_D0').r_cut == 2.0
    assert len(back.dielectrics) == len([x for x in d['dielectrics'] if x['zTopUm'] - x['zBottomUm'] < 500])


def _stream_layout():
    """Layout imported 'without a profile': layers named L<n>_D<d> with their numbers."""
    shapes = [synth.box('L11_D0', 0, 0, 40, 1, net=''), synth.box('L12_D0', 38, 0, 40, 20, net=''),
              synth.box('L31_D0', 38.4, 0.3, 38.6, 0.5), synth.box('L31_D0', 39.2, 0.3, 39.4, 0.5),
              synth.box('L11_D0', 0, 2, 30, 3, net=''), synth.box('L99_D0', -5, -5, 50, 30)]
    for s in shapes:
        num, dt = s['layer'][1:].split('_D')
        s['layerNumber'], s['datatype'] = int(num), int(dt)
    lay = synth.layout(shapes, labels=[{'text': 'A', 'layer': '11/0', 'x': 1, 'y': 0.5},
                                       {'text': 'B', 'layer': '12/0', 'x': 39, 'y': 19},
                                       {'text': 'C', 'layer': '11/0', 'x': 1, 'y': 2.5}])
    lay['layers'] = [{'name': n, 'layerNumber': int(n[1:].split('_D')[0]), 'datatype': 0, 'kind': 'stream',
                      'routing': False, 'approximate': True, 'zBottomUm': 0, 'zTopUm': 0.2}
                     for n in ('L11_D0', 'L12_D0', 'L31_D0', 'L99_D0')]
    return lay


def test_stream_numbers_map_layout_layers_and_labels():
    d = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    s = _open(_stream_layout(), tech=d)
    info = s.info()
    assert {m['layout'] for m in info['layerMapping']} >= {'L11_D0', 'L12_D0'}   # L31_D0: same name
    assert [u['layer'] for u in info['unusedLayoutLayers']] == ['L99_D0']
    names = {r['name'] for r in s.nets()}
    assert {'A', 'C'} <= names                                # labels on "11/0" resolve through gds
    r = s.resistance('A', terminals=[{'box': [0, 0, 0, 1]}, {'box': [38, 20, 40, 20]}])
    assert r['R'] > 0 and any(v['layer'] == 'L31_D0' for v in r['byVia'])
    c = s.capacitance('A', to='C')
    assert c['C_to'] > 0


def test_layer_map_roles_ignore_and_create():
    d = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    lmap = {'99/0': {'role': 'ignore'}, 'L12_D0': {'tech': 'm2', 'role': 'metal'}}
    s = _open(_stream_layout(), tech=d, options={'layerMap': lmap})
    assert s.info()['unusedLayoutLayers'] == [{'layer': 'L99_D0', 'shapes': 1}]
    rep = check(d, load_layout(_stream_layout()), layer_map=lmap)
    assert not [f for f in rep['findings'] if f['code'] == 'layout-layer-unknown']
    rep2 = check(d, load_layout(_stream_layout()))
    assert [f for f in rep2['findings'] if f['code'] == 'layout-layer-unknown' and f['layer'] == 'L99_D0']
    # a layer the technology lacks can be created by role (textbook values, reported as assumed)
    tech = T.load_tech(d, [{'name': 'XTRA', 'kind': 'stream'}], layer_map={'XTRA': {'role': 'metal'}})
    assert tech.layer('XTRA').kind == 'metal' and 'conductivity' in tech.layer('XTRA').assumed


def test_suggest_map_by_numbers_names_and_geometry():
    d = convert_one('emx', os.path.join(DATA, 'fictional_emx.txt'))
    sug = suggest_map(load_layout(_stream_layout()), d)
    assert sug['layers']['L11_D0']['tech'] == 'M1' and sug['layers']['L11_D0']['confidence'] >= 0.95
    assert sug['layers']['L31_D0']['tech'] == 'L31_D0'
    assert [u['layer'] for u in sug['unmapped']] == ['L99_D0']
    # names only, no numbers: MET1 ~ M1; unnamed square cuts between MET1 and MET2 -> the via
    shapes = [synth.box('MET1', 0, 0, 10, 1), synth.box('MET2', 0, 0, 1, 10)]
    shapes += [synth.box('XQ', 0.1 + 0.4 * k, 0.1, 0.3 + 0.4 * k, 0.3) for k in range(2)]
    shapes += [synth.box('MET1', 20, 0, 30, 1), synth.box('MET2', 20, 0, 21, 10)]
    shapes += [synth.box('XQ', 20.1 + 0.4 * k, 0.1, 20.3 + 0.4 * k, 0.3) for k in range(2)]
    lay = load_layout(synth.layout(shapes))
    sug2 = suggest_map(lay, synth.tech())
    assert sug2['layers']['MET1']['tech'] == 'M1' and sug2['layers']['MET2']['tech'] == 'M2'
    assert sug2['layers']['XQ']['tech'] == 'V1' and sug2['layers']['XQ']['cutSizeUm'] == [0.2, 0.2]
    m = map_file(sug2, 0.7)
    assert m['XQ'] == {'tech': 'V1', 'role': 'via'}


def test_suggest_map_poly_vs_diffusion_under_contacts():
    tech = synth.tech()
    tech['layers'] += [
        {'name': 'PO', 'kind': 'poly', 'zBottomUm': 0.2, 'zTopUm': 0.3},
        {'name': 'OD', 'kind': 'diffusion', 'zBottomUm': 0.0, 'zTopUm': 0.05},
        {'name': 'CO', 'kind': 'contact', 'lowerLayers': ['PO', 'OD'], 'upperLayer': 'M1',
         'zBottomUm': 0.3, 'zTopUm': 1.0}]
    shapes = [synth.box('M1', 0, 0, 30, 4)]
    shapes += [synth.box('AREA', 0, 0, 10, 4)]                                         # wide diffusion
    shapes += [synth.box('STRIP', 12 + 2 * k, 0, 12.1 + 2 * k, 4) for k in range(5)]  # narrow gates
    shapes += [synth.box('CC', 1 + k, 1, 1.1 + k, 1.1) for k in range(6)]               # contacts on AREA
    shapes += [synth.box('CC', 12.0 + 2 * k, 2, 12.1 + 2 * k, 2.1) for k in range(5)]  # contacts on STRIP
    sug = suggest_map(load_layout(synth.layout(shapes)), tech)
    assert sug['layers']['CC']['tech'] == 'CO'
    assert sug['layers']['STRIP']['tech'] == 'PO' and sug['layers']['AREA']['tech'] == 'OD'
    assert sug['layers']['STRIP']['confidence'] <= 0.5


def test_suggest_map_takes_no_marker_for_metal():
    """Three metals and stacked vias; a marker over a whole device, and a plate that only the vias to it land on."""
    tech = synth.tech()
    tech['layers'] += [{'name': 'M3', 'kind': 'metal', 'zBottomUm': 3.2, 'zTopUm': 3.6},
                       {'name': 'V2', 'kind': 'via', 'lowerLayer': 'M2', 'upperLayer': 'M3', 'zBottomUm': 2.4, 'zTopUm': 3.2}]
    metals = [synth.box(m, 20 * k, 0, 20 * k + 10, 10) for k in range(3) for m in ('M1', 'M2', 'M3')]
    cuts = lambda layer, x, y: [synth.box(layer, x + k, y, x + k + 0.2, y + 0.2) for k in range(8)]
    vias = [c for k in range(3) for name in ('XA', 'XB') for c in cuts(name, 20 * k + 1, 2)]     # XA M1-M2, XB M2-M3, stacked
    shapes = metals + vias + cuts('XA', 41, 4) + [synth.box('M1', 60, 0, 70, 10), synth.box('M2', 60, 0, 70, 10)] + \
        cuts('XA', 61, 2) + [synth.box('DEVICE', 0, 0, 12, 12)]
    got = suggest_map(load_layout(synth.layout(shapes)), tech)['layers']
    assert 'DEVICE' not in got and got['XA']['tech'] == 'V1'
    assert 'XB' not in got or got['XB']['tech'] == 'V2'
    # the same with a plate under cuts of the upper via alone
    shapes += [synth.box('M2', 80, 0, 90, 10), synth.box('M3', 80, 0, 90, 10), synth.box('PLATE', 82, 2, 89, 8)] + cuts('XB', 81, 4)
    got = suggest_map(load_layout(synth.layout(shapes)), tech)['layers']
    assert got['XB']['tech'] == 'V2' and got['PLATE'].get('create') and 'DEVICE' not in got
    # a metal the technology has and no layer is named after: what the cuts of one level land on, not what those of all do
    tech['layers'][-2]['name'], tech['layers'][-1]['upperLayer'] = 'TOPMOST', 'TOPMOST'
    marked = [s for s in shapes if s['layer'] not in ('M3', 'PLATE')]
    got = suggest_map(load_layout(synth.layout([dict(s, layer='V2') if s['layer'] == 'XB' else s for s in marked])), tech)
    assert got['layers'].get('DEVICE', {'confidence': 0})['confidence'] < 0.3
    assert 'DEVICE' not in map_file(got, 0.3)


def test_read_cadence_stream_map():
    tmp = tempfile.mkdtemp(prefix='rcprobe-test-')
    try:
        path = os.path.join(tmp, 'x.map')
        with open(path, 'w') as handle:
            handle.write('# fictional\nMETAL1 drawing 11 0\nMETAL1 pin 11 2\nPOLY1 drawing 2 0\n')
        names = read_stream_map(path)
        assert names == {'11/0': 'METAL1', '11/2': 'METAL1', '2/0': 'POLY1'}
        lay = synth.layout([synth.box('L2_D0', 0, 0, 1, 1)])
        lay['layers'] = [{'name': 'L2_D0', 'layerNumber': 2, 'datatype': 0}]
        sug = suggest_map(load_layout(lay), {
            'schema': 'rcprobe.tech.v1', 'layers': [{'name': 'POLY', 'kind': 'poly', 'zBottomUm': 0.2,
                                                     'zTopUm': 0.3}]}, stream_map=names)
        assert sug['layers']['L2_D0']['tech'] == 'POLY'
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_check_reports_units_and_never_raises():
    bad = synth.tech()
    bad['layers'][0]['zTopUm'] = 301.0                 # a thickness in nm typed as um
    bad['layers'][2]['conductivitySPerM'] = 1.7e-6     # ohm*cm typed as S/m
    bad['layers'].append({'name': 'VX', 'kind': 'via', 'lowerLayer': 'M2', 'upperLayer': 'M9'})
    bad['layers'].append({'name': 'M7', 'kind': 'metal'})
    rep = check(bad)
    codes = {(f['code'], f.get('layer')) for f in rep['findings']}
    assert ('unit-thickness', 'M1') in codes and ('unit-sigma', 'M2') in codes
    assert ('cut-endpoint-missing', 'VX') in codes and ('no-z', 'M7') in codes
    assert rep['summary']['errors'] >= 3
    ok = check(os.path.join(HERE, 'examples', 'generic.tech.json'))
    assert ok['summary']['errors'] == 0


def test_cut_size_measured_from_layout_for_area_resistance():
    t = synth.tech()
    t['layers'][1].pop('resistancePerCutOhm')
    t['layers'][1]['resistanceAreaOhmUm2'] = 0.08
    lay = load_layout(synth.layout([synth.box('M1', 0, 0, 5, 5), synth.box('M2', 0, 0, 5, 5),
                                    synth.box('V1', 1, 1, 1.4, 1.4), synth.box('V1', 2, 1, 2.4, 1.4)]))
    tech = T.load_tech(t, lay.layers_info, layout=lay)
    _close(tech.layer('V1').r_cut, 0.08 / 0.16)
    assert any('measured from the layout' in a for a in tech.layer('V1').assumed)


# What viewer 1.3.0 accepts in a layer profile (its tools/pdk_profile.py). It refuses a file with any other field when it opens an OA library.
PROFILE_FIELDS = set(('schemaVersion', 'id', 'version', 'extends', 'match', 'preferences', 'defaults', 'rules', 'auxiliary', 'streamLayers', 'dielectrics',
                      'substrate', 'electricalExtras'))
LAYER_FIELDS = set(('kind', 'semantic', 'routing', 'defaultVisible', 'metal', 'lowerMetal', 'upperMetal', 'lowerLayer', 'upperLayer', 'lowerLayers',
                    'upperLayers', 'stackIndex', 'thicknessUm', 'thicknessSource', 'zBottomUm', 'zTopUm', 'approximate', 'conductivitySPerM',
                    'sheetResistanceOhmSq', 'resistancePerCutOhm', 'cutSizeUm', 'electrical'))


def test_a_written_profile_is_one_the_viewer_takes():
    path = lambda name: os.path.join(DATA, name)
    docs = [convert_one('emx', path('fictional_emx.txt')), convert_one('ict', path('fictional_ict.txt')), convert_one('itf', path('fictional_itf.txt')),
            convert_one('calibre', path('fictional_xrc.txt')), convert([('auto', path('fictional_emx.txt')), ('auto', path('fictional_xrc.txt'))])]
    with open(os.path.join(HERE, 'examples', 'generic.tech.json')) as handle:
        docs.append(dict(json.load(handle), name='my process (rev 2)'))
    profiles = [emit_profile(d) for d in docs]
    cuts = 0
    for prof in profiles:
        assert not set(prof) - PROFILE_FIELDS and re.match(r'^[A-Za-z0-9_.:+-]+$', prof['id']), prof['id']
        for layer in prof['streamLayers'].values():
            assert not set(layer) - LAYER_FIELDS - set(('name', 'purpose', 'color')), layer
        for rule in prof['rules']:
            assert set(rule) == set(('layers', 'properties')) and not set(rule['properties']) - LAYER_FIELDS, rule
        for layer in list(prof['streamLayers'].values()) + [r['properties'] for r in prof['rules']]:
            if layer['kind'] in ('via', 'contact'):                      # what a cut connects is said by its end points
                assert (layer.get('lowerLayer') or layer.get('lowerLayers')) and (layer.get('upperLayer') or layer.get('upperLayers')), layer
                cuts += 1
    assert cuts and profiles[-1]['id'] == 'my-process-rev-2'
    tool = os.path.join(os.environ.get('VL3D_ROOT') or '', 'tools', 'pdk_profile.py')
    if os.path.isfile(tool):                                             # the viewer's own check, where there is a viewer
        tmp = tempfile.mkdtemp(prefix='rcprobe-test-')
        try:
            for k, prof in enumerate(profiles):
                name = os.path.join(tmp, '%d.json' % k)
                with open(name, 'w') as handle:
                    json.dump(prof, handle)
                subprocess.check_output([sys.executable, tool, '--check', name], stderr=subprocess.STDOUT, env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


def test_cli_tech_convert_check_suggest_and_doctor():
    import rcprobe.cli  # noqa: F401  the last steps are RCprobe's commands
    tmp = tempfile.mkdtemp(prefix='rcprobe-test-')
    try:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
        py = sys.executable
        out = os.path.join(tmp, 'tech.json')
        prof = os.path.join(tmp, 'profile.json')
        cmd = [py, '-m', 'probecore', 'tech', 'convert', os.path.join(DATA, 'fictional_emx.txt'),
               os.path.join(DATA, 'fictional_xrc.txt'), '-o', out, '--emit-vl3d-profile', prof]
        subprocess.check_call(cmd, cwd=HERE, env=env, stderr=subprocess.DEVNULL)
        doc = json.load(open(out))
        assert doc['schema'] == 'rcprobe.tech.v1' and len(doc['importedFrom']) == 2
        assert json.load(open(prof))['schemaVersion'] == 1
        lay = os.path.join(tmp, 'lay.json')
        with open(lay, 'w') as handle:
            json.dump(_stream_layout(), handle)
        rep = json.loads(subprocess.check_output([py, '-m', 'probecore', 'tech', 'check', out, lay, '--json'],
                                                 cwd=HERE, env=env))
        assert rep['schema'] == 'rcprobe.techcheck.v1'
        mp = os.path.join(tmp, 'map.json')
        subprocess.check_call([py, '-m', 'probecore', 'tech', 'suggest-map', lay, out, '-o', mp, '--json'], cwd=HERE,
                              env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        assert json.load(open(mp))['L11_D0']['tech'] == 'M1'
        txt = subprocess.check_output([py, '-m', 'rcprobe', 'nets', lay, '--tech', out, '--layer-map', mp],
                                      cwd=HERE, env=env).decode('utf-8')
        assert 'A' in txt
        doc = json.loads(subprocess.check_output([py, '-m', 'rcprobe', 'doctor', '--json', '--port', '0'],
                                                 cwd=HERE, env=env))
        assert doc['ok'] is True and any(i['check'] == 'self-test' and i['status'] == 'ok' for i in doc['items'])
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _mos_tech():
    t = synth.tech()
    t['layers'] += [
        {'name': 'PO', 'kind': 'poly', 'zBottomUm': 0.2, 'zTopUm': 0.35, 'sheetResistanceOhmSq': 8.0},
        {'name': 'OD', 'kind': 'diffusion', 'zBottomUm': 0.0, 'zTopUm': 0.05, 'sheetResistanceOhmSq': 9.0},
        {'name': 'CO', 'kind': 'contact', 'lowerLayers': ['PO', 'OD'], 'upperLayer': 'M1', 'resistancePerCutOhm': 15}]
    return t


def _mos_layout():
    # one transistor: diffusion 0..6 x 0..2, gate poly 2.9..3.1 crossing it, extended to a pad at y=4
    shapes = [synth.box('OD', 0, 0, 6, 2), synth.box('PO', 2.9, -0.4, 3.1, 4.0), synth.box('PO', 2.5, 3.5, 3.5, 4.0),
              synth.box('M1', 0.2, 0.5, 1.0, 1.5), synth.box('CO', 0.4, 0.8, 0.6, 1.0),
              synth.box('M1', 5.0, 0.5, 5.8, 1.5), synth.box('CO', 5.2, 0.8, 5.4, 1.0)]
    return synth.layout(shapes, labels=[{'text': 'G', 'layer': 'PO', 'x': 3.0, 'y': 3.8},
                                        {'text': 'S', 'layer': 'M1', 'x': 0.5, 'y': 1.0},
                                        {'text': 'D', 'layer': 'M1', 'x': 5.5, 'y': 1.0}])


def test_gate_region_and_default_poly_cut():
    # no cutBy given: diffusion is cut by poly by default (reported), so S and D are separate nets
    s = _open(_mos_layout(), tech=_mos_tech(), options={'deviceMode': 'conductor'})
    names = {r['name'] for r in s.nets()}
    assert {'S', 'D', 'G'} <= names
    assert s.ix.stats['gateRects'] >= 1
    assert any('cut by PO' in a for a in s.ix.tech.layer('OD').assumed)
    c_ideal_gate = s.capacitance('G')['C_total']
    s2 = _open(_mos_layout(), tech=_mos_tech(), options={'deviceMode': 'conductor',
                                                                   'gateRegions': 'conductor'})
    c_full = s2.capacitance('G')['C_total']
    assert c_ideal_gate < c_full          # the poly over the channel is the device, not wiring


def test_surface_conductor_has_no_area_cap_to_substrate():
    s = _open(_mos_layout(), tech=_mos_tech(), options={'deviceMode': 'conductor'})
    c = s.capacitance('S')
    sub = [r for r in c['byLayerPair'] if r['layer'] == 'OD' and r['other'] == 'substrate']
    assert not sub or sum(r['fF'] for r in sub) < 1e-6
    assert any('junction' in a for a in c['approximations'])


def test_suggest_map_text_layers_created_layers_and_marker_cuts():
    tmp = tempfile.mkdtemp(prefix='rcprobe-test-')
    try:
        smap = os.path.join(tmp, 's.map')
        with open(smap, 'w') as handle:
            handle.write('# fictional stream map\nME1 drawing 11 0\nME1 pin 111 0\nME2 drawing 12 0\nME2TXT drawing 112 0\n'
                         'POLY drawing 2 0\nACTIVE drawing 1 0\nCONT drawing 3 0\nNWELL drawing 9 0\nRESMK drawing 7 0\n')
        names = read_stream_map(smap)
        assert names.purpose['111/0'] == 'pin'
        # a technology that only knows the metals and the via (like an EMX file without front-end layers)
        t = {'schema': 'rcprobe.tech.v1', 'layers': [
            {'name': 'M1', 'kind': 'metal', 'zBottomUm': 0.8, 'zTopUm': 1.1, 'gds': '11/0'},
            {'name': 'M2', 'kind': 'metal', 'zBottomUm': 1.5, 'zTopUm': 1.8, 'gds': '12/0'},
            {'name': 'V1', 'kind': 'via', 'lowerLayer': 'M1', 'upperLayer': 'M2', 'gds': '31/0',
             'resistancePerCutOhm': 2.0}]}
        shapes = [synth.box('L1_D0', 0, 0, 10, 3), synth.box('L2_D0', 4.9, -0.5, 5.1, 6),
                  synth.box('L2_D0', 4.5, 5, 5.5, 6), synth.box('L11_D0', 0, 0.5, 2, 1.5),
                  synth.box('L11_D0', 4.4, 5.1, 5.6, 5.9), synth.box('L9_D0', -2, -2, 12, 8),
                  synth.box('L7_D0', 6, 3.5, 7, 4.5)]
        shapes += [synth.box('L3_D0', 0.3 + 0.4 * k, 0.8, 0.5 + 0.4 * k, 1.0) for k in range(3)]
        shapes += [synth.box('L3_D0', 4.7 + 0.4 * k, 5.4, 4.9 + 0.4 * k, 5.6) for k in range(2)]
        for s in shapes:
            num, dt = s['layer'][1:].split('_D')
            s['layerNumber'], s['datatype'] = int(num), int(dt)
        lay = synth.layout(shapes, labels=[{'text': 'G', 'layer': '111/0', 'x': 5, 'y': 5.5},
                                           {'text': 'S', 'layer': '112/0', 'x': 1, 'y': 1}])
        lay['layers'] = [{'name': 'L%d_D0' % n, 'layerNumber': n, 'datatype': 0} for n in (1, 2, 3, 7, 9, 11)]
        sug = suggest_map(load_layout(lay), t, stream_map=names)
        assert sug['textLayers']['111/0']['tech'] == 'M1'
        assert sug['layers']['L2_D0']['role'] == 'poly' and sug['layers']['L2_D0'].get('create')
        assert sug['layers']['L1_D0']['role'] == 'diffusion'
        assert sug['layers']['L3_D0']['role'] == 'contact'
        assert set(sug['layers']['L3_D0']['lowerLayers']) == {'POLY', 'ACTIVE'}
        assert 'L9_D0' not in sug['layers']                       # a well is never a conductor
        m = map_file(sug)
        assert m['111/0'] == {'tech': 'M1', 'role': 'text'} and m['L2_D0']['assumed']
        m['7/0'] = {'tech': 'RESMK', 'role': 'marker', 'cuts': ['POLY']}
        s = _open(lay, tech=t, options={'layerMap': m, 'deviceMode': 'conductor'})
        names_found = {r['name'] for r in s.nets()}
        assert 'G' in names_found
        tech = s.ix.tech
        assert 'RESMK' in tech.layer('POLY').cut_by and tech.layer('ACTIVE').cut_by == ['POLY']
        assert any('created from the layer map' in a for a in tech.layer('POLY').assumed)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_stream_map_gives_numbers_to_named_layers():
    """An exported layout has layer names, the process file stream numbers: the stream map joins them."""
    from tests.synth import box, layout
    doc = {'schema': 'rcprobe.tech.v1', 'name': 'n', 'layers': [
        {'name': 'm1', 'kind': 'metal', 'zBottomUm': 1.0, 'zTopUm': 1.2, 'gds': '61/0', 'conductivitySPerM': 5e7},
        {'name': 'L70_D0', 'kind': 'via', 'zBottomUm': 1.2, 'zTopUm': 1.5, 'gds': '70/0', 'lowerLayer': 'm1',
         'upperLayer': 'mt1', 'resistancePerCutOhm': 1.0},
        {'name': 'mt1', 'kind': 'metal', 'zBottomUm': 1.5, 'zTopUm': 2.5, 'gds': '120/0', 'conductivitySPerM': 5e7}]}
    folder = tempfile.mkdtemp()
    try:
        path = os.path.join(folder, 'stream.map')
        with open(path, 'w') as handle:
            handle.write('; names\n M1 drawing 61 0\n V1 drawing 70 0\n V1 pin 70 3\n TM1 drawing 120 0\n')
        lay = layout([box('M1', 0, 0, 9, 1), box('TM1', 0, 0, 9, 1), box('V1', 1, 0.4, 1.2, 0.6)])
        source = os.path.join(folder, 'lay.json')
        with open(source, 'w') as handle:
            json.dump(lay, handle)
        got = suggest_map(load_layout(source), doc, read_stream_map(path))['layers']
        assert got['TM1']['tech'].upper() == 'MT1' and got['V1']['tech'].upper() == 'L70_D0', got
    finally:
        shutil.rmtree(folder)
