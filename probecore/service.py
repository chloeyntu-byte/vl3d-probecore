"""The loopback HTTP service every Python plugin shares (standard library only).

One process, one set of layout sessions, any number of feature packs. JSON in / JSON out; errors are
``{"error": {"code", "message"}}``. Routes at the root, whatever packs are mounted:

  GET    /health              service state, state of every pack
  POST   /session             {layoutPath | layout, techPath | tech, labelsPath | labels, options, maxNets?,
                              baseSessionId?, changed?, async?, patience?}
                              ``async``: 202 with a job (stages ``read``, ``shapes``, ``connect``, ``names``) whose result is the
                              answer (after ``patience`` seconds: until then the answer itself is waited for)
  GET    /session/<id>        session info;  /session/<id>/change: what differs from the session it was derived from
  DELETE /session/<id>
  POST   /follow              {sessionId, pack, stop: true}: a pack no longer looks at the layout (probecore/follow.py)
  GET    /jobs/<id>           progress / result of a background job: {state, stage?, done, total, etaS?, detail?, result?}
  DELETE /jobs/<id>           cancel
  GET    /nets?session=<id>[&named=1]
  GET    /pins?session=<id>&net=<name>
  POST   /net-shapes          {sessionId, net} -> {indices}
  POST   /terminals           {sessionId, net} -> pins / labels and device contacts of the net

A pack's routes are under ``/<pack>/...``. ``/<pack>/<root route>`` is the root route, so a plugin's front end
uses the same unprefixed paths for its own routes and for the shared ones. A proxy that cannot add the prefix may
name the pack in the ``X-VL3D-Extension`` header instead.
"""
from __future__ import print_function

import collections
import hashlib
import json
import os
import re
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, HTTPServer
from socketserver import ThreadingMixIn
from urllib.parse import parse_qs, urlparse

import numpy as np

from . import __version__
from . import edits, jobs, layoutcache, memory, progress
from .errors import ProbeError, http_status
from .digest import layout_digest, shape_digests
from .follow import Follower
from .jsonutil import no_gc, plain, read_bytes
from .layout import LayoutText, load_layout, match
from .packs import Reply, RouteTable, load_pack, parse_names
from .session import Session

MAX_BODY = 256 * 1024 * 1024
MAX_SESSIONS = 4           # layouts open at a time
CHECK_AFTER, CHECK_WITHIN = 2.0, 60.0      # seconds without a request before a file is checked, and the longest it waits
KEEP_VERSIONS = 2          # sessions of earlier versions of them kept besides (RCPROBE_KEEP_VERSIONS)
_LOOPBACK_ORIGIN = re.compile(r'^http://(127\.0\.0\.1|localhost|\[::1\])(:\d+)?$')


class Request(object):
    """What a route handler gets."""

    def __init__(self, handler, service, pack, method, path, query, tail):
        self.handler = handler         # the HTTP handler, for routes that write their own response
        self.service = service
        self.pack = pack
        self.method = method
        self.path = path               # without the pack prefix
        self.query = query
        self.tail = tail               # what a '/*' route matched

    @property
    def body(self):
        """The JSON object of the request ({} when there is none)."""
        return self.handler.json_body()

    def session(self, session_id=None):
        """The layout session: the given id, else ``sessionId`` of the body, else the query string."""
        s = self.service.session(session_id or (self.body.get('sessionId') if self.method == 'POST' else None)
                                 or self.query.get('sessionId') or self.query.get('session'))
        self.service.follower.used(s)
        self.follow(s)
        return s

    def follow(self, session):
        """The client keeps looking at the layout (``follow: "<pack>"``): index its next version ahead of the question."""
        if self.method == 'POST' and self.body.get('follow'):
            self.service.follower.follow(session, str(self.body['follow']))

    def feature(self, session_id=None):
        """This pack's object on the session (``pack.feature(factory)``)."""
        return self.session(session_id).feature(self.pack.name, self.pack.factory)

    def job(self, kind, fn):
        """Run ``fn(job)`` in the background; reply 202 with the job id for ``GET /jobs/<id>``. A client that sends ``patience``
        (seconds, 1 at most) gets the result itself when it is there by then."""
        patience = self.body.get('patience') if self.method == 'POST' else None
        job = jobs.Job(kind, fn, reply_result=True)
        if patience and job.wait(min(float(patience), 1.0)) == 'done':
            return job.result
        return Reply(job.to_dict(), 202)


