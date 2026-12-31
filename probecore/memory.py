"""How much memory this process may use, and giving it back.

``limit``: ``RCPROBE_MEMORY_MB``, or 3 GB, or half of the machine's memory when that is less. Whoever keeps large results looks at
``used`` and keeps less of them, or stops with ``too_much``, before the machine runs out.

A session is a hundred megabytes and more. ``Session.close`` takes apart what would keep it alive, but the C library holds on to the
pages unless it is asked to return them, and a circle somebody forgot needs a collection (``tidy``)."""
from __future__ import division

import ctypes
import gc
import os
import threading

from .errors import ProbeError

MB = 1048576.0
LIMIT = 3072 * MB
DELAY = 2.0                 # seconds; a request that follows at once goes first
OFTEN = 10                  # a collection takes a quarter of a second for a large layout: only every so many times
_waiting, _lock, _times = None, threading.Lock(), [0]


def _physical():
    try:
        return float(os.sysconf('SC_PAGE_SIZE')) * os.sysconf('SC_PHYS_PAGES')
    except (AttributeError, OSError, ValueError):
        return None


def limit():
    """Bytes."""
    try:
        given = float(os.environ.get('RCPROBE_MEMORY_MB') or 0)
    except ValueError:
        given = 0.0
    if given > 0:
        return given * MB
    return min(LIMIT, 0.5 * (_physical() or 2 * LIMIT))


def used():
    """Bytes this process has in memory now; 0 where the system does not say."""
    try:
        with open('/proc/self/statm') as handle:
            return int(handle.read().split()[1]) * float(os.sysconf('SC_PAGE_SIZE'))
    except (OSError, ValueError, IndexError, AttributeError):
        return 0.0


def too_much(what):
    """The error for work that does not fit."""
    return ProbeError('RCP-E3001', '%s needs more memory than this process may use (%d MB): look at a part of the layout, or set '
                      'RCPROBE_MEMORY_MB to more' % (what, round(limit() / MB)), limitMB=int(round(limit() / MB)))


def trim():
    """Give back now what is not in use."""
    try:
        ctypes.CDLL(None).malloc_trim(0)
    except (OSError, AttributeError, TypeError):          # another C library
        pass


def _run():
    global _waiting
    with _lock:
        _waiting = None
        _times[0] += 1
    if _times[0] % OFTEN == 0:
        gc.collect()
    trim()


def tidy(delay=None):
    """In the background, once for all calls until then."""
    global _waiting
    with _lock:
        if _waiting is None:
            _waiting = threading.Timer(DELAY if delay is None else delay, _run)
            _waiting.daemon = True
            _waiting.start()
        return _waiting
