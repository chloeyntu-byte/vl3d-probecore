"""Background jobs with progress, cancellation and a small registry (``/jobs/<id>`` of the service)."""
from __future__ import division

import threading
import time
import uuid

from .errors import Cancelled, ProbeError
from .progress import Task, on

_JOBS = {}
_LOCK = threading.Lock()
MAX_DONE = 24                 # finished jobs that can still be asked for; their results may be large


class Job(object):
    """Run ``fn(job)`` in a daemon thread. ``fn`` calls ``job.progress(done, total)`` (or what it calls reports with
    ``probecore.progress``) and checks ``job.cancelled()``; its return value becomes ``result``. ``done`` means that ``done == total``: when
    something is missing in the end, ``fn`` has to raise. With ``reply_result=True`` (an async
    HTTP query) the JSON form also carries the result and the ``status`` field such queries always had."""

    def __init__(self, kind, fn, start=True, reply_result=False):
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.state = 'running'
        self.task = Task()
        self.result = None
        self.error = None
        self.next = None                       # Job that goes on where this one ended
        self.started = time.time()
        self.finished = None
        self._cancel = threading.Event()
        self._fn = fn
        self._reply_result = reply_result
        self.thread = threading.Thread(target=self._run)
        self.thread.daemon = True
        with _LOCK:
            _JOBS[self.id] = self
            done = sorted((j for j in _JOBS.values() if j.state != 'running'), key=lambda j: j.finished or j.started)
            for old in done[:max(len(done) - MAX_DONE, 0)]:
                _JOBS.pop(old.id, None)
        if start:
            self.thread.start()

    def _run(self):
        try:
            with on(self.task):
                self.result = self._fn(self)
            if self.task.total and not self._cancel.is_set():
                self.task.done = self.task.total           # the last report may be older than the last piece of work
            self.state = 'cancelled' if self._cancel.is_set() else 'done'
        except Cancelled:
            self.state = 'cancelled'
        except ProbeError as error:
            self.error = error.to_dict()
            self.state = 'error'
        except Exception as error:  # pragma: no cover - reported, not raised
            self.error = {'code': 'RCP-E5000', 'message': '%s: %s' % (type(error).__name__, error)}
            self.state = 'error'
        self.finished = time.time()
        self._fn = self.task.left = None       # they know the session: that must be free to go

    def progress(self, done, total=None):
        self.task.count(done, total)

    @property
    def done(self):
        return self.task.done

    @property
    def total(self):
        return self.task.total

    def cancel(self):
        self._cancel.set()

    def cancelled(self):
        return self._cancel.is_set()

    def wait(self, timeout=None):
        self.thread.join(timeout)
        return self.state

    def to_dict(self):
        out = dict(self.task.to_dict(), jobId=self.id, kind=self.kind, state=self.state,
                   elapsedSeconds=round((self.finished or time.time()) - self.started, 3))
        if self.state != 'running':
            out.pop('etaS', None)
            if 'share' in out and self.state == 'done':
                out['share'] = 1.0
            if self.next is not None:
                out['next'] = self.next.id
        if self._reply_result:
            out['status'] = self.state
            if self.state != 'running':
                out.update(done=1, total=1)
            if self.result is not None:
                out['result'] = self.result
        if self.error is not None:
            out['error'] = self.error
        return out


def get(job_id):
    return _JOBS.get(str(job_id))


def count():
    return len(_JOBS)