class Service(object):
    """Sessions and mounted packs of one server process."""

    def __init__(self, packs=(), name='probe-core'):
        self.name = name
        self.root = RouteTable()       # unprefixed routes packs keep for old clients
        self.core = RouteTable()
        self.packs = collections.OrderedDict((n, load_pack(n, self.root)) for n in parse_names(packs))
        self.sessions = collections.OrderedDict()      # id -> Session, least recently used first
        self.index_builds = 0          # indexes made
        self.index_edits = 0           # ... of these as a change of an open one
        self.wrong = 0                 # lists of changes that did not lead to what was in the file
        self.unread = {}               # session id -> made from a list of changes, its file not looked at yet (or it differs)
        self._last = 0.0               # when the latest request ended, and how many there are now
        self._busy = 0
        self._checking = None
        self._families = {}            # session id -> technology, labels and options it was opened with
        self._opened_with = {}         # session id -> body of its request
        self._keys = {}
        self._opening = {}
        self._making = {}              # content -> event: a session of it is being made
        self._mine = threading.local()                 # of the request in this thread: ``ahead``, the contents it is making
        self._lock = threading.Lock()
        self.follower = Follower(self)
        _core_routes(self.core)

    # ---------------------------------------------------------- sessions
    def open_session(self, body, content=None, ahead=False):
        """``(session, reused)``. Identical requests share one session, also while it is being indexed;
        ``content`` is the digest that identifies a request with an inline layout. A file that was written again
        (or a copy of it) with the same content gets the session it already has: at once when its bytes are the same, else
        after reading it. An edited version of an open layout is indexed as a change of it (``Session.reindex``). ``ahead``: no
        client waits for it yet."""
        self._mine.ahead, self._mine.making = ahead, []
        try:
            return self._open_session(body, content)
        finally:
            with self._lock:
                for known in self._mine.making:
                    self._making.pop(known).set()

    def _open_session(self, body, content):
        if not (body.get('layoutPath') or body.get('layout') or edits.standard(body.get('changed'))):
            raise ProbeError('RCP-E4001', 'layoutPath, layout or a complete list of changes required')
        key = _session_key(body, content)
        while key:
            with self._lock:
                found = self.sessions.get(self._keys.get(key))
                if found is not None:
                    self._wanted(found)
                    return found, True
                pending = self._opening.get(key)
                if pending is None:
                    self._opening[key] = (threading.Event(), progress.current() or progress.Task())
                    break
            with progress.waiting(pending[1]):         # another client is indexing the same layout
                pending[0].wait()
        try:
            started = time.time()
            with no_gc():
                s, bytes_key, content_key, read = self._open(body, key)
            if s.id in self.sessions:
                return s, True
            if read is not None:
                s.timing['loadSeconds'] = round(read - started, 3)
            with self._lock:
                self.index_builds += 1
                self.index_edits += s.change is not None
                s.asked = not self._mine.ahead
                family = _family_key(body)
                for other in self.sessions.values() if s.change is None and s.layout.source_path else ():
                    if other.layout.source_path == s.layout.source_path and self._families.get(other.id) == family:
                        s.lineage = other.lineage                  # the same file, with too much changed to derive it
                self.sessions[s.id] = s
                self._families[s.id] = family
                self._opened_with[s.id] = dict((k, v) for k, v in body.items() if k not in ('layout', 'baseSessionId', 'changed', 'follow', 'patience'))
                for k in (key, bytes_key, content_key):
                    if k:
                        self._keys[k] = s.id
                if read is None and key:
                    self.unread[s.id] = (key, dict((k, v) for k, v in body.items() if k != 'changed'))
                gone = [self.sessions.pop(sid) for sid in self._superfluous()]
                self.unread = dict((k, v) for k, v in self.unread.items() if k in self.sessions)
                self._keys = dict((k, v) for k, v in self._keys.items() if v in self.sessions)
                self._families = dict((k, v) for k, v in self._families.items() if k in self.sessions)
                self._opened_with = dict((k, v) for k, v in self._opened_with.items() if k in self.sessions)
            for old in gone:
                old.close()
            if gone:
                memory.tidy()
            if self.unread:
                self._check_later()
            return s, False
        finally:
            if key:
                with self._lock:
                    self._opening.pop(key)[0].set()

    def opened_with(self, session):
        """``(body of the request that opened it, its family)``."""
        return self._opened_with.get(session.id), self._families.get(session.id)

    def _superfluous(self):
        """Ids of the sessions to give up, the least recently used first: of every layout file (with the same technology and
        options) the latest version counts as open, those before it are only good for deriving the next one. Versions that were
        made ahead (``follow.py``) and nobody asked for go before those somebody did."""
        latest, older = {}, []
        for sid, s in reversed(list(self.sessions.items())):
            if s.lineage in latest:
                older.append(sid)
            else:
                latest[s.lineage] = sid
        older.sort(key=lambda sid: not self.sessions[sid].asked)
        keep = max(int(os.environ.get('RCPROBE_KEEP_VERSIONS') or KEEP_VERSIONS), 0)
        return list(latest.values())[MAX_SESSIONS:] + older[keep:]

    def _open(self, body, key):
        """``(session, bytes key, content key, time it was read or None when it was not)``; the session may be one that is open
        already."""
        layout, family = body.get('layoutPath') or body.get('layout'), _family_key(body)
        s, content_key = self._from_changes(body, family, key)
        if s is not None:
            return s, None, content_key, None
        if not layout:
            raise ProbeError('RCP-E4004', 'the changes do not lead on from an open session: send the layout')
        progress.stage('read')
        raw = _file_bytes(body)
        file_digest = hashlib.sha256(raw).hexdigest() if raw is not None else None
        bytes_key = 'bytes:' + json.dumps([file_digest, family]) if raw is not None else None
        found = self._claim(bytes_key, key)
        if found is not None:
            return found, bytes_key, None, None
        parsed, base, src = self._from_earlier(body, raw, family)
        edited = parsed is not None
        if edited:
            parsed.file_digest = file_digest
        else:
            parsed = load_layout(layout, labels=body.get('labelsPath') or body.get('labels'), raw=raw)
        read = time.time()
        content_key = _content_key(parsed, body)
        if parsed.file_digest:
            layoutcache.save(parsed.file_digest, parsed, layoutcache.SETTLED if edited else 0)
        found = self._claim(content_key, key, bytes_key)
        if found is not None:
            return found, bytes_key, None, None
        if base is None:
            base, src = self._matching(body, parsed, family)
        if base is not None:
            s = base.reindex(parsed, src)
        else:
            s = Session(parsed, tech=body.get('techPath') or body.get('tech'), options=body.get('options') or {})
        return s, bytes_key, content_key, read

    def _from_changes(self, body, family, key):
        """A session made from a complete list of changes, the request's own or the exporter's beside the layout file, without
        opening that file: ``(session, content key)``, else ``(None, None)``."""
        earlier = self._earlier(body, family)
        changed, path = body.get('changed'), body.get('layoutPath')
        if not earlier or body.get('layout') or path is not None and not isinstance(path, str):
            return None, None
        base = earlier[0] if earlier[0].id == body.get('baseSessionId') else None
        said = edits.standard(changed)
        if said is not None and said[3]:                                       # it names the version it starts from
            base = next((s for s in earlier if s.layout.export_id == said[3]), None)
        if said is None:
            base, found = None, edits.beside(path) if path else None
            if found is not None:
                base = next((s for s in earlier if s.layout.export_id == found[0]), None)
                changed = found[1]
        got = edits.apply(base.layout, changed) if base is not None else None
        if got is None:
            return None, None
        parsed, src = got
        parsed.source_path = os.path.abspath(path) if path else None
        content_key = _content_key(parsed, body)
        found = self._claim(content_key, key)
        if found is None:
            found = base.reindex(parsed, src)
            found.from_changes = True
        return found, content_key

    # ---------------------------------------------------------- the files behind sessions made from lists of changes
    def _check_later(self):
        with self._lock:
            if self._checking is not None:
                return
            self._checking = threading.Thread(target=self._check)
            self._checking.daemon = True
            self._checking.start()

    def _check(self):
        """Read them when nobody asks for anything. A session that is not what its file says is dropped: the client is told that
        it does not exist (RCP-E4004) and opens the layout again, from the file."""
        since = time.time()
        while True:
            time.sleep(CHECK_AFTER / 4.0)
            with self._lock:
                waiting = [sid for sid in self.sessions if sid in self.unread]
                if not waiting:
                    self._checking = None
                    return
                sid, (key, body) = waiting[-1], self.unread[waiting[-1]]
                s = self.sessions[sid]
                if (self._busy or time.time() - self._last < CHECK_AFTER) and time.time() - since < CHECK_WITHIN:
                    continue
            since, right, raw = time.time(), None, None
            try:
                raw = _file_bytes(body) if _session_key(body) == key else None
                if raw is not None and _session_key(body) == key:              # not written again since
                    right = edits.verify(s.layout, raw)
            except Exception:                                  # whatever is wrong with the file: it is not this layout
                right = False
            with self._lock:
                if right and sid in self.sessions:
                    s.layout.file_digest = hashlib.sha256(raw).hexdigest()
                    self._keys['bytes:' + json.dumps([s.layout.file_digest, self._families.get(sid)])] = sid
            if right is False:
                self.wrong += 1
                self.close_session(sid)
            elif right:
                layoutcache.save(s.layout.file_digest, s.layout, layoutcache.SETTLED)
            with self._lock:
                self.unread.pop(sid, None)                     # only now: whoever waits for this finds it settled
            raw = s = None
            memory.tidy()

    def _earlier(self, body, family):
        """Open sessions this layout may be a later version of: ``baseSessionId`` first, then the latest used."""
        with self._lock:
            rows = [s for s in reversed(list(self.sessions.values())) if self._families.get(s.id) == family]
        rows.sort(key=lambda s: s.id != body.get('baseSessionId'))
        return rows

    def _from_earlier(self, body, raw, family):
        """An edited layout file, read as a difference to an open session's: ``(layout, that session, earlier number of
        every shape)``, or three times ``None``. Only shapes whose text is new are decoded."""
        candidates = [s for s in self._earlier(body, family) if s.layout.fingerprint() is not None]
        text = LayoutText.of(raw) if raw is not None and candidates else None
        if text is not None:
            for base in candidates:
                if not text.learn(base.layout.text).close_to(base.layout.text):
                    continue
                got = text.edited(base.layout)
                if got is not None:
                    parsed, src = got
                    parsed.source_path = os.path.abspath(str(body['layoutPath']))
                    parsed.text = text.forget_text()
                    shape_digests(parsed, base.layout, src)
                    return parsed, base, src
        return None, None, None

    def _matching(self, body, parsed, family):
        """``(session, earlier number of every shape)`` for a layout that was read in full."""
        for base in self._earlier(body, family):
            src = _given_edit(body.get('changed'), base.layout, parsed) if base.id == body.get('baseSessionId') else None
            if src is None:
                src = match(shape_digests(base.layout), shape_digests(parsed))
            if (src >= 0).sum() > 0.8 * max(len(src), base.layout.n_shapes):
                return base, src
        return None, None

    def _wanted(self, s):
        """Somebody gets this open session (the lock is held)."""
        self.sessions.move_to_end(s.id)
        s.asked = s.asked or not self._mine.ahead

    def _claim(self, known, *names):
        """The open session with the content ``known``, from now on also found under ``names``; ``None`` when this request is to make it.
        Meanwhile others with the same content wait: a file that is copied, or looked at while it is being written and its time set, is
        the same content under several names."""
        while known:
            with self._lock:
                found = self.sessions.get(self._keys.get(known))
                if found is not None:
                    self._wanted(found)
                    self._keys.update((name, found.id) for name in names if name)
                    return found
                pending = self._making.get(known)
                if pending is None:
                    self._making[known] = threading.Event()
                    self._mine.making.append(known)
                if pending is None or known in self._mine.making:
                    return None
            pending.wait()
        return None

    def session(self, sid):
        with self._lock:
            s = self.sessions.get(str(sid or ''))
            if s is None:
                raise ProbeError('RCP-E4004', 'unknown session %s (POST /session first)' % sid)
            self.sessions.move_to_end(s.id)
            s.asked = True
            return s

    def close_session(self, sid):
        with self._lock:
            s = self.sessions.pop(str(sid), None)
        if s is not None:
            s.close()
            memory.tidy()

    # ---------------------------------------------------------- routing
    def health(self):
        return {'ok': True, 'service': self.name, 'version': __version__, 'pid': os.getpid(),
                'sessions': len(self.sessions), 'jobs': jobs.count(), 'indexBuilds': self.index_builds,
                'indexEdits': self.index_edits, 'unread': len(self.unread), 'wrongChanges': self.wrong,
                'packs': dict((n, p.status()) for n, p in self.packs.items())}

    def resolve(self, method, path, named=None):
        """``(handler, pack, path without prefix, tail)``. ``named``: the pack a proxy names in its header."""
        first, _, rest = path[1:].partition('/')
        pack = self.packs.get(first)
        if pack is not None:
            path = '/' + rest
        else:
            pack = self.packs.get(named or '')
        if pack is None:
            order = (self.core, self.root)
        else:
            order = (pack.routes, self.core)
        for table in order:
            fn, tail = table.find(method, path)
            if fn is not None:
                return fn, pack, path, tail
        if pack is None and named and first == named:        # a plugin is there, its Python package is not
            raise ProbeError('RCP-E4010', 'the Python package of %s is not installed in %s: pip install it there (see the '
                             'README of the plugin)' % (named, sys.executable))
        if pack is not None and not pack.available:
            raise ProbeError('RCP-E4010', 'pack %s is not available in this service (%s)' % (pack.name, pack.error))
        raise ProbeError('RCP-E4004', 'no route %s %s%s' % (method, '/' + pack.name if pack else '', path))


