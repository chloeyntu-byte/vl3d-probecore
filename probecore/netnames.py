"""Schematic names for the nets of a layout that only knows its own.

A net that was read from GDSII has the name of a label on it, or none. Four things that say what it is called in the circuit, whichever is at hand:

* the folder an LVS run leaves (``svdb``): its layout netlist places every transistor (``$X``, ``$Y``) and its net cross reference (``.nxf``) names the nets of both sides;
* an extracted netlist with coordinates (DSPF): a node on a piece of metal names it;
* the netlist of the schematic (CDL, SPICE): nets are paired by what is connected to them, starting from the ones with the same name on both sides;
* a table with two columns, the layout's name and the schematic's.

``read(path)`` finds out which it is, ``Source.names(session)`` gives ``{net of the layout: name}``.
"""
from __future__ import division

import collections
import csv
import io
import math
import os
import re

import numpy as np

from .errors import ProbeError
from .spatial import GridIndex

UNITS = {'t': 1e12, 'g': 1e9, 'meg': 1e6, 'x': 1e6, 'k': 1e3, 'm': 1e-3, 'u': 1e-6, 'n': 1e-9, 'p': 1e-12, 'f': 1e-15, 'a': 1e-18}
ROUNDS = 40                       # of telling nets apart by their surroundings
DEEP = 40                         # levels of hierarchy
_NUMBER = re.compile(r'^([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|[a-z])?', re.I)
_RAIL = re.compile(r'(?i)vss|gnd|vdd|vcc|vee|sub')
_MODEL = re.compile(r'\$\[([^\]\s]+)\]')                   # CDL: C0 a b 1p $[model]
_CELL = re.compile(r'^%\s+(\S+)\s+-?\d+\s+(\S+)\s+-?\d+')


def _text(path):
    try:
        with io.open(path, encoding='utf-8', errors='replace') as handle:
            return handle.read()
    except OSError:
        raise ProbeError('RCP-E1001', 'file with names not found: %s' % os.path.basename(str(path)))


def number(text):
    """``310n``, ``3.1e-07``; ``None`` when it is not a number."""
    m = _NUMBER.match(str(text).strip().strip("'\""))
    return float(m.group(1)) * UNITS.get((m.group(2) or '').lower(), 1.0) if m else None


# ---------------------------------------------------------------------------------------------- netlists
Device = collections.namedtuple('Device', 'path model nets width length at')          # nets: drain, gate, source of a transistor; all of a black box


class Netlist(object):
    """A SPICE or CDL file: ``cells[NAME] = (ports, [card])``. Reads what connectivity needs: subcircuits, their instances and transistors."""

    def __init__(self, text):
        self.cells, self.top, self._passives = collections.OrderedDict(), [], set()
        name, ports, cards = None, [], self.top
        for line in _logical(text):
            word = line.split(None, 1)[0].lower()
            if word == '.subckt':
                parts = [p for p in line.split()[1:] if '=' not in p and p != '/']
                name, ports, cards = parts[0], parts[1:], []
                self.cells[name.upper()] = (name, ports, cards)
            elif word == '.ends':
                name, cards = None, self.top
            elif word[0] in 'mx':
                cards.append(line)
            elif word[0] in 'crd':
                self._passives.update(_MODEL.findall(line))

    def black_boxes(self):
        """Models that are circuits of their own - called like one, but defined elsewhere: they describe a device with the metal in its cell."""
        called = set(_instance(card)[2] for _, _, cards in list(self.cells.values()) + [(None, None, self.top)] for card in cards if card[0] in 'xX')
        return sorted(set(m for m in called if m and m.upper() not in self.cells) | self._passives)

    def pick(self, cell):
        """The subcircuit called ``cell``; else the only one that no other uses; else the last one."""
        if cell and cell.upper() in self.cells:
            return cell.upper()
        used = set(_instance(c)[2].upper() for _, _, cards in self.cells.values() for c in cards if c[0] in 'xX')
        tops = [c for c in self.cells if c not in used and self.cells[c][2]]
        if not tops:
            raise ProbeError('RCP-E4001', 'the netlist has no subcircuit with devices in it')
        return tops[-1]

    def flat(self, cell=None):
        """Every device below ``cell``, nets with their path: ``[Device]``. A subcircuit that is missing or empty is a black box."""
        top, out = self.pick(cell), []

        def walk(key, prefix, given, frame, depth):
            _, ports, cards = self.cells[key]
            of = dict(zip([p.upper() for p in ports], given))
            net = lambda n: of.get(n.upper()) or prefix + n
            for card in cards:
                if card[0] in 'mM':
                    name, nets, model, values = _transistor(card)
                    at = _place(frame, values)
                    out.append(Device(prefix + name, model, tuple(net(n) for n in nets[:3]), values.get('w'), values.get('l'), at))
                    continue
                name, nets, model, values = _instance(card)
                inner = self.cells.get(model.upper())
                mine = [net(n) for n in nets]
                if inner is not None and any(c[0] in 'mMxX' for c in inner[2]) and depth < DEEP:
                    walk(model.upper(), prefix + name + '/', mine, _frame(frame, values), depth + 1)
                else:
                    out.append(Device(prefix + name, model, tuple(mine), None, None, _place(frame, values)))
        ports = self.cells[top][1]
        walk(top, '', list(ports), (1.0, 0.0, 0.0, 1.0, 0.0, 0.0), 0)
        return out


