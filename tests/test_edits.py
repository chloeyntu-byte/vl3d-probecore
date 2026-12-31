"""A layout version made from a list of changes instead of its file (probecore/edits.py), and what a service keeps in memory."""
import copy
import gc
import json
import os
import random
import shutil
import tempfile
import threading
import time

import numpy as np

from probecore import digest, edits, jobs, layout as L, service
from probecore.errors import ProbeError
from probecore.session import Session
from tests import synth
from tests import test_reindex as made


def _raw(lay):
    return json.dumps(lay, separators=(',', ':'), sort_keys=True).encode()


def _delta(base, lay, changed, was, now):
    """The exporter's file for the same change."""
    src = edits.source_numbers(dict(changed['shapes'], runs=changed.get('runs')), len(base['shapes']))
    at = np.nonzero(src >= 0)[0]
    runs = [[int(src[i]), int(i), 1] for i in at]
    same = sorted(k for k in lay if k in base and k != 'shapes' and lay[k] == base[k])
    control = {'schema': edits.DELTA, 'from': was, 'to': now, 'shapeCount': len(lay['shapes']), 'runs': runs,
               'removed': changed['shapes']['removed'], 'added': changed['shapes']['added'], 'same': same, 'keys': sorted(lay)}
    out = dict((k, lay[k]) for k in lay if k not in same)
    out['shapes'] = [lay['shapes'][i] for i in changed['shapes']['added']]
    out['vl3dDelta'] = control
    return out


def test_a_list_of_changes_gives_what_the_file_gives():
    tech, seen = made._tech(), 0
    for seed in range(16):
        rnd = random.Random(500 + seed)
        lay = made._layout(rnd, 120)
        s = Session(L.load_layout(copy.deepcopy(lay)), tech=tech)
        for step in range(3):                                      # edits of edits
            new = made._edit(rnd, lay)
            changed = json.loads(json.dumps(edits.between(s.layout, _raw(new))))
            for form in (changed, json.loads(json.dumps(_delta(lay, new, changed, 'a', 'b')))):
                got = edits.apply(s.layout, form)
                assert got is not None, (seed, step)
                parsed, src = got
                whole = L.load_layout(copy.deepcopy(new))
                assert digest.layout_digest(parsed) == digest.layout_digest(whole)
                for name in ('shape_layer', 'shape_net', 'shape_path', 'shape_purpose', 'pins', 'labels', 'instances', 'device_scopes'):
                    assert getattr(parsed, name) == getattr(whole, name), name
                assert np.array_equal(parsed.shape_bbox, whole.shape_bbox) and parsed.shape_rings == whole.shape_rings
                now = s.reindex(parsed, src)
                made._same_index(now.ix, Session(whole, tech=tech).ix)
                seen += now.change is not None
                s._earlier = {}
            lay, s = new, now
    assert seen > 80


def _same_shapes(got, want):
    for name in ('shape_layer', 'shape_net', 'shape_path', 'shape_purpose', 'shape_rings'):
        assert getattr(got, name) == getattr(want, name), name
        if name != 'shape_rings':
            values, code = got.codes(name[len('shape_'):])
            assert [values[k] for k in code.tolist()] == getattr(want, name), name
    assert np.array_equal(got.shape_bbox, want.shape_bbox) and np.array_equal(got.shape_isbox, want.shape_isbox)