def _stat(path):
    try:
        st = os.stat(path)
        return [os.path.realpath(path), st.st_size, st.st_mtime]
    except (OSError, TypeError, ValueError):
        return path


def _session_key(body, content=None):
    if body.get('layoutPath'):
        layout = _stat(body['layoutPath'])
        if not isinstance(layout, list):
            return None
    elif content:
        return 'inline:' + content
    else:
        return None
    return json.dumps([layout, _stat(body['labelsPath']) if body.get('labelsPath') else None, body.get('labels')]
                      + _conventions(body), sort_keys=True, default=str)


def _file_bytes(body):
    """The layout file, uncompressed; ``None`` for an inline layout or a file that cannot be read."""
    if not body.get('layoutPath'):
        return None
    try:
        return read_bytes(body['layoutPath'])
    except (OSError, EOFError):
        return None                    # reading it properly gives the error to report


def _family_key(body):
    """Everything about a session request but the layout itself."""
    return json.dumps([_stat(body['labelsPath']) if body.get('labelsPath') else None, body.get('labels')]
                      + _conventions(body), sort_keys=True, default=str)


def _given_edit(changed, old, new):
    """Earlier number of every shape from a caller's ``{shapes: {added: [new numbers], removed: [earlier numbers]}}``
    (the others keep their order); ``None`` when there is none or it does not fit the two layouts."""
    try:
        added, removed = changed['shapes']['added'], changed['shapes']['removed']
        src = np.full(new.n_shapes, -1, dtype=np.int64)
        stay_new, stay_old = np.ones(new.n_shapes, dtype=bool), np.ones(old.n_shapes, dtype=bool)
        stay_new[np.asarray(added, dtype=np.int64)] = False
        stay_old[np.asarray(removed, dtype=np.int64)] = False
        src[stay_new] = np.nonzero(stay_old)[0]
    except (TypeError, KeyError, ValueError, IndexError):
        return None
    now = np.nonzero(src >= 0)[0]
    ok = shape_digests(new)[now] == shape_digests(old)[src[now]]
    src[now[~ok]] = -1
    return src