def _logical(text):
    """Lines with their continuations; no comments. What follows a dollar sign stays: an extracted netlist has the places there."""
    buffer = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line[0] == '*' or line.startswith('//'):
            continue
        if line[0] == '+':
            if buffer is not None:
                buffer += ' ' + line[1:]
            continue
        if buffer:
            yield buffer
        buffer = line
    if buffer:
        yield buffer


def _values(words):
    out = {}
    for w in words:
        if '=' in w:
            k, _, v = w.partition('=')
            out[k.lower()] = number(v) if k.lower() != '$t' else v
    return out


def _transistor(card):
    words = card.split()
    plain = [w for w in words[1:] if '=' not in w and w[0] != '$' and w != '/']
    values = _values(words)
    times = (values.get('m') or 1.0) * (values.get('nf') or values.get('fingers') or 1.0)
    if values.get('w') is not None:
        values['w_total'] = values['w'] * times
    return words[0], plain[:4], plain[4] if len(plain) > 4 else '', values


def _instance(card):
    head, _, rest = card.partition(' $T=')
    words = head.split()
    plain = [w for w in words[1:] if '=' not in w and w[0] != '$' and w != '/']
    values = _values(words)
    if rest:                                                 # "$T=x y mirror angle $X=.. $Y=.."
        t = [number(v) for v in rest.split()[:4]]
        values['place'] = t if len(t) == 4 and None not in t else None
        values.update(_values(rest.split()))
    return words[0], plain[:-1], plain[-1] if plain else '', values


def _frame(outer, values):
    t = values.get('place')
    if not t:
        return outer
    x, y, flip, angle = t
    c, s = round(math.cos(math.radians(angle)), 9), round(math.sin(math.radians(angle)), 9)
    # mirrored about the x axis first, then turned
    f = -1.0 if flip else 1.0
    a, b, d, e, u, v = outer
    la, lb, ld, le = c, -s * f, s, c * f
    return (a * la + b * ld, a * lb + b * le, d * la + e * ld, d * lb + e * le, a * x + b * y + u, d * x + e * y + v)


def _place(frame, values):
    x, y = values.get('$x'), values.get('$y')
    if x is None or y is None or frame is None:
        return None
    a, b, d, e, u, v = frame
    return a * x + b * y + u, d * x + e * y + v


