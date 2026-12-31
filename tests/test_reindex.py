"""An edited layout: indexed as a change of the earlier one, with the results of an index made from scratch."""
import copy
import gzip
import json
import os
import random
import shutil
import tempfile
import threading

import numpy as np

from probecore import digest, layout as L, layoutcache, service
from probecore.jsonutil import plain, read_bytes
from probecore.session import Session
from tests import synth
from tests.edited import _edit, _layout, _shape, _tech

OD, PO, M1, M2 = 'OD', 'PO', 'M1', 'M2'


def _same_index(a, b):
    for name in ('R', 'r_shape', 'r_layer', 'r_grow', 'r_gate', 'r_ideal', 'comp', 'comp_order', 'comp_bounds', 'shape_comp'):
        x, y = getattr(a, name), getattr(b, name)
        assert x.shape == y.shape and (x == y).all(), name
    assert a.comp_name == b.comp_name and a.net_comps == b.net_comps
    edges = [sorted(set(zip(np.minimum(*ix.edges).tolist(), np.maximum(*ix.edges).tolist()))) for ix in (a, b)]
    assert edges[0] == edges[1]
    assert dict(a.pins_by_comp) == dict(b.pins_by_comp)
    assert a.geometry_exact == b.geometry_exact
    drop = ('indexSeconds', 'connectSeconds', 'nameSeconds')
    assert dict((k, v) for k, v in a.stats.items() if k not in drop) == dict((k, v) for k, v in b.stats.items() if k not in drop)


def test_random_edits_give_the_index_made_from_scratch():
    tech = _tech()
    for seed in range(60):
        rnd = random.Random(seed)
        lay = _layout(rnd, 160)
        s = Session(lay, tech=tech, options={'deviceMode': rnd.choice(['ideal', 'exclude', 'conductor'])})
        for _ in range(3):                             # edits of edits
            lay = _edit(rnd, lay)
            new = s.reindex(lay)
            assert new.change is not None
            fresh = Session(lay, tech=tech, options=s.options)
            _same_index(new.ix, fresh.ix)
            _same_index(new.net_ix, fresh.net_ix)
            _check_change(s, new)
            s = new


def _check_change(old, new):
    c = new.change
    for i, k in enumerate(c.shape_src.tolist()):
        if k >= 0:
            a, b = old.layout, new.layout
            assert (a.shape_layer[k], a.shape_path[k], a.shape_net[k]) == (b.shape_layer[i], b.shape_path[i], b.shape_net[i])
            assert np.array_equal(a.shape_bbox[k], b.shape_bbox[i])
    boxes = lambda ix, comp: sorted(map(tuple, np.column_stack([ix.R, ix.r_layer])[ix.comp == comp].tolist()))
    for k, i in enumerate(c.pieces.same.tolist()):
        if i >= 0:
            assert boxes(old.ix, k) == boxes(new.ix, i)
    runs = c.shape_runs()
    src = np.full(new.layout.n_shapes, -1)
    for a, b, n in runs:
        src[a:a + n] = np.arange(b, b + n)
    assert (src == c.shape_src).all()


def _rows(session, kind):
    rows = session.table(kind, page_size=10000, wait=True)['rows']
    key = (lambda r: r['net']) if kind == 'nets' else (lambda r: tuple(sorted((r['netA'], r['netB']))))
    return dict((key(r), r) for r in rows)


def _close(a, b):
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_close(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_close(x, y) for x, y in zip(a, b))
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= 1e-9 * max(abs(a), abs(b), 1e-3)
    return a == b