def test_a_new_shape_at_every_place():
    """Before the first shape, too: there the numbers -1 (new) and 0 follow each other like those of shapes that stayed."""
    tech, rnd = made._tech(), random.Random(3)
    lay = made._layout(rnd, 14)
    s = Session(L.load_layout(copy.deepcopy(lay)), tech=tech)
    s.layout.text = L.LayoutText.of(_raw(lay))
    for name in ('layer', 'net', 'path', 'purpose'):
        s.layout.codes(name)
    n, seen = len(lay['shapes']), 0
    news = [synth.box('M1', 1, 1, 9, 2, net, path=path) for net, path in (('', 'TOP'), ('Z', 'TOP/NEW'), ('', 'TOP'))]
    for at in range(n + 1):
        for more, gone in ((1, []), (2, []), (3, []), (1, [0]), (1, [min(at, n - 1)]), (2, [n - 1])):
            new = copy.deepcopy(lay)
            left = [x for k, x in enumerate(new['shapes']) if k not in gone]
            new['shapes'] = left[:at] + copy.deepcopy(news[:more]) + left[at:]
            whole = L.load_layout(copy.deepcopy(new))
            text = L.LayoutText.of(_raw(new))
            ways = [edits.apply(s.layout, edits.between(s.layout, _raw(new))), text.edited(s.layout)]
            for way, got in enumerate(ways):
                assert got is not None, (at, more, gone, way)
                _same_shapes(got[0], whole)
            now, fresh = s.reindex(*ways[0]).ix, Session(whole, tech=tech).ix
            if now.layer_names == fresh.layer_names:                 # a layer whose last shape went is still listed in an edited layout
                made._same_index(now, fresh)
                seen += 1
            s._earlier = {}
    assert seen > 6 * n


def test_what_is_not_complete_or_contradicts_itself_is_not_taken():
    rnd = random.Random(1)
    lay = made._layout(rnd, 40)
    base = L.load_layout(copy.deepcopy(lay))
    new = made._edit(rnd, lay, ('new', 'drop'))
    good = edits.between(base, _raw(new))
    assert edits.apply(base, good) is not None

    def broken(change):
        bad = copy.deepcopy(good)
        change(bad)
        return edits.apply(base, bad)
    n = len(good['shapes']['added'])
    assert broken(lambda c: c.pop('rest')) is None                                 # does not say that all else is the same
    assert broken(lambda c: c['shapes'].pop('content')) is None                    # numbers only
    assert broken(lambda c: c['shapes']['content'].append({})) is None
    assert broken(lambda c: c['shapes'].update(added=[5000])) is None
    assert broken(lambda c: c['shapes'].update(removed=[3, 3])) is None
    assert broken(lambda c: c.update(runs=[[0, 0, 5000]])) is None
    assert broken(lambda c: c['shapes'].update(shapeCount=n)) is None
    assert edits.apply(base, {'vl3dDelta': {'schema': 'other'}}) is None and edits.apply(base, None) is None


class _Server(object):
    """A service with its HTTP side left out, and a folder for layout files."""

    def __enter__(self):
        self.tmp = tempfile.mkdtemp(prefix='probecore-edits-')
        self.before = service.CHECK_AFTER
        service.CHECK_AFTER = 0.1
        self.svc = service.Service()
        self.path = os.path.join(self.tmp, 'top.json')
        self.tech = os.path.join(self.tmp, 'tech.json')
        with open(self.tech, 'w') as handle:
            json.dump(made._tech(), handle)
        return self

    def __exit__(self, *error):
        service.CHECK_AFTER = self.before
        shutil.rmtree(self.tmp, ignore_errors=True)

    def write(self, lay, path=None):
        with open(path or self.path, 'wb') as handle:
            handle.write(_raw(lay))
        self.count = getattr(self, 'count', 0) + 1
        os.utime(path or self.path, (self.count, self.count))              # another time, however fast the test is

    def open(self, **more):
        return self.svc.open_session(dict({'layoutPath': self.path, 'techPath': self.tech}, **more))[0]

    def checked(self):
        end = time.time() + 10
        while self.svc.unread and time.time() < end:
            time.sleep(0.02)
        assert not self.svc.unread