# ---------------------------------------------------------------------------------------------- the transistors of the layout
def channels(ix, left_out=None):
    """Transistors: ``(box of the channel, component of the gate, components beside it, length, width)`` each. ``left_out``: per shape, in a device that is something else."""
    ids = np.nonzero(ix.r_gate if left_out is None else ix.r_gate & ~left_out[ix.r_shape])[0]
    if not len(ids):
        return []
    from .spatial import components
    a, b = GridIndex(ix.R[ids]).self_pairs(pad=1e-6)
    same = ix.r_shape[ids[a]] == ix.r_shape[ids[b]]
    label = components(len(ids), a[same], b[same])
    order = np.argsort(label, kind='mergesort')
    first = np.nonzero(np.concatenate([[True], np.diff(label[order]) != 0]))[0]
    r = ix.R[ids[order]]
    box = np.column_stack([f.reduceat(r[:, c], first) for f, c in ((np.minimum, 0), (np.minimum, 1), (np.maximum, 2), (np.maximum, 3))])
    gate = ix.comp[ids[order[first]]]
    sides, across, grid = [set() for _ in box], [None] * len(box), GridIndex(box)
    for lid, layer in enumerate(ix.layers):
        rects = ix.layer_rects[lid] if layer.kind == 'diffusion' else []
        if not len(rects):
            continue
        q, g = grid.query_pairs(ix.R[rects], pad=1e-6)
        r, c = ix.R[rects[q]], box[g]
        deep = np.minimum(r[:, 2:], c[:, 2:]) - np.maximum(r[:, :2], c[:, :2])
        ok = (deep > -1e-6).all(axis=1) & (deep > 1e-6).any(axis=1)
        for k, comp, flat in zip(g[ok].tolist(), ix.comp[rects[q[ok]]].tolist(), (deep[ok, 0] < deep[ok, 1]).tolist()):
            sides[k].add(comp)
            across[k] = 0 if flat else 1
    out = []
    for k, b in enumerate(box):
        size = b[2] - b[0], b[3] - b[1]
        axis = across[k] if across[k] is not None else int(size[0] > size[1])
        out.append((b, int(gate[k]), sorted(sides[k]), float(size[axis]), float(size[1 - axis])))
    return out


def model_of(cell, models):
    """The device model a layout cell is drawn for: its name begins with the model's (``cap_rf``: ``cap_rf_12``, ``cap_rf$$3``)."""
    cell = cell.lower()
    return max((m for m in models if cell == m.lower() or cell.startswith((m.lower() + '_', m.lower() + '$'))), key=len, default=None)


def boxes(ix, models):
    """Devices in cells of their own: ``(model, [net that goes on outside the cell])`` each, and per shape whether it is in one. ``models``: names a cell's begins with."""
    found = {}
    for inst in ix.layout.instances:
        cell = str((inst.get('master') or {}).get('cell') or inst.get('cell') or '').lower()
        model = model_of(cell, models)
        if model and inst.get('hierPath'):
            found[inst['hierPath']] = model
    paths, code = ix.layout.codes('path')
    roots, root = sorted(found), np.full(len(paths), -1, dtype=np.int64)
    order = dict((r, n) for n, r in enumerate(roots))
    for k, path in enumerate(paths):
        while path and path not in order:
            path = path.rpartition('/')[0]
        root[k] = order.get(path, -1)
    root = root[code]
    there = np.unique(np.column_stack([ix.comp, root[ix.r_shape]]), axis=0)                # which component is in which device, -1: outside
    several = np.bincount(there[:, 0], minlength=ix.n_comp) > 1
    nets = collections.defaultdict(set)
    for comp, k in there[several[there[:, 0]] & (there[:, 1] >= 0)].tolist():
        nets[k].add(ix.comp_name[comp])
    return [(found[path], sorted(nets[k])) for k, path in enumerate(roots) if nets[k]], root >= 0


class _Votes(object):
    def __init__(self):
        self.of = collections.defaultdict(collections.Counter)

    def add(self, comp, name, weight=1):
        if comp >= 0 and name:
            self.of[int(comp)][str(name)] += weight

    def names(self, ix):
        """``{net: name}``: the name most say, each net and each name once."""
        by_net = collections.defaultdict(collections.Counter)
        for comp, votes in self.of.items():
            by_net[ix.comp_name[comp]].update(votes)
        rows = sorted(((-n, name, net) for net, votes in by_net.items() for name, n in votes.items()))
        out, taken = {}, set()
        for _, name, net in rows:
            if net not in out and name not in taken:
                out[net] = name
                taken.add(name)
        return out


