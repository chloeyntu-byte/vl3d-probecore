"""Layers nobody has given a role: the top plate of a capacitor, the film of a resistor, and layers with a place in the order only."""
import copy

from probecore.tech import load_tech
from probecore.session import Session
from tests import synth

CAP, RES = 'TOP/C0', 'TOP/R0'


def _capacitor(scopes=True, extra=(), path=CAP):
    """A plate PLT on M1, contacted from M2 by cuts that the layout does not say the lower end of; MARK is drawn around it."""
    shapes = [synth.box('M1', 0, 0, 20, 20, path=path), synth.box('PLT', 2, 2, 18, 18, path=path), synth.box('MARK', 1, 1, 19, 19, path=path),
              synth.box('M2', 3, 3, 17, 17, path=path)]
    shapes += [synth.box('V1', x, y, x + 1, y + 1, path=path) for x in range(4, 16, 3) for y in range(4, 16, 3)]
    shapes += [synth.box('M1', -10, 8, 0, 12, net='BOTTOM'), synth.box('M2', 17, 8, 40, 12, net='TOPSIDE')] + list(extra)
    lay = synth.layout(shapes)
    if scopes:
        lay['deviceScopes'] = {path: {'kind': 'capacitor'}}
    return lay


def _nets(session):
    return sorted(n for n in session.ix.net_comps if not n.startswith('_s'))


def _codes(session):
    return [w['code'] for w in session.info()['warnings'] if w['code'].startswith('capacitor')]


def test_the_plate_of_a_capacitor_is_found_by_how_it_is_drawn():
    s = Session(_capacitor(), tech=synth.tech())
    assert _nets(s) == ['BOTTOM', 'TOPSIDE']
    comp = lambda name: set(s.ix.net_comps[name])
    assert not comp('BOTTOM') & comp('TOPSIDE')
    plate = s.tech.layers['PLT']
    m1, m2 = s.tech.layers['M1'], s.tech.layers['M2']
    assert plate.kind == 'metal' and m1.zt < plate.zb < plate.zt < m2.zb and any(a.startswith('kind') for a in plate.assumed)
    assert 'MARK' not in s.tech.layers                       # the marker around it is none
    hint, = [w for w in s.info()['warnings'] if w['code'] == 'capacitor-plate-assumed']
    assert hint['layer'] == 'PLT' and hint['between'] == ['M1', 'M2'] and hint['cut'] == 'V1' and hint['message']
    # a via layer may name layers the technology does not describe
    tech = synth.tech()
    tech['layers'][1]['lowerLayers'] = ['M1', 'RIM']
    assert _nets(Session(_capacitor(), tech=tech)) == ['BOTTOM', 'TOPSIDE']
    # currents and capacitances have one idea of what is connected
    assert s.net_ix.net_comps.keys() == s.ix.net_comps.keys()


def test_without_devices_in_the_layout_it_is_only_told():
    s = Session(_capacitor(scopes=False), tech=synth.tech())
    assert len(s.ix.net_comps) == 1 and 'PLT' not in s.tech.layers
    assert _codes(s).count('capacitor-plate-not-known') == 1 and 'capacitor-plate-assumed' not in _codes(s)


def test_a_role_that_was_given_is_kept():
    tech = synth.tech()
    tech['layers'].append({'name': 'PLT', 'kind': 'ignore'})
    s = Session(_capacitor(), tech=tech)
    assert not set(('PLT', 'MARK')) & set(s.tech.layers) and len(s.ix.net_comps) == 1 and not _codes(s)
    tech['layers'][-1] = {'name': 'PLT', 'kind': 'metal', 'zBottomUm': 1.3, 'zTopUm': 1.5}
    tech['layers'][1]['lowerLayer'] = ['M1', 'PLT']
    s = Session(_capacitor(), tech=tech)
    assert _nets(s) == ['BOTTOM', 'TOPSIDE'] and s.tech.layers['PLT'].zt == 1.5 and not _codes(s)