def _conventions(body):
    options = dict(body.get('options') or {})
    if isinstance(options.get('layerMap'), str):
        options['layerMap'] = _stat(options['layerMap'])
    return [_stat(body['techPath']) if body.get('techPath') else None, body.get('tech'), options]


def _numbers(value):
    """``1`` and ``1.0`` are the same number, however a file spells it."""
    if isinstance(value, dict):
        return dict((k, _numbers(v)) for k, v in value.items())
    if isinstance(value, list):
        return [_numbers(v) for v in value]
    return float(value) if isinstance(value, int) and not isinstance(value, bool) else value


def _content_key(layout, body):
    """What the index is made of: the layout's content (labels included), its own layer table, technology, options."""
    return 'content:' + json.dumps([layout_digest(layout), _numbers(layout.layers_info), _numbers(layout.technology)]
                                   + _conventions(body),
                                   sort_keys=True, default=str)


# -------------------------------------------------------------- routes of the service itself
def _core_routes(table):
    def open_session(req):
        body, digest = req.body, req.handler.body_digest() if req.body.get('layout') else None
        waited = body.pop('async', None)

        def run(job=None):
            s, reused = req.service.open_session(body, digest)
            req.follow(s)
            info = s.info()
            info['reused'] = reused
            info['netList'] = s.nets(named_only=False)[:int(body.get('maxNets') or 500)]
            if s.change is not None:
                info['change'] = s.change.summary()
            return info
        return req.job('session', run) if waited else run()

    def get_session(req):
        sid, _, part = req.tail.partition('/')
        s = req.session(sid)
        if part == 'change':
            return s.change.summary(None) if s.change is not None else {}
        return s.info()

    def follow(req):
        if req.body.get('stop'):
            req.service.follower.stop(req.session(), str(req.body.get('pack') or ''))
        return {'ok': True}

    def close_session(req):
        req.service.close_session(req.tail)
        return {'ok': True}

    def job(req):
        j = jobs.get(req.tail)
        if j is None:
            raise ProbeError('RCP-E4004', 'unknown job')
        if req.method == 'DELETE':
            j.cancel()
            return {'jobId': j.id, 'state': 'cancelling', 'status': 'cancelling'}
        return j.to_dict()

    table.add('GET', '/health', lambda req: req.service.health())
    table.add('POST', '/session', open_session)
    table.add('GET', '/session/*', get_session)
    table.add('DELETE', '/session/*', close_session)
    table.add('POST', '/follow', follow)
    table.add('GET', '/jobs/*', job)
    table.add('DELETE', '/jobs/*', job)
    table.add('GET', '/nets', lambda req: {'nets': req.session().nets(named_only=req.query.get('named') in ('1', 'true'))})
    table.add('GET', '/pins', lambda req: {'pins': req.session().pins(req.query.get('net'))})
    table.add('POST', '/net-shapes', lambda req: {'net': req.body.get('net'),
                                                  'indices': req.session().net_shapes(req.body.get('net'))})
    table.add('POST', '/terminals', lambda req: req.session().terminals(req.body.get('net')))