def test_tables_keep_what_the_edit_cannot_reach():
    """Wires far apart: only the ones near the edit are computed again, and every value is the one of a new table."""
    from rcprobe import table as tablemod
    from rcprobe.session import Session as RcSession
    shapes = []
    for k in range(12):
        x = 80.0 * k
        for j, name in enumerate(('A', 'B', 'C')):
            shapes.append(synth.box('M%d' % (1 + j % 2), x + j, 0, x + j + 0.5, 20, '%s%d' % (name, k)))
    shapes.append(synth.box('M2', 0, 30, 900, 31, 'LONG'))
    lay = synth.layout(shapes, [synth.pin('A0', 'M1', 0, 0, 0.5, 1), synth.pin('A0X', 'M1', 0, 19, 0.5, 20)])
    lay['pins'][1]['net'] = 'A0'
    tech = synth.tech()
    s = RcSession(lay, tech=tech)
    s.table('nets', wait=True)
    edited = copy.deepcopy(lay)
    edited['shapes'][15] = synth.box('M1', 400, 0, 401.0, 20, 'A5')             # a wire of group 5 gets wider
    edited['shapes'].insert(0, synth.box('M1', 400, 40, 401, 42, 'NEW'))        # and all numbers move
    new = s.reindex(edited)
    assert new.change.changed_nets == ['A5', 'NEW'] and new.change.gone_nets == []
    state = new.table_state()
    todo = [new.net_ix.comp_name[c] for c in range(new.net_ix.n_comp) if c not in state.comp_done]
    assert set(todo) == {'A5', 'B5', 'C5', 'LONG', 'NEW'}, todo
    assert 'A0' in state.r_done and state.r_done['A0']['ohm'] > 0
    got = dict((k, _rows(new, k)) for k in ('nets', 'couplings'))
    tablemod._MEMORY.clear()
    want = dict((k, _rows(RcSession(edited, tech=tech), k)) for k in ('nets', 'couplings'))
    for kind in got:
        assert got[kind].keys() == want[kind].keys()
        for name in got[kind]:
            assert _close(got[kind][name], want[kind][name]), (got[kind][name], want[kind][name])


def test_a_supply_net_is_updated_where_the_edit_is():
    """A grid that is most of the layout: after an edit only what is near it is evaluated again, with the result of a new one."""
    from rcprobe import cap
    from rcprobe.session import Session as RcSession
    shapes = [synth.box('M1', 0, 5.0 * k, 200, 5.0 * k + 1, 'VSS') for k in range(40)] + [synth.box('M2', 5.0 * k, 0, 5.0 * k + 1, 200, 'VSS') for k in range(40)]
    shapes += [synth.box('V1', 5.0 * k + 0.4, 5.0 * j + 0.4, 5.0 * k + 0.6, 5.0 * j + 0.6, 'VSS') for k in range(40) for j in range(40)]
    shapes += [synth.box('M1', 10, 5.0 * k + 2, 60, 5.0 * k + 3, 'N%d' % k) for k in range(20)]
    s = RcSession(synth.layout(shapes), tech=synth.tech())
    before = s.capacitance('VSS')['C_total']
    edited = copy.deepcopy(shapes)
    edited[-1] = synth.box('M1', 10, 97, 80, 98, 'N19')                         # a wire gets longer
    del edited[0]                                                               # and a rail goes
    new = s.reindex(synth.layout(edited))
    got = new.capacitance('VSS')['C_total']
    m = cap.model(new.net_ix)
    assert m.taken_over > 0.8 * sum(len(h) for h in m.have.values())
    want = RcSession(synth.layout(edited), tech=synth.tech()).capacitance('VSS')['C_total']
    assert abs(got / want - 1) < 1e-9 and abs(got / before - 1) > 1e-3


def test_random_tables_after_an_edit():
    from rcprobe import table as tablemod
    from rcprobe.session import Session as RcSession
    tech = _tech()
    reused = 0
    for seed in range(12):
        rnd = random.Random(100 + seed)
        lay = _layout(rnd, 60)
        for s in lay['shapes']:                        # two groups, out of each other's reach
            if rnd.random() < 0.5:
                s['points'] = [[x + 200.0, y] for x, y in s['points']]
                s.pop('bbox', None)
        s = RcSession(lay, tech=tech)
        s.table('nets', wait=True)
        # (not the order of the shapes: where two equally near conductors overlap it decides which one counts)
        lay = _edit(rnd, lay, ('new', 'drop', 'replace'))
        new = s.reindex(lay)
        state = new.table_state()
        reused += len(state.comp_done)
        got = _rows(new, 'nets')
        tablemod._MEMORY.clear()
        want = _rows(RcSession(lay, tech=tech), 'nets')
        assert got.keys() == want.keys()
        for name in got:
            assert _close(got[name], want[name]), (seed, got[name], want[name])
    assert reused > 50


