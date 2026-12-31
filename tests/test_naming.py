"""Net names of hierarchical layouts whose shapes carry the net of the cell they are drawn in (OA exports)."""
from probecore.session import Session

from tests import synth


def _device(path, x, name):
    """A cell whose own terminal ``name`` is a figure with that net name; nothing else in it is named."""
    return [synth.box('M1', x, 0, x + 2, 1, '', path=path), synth.box('M1', x, 0, x + 0.5, 1, name, path=path),
            synth.box('M1', x + 1, 0, x + 1.5, 1, name, path=path)]


def _layout(top_named):
    """Two instances of one device (terminal D): one wired to top net OUT, one to VDD; a third left alone."""
    shapes = [synth.box('M1', 1.5, 0, 10, 1, 'OUT' if top_named else ''), synth.box('M1', 21.5, 0, 30, 1, 'VDD')]
    shapes += _device('TOP/I1/M', 0, 'D') + _device('TOP/I2/M', 20, 'D') + _device('TOP/I3/M', 40, 'D')
    return synth.layout(shapes, [])


def _names(lay, **options):
    ix = Session(lay, tech=synth.tech(), options=options).ix
    return dict((n, len(c)) for n, c in ix.net_comps.items())


def test_top_level_net_names_win_over_device_terminals():
    assert _names(_layout(True)) == {'OUT': 1, 'VDD': 1, 'I3/M/D': 1}


def test_equal_local_names_do_not_join_instances():
    assert _names(_layout(False)) == {'VDD': 1, 'I1/M/D': 1, 'I3/M/D': 1}


def test_top_level_pieces_of_one_name_still_join():
    lay = _layout(True)
    lay['shapes'].append(synth.box('M1', 60, 0, 61, 1, 'OUT'))
    assert _names(lay)['OUT'] == 2
    lay['shapes'].append(synth.box('M1', 70, 0, 71, 1, 'OUT', path='TOP/I4'))       # the same name inside a cell
    names = _names(lay)
    assert names['OUT'] == 2 and names['I4/OUT'] == 1


def _tank(ends=('OUTP', 'OUTN'), block=('P', 'N'), bridge=False):
    """Two wires of the top cell joined by the coil of a block of passives (on M2), and an unrelated wire."""
    ring = [(0, 10, 1, 40), (0, 39, 30, 40), (29, 10, 30, 40)]
    shapes = [synth.box('M1', 0, 0, 1, 6, ends[0]), synth.box('M1', 29, 0, 30, 6, ends[1])]
    for x in (0, 29):                                          # the block's own leads: M1, via, M2
        shapes += [synth.box('M1', x, 5, x + 1, 9, path='TOP/P1'), synth.box('V1', x + 0.3, 8, x + 0.7, 8.4, path='TOP/P1'),
                   synth.box('M2', x, 7.5, x + 1, 10.5, path='TOP/P1')]
    shapes += [synth.box('M2', *b, path='TOP/P1/COIL') for b in ring]
    shapes += [synth.box('M2', 14, 38, 15, 42, path='TOP/P1/COIL/STRAP')]
    if bridge:
        shapes.append(synth.box('M1', 0, 0, 30, 1, path='TOP/B7'))
    pins = [dict(synth.pin(n, 'M1', x, 6, x + 1, 9), hierPath='TOP/P1') for n, x in zip(block, (0, 29))]
    lay = synth.layout(shapes + [synth.box('M1', 50, 0, 51, 9, 'VC')], pins)
    lay['instances'] = [{'hierPath': p, 'master': {'cell': p[-2:]}} for p in ('TOP/P1', 'TOP/P1/COIL', 'TOP/P1/COIL/STRAP')]
    return lay


def test_a_coil_does_not_make_one_net_of_its_two_ends():
    s = Session(_tank(), tech=synth.tech())
    assert len(s.ix.net_comps) == 2                               # one piece of metal
    ix = s.net_ix
    assert sorted(ix.net_comps) == ['OUTN', 'OUTP', 'VC']
    assert ix.warnings[-1] == {'code': 'nets-joined-by-device',
                               'items': [{'instance': 'TOP/P1/COIL', 'nets': ['OUTN', 'OUTP']}]}
    assert sorted(n['name'] for n in s.nets()) == ['OUTN', 'OUTP', 'VC']
    # the leads belong to the nets; the coil is a device interior that hangs on the nearer end
    assert len(s.net_shapes('OUTP')) == len(s.net_shapes('OUTN')) == 4
    coil = [i for i, p in enumerate(s.layout.shape_path) if p.startswith('TOP/P1/COIL')]
    assert not set(coil) & set(s.net_shapes('OUTP') + s.net_shapes('OUTN'))
    assert set(ix.comp[ix.r_joint].tolist()) == set(ix.net_comps['OUTP'] + ix.net_comps['OUTN'])
    assert len(s.target(indices=coil)[0]) == 4                    # asked for by its shapes, it is a conductor


def test_the_two_ends_have_a_capacitance_each_and_the_coil_a_resistance():
    from rcprobe.session import Session as RcSession
    s = RcSession(_tank(), tech=synth.tech())
    p, n = s.capacitance('OUTP', to='OUTN'), s.capacitance('OUTN')
    assert abs(p['C_total'] / n['C_total'] - 1) < 1e-6 and p['C_total'] > 0
    rows = s.table('nets', wait=True)['rows']
    assert sorted(r['net'] for r in rows) == ['OUTN', 'OUTP', 'VC'] and all(r['cTotalFF'] > 0 for r in rows)
    every = list(range(len(s.layout.shape_layer) - 1))
    r = s.resistance(indices=every, terminals=[{'point': [0.5, 0.5], 'layer': 'M1'}, {'point': [29.5, 0.5], 'layer': 'M1'}])
    assert r['R'] > 0


def test_metal_decides_when_no_device_explains_two_names():
    def nets(lay, **options):
        return sorted(Session(lay, tech=synth.tech(), options=options).net_ix.net_comps)
    assert nets(_tank(bridge=True)) == ['OUTN', 'VC']             # shorted by wiring as well
    assert nets(_tank(block=('P', 'P'))) == ['OUTN', 'VC']        # the block knows one net only
    assert nets(_tank(ends=('OUTP', 'OUTP'))) == ['OUTP', 'VC']   # one name: nothing to separate
    assert nets(_tank(), joinedNets='together') == ['OUTN', 'VC']
    assert nets(_tank(), deviceMode='conductor') == ['OUTN', 'VC']


def test_a_label_on_an_unmapped_layer_names_fill_only_when_nothing_else_says_the_name():
    def names(*labels):
        shapes = [synth.box('M1', 0, 0, 10, 1), synth.box('M2', 4, -5, 9, 5)]                    # a wire, and fill over it
        return sorted(Session(synth.layout(shapes, labels=list(labels)), tech=synth.tech()).ix.comp_name)

    def label(layer, path='TOP'):
        return {'text': 'OUT', 'layer': layer, 'x': 5.0, 'y': 0.5, 'hierPath': path}
    assert names(label('NOTES')) == ['OUT', '_s0']                          # the topmost metal, for want of better
    assert names(label('M1'), label('NOTES')) == ['OUT', '_s1']
    assert '_s1' not in names(label('M1', 'TOP/X1'), label('NOTES'))        # OUT of another cell is another net