# -------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def version_string(self):
        return '%s/%s' % (self.server.service.name, __version__)

    def log_message(self, fmt, *args):  # quiet unless asked
        if os.environ.get('RCPROBE_HTTP_LOG'):
            sys.stderr.write('%s %s\n' % (self.address_string(), fmt % args))

    def _loopback(self):
        host = self.client_address[0]
        return host in ('127.0.0.1', '::1', '::ffff:127.0.0.1') or host.startswith('127.')

    def _origin(self):
        origin = self.headers.get('Origin') or ''
        return origin if _LOOPBACK_ORIGIN.match(origin) else None

    def send_reply(self, reply):
        data = reply.payload if isinstance(reply.payload, bytes) else json.dumps(plain(reply.payload)).encode('utf-8')
        self.send_response(reply.status)
        self.send_header('Content-Type', reply.content_type)
        self.send_header('Content-Length', str(len(data)))
        headers = dict({'Cache-Control': 'no-store'}, **reply.headers)
        origin = self._origin()
        if origin:
            headers.update({'Access-Control-Allow-Origin': origin, 'Vary': 'Origin'})
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _error(self, error):
        self.send_reply(Reply({'error': error.to_dict()}, http_status(error.code)))

    # ---------------------------------------------------------- body: read once, before any reply
    def _read_body(self):
        self._raw = b''
        self._json = None
        length = int(self.headers.get('Content-Length') or 0)
        if length > MAX_BODY:
            self.close_connection = True
            raise ProbeError('RCP-E4001', 'request body too large')
        if length:
            self._raw = self.rfile.read(length)

    def json_body(self):
        if self._json is None:
            body = {}
            if self._raw:
                try:
                    body = json.loads(self._raw.decode('utf-8'))
                except ValueError as error:
                    raise ProbeError('RCP-E4001', 'invalid JSON body: %s' % error)
                if not isinstance(body, dict):
                    raise ProbeError('RCP-E4001', 'JSON body must be an object')
            self._json = body
        return self._json

    def body_digest(self):
        return hashlib.sha256(self._raw).hexdigest()

    # ---------------------------------------------------------- dispatch
    def do_OPTIONS(self):
        self.send_response(204)
        origin = self._origin()
        if origin:
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, DELETE, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _dispatch(self):
        method = self.command
        service = self.server.service
        with service._lock:
            service._busy += 1
        try:
            self._read_body()
            if not self._loopback():
                raise ProbeError('RCP-E4003', 'loopback clients only')
            url = urlparse(self.path)
            query = dict((k, v[-1]) for k, v in parse_qs(url.query).items())
            fn, pack, path, tail = service.resolve(method, url.path.rstrip('/') or '/',
                                                   self.headers.get('X-VL3D-Extension'))
            reply = fn(Request(self, service, pack, method, path, query, tail))
            if reply is None:              # the route wrote its own response
                return
            self.send_reply(reply if isinstance(reply, Reply) else Reply(reply))
        except ProbeError as error:
            self._error(error)
        except (BrokenPipeError, ConnectionResetError):  # the client went away
            self.close_connection = True
        except Exception as error:  # pragma: no cover
            traceback.print_exc()
            self._error(ProbeError('RCP-E5000', '%s: %s' % (type(error).__name__, error)))
        finally:
            with service._lock:
                service._busy -= 1
                service._last = time.time()

    do_GET = do_POST = do_DELETE = _dispatch


class Server(ThreadingMixIn, HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service):
        self.service = service
        HTTPServer.__init__(self, address, Handler)


def make_server(host='127.0.0.1', port=5188, packs=(), name='probe-core'):
    if host not in ('127.0.0.1', 'localhost', '::1'):
        raise ProbeError('RCP-E4003', 'the service binds to loopback only')
    return Server((host, port), Service(packs, name))


def serve(host='127.0.0.1', port=5188, packs=(), name='probe-core'):
    httpd = make_server(host, port, packs, name)
    port = httpd.server_address[1]
    print('%s %s listening on http://%s:%d' % (name, __version__, host, port), flush=True)
    for pack in httpd.service.packs.values():
        if not pack.available:
            print('pack %s not available: %s' % (pack.name, pack.error), file=sys.stderr, flush=True)
    print('PROBECORE_READY ' + json.dumps({'port': port, 'packs': [p.name for p in httpd.service.packs.values()
                                                                  if p.available]}), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