def test_layers_around_vias_are_no_plates():
    """A frame drawn over a whole block, and a pad opening that cuts of two via layers lie in."""
    tech = synth.tech()
    tech['layers'] += [{'name': 'V2', 'kind': 'via', 'lowerLayer': 'M2', 'upperLayer': 'M3'},
                       {'name': 'M3', 'kind': 'metal', 'zBottomUm': 3.0, 'zTopUm': 3.4}]
    shapes = [synth.box('M1', 0, 0, 20, 20, net='A'), synth.box('M2', 0, 0, 20, 20), synth.box('M3', 0, 0, 20, 20), synth.box('OPEN', 1, 1, 19, 19)]
    shapes += [synth.box(cut, x, 5, x + 1, 6) for cut in ('V1', 'V2') for x in range(3, 15, 2)]
    shapes += [synth.box('BLOCK', -50, -50, 60, 60)]
    s = Session(synth.layout(shapes), tech=tech)
    assert _nets(s) == ['A'] and not _codes(s) and 'OPEN' not in s.tech.layers


def test_the_film_of_a_resistor_joins_nothing():
    """No marker layer says where the body is, but the layout says that it is a resistor."""
    tech = {'schema': 'rcprobe.tech.v1', 'layers': [
        {'name': 'PO', 'kind': 'poly', 'zBottomUm': 0.3, 'zTopUm': 0.5}, {'name': 'M1', 'kind': 'metal', 'zBottomUm': 1.0, 'zTopUm': 1.2},
        {'name': 'CO', 'kind': 'contact', 'lowerLayer': 'PO', 'upperLayer': 'M1'}]}
    shapes = [synth.box('PO', 0, 0, 20, 2, path=RES), synth.box('M1', 0, 0, 2, 2, path=RES), synth.box('M1', 18, 0, 20, 2, path=RES),
              synth.box('CO', 0.5, 0.5, 1.5, 1.5, path=RES), synth.box('CO', 18.5, 0.5, 19.5, 1.5, path=RES),
              synth.box('M1', -20, 0, 0, 2, net='A'), synth.box('M1', 20, 0, 40, 2, net='B')]
    lay = synth.layout(shapes)
    assert len(Session(copy.deepcopy(lay), tech=tech).ix.net_comps) == 1
    lay['deviceScopes'] = {RES: {'kind': 'resistor'}}
    s = Session(lay, tech=tech)
    assert _nets(s) == ['A', 'B']
    assert len(Session(lay, tech=tech, options={'deviceMode': 'conductor'}).ix.net_comps) == 1          # metal decides alone


def test_an_order_of_layers_is_no_height():
    """What an exporter without process data writes: evenly spaced places to draw at. Heights are made up from the order and say so."""
    layers = [{'name': 'M1', 'kind': 'metal', 'z': 15, 'height': 2, 'geometryApproximate': True},
              {'name': 'V1', 'kind': 'via', 'z': 18, 'height': 1, 'geometryApproximate': True, 'lowerLayer': 'M1', 'upperLayer': 'M2'},
              {'name': 'M2', 'kind': 'metal', 'z': 21, 'height': 2, 'geometryApproximate': True}]
    tech = load_tech(None, layers)
    m1, m2 = tech.layers['M1'], tech.layers['M2']
    assert 0 < m1.zb < m1.zt < m2.zb < m2.zt < 5 and all(any(a.startswith('z (') for a in l.assumed) for l in (m1, m2))
    assert all(l.zb is not None and l.zb >= 0 for l in tech.layers.values())
    # a known metal above: the others go below it
    tech = load_tech({'schema': 'rcprobe.tech.v1', 'layers': [{'name': 'M2', 'kind': 'metal', 'zBottomUm': 1.0, 'zTopUm': 1.5}]}, layers)
    assert 0 < tech.layers['M1'].zb < tech.layers['M1'].zt < 1.0 and tech.layers['M2'].zb == 1.0
    # real heights stay
    real = [dict(l, geometryApproximate=False) for l in layers]
    assert load_tech(None, real).layers['M1'].zb == 15


def test_heights_that_are_placeholders_say_so():
    layers = [{'name': 'M1', 'kind': 'metal', 'zBottomUm': 1.0, 'zTopUm': 1.4, 'approximate': True},
              {'name': 'M2', 'kind': 'metal', 'zBottomUm': 2.0, 'zTopUm': 2.4}]
    tech = load_tech({'schema': 'rcprobe.tech.v1', 'layers': layers})
    assert 'z' in tech.layers['M1'].assumed and 'z' not in tech.layers['M2'].assumed
