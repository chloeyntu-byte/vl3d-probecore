"""Names of the schematic for a layout that only knows its own: from its netlist, an LVS run, an extraction, a table."""
import os
import shutil
import tempfile

from probecore import cliutil, netnames
from probecore.aliases import aliases
from probecore.errors import ProbeError
from probecore.layout import load_layout
from probecore.session import Session
from tests import synth

def _net(session, x, y):
    (comp, _), = session.net_ix.comps_at([(x, y)], tol=1e-3, include_ideal=True)[0]
    return session.net_ix.comp_name[comp]


class _Folder(object):
    def __enter__(self):
        self.path = tempfile.mkdtemp(prefix='rcprobe-names-')
        return self

    def __exit__(self, *_):
        shutil.rmtree(self.path, ignore_errors=True)

    def write(self, name, text):
        with open(os.path.join(self.path, name), 'w') as handle:
            handle.write(text)
        return os.path.join(self.path, name)


def test_by_what_the_nets_are_connected_to():
    s = Session(synth.stages(), tech=synth.device_tech())
    with _Folder() as f:
        got, (report,) = netnames.names_for(s, f.write('chain.cdl', synth.STAGES))
    assert report == {'file': 'chain.cdl', 'how': 'connectivity', 'nets': 3}, report
    assert got == {'IN': 'IN', _net(s, 10, 0.45): 'MID', _net(s, -0.3, 2.0): 'A1'}, got
    # the two sides of the last transistor look the same: no guess


def test_a_device_with_a_model_of_its_own_is_known_from_the_netlist_and_names_its_nets():
    with _Folder() as f:
        source = netnames.read(f.write('chain.cdl', synth.STAGES))
    assert source.models() == ['mom']
    s = Session(synth.stages(True), tech=synth.device_tech(), options={'idealCells': ['mom*']})
    assert s.net_ix.ideal_roots == ['TOP/C1']
    got, _ = netnames.names_for(s, source)
    assert got[_net(s, 5.2, 7.0)] == 'CTL' and got[_net(s, 10, 0.45)] == 'MID', got
    assert netnames.Netlist('.subckt A P N\nC0 P N 1p $[film]\nR1 P N 5 $[bar]\n.ends').black_boxes() == ['bar', 'film']


def test_only_devices_with_wiring_are_left_to_their_models():
    """A resistor is poly with contacts and a piece of the first metal at its ends: extracted as drawn, whatever the netlist calls it with."""
    lay = synth.stages(True)
    lay['shapes'] += [dict(s, hierPath='TOP/R1') for s in synth.transistor(40.0, 'x') if s['layer'] != 'OD'] + [
        dict(s, hierPath='TOP/Q1') for s in synth.transistor(60.0, 'x') + [synth.box('M2', 60, 0, 61, 1)]]
    lay['instances'] += [synth.instance('TOP/R1', 'bar_2'), synth.instance('TOP/Q1', 'rf_1'), synth.instance('TOP/Q2', 'other')]
    cells = cliutil.cells_with_wiring(load_layout(lay), ['mom', 'bar', 'rf', 'none'], synth.device_tech())
    assert cells == {'mom_17': 'mom', 'rf_1': 'rf'}, cells


def test_transistors_in_cells_of_their_own_count_as_well():
    lay = synth.stages()
    lay['deviceScopes'] = dict((p, {'kind': 'mos'}) for p in ('TOP/IA', 'TOP/IB'))
    lay['instances'] = [synth.instance(p, 'transistor_5') for p in ('TOP/IA', 'TOP/IB')]
    s = Session(lay, tech=synth.device_tech())
    assert len(s.net_ix.ideal_roots) == 2
    with _Folder() as f:
        got, _ = netnames.names_for(s, f.write('chain.cdl', synth.STAGES))
    assert got[_net(s, 10, 0.45)] == 'MID', got


def test_from_an_lvs_folder():
    s = Session(synth.stages(), tech=synth.device_tech())
    with _Folder() as f:
        os.mkdir(os.path.join(f.path, 'svdb'))
        f.write('svdb/CHAIN.sp', '.SUBCKT CHAIN IN\nX0 4 7 5 1 STAGE $T=20000 0 0 0 $X=19500 $Y=-1400\nM0 7 IN 3 1 nch L=1e-07 W=1e-06 $X=0 $Y=0 $D=1\n.ENDS\n'
                                '.SUBCKT STAGE 1 2 3 4\nM0 1 2 3 4 nch L=1e-07 W=1e-06 $X=0 $Y=0 $D=1\n.ENDS\n')
        f.write('svdb/CHAIN.nxf', '% CHAIN 5 CHAIN 5\n0 IN 0 IN\n0 7 0 MID\n0 3 0 A1\n0 4 0 OUT\n0 5 0 A2\n')
        got, (report,) = netnames.names_for(s, f.path)
    assert report['how'] == 'LVS'
    assert got[_net(s, 10, 0.45)] == 'MID' and got[_net(s, -0.3, 2.0)] == 'A1' and got['IN'] == 'IN', got
    assert set(got.values()) == set(('IN', 'MID', 'A1', 'OUT', 'A2')), got


def test_by_coordinates_and_from_a_table():
    s = Session(synth.stages(), tech=synth.device_tech())
    middle = _net(s, 10, 0.45)
    with _Folder() as f:
        dspf = f.write('x.dspf', '*|DSPF 1.5\n*|NET X1/MID 1.0PF\n*|S (X1/MID:1 10.0 0.45)\n*|S (X1/MID:2 12.0\n*|+ 0.45)\n')
        got, (report,) = netnames.names_for(s, dspf)
        assert got == {middle: 'X1/MID'} and report['how'] == 'coordinates'
        table = f.write('names.txt', 'layout, schematic\n%s, MIDDLE\nin, INPUT  # any case\nGONE, X\n' % middle)
        got, _ = netnames.names_for(s, [table, dspf])
        assert got == {middle: 'MIDDLE', 'IN': 'INPUT'}, got                    # what the first file says stands
        # the service: names of a file for every pack, read again when the file changes
        a = aliases(s)
        assert a.read(table)[0]['nets'] == 2 and a.first() == {middle: 'MIDDLE', 'IN': 'INPUT'} and a.resolve('INPUT') == 'IN'
        version = a.table()['version']
        a.read(table)
        assert a.table()['version'] == version
        with open(table, 'w') as handle:
            handle.write('IN INPUT2\n')
        os.utime(table, (1, 1))
        a.read(table)
        assert a.first() == {'IN': 'INPUT2'}
        a.read(None)
        assert a.first() == {}
    for path in (dspf, None):
        try:
            netnames.read(dspf) if path else a.read(dspf)
        except ProbeError as error:
            assert error.code == 'RCP-E1001'
        else:
            raise AssertionError('a file that is gone')