def test_the_service_does_not_open_the_file_and_looks_at_it_later():
    rnd = random.Random(8)
    lay = made._layout(rnd, 80)
    with _Server() as here:
        here.write(lay)
        first = here.open()
        new = made._edit(rnd, lay, ('new', 'replace'))
        here.write(new)
        changed = edits.between(first.layout, _raw(new))
        read, me = service._file_bytes, threading.current_thread()

        def watched(body):
            assert threading.current_thread() is not me, 'read while the client waits'
            return read(body)
        service._file_bytes = watched
        try:
            s = here.open(baseSessionId=first.id, changed=changed)
        finally:
            service._file_bytes = read
        assert s.from_changes and s.info()['fromChanges'] and s.change.base_id == first.id
        made._same_index(s.ix, Session(L.load_layout(copy.deepcopy(new)), tech=here.tech).ix)
        here.checked()
        assert s.id in here.svc.sessions and s.layout.file_digest and here.svc.wrong == 0
        # the next one is read as an edit of it, and the same file again is this session
        assert here.svc.open_session({'layoutPath': here.path, 'techPath': here.tech})[0] is s
        third = made._edit(rnd, new, ('replace',))
        here.write(third)
        assert here.open().change.base_id == s.id
        # changes that lead somewhere else than to what is in the file
        fourth = made._edit(rnd, third, ('new',))
        here.write(fourth)
        last = here.svc.open_session({'layoutPath': here.path, 'techPath': here.tech})[0]
        wrong = edits.between(last.layout, _raw(made._edit(rnd, fourth, ('replace',))))
        here.write(made._edit(rnd, fourth, ('replace',)))
        bad = here.open(baseSessionId=last.id, changed=wrong)
        assert bad.from_changes
        close = here.svc.close_session
        here.svc.close_session = lambda sid: (time.sleep(0.1), close(sid))             # what is not "unread" any more is settled
        here.checked()
        assert here.svc.wrong == 1 and bad.id not in here.svc.sessions
        right = here.open(baseSessionId=last.id)
        assert not right.from_changes and digest.layout_digest(right.layout) != digest.layout_digest(bad.layout)


def test_the_list_the_exporter_wrote_beside_the_layout_is_used():
    rnd = random.Random(9)
    lay = dict(made._layout(rnd, 80), exportId='aa11')
    with _Server() as here:
        here.write(lay)
        first = here.open()
        assert first.layout.export_id == 'aa11'
        for step, (was, now) in enumerate((('aa11', 'bb22'), ('bb22', 'cc33'))):
            new = dict(made._edit(rnd, lay, ('new', 'replace')), exportId=now)
            base = here.svc.sessions[next(reversed(here.svc.sessions))]
            side = _delta(lay, new, edits.between(base.layout, _raw(new)), was, now)
            here.write(new)
            here.write(side, here.path[:-5] + '.delta.json')
            s = here.open()
            assert s.from_changes and s.layout.export_id == now, step
            made._same_index(s.ix, Session(L.load_layout(copy.deepcopy(new)), tech=here.tech).ix)
            lay = new
        # one that leads to another version than the one in the file
        new = dict(made._edit(rnd, lay, ('new',)), exportId='dd44')
        here.write(new)
        assert not here.open().from_changes


def test_changes_without_a_file():
    rnd = random.Random(10)
    lay = made._layout(rnd, 60)
    svc = service.Service()
    first = svc.open_session({'layout': copy.deepcopy(lay), 'tech': made._tech()})[0]
    new = made._edit(rnd, lay, ('new',))
    changed = edits.between(first.layout, _raw(new))
    s = svc.open_session({'tech': made._tech(), 'baseSessionId': first.id, 'changed': changed})[0]
    assert digest.layout_digest(s.layout) == digest.layout_digest(L.load_layout(new)) and not svc.unread
    for _ in range(5):
        one = L.load_layout(copy.deepcopy(new))
        new = made._edit(rnd, new, ('new',))
        s = svc.open_session({'tech': made._tech(), 'baseSessionId': s.id, 'changed': edits.between(one, _raw(new))})[0]
    assert len(svc.sessions) == 1 + service.KEEP_VERSIONS and s.change is not None
    for body in ({'tech': made._tech(), 'baseSessionId': 'gone', 'changed': changed}, {'tech': made._tech()}):
        try:
            svc.open_session(body)
        except ProbeError as error:
            assert error.code in ('RCP-E4004', 'RCP-E4001')
        else:
            raise AssertionError('no error')


def _alive():
    gc.collect()
    return sum(isinstance(o, Session) for o in gc.get_objects())