# ---------------------------------------------------------------------------------------------- where the names come from
class Source(object):
    how = None

    def __init__(self, path):
        self.path = path

    def names(self, session, known=None, cell=None):
        raise NotImplementedError

    def models(self):
        """Devices with a model of their own, as far as the file tells."""
        return []


class Table(Source):
    """``layout name, schematic name`` per line; a first line that is a title is one."""
    how = 'table'

    def __init__(self, path):
        Source.__init__(self, path)
        self.rows = []
        for line in _text(path).splitlines():
            line = line.split('#', 1)[0].strip()
            row = next(csv.reader([line])) if ',' in line else line.split()
            if len(row) >= 2 and row[0].strip().lower() not in ('layout', 'net', 'layoutnet'):
                self.rows.append((row[0].strip(), row[1].strip()))

    def names(self, session, known=None, cell=None):
        nets = dict((n.upper(), n) for n in session.net_ix.net_comps)
        return dict((nets[a.upper()], b) for a, b in self.rows if a.upper() in nets)


class Dspf(Source):
    """An extracted netlist: the net of every node with coordinates (``*|P``, ``*|I``, ``*|S``)."""
    how = 'coordinates'
    _POINT = re.compile(r'^\*\|[PIS]\s*\((\S+)\s.*?([-\d.eE+]+)\s+([-\d.eE+]+)\)')

    def __init__(self, path):
        Source.__init__(self, path)
        self.points, net = [], None
        for line in _logical_dspf(_text(path)):
            if line.startswith('*|NET'):
                net = line.split()[1]
            elif net:
                m = self._POINT.match(line)
                if m:
                    self.points.append((float(m.group(2)), float(m.group(3)), net))

    def names(self, session, known=None, cell=None):
        ix, votes = session.net_ix, _Votes()
        if not self.points:
            raise ProbeError('RCP-E4001', '%s has no coordinates: extract with them, or give the schematic netlist' % os.path.basename(self.path))
        at = np.array([p[:2] for p in self.points])
        for (_, _, net), hits in zip(self.points, ix.comps_at(at, tol=1e-3, include_ideal=True)):
            for comp in set(c for c, _ in hits):
                votes.add(comp, net)
        return votes.names(ix)


def _logical_dspf(text):
    buffer = None
    for line in text.splitlines():
        if line.startswith('+') and buffer is not None:
            buffer += ' ' + line[1:]
            continue
        if buffer:
            yield buffer
        buffer = line if line.startswith('*|') else None
    if buffer:
        yield buffer