def _write(path, lay, **dump):
    raw = json.dumps(lay, **(dump or {'separators': (',', ':'), 'sort_keys': True})).encode()
    with (gzip.open(path, 'wb') if path.endswith('.gz') else open(path, 'wb')) as handle:
        handle.write(raw)


def test_an_edited_file_is_read_as_a_difference():
    tmp = tempfile.mkdtemp(prefix='probecore-edit-')
    try:
        for seed in range(25):
            rnd = random.Random(seed)
            lay = _layout(rnd, 80)
            lay.update({'generatedAt': '2000', 'shapeCount': 80, 'bbox': {'min': [0, 0], 'max': [20, 20]}, 'exportStatus': {'n': [1]}})
            path = os.path.join(tmp, 'a.json' + rnd.choice(['', '.gz']))
            dump = rnd.choice([{}, {'separators': (', ', ': ')}])
            _write(path, lay, **dump)
            base = L.load_layout(path, raw=read_bytes(path))
            assert base.fingerprint() is not None
            new = _edit(rnd, lay)
            new.update({'generatedAt': '2001', 'shapeCount': len(new['shapes']), 'bbox': {'min': [0, 0], 'max': [21, 20]},
                        'exportStatus': {'n': [2]}})
            _write(path, new, **dump)
            text = L.LayoutText.of(read_bytes(path))
            same_rest = new['pins'] == lay['pins'] and new['deviceScopes'] == lay['deviceScopes']
            assert (text.head_hash == base.text.head_hash) == same_rest
            got, src = text.edited(base)
            want = L.load_layout(path)
            assert digest.layout_digest(got) == digest.layout_digest(want)
            assert got.pins == want.pins and got.device_scopes == want.device_scopes
            assert np.array_equal(np.nan_to_num(got.shape_bbox), np.nan_to_num(want.shape_bbox))
            assert (src < 0).sum() <= 6
            for field in ('layer', 'net', 'path', 'purpose'):
                values, code = got.codes(field)
                assert [values[k] for k in code] == getattr(want, 'shape_' + field)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_only_top_level_fields_are_volatile():
    def head(**more):
        lay = dict(synth.layout([synth.box('M1', 0, 0, 1, 1)]), instances=[{'hierPath': 'TOP/A', 'bbox': {'min': [0, 0], 'max': more.pop('at', [1, 1])}}])
        return L.LayoutText.of(json.dumps(dict(sorted(dict(lay, **more).items()))).encode(), 1).head_hash
    assert head() != head(at=[2, 2])                        # an instance that moved is not the bounding box of the cell
    assert head(bbox={'min': [0, 0], 'max': [1, 1]}) == head(bbox={'min': [0, 0], 'max': [2, 1]})
    assert head(exportStatus={'n': 1}) == head(exportStatus={'n': 2}) != head(units='nm')


def test_layout_text_refuses_what_it_cannot_take_apart():
    shape = synth.box('M1', 0, 0, 1, 1, 'A')
    ok = json.dumps({'shapes': [shape, shape]}).encode()
    assert L.LayoutText.of(ok, 2) is not None
    nested = json.dumps({'shapes': [dict(shape, extra=[{'a': 1}, {'b': 2}]), shape]}).encode()
    assert L.LayoutText.of(nested, 2) is None
    assert L.LayoutText.of(json.dumps({'shapes': [shape, shape]}, indent=1).encode(), 2) is None
    assert L.LayoutText.of(b'{"shapes":[]}', 0) is None
    tricky = {'shapes': [dict(shape, label='},{'), shape]}
    assert L.LayoutText.of(json.dumps(tricky, separators=(',', ':')).encode(), 2) is None
    assert L.LayoutText.of(json.dumps(tricky).encode(), 2) is not None