def test_earlier_versions_go():
    from rcprobe.quick import QuickQueries
    from rcprobe.queries import RcQueries
    shapes = [synth.box('M1', 0, 3 * k, 50, 3 * k + 1, 'N%d' % k) for k in range(12)]
    lay = synth.layout(shapes)
    before = _alive()
    with _Server() as here:
        here.write(lay)
        s = here.open()
        for step in range(12):
            view = s.with_electrical({'schema': 'vl3d.tech.v1', 'layers': [{'name': 'M1', 'conductivitySPerM': 3e7, 'sources': {'conductivitySPerM': 'user'}}]})
            quick = view.feature('rcprobe.quick', QuickQueries)
            job = jobs.Job('quick', lambda job, quick=quick: quick.quick('N3', parts=('c',)))
            assert job.wait(20) == 'done'
            s.feature('rcprobe', RcQueries).table('nets', wait=True)
            del view, quick
            k = step % 12
            lay = copy.deepcopy(lay)
            lay['shapes'][k] = synth.box('M1', 0, 3 * k, 50, 3 * k + 1.1 + 0.05 * step, 'N%d' % k)
            here.write(lay)
            s = here.open(baseSessionId=s.id)
            assert s.change is not None
            assert len(here.svc.sessions) <= 1 + service.KEEP_VERSIONS
        assert _alive() - before <= 2 + service.KEEP_VERSIONS + 1          # the views of the technology, too
        first = here.svc.sessions[next(iter(here.svc.sessions))]
        assert first.id != s.id
        # another layout does not push out this one, and the environment says how many versions stay
        os.environ['RCPROBE_KEEP_VERSIONS'] = '0'
        try:
            other = os.path.join(here.tmp, 'other.json')
            here.write(synth.layout(shapes), other)
            here.svc.open_session({'layoutPath': other, 'techPath': here.tech})
            assert len(here.svc.sessions) == 2 and s.id in here.svc.sessions
        finally:
            os.environ.pop('RCPROBE_KEEP_VERSIONS')


def test_results_of_old_jobs_go():
    done = [jobs.Job('x', lambda job, k=k: k, reply_result=True) for k in range(jobs.MAX_DONE + 10)]
    for job in done:
        job.wait(5)
    last = jobs.Job('x', lambda job: 'last')
    last.wait(5)
    assert jobs.get(done[0].id) is None and jobs.get(done[-1].id).to_dict()['result'] == jobs.MAX_DONE + 9
    assert all(job._fn is None for job in done) and isinstance(threading.current_thread(), threading.Thread)


def test_a_version_made_ahead_is_the_one_a_client_describes():
    """A file that is followed (probecore/follow.py) and a client that sends the changes: one session, whoever is first."""
    from probecore import follow
    rnd = random.Random(12)
    lay = made._layout(rnd, 60)
    poll, follow.POLL = follow.POLL, 0.01
    try:
        with _Server() as here:
            here.svc.packs['none'] = type('Pack', (), {'factory': None})()
            here.write(lay)
            shown = here.open()
            here.svc.follower.follow(shown, 'none')
            for step in range(8):
                new = made._edit(rnd, lay, ('new', 'replace'))
                changed = edits.between(shown.layout, _raw(new))
                here.write(new)
                if step % 2:                                             # the client is first, or at the same time
                    time.sleep(0.05)
                s = here.open(baseSessionId=shown.id, changed=changed)
                end = time.time() + 5
                while (here.svc._opening or here.svc.follower.files and next(iter(here.svc.follower.files.values()))['seen']
                       != follow.Follower._stat(here.path)) and time.time() < end:
                    time.sleep(0.01)
                assert here.open() is s and len(here.svc.sessions) <= 1 + service.KEEP_VERSIONS
                made._same_index(s.ix, Session(L.load_layout(copy.deepcopy(new)), tech=here.tech).ix)
                lay, shown = new, s
            # nobody asks while the file is saved again and again: the version on show stays, the others go
            for step in range(6):
                lay = made._edit(rnd, lay, ('new', 'replace'))
                here.write(lay)
                latest, end = follow.Follower._stat(here.path), time.time() + 5
                entry = next(iter(here.svc.follower.files.values()))
                while (entry['seen'] != latest or here.svc._opening) and time.time() < end:
                    time.sleep(0.01)
                time.sleep(0.03)
            assert len(here.svc.sessions) <= 1 + service.KEEP_VERSIONS and shown.id in here.svc.sessions
            last = here.open()
            assert last.id != shown.id and digest.layout_digest(last.layout) == digest.layout_digest(L.load_layout(copy.deepcopy(lay)))
            here.svc.follower.stop(last, 'none')
            assert not here.svc.follower.files
    finally:
        follow.POLL = poll