class CrossReference(Source):
    """The folder of an LVS run: layout netlist (``<cell>.sp``) and net cross reference (``<cell>.nxf``)."""
    how = 'LVS'

    def __init__(self, path):
        Source.__init__(self, path)
        folder = path if os.path.isdir(path) else os.path.dirname(path)
        stems = sorted(f[:-4] for f in os.listdir(folder or '.') if f.endswith('.nxf'))
        if path.endswith('.nxf'):
            stems = [os.path.basename(path)[:-4]]
        if not stems or not os.path.isfile(os.path.join(folder, stems[0] + '.sp')):
            raise ProbeError('RCP-E1001', 'no net cross reference (.nxf) with its layout netlist (.sp) in %s' % (os.path.basename(folder.rstrip('/')) or 'the folder'))
        self.cell = stems[0]
        self.netlist = Netlist(_text(os.path.join(folder, self.cell + '.sp')))
        self.pairs, here = {}, None
        for line in _text(os.path.join(folder, self.cell + '.nxf')).splitlines():
            m = _CELL.match(line)
            if m:
                here = self.pairs.setdefault(m.group(1).upper(), {})
                continue
            row = line.split()
            if here is not None and len(row) >= 4 and row[0].lstrip('-').isdigit():
                here[row[1].upper()] = row[3]

    def names(self, session, known=None, cell=None):
        ix, votes = session.net_ix, _Votes()
        own = self.pairs.get(self.cell.upper()) or (list(self.pairs.values())[-1] if self.pairs else {})
        name = lambda net: own.get(net.upper())
        devices = [d for d in self.netlist.flat(self.cell) if d.at is not None and len(d.nets) == 3]
        found = channels(ix)
        if not found or not devices:
            return {}
        at = np.array([d.at for d in devices])
        scale = 1e-3 if np.abs(at).max() > 50.0 * np.abs(ix.R).max() else 1.0           # database units
        q, i = GridIndex(np.array([c[0] for c in found])).query_pairs(np.concatenate([at, at], axis=1) * scale, pad=2e-3)
        pairs = []
        for k, c in zip(q.tolist(), i.tolist()):
            _, gate, sides, _, _ = found[c]
            drain, gate_net, source = devices[k].nets
            votes.add(gate, name(gate_net), 3)
            pairs.append((sides, sorted(set((name(drain), name(source))) - {None})))
        # which side is the drain is not said: what is known on one side, or from a neighbour, tells the other
        sure = dict((comp, max(v, key=v.get)) for comp, v in votes.of.items())
        for net, comps in ix.net_comps.items():
            for comp in comps:
                if own.get(net.upper()):
                    sure.setdefault(comp, own[net.upper()])
        for _ in range(ROUNDS):
            before = len(sure)
            for sides, both in pairs:
                left, open_ = [n for n in both if n not in [sure.get(s) for s in sides]], [s for s in sides if s not in sure]
                if len(open_) == 1 and len(left) == 1:
                    sure[open_[0]] = left[0]
            if len(sure) == before:
                break
        for comp, net in sure.items():
            votes.add(comp, net, 2)
        for sides, both in pairs:
            for s in sides:
                for n in both:
                    votes.add(s, n, 1)
        return votes.names(ix)


class Schematic(Source):
    """The netlist of the circuit. Nets are told apart by the devices on them and what those are connected to, round by round."""
    how = 'connectivity'

    def __init__(self, path):
        Source.__init__(self, path)
        self.netlist = Netlist(_with_includes(path))

    def models(self):
        return self.netlist.black_boxes()

    def names(self, session, known=None, cell=None):
        ix = session.net_ix
        theirs, mine = _Graph(), _Graph()
        rail = lambda net: _RAIL.search(net.rpartition('/')[2])
        found, inside = boxes(ix, self.netlist.black_boxes())
        drawn = set(model.lower() for model, _ in found)
        for model, nets in found:                           # bulk and wells are not connected in the same way on both sides: without the rails
            mine.add(None, [n for n in nets if not rail(n)], 0, model.lower())
        for d in self.netlist.flat(cell or ix.layout.cell):
            if d.length:
                theirs.add(d.nets[1], (d.nets[0], d.nets[2]), round(d.length * 1e6, 3))
            elif d.model.lower() in drawn:
                theirs.add(None, [n for n in d.nets if not rail(n)], 0, d.model.lower())
        for _, gate, sides, length, _ in channels(ix, inside):
            both = [ix.comp_name[c] for c in sides]
            if both:
                mine.add(ix.comp_name[gate], (both[0], both[-1]), round(length, 3))
        upper = dict((n.upper(), n) for n in theirs.nets)
        last = collections.defaultdict(list)
        for n in theirs.nets:
            last[n.upper().rpartition('/')[2]].append(n)
        seeds = dict((n, upper[n.upper()]) for n in mine.nets if n.upper() in upper)
        used = set(seeds.values())                          # a label of a net further down
        seeds.update((n, last[n.upper()][0]) for n in mine.nets if n not in seeds and len(last.get(n.upper(), ())) == 1 and last[n.upper()][0] not in used)
        seeds.update((n, upper[v.upper()]) for n, v in (known or {}).items() if n in mine.nets and v.upper() in upper)
        return _pair(mine, theirs, seeds)