def test_the_service_derives_an_edited_layout_and_says_what_changed():
    tmp = tempfile.mkdtemp(prefix='probecore-live-')
    svc = service.Service('rcprobe')
    try:
        rnd = random.Random(5)
        lay = _layout(rnd, 200)
        path, tech = os.path.join(tmp, 'v.json.gz'), os.path.join(tmp, 't.json')
        _write(path, lay)
        with open(tech, 'w') as handle:
            json.dump(_tech(), handle)
        ask = {'layoutPath': path, 'techPath': tech}
        one, reused = svc.open_session(ask)
        assert not reused and one.change is None
        del lay['shapes'][7]
        for k, s in enumerate(lay['shapes']):
            s['id'] = k
        _write(path, lay)
        os.utime(path, (1, 1))
        got = []
        threads = [threading.Thread(target=lambda: got.append(svc.open_session(dict(ask)))) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        two = got[0][0]
        assert all(s is two for s, _ in got) and svc.index_builds == 2 and svc.index_edits == 1
        assert two.change.base_id == one.id
        assert two.change.summary()['shapes'] == {'added': [], 'removed': [7], 'runs': [[0, 0, 7], [7, 8, 192]]}
        # written with other spacing: read in full, still matched by content; the caller may say what changed
        lay['shapes'].append(synth.box('M1', 50, 50, 51, 51, 'FAR'))
        _write(path, lay, indent=1)
        os.utime(path, (2, 2))
        three, _ = svc.open_session(dict(ask, baseSessionId=two.id, changed={'shapes': {'added': [199], 'removed': []}}))
        assert three.change.base_id == two.id and three.change.summary()['shapes']['added'] == [199]
        assert three.change.changed_nets == ['FAR']
        # a wrong statement about the change does no harm
        lay['shapes'][3] = synth.box('M1', 60, 50, 61, 51, 'FAR2')
        inline, _ = svc.open_session(dict({'layout': lay, 'techPath': tech}, baseSessionId=three.id,
                                          changed={'shapes': {'added': [5], 'removed': [5]}}))
        assert 'FAR2' in inline.net_ix.net_comps
        _same_index(inline.ix, Session(lay, tech=tech).ix)
        # other technology or options: another session, from scratch
        with open(tech, 'a') as handle:
            handle.write('\n')
        four, _ = svc.open_session(ask)
        assert four.change is None and svc.index_builds == svc.index_edits + 2
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cells_and_what_is_in_them():
    lay = L.load_layout(_layout(random.Random(9), 80))
    paths = lay.shape_path + ['TOP/D', 'TOP/D1/', 'NOPE']
    for cell in set(paths):
        want = [p == cell or p.startswith(cell + '/') for p in lay.shape_path]
        assert lay.below(cell).tolist() == want, cell


def test_numbers_for_json():
    nan, inf = float('nan'), float('inf')
    got = plain({1: np.array([1.0, nan, inf]), 'a': [1.5, -inf], 'b': [1, 2.5, None], 'c': (True, 'x', np.int32(3)), 'd': [np.float32(nan), [nan]],
                 'e': np.arange(3), 'f': []})
    assert got == {'1': [1.0, None, None], 'a': [1.5, None], 'b': [1, 2.5, None], 'c': [True, 'x', 3], 'd': [None, [None]], 'e': [0, 1, 2], 'f': []}


def test_decoded_layouts_are_cached_on_disk():
    tmp = tempfile.mkdtemp(prefix='probecore-cache-')
    had, small = dict(os.environ), layoutcache.MIN_SHAPES
    try:
        os.environ['RCPROBE_CACHE_DIR'] = tmp
        os.environ.pop('RCPROBE_LAYOUT_CACHE', None)
        layoutcache.MIN_SHAPES = 10
        lay = _layout(random.Random(3), 50)
        path = os.path.join(tmp, 'a.json')
        _write(path, lay)
        raw = read_bytes(path)
        first = L.load_layout(path, raw=raw)
        digest.layout_digest(first)
        layoutcache.save(first.file_digest, first).join()
        again = layoutcache.load(first.file_digest, path)
        assert again is not None and digest.layout_digest(again) == digest.layout_digest(first)
        _same_index(Session(again, tech=_tech()).ix, Session(first, tech=_tech()).ix)
        name = os.path.join(tmp, 'layouts', os.listdir(os.path.join(tmp, 'layouts'))[0])
        with open(name, 'wb') as handle:
            handle.write(b'broken')
        assert layoutcache.load(first.file_digest, path) is None
        assert L.load_layout(path, raw=raw).n_shapes == 50
        os.environ['RCPROBE_LAYOUT_CACHE'] = '0'
        assert layoutcache.save(first.file_digest, first) is None
        # versions of a layout that is being edited are not worth writing before the edits stop
        os.environ.pop('RCPROBE_LAYOUT_CACHE')
        early = layoutcache.save('1' * 64, first, 60.0)
        late = layoutcache.save('2' * 64, first, 0.05)
        late.join()
        assert early.finished.is_set() and layoutcache.load('1' * 64) is None and layoutcache.load('2' * 64) is not None
    finally:
        layoutcache.MIN_SHAPES = small
        os.environ.clear()
        os.environ.update(had)
        shutil.rmtree(tmp, ignore_errors=True)


def test_equal_elements_are_paired_in_order():
    rng = np.random.RandomState(2)
    for _ in range(200):
        old = rng.randint(0, 6, rng.randint(0, 12))
        new = np.concatenate([old[:rng.randint(0, len(old) + 1)], rng.randint(0, 6, rng.randint(0, 4)), old[rng.randint(0, len(old) + 1):]])
        src = L.match(old, new)
        got = src[src >= 0]
        assert len(src) == len(new) and len(set(got.tolist())) == len(got) and (old[got] == new[src >= 0]).all()
        assert len(got) == sum(min((old == v).sum(), (new == v).sum()) for v in range(6)), 'nothing that has a partner is left over'


def test_hashes_learned_from_the_earlier_file_are_those_of_the_text():
    shape = lambda k, x: '{"id":%d,"layer":"M1","points":[[%d,0],[9,0],[9,9],[%d,9]]}' % (k, x, x)
    text = lambda xs: ('{"a":[{"b":1},{"b":2}],"shapes":[%s],"z":[{"c":1},{"c":2}]}'
                       % ','.join(shape(k, x) for k, x in enumerate(xs))).encode()
    first = L.LayoutText.of(text([1, 2, 3, 4, 5]), 5)
    for xs in ([1, 2, 3, 4, 5], [1, 2, 7, 4, 5], [0, 1, 2, 3, 4, 5], [1, 2, 4, 5], [5]):
        now, plain = L.LayoutText.of(text(xs), len(xs)), L.LayoutText.of(text(xs), len(xs))
        assert [p[:5] for p in now.parts] == [b'"id":'] * len(xs) and now.parts[-1].endswith(b']]')
        assert (now.learn(first).hashes == plain.hashes).all() and now.head_hash == first.head_hash
        assert (L.match(first.hashes, now.hashes) >= 0).tolist() == [x in (1, 2, 3, 4, 5) for x in xs]
def test_what_is_near_many_changes_is_found_without_all_pairs():
    """Thousands of changed cuts among as many others: the pairs within reach of each other would be millions."""
    from probecore import spatial
    rnd = np.random.RandomState(3)
    at = rnd.randint(0, 400, (900, 2)) / 10.0
    rects = np.concatenate([at, at + 0.2], axis=1)
    grid = spatial.GridIndex(rects)
    boxes = rects[::2] + np.array([-3.0, -3.0, 3.0, 3.0])
    want = grid.query_pairs(boxes, pad=0.5)
    most, seen = spatial.MOST, []
    try:
        spatial.MOST = 2000
        real = spatial.unique_sorted
        spatial.unique_sorted = lambda v: seen.append(len(v)) or real(v)
        got = grid.query_pairs(boxes, pad=0.5)
    finally:
        spatial.MOST, spatial.unique_sorted = most, real
    assert np.array_equal(got[0], want[0]) and np.array_equal(got[1], want[1]) and len(seen) > 10 and max(seen) <= 2000
    shapes = [synth.box('M1', 3 * k, 0, 3 * k + 1, 10, 'N%d' % k) for k in range(30)]
    s = Session(L.load_layout(synth.layout(shapes)), tech=synth.tech())
    moved = copy.deepcopy(shapes)
    moved[4] = synth.box('M1', 12, 0, 13.5, 10, 'N4')
    near = s.reindex(synth.layout(moved)).change.nets.near(5.0)
    names = sorted(int(s.ix.comp_name[c][1:]) for c in near)
    assert names[0] >= 2 and names[-1] <= 6 and set(names) >= {3, 4, 5}