def test_one_content_under_several_names_at_once():
    """A copy of the file, or the file while its time is being set, asked for by several clients at the same moment: one session. The first
    one to come makes it; when that fails, the next one does."""
    rnd = random.Random(13)
    lay = made._layout(rnd, 60)
    load, extract, calls = service.load_layout, Session.reindex, []

    def together(here, bodies):
        """The sessions of all these requests, started at once."""
        got, start = [None] * len(bodies), threading.Barrier(len(bodies))

        def ask(k):
            start.wait()
            try:
                got[k] = here.svc.open_session(dict({'techPath': here.tech}, **bodies[k]), ahead=k % 2 == 1)[0]
            except ProbeError as error:
                got[k] = error
        threads = [threading.Thread(target=ask, args=(k,)) for k in range(len(bodies))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
            assert not thread.is_alive()
        return got

    def slow_load(*args, **more):
        calls.append('load')
        time.sleep(0.05)
        if len(calls) == 1:
            raise ProbeError('RCP-E1002', 'half a file')
        return load(*args, **more)

    def slow_reindex(self, *args, **more):
        calls.append('edit')
        time.sleep(0.05)
        return extract(self, *args, **more)
    with _Server() as here:
        paths = [here.path] + [os.path.join(here.tmp, 'copy%d.json' % k) for k in range(3)]
        for path in paths:
            here.write(lay, path)
        service.load_layout, Session.reindex = slow_load, slow_reindex
        try:
            got = together(here, [{'layoutPath': path} for path in paths + paths])
            assert calls == ['load', 'load'] and here.svc.index_builds == 1
            sessions = set(s for s in got if isinstance(s, Session))
            assert len(sessions) == 1 and sum(isinstance(s, ProbeError) for s in got) == 1             # who waited for the first one tries it himself
            first = sessions.pop()
            assert first.asked and not here.svc._making and not here.svc._opening
            # the next version: from its files, and from a description of the changes
            for _ in range(3):
                new, base = made._edit(rnd, lay, ('new', 'replace')), here.svc.sessions[next(reversed(here.svc.sessions))]
                changed = json.loads(json.dumps(edits.between(base.layout, _raw(new))))
                for path in paths:
                    here.write(new, path)
                del calls[:]
                got = together(here, [{'layoutPath': path} for path in paths] + [{'layoutPath': here.path, 'baseSessionId': base.id, 'changed': changed}])
                assert calls == ['edit'] and len(set(got)) == 1 and got[0].asked, calls
                assert len(here.svc.sessions) <= 1 + service.KEEP_VERSIONS and not here.svc._making
                here.checked()
                lay = new
        finally:
            service.load_layout, Session.reindex = load, extract


def test_a_version_somebody_got_stays():
    """Made ahead, then asked for: from that moment it does not go before others that were made ahead."""
    rnd = random.Random(14)
    lay = made._layout(rnd, 40)
    with _Server() as here:
        here.write(lay)
        here.open()
        body = {'layoutPath': here.path, 'techPath': here.tech}
        for ways in ({}, {'layoutPath': os.path.join(here.tmp, 'copy.json')}):
            lay = made._edit(rnd, lay, ('new',))
            here.write(lay)
            ahead = here.svc.open_session(body, ahead=True)[0]
            assert not ahead.asked
            for path in ways.values():
                here.write(lay, path)
            assert here.svc.open_session(dict(body, **ways))[0] is ahead and ahead.asked
            for _ in range(5):
                lay = made._edit(rnd, lay, ('new',))
                here.write(lay)
                here.svc.open_session(body, ahead=True)
            assert ahead.id in here.svc.sessions and len(here.svc.sessions) == 1 + service.KEEP_VERSIONS