def _with_includes(path, depth=0):
    text = _text(path)
    if depth > 4:
        return text
    folder = os.path.dirname(os.path.abspath(path))

    def put(m):
        other = m.group(2)
        other = other if os.path.isabs(other) else os.path.join(folder, other)
        return _with_includes(other, depth + 1) if os.path.isfile(other) else ''
    return re.sub(r'(?im)^\s*\.inc(lude)?\s+["\']?([^"\'\s]+)["\']?.*$', lambda m: put(m) if m.group(2) else '', text)


class _Graph(object):
    """Devices, those in parallel as one: ``devices[(model, gate, (side, side))]`` = channel lengths; ``nets[net]`` = the devices on it. The model and no gate for a
    black box, whose sides are all its nets."""

    def __init__(self):
        self.devices, self.nets = {}, {}

    def add(self, gate, sides, length, model=''):
        key = (model, gate, tuple(sorted(sides)))
        if key not in self.devices:
            for role, net in ([('g', gate)] if gate else []) + [('s', n) for n in set(sides)]:
                self.nets.setdefault(net, []).append((role, key))
        self.devices.setdefault(key, set()).add(length)


def _pair(a, b, seeds):
    """Nets of ``a`` with nets of ``b``: ``seeds`` are known; two nets that alone among all have the same surroundings are one."""
    found = dict(seeds)
    for sizes in (True, False):                                         # first with the channel lengths, then without
        for _ in range(ROUNDS):
            back = dict((v, k) for k, v in found.items())
            colours = []
            for graph, known in ((a, dict((n, 'known ' + v) for n, v in found.items())), (b, dict((n, 'known ' + n) for n in back))):
                colour = dict((n, known.get(n, 'net')) for n in graph.nets)
                for _ in range(6):
                    device = dict((key, hash((key[0], colour.get(key[1]), tuple(sorted(str(colour[s]) for s in key[2])), tuple(sorted(size)) if sizes else 0))) for key, size in graph.devices.items())
                    fresh = {}
                    for net, there in graph.nets.items():
                        fresh[net] = known[net] if net in known else hash((colour[net], tuple(sorted((role, device[key]) for role, key in there))))
                    colour = fresh
                alone = collections.defaultdict(list)
                for net, c in colour.items():
                    alone[c].append(net)
                colours.append(alone)
            more = 0
            for c, nets in colours[0].items():
                other = colours[1].get(c, ())
                if len(nets) == 1 and len(other) == 1 and nets[0] not in found and other[0] not in back:
                    found[nets[0]] = other[0]
                    more += 1
            if not more:
                break
    return found


# ---------------------------------------------------------------------------------------------- the entry
def read(path):
    """The ``Source`` a file or folder is."""
    path = str(path)
    if os.path.isdir(path):
        inner = os.path.join(path, 'svdb')
        return CrossReference(inner if os.path.isdir(inner) else path)
    if path.lower().endswith('.nxf'):
        return CrossReference(path)
    text = _text(path)
    if text.lstrip()[:7].upper() == '*|DSPF ' or '\n*|NET ' in text[:200000]:
        return Dspf(path)
    if re.search(r'(?im)^\s*\.subckt\s', text) or re.search(r'(?im)^\s*\.inc', text):
        return Schematic(path)
    return Table(path)


def names_for(session, paths, cell=None):
    """``({net of the layout: name in the circuit}, [{'file', 'how', 'nets'}])`` from one or several files (or ``Source``); what an earlier one says stands."""
    found, report = {}, []
    for source in [paths] if isinstance(paths, (str, Source)) else paths:
        source = source if isinstance(source, Source) else read(source)
        got = source.names(session, dict(found), cell)
        taken = set(found.values())
        new = dict((k, v) for k, v in got.items() if k not in found and v not in taken)
        found.update(new)
        report.append({'file': os.path.basename(str(source.path).rstrip('/')), 'how': source.how, 'nets': len(new)})
    return found, report
