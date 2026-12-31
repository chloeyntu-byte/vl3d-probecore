"""What long work is doing right now, for whoever waits for it.

The code that does the work names the stage it enters (``stage``) and, where the amount is known, how much of it is done (``count``). The
thread it runs in belongs to a ``Task`` (``with on(task):``; every ``jobs.Job`` has one): outside of that both do nothing. So the same
code reports to a background job, to a client that waits for a plain request, or to nobody.

Nothing is made up here: without an amount there is a stage and no share, and the time left is told only once enough of the work has
been done to know its speed.
"""
from __future__ import division

import contextlib
import threading
import time

_local = threading.local()


def remaining(elapsed, done, total, least=1.0):
    """Seconds left at the speed so far; ``None`` while that says little."""
    if not total or done < 0.1 * total or done >= total or elapsed < least:
        return None
    return round(elapsed * (total - done) / done, 1)


class Task(object):
    """``stage`` (an id), ``done`` of ``total`` of it in any unit that is proportional to time, ``detail``: a few words.
    ``left``: a function giving the seconds until all of it is done, or ``None``; without one the speed of a task that has no
    stages is taken."""

    def __init__(self):
        self.started = self.entered = time.time()
        self.stage = self.detail = self.left = None
        self.done = self.total = 0
        self.staged = False
        self._other = None
        self._plan, self._share = None, 0.0

    def plan(self, **weights):
        """All stages there will be, with the part of the time each usually takes: ``share`` then tells how much of the whole is
        done. It stands still where a stage does not say how far it is, and never goes back. No time left is told."""
        self._plan = list(weights.items())
        self.left = lambda: None

    def share(self):
        """Of the planned stages, 0 .. 1; ``None`` without a plan."""
        if self._plan is None:
            return None
        names = [name for name, _ in self._plan]
        if self.stage in names:
            at = names.index(self.stage)
            own = min(self.done / float(self.total), 1.0) if self.total else 0.0
            ready = sum(weight for _, weight in self._plan[:at]) + self._plan[at][1] * own
            self._share = max(self._share, ready / float(sum(weight for _, weight in self._plan)))
        return self._share

    def enter(self, stage, detail=None):
        if stage != self.stage:
            self.staged = self.staged or self.stage is not None
            self.stage, self.entered = stage, time.time()
        self.done, self.total, self.detail = 0, 0, detail

    def count(self, done, total=None, detail=None):
        self.done = done
        if total is not None:
            self.total = total
        if detail is not None:
            self.detail = detail

    def eta(self):
        if self.left is not None:
            return self.left()
        return None if self.staged else remaining(time.time() - self.entered, self.done, self.total)

    def to_dict(self):
        """``{stage?, done, total, detail?, share?, etaS?}``; ``total`` 0: how much there is to do is not known."""
        if self._other is not None:
            return self._other.to_dict()
        out = {'done': _whole(self.done), 'total': _whole(self.total)}
        share = self.share()
        for name, value in (('stage', self.stage), ('detail', self.detail), ('share', share and round(share, 4)), ('etaS', self.eta())):
            if value is not None:
                out[name] = value
        return out


def _whole(value):
    return int(value) if value == int(value) or value >= 1000 else round(float(value), 3)


@contextlib.contextmanager
def on(task):
    """What this thread does in the block is reported to ``task``."""
    before, _local.task = current(), task
    try:
        yield task
    finally:
        _local.task = before


@contextlib.contextmanager
def waiting(other):
    """This thread waits for the work of another ``task``: meanwhile its own task tells what that one does."""
    mine = current()
    if mine is not None and mine is not other:
        mine._other = other
    try:
        yield
    finally:
        if mine is not None:
            mine._other = None


def current():
    return getattr(_local, 'task', None)


def stage(name, detail=None):
    task = current()
    if task is not None:
        task.enter(name, detail)


def count(done, total=None, detail=None):
    task = current()
    if task is not None:
        task.count(done, total, detail)
