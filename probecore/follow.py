"""Layout files somebody is looking at: a new version is indexed as soon as it is on disk.

A viewer notices the file, reads it and draws it before a plugin can ask about it; that time is enough for most of the
work here. A client asks for it with ``follow: "<pack>"`` in a request on the session (or in the body that opens it) and
ends it with ``POST /follow {sessionId, pack, stop: true}``. Without any request on the layout it ends by itself.
"""
from __future__ import division

import os
import threading
import time

POLL = 0.2                 # seconds between looks at the file
IDLE = 900.0               # seconds without a request after which a file is left alone


class Follower(object):
    def __init__(self, service):
        self.service = service
        self.files = {}                # (path, family) -> {'body', 'seen', 'packs', 'until'}
        self._lock = threading.Lock()
        self._thread = None

    @staticmethod
    def _stat(path):
        try:
            st = os.stat(path)
            return st.st_mtime, st.st_size, st.st_ino
        except OSError:
            return None

    def follow(self, session, pack):
        """Keep the file of ``session`` ready for ``pack``."""
        body, family = self.service.opened_with(session)
        path = (body or {}).get('layoutPath')
        if not path:
            return
        with self._lock:
            entry = self.files.setdefault((os.path.abspath(path), family), {'body': body, 'packs': set(), 'seen': self._stat(path)})
            entry['packs'].add(pack)
            entry['until'] = time.time() + IDLE
            if self._thread is None:
                self._thread = threading.Thread(target=self._run)
                self._thread.daemon = True
                self._thread.start()

    def stop(self, session, pack):
        body, family = self.service.opened_with(session)
        key = (os.path.abspath((body or {}).get('layoutPath') or ''), family)
        with self._lock:
            entry = self.files.get(key)
            if entry is not None:
                entry['packs'].discard(pack)
                if not entry['packs']:
                    del self.files[key]

    def used(self, session):
        """A request on the session: whoever follows its file is still there."""
        if self.files:
            body, family = self.service.opened_with(session)
            entry = self.files.get((os.path.abspath((body or {}).get('layoutPath') or ''), family))
            if entry is not None:
                entry['until'] = time.time() + IDLE

    def _run(self):
        while True:
            time.sleep(POLL)
            with self._lock:
                for key in [k for k, e in self.files.items() if e['until'] < time.time()]:
                    del self.files[key]
                if not self.files:
                    self._thread = None
                    return
                entries = list(self.files.values())
            for entry in entries:
                now = self._stat(entry['body']['layoutPath'])
                if now is None or now == entry['seen']:
                    continue
                entry['seen'] = now
                try:
                    session, _ = self.service.open_session(entry['body'], ahead=True)
                    for name in sorted(entry['packs']):
                        pack = self.service.packs.get(name)
                        if pack is not None and pack.factory is not None and session.had_feature(name):
                            session.feature(name, pack.factory)
                except Exception:      # half a file, or none: whoever asks for it hears why
                    pass
