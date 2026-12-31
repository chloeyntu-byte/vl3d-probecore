"""What the circuit calls the nets of a layout.

Metal without a label in the top cell has a name made from the layout (``A/M1/D``, or ``_s123``); the schematic has another
one for it (``A/TAIL``). A pack that has matched the two - Iprobe does when it maps a simulation to the layout - registers the
pairs here, on the layout session, and every pack can show and accept the schematic's names::

    from probecore.aliases import aliases
    aliases(session).set('iprobe', [{'shape': 1201, 'name': 'A/TAIL'}, {'net': 'A/M1/D', 'name': 'A/TAIL'}])
    aliases(session).resolve('A/TAIL')          # 'A/M1/D'

``shape`` (any shape of the metal) is the better key: names of metal can change with an edit of the layout, and packs may name
it differently. The table follows a session that is derived from this one after an edit.
"""
from __future__ import division

import collections
import os
import threading

from .errors import ProbeError
from .session import Feature


class Aliases(Feature):
    def __init__(self, session):
        Feature.__init__(self, session)
        self.version = 0
        self._sources = collections.OrderedDict()        # source -> [(net | None, shape | None, name)]
        self._made = None
        self._read = None                                # (file, its time) the names of source 'file' are from, and what was said about them
        self._guard = threading.RLock()

    def adopt(self, earlier, change):
        now = change.shape_map
        with earlier._guard:
            sources, self.version = list(earlier._sources.items()), earlier.version
        for source, rows in sources:
            kept = []
            for net, shape, name in rows:
                if shape is not None:
                    shape = int(now[shape]) if shape < len(now) else -1
                    if shape < 0:
                        continue
                kept.append((net, shape, name))
            self._sources[source] = kept

    def set(self, source, entries):
        """Everything ``source`` knows, instead of what it registered before: ``[{net | shape, name | names}]`` or
        ``{layout net: name}``. Entries for metal that does not exist are left out later, not refused."""
        if isinstance(entries, dict):
            entries = [{'net': net, 'name': name} for net, name in entries.items()]
        rows = []
        for entry in entries or []:
            if not isinstance(entry, dict) or (entry.get('net') is None and entry.get('shape') is None):
                raise ProbeError('RCP-E4001', 'an alias needs net or shape, and name')
            names = entry.get('names') or entry.get('name') or []
            for name in [names] if isinstance(names, str) else names:
                shape = entry.get('shape')
                rows.append((None if shape is not None else str(entry['net']), int(shape) if shape is not None else None,
                             str(name)))
        with self._guard:
            self._sources[str(source or 'user')] = rows
            self.version += 1
            self._made = None
        return self.table()

    def read(self, path):
        """Names out of a file or folder of the circuit (``probecore.netnames``), in place of those of an earlier one; ``None``: none. ``[{file, how, nets}]``."""
        from .netnames import names_for
        with self._guard:
            try:
                stamp = (str(path), os.path.getmtime(str(path))) if path else None
            except OSError:
                raise ProbeError('RCP-E1001', 'file with names not found: %s' % os.path.basename(str(path).rstrip('/')))
            if self._read is None or self._read[0] != stamp:
                found, report = names_for(self.session, str(path)) if path else ({}, [])
                if found or self._sources.get('file'):
                    self.set('file', found)
                self._read = stamp, report
            return self._read[1]

    def first(self):
        """``{layout net: schematic name}`` for a list with one name each."""
        return dict((net, names[0]) for net, names in self._tables()[0].items())

    def _tables(self):
        with self._guard:
            if self._made is None:
                ix = self.session.net_ix
                names = collections.OrderedDict()        # layout net -> schematic names
                for rows in self._sources.values():
                    for net, shape, name in rows:
                        if shape is not None:
                            comp = int(ix.shape_comp[shape]) if 0 <= shape < len(ix.shape_comp) else -1
                            net = ix.comp_name[comp] if comp >= 0 else None
                        if net in ix.net_comps and name not in names.setdefault(net, []):
                            names[net].append(name)
                back = {}
                for net, found in names.items():
                    for name in found:
                        back.setdefault(name, []).append(net)
                self._made = (dict((n, v) for n, v in names.items() if v and v != [n]), back)
            return self._made

    def table(self):
        """``{version, nets: {layout net: [schematic names]}}``: only the nets with another name than the layout's."""
        return {'version': self.version, 'nets': self._tables()[0]}

    def resolve(self, name):
        """The layout net of a name from either side; the name itself when nobody knows it."""
        ix, text = self.session.net_ix, str(name)
        if text in ix.net_comps:
            return text
        back = self._tables()[1]
        for table in (back, dict((k.upper(), v) for k, v in back.items())):
            found = table.get(text) or table.get(text.upper())
            if found:                                    # several pieces of metal: the largest
                return max(found, key=lambda net: sum(len(ix.comp_rects([c])) for c in ix.net_comps[net]))
        for net in ix.net_comps:
            if net.upper() == text.upper():
                return net
        return text


def aliases(session):
    """The table of a layout session (one per session, shared by the packs)."""
    return session.feature('aliases', Aliases)
