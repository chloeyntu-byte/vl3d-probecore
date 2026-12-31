"""Technology importers: turn process files users already have into ``rcprobe.tech.v1``.

Formats (``convert(fmt, paths)``):

* ``emx``     EMX process file (``.proc``)
* ``itf``     Synopsys ITF (interconnect technology format)
* ``ict``     Cadence ICT (techgen input)
* ``calibre`` the plain-text parts of a Calibre xRC rule file: the field-profile stack
  table in the header comments, ``RESISTANCE SHEET`` / ``RESISTANCE CONNECTION`` and
  ``PEX TABLE`` resistance tables (encrypted blocks are skipped and reported)
* ``vl3d``    a VL3D layer profile with electrical fields (read as is)
* ``rcprobe`` an existing ``rcprobe.tech.v1`` file

Several files are merged in order (``merge``): the first file wins, later files only fill
fields the earlier ones lack (for example: an EMX file for metals, vias and stream layer
numbers plus a rule file for poly/diffusion sheet resistance). Every value an importer had
to assume is listed in ``assumed`` and repeated in the notes of every result.
"""
from __future__ import division

import copy
import io
import json
import os

from ..errors import ProbeError
from .stack import TECH_SCHEMA, norm_name

FORMATS = ('emx', 'itf', 'ict', 'calibre', 'vl3d', 'rcprobe')


def _read_text(path):
    if not os.path.isfile(path):
        raise ProbeError('RCP-E1101', 'technology source not found: %s' % os.path.basename(path))
    with io.open(path, 'rb') as handle:
        data = handle.read()
    if path.endswith('.gz'):
        import gzip
        data = gzip.decompress(data)
    for enc in ('utf-8', 'latin-1'):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode('latin-1', 'replace')


def detect_format(path, text=None):
    """Best guess of a file's format from its extension and first lines."""
    low = os.path.basename(path).lower()
    if text is None:
        text = _read_text(path)
    head = text[:20000]
    hu = head.upper()
    import re
    if low.endswith('.proc') or (re.search(r'^\s*layer\s+\S+\s+\S+', head, re.M) and
                                 re.search(r'^\s*conductor\s+\S+\s+\S+', head, re.M)):
        return 'emx'
    if low.endswith('.itf') or ('CONDUCTOR ' in hu and 'DIELECTRIC ' in hu and 'THICKNESS=' in hu.replace(' ', '')):
        return 'itf'
    if low.endswith('.ict') or ('conductor "' in head.lower() and 'dielectric "' in head.lower()):
        return 'ict'
    if 'Z-COORD' in head or 'RESISTANCE SHEET' in hu or 'PEX TABLE' in hu or 'CAPACITANCE ORDER' in hu:
        return 'calibre'
    stripped = head.lstrip()
    if stripped.startswith('{'):
        try:
            payload = json.loads(text)
        except ValueError:
            payload = {}
        if payload.get('schema') == TECH_SCHEMA:
            return 'rcprobe'
        if payload.get('schemaVersion') == 1:
            return 'vl3d'
    raise ProbeError('RCP-E1101', 'cannot tell the format of %s; pass --from' % os.path.basename(path))


def convert_one(fmt, path, options=None):
    options = dict(options or {})
    text = _read_text(path)
    if fmt in (None, '', 'auto'):
        fmt = detect_format(path, text)
    name = os.path.basename(path)
    if fmt == 'emx':
        from .emx import parse_emx
        doc = parse_emx(text, name, options).finish()
    elif fmt == 'itf':
        from .itf import parse_itf
        doc = parse_itf(text, name, options).finish()
    elif fmt == 'ict':
        from .ict import parse_ict
        doc = parse_ict(text, name, options).finish()
    elif fmt == 'calibre':
        from .calibre import parse_calibre
        doc = parse_calibre(text, name, options).finish()
    elif fmt == 'rcprobe':
        doc = json.loads(text)
        doc.setdefault('importedFrom', [{'format': 'rcprobe', 'file': name}])
    elif fmt == 'vl3d':
        from .vl3d import profile_to_tech
        doc = profile_to_tech(json.loads(text), name)
    else:
        raise ProbeError('RCP-E1101', 'unknown technology format %r (one of %s)' % (fmt, ', '.join(FORMATS)))
    if options.get('name'):
        doc['name'] = options['name']
    elif not doc.get('name'):
        doc['name'] = os.path.splitext(name)[0]
    return doc


def convert(sources, options=None):
    """``sources``: list of (format, path). Returns one merged rcprobe.tech.v1 dict."""
    docs = [convert_one(fmt, path, options) for fmt, path in sources]
    if not docs:
        raise ProbeError('RCP-E1101', 'no technology source given')
    out = docs[0]
    for extra in docs[1:]:
        out = merge(out, extra)
    if options and options.get('name'):
        out['name'] = options['name']
    return out


# --------------------------------------------------------------------------- merge
_FILL_KEYS = ('zBottomUm', 'zTopUm', 'conductivitySPerM', 'sheetResistanceOhmSq', 'rhoVsWidth', 'rhoVsWidthSpacing',
              'thicknessVsWidthSpacing', 'widthBiasUm', 'gds',
              'gdsExpression', 'cutBy', 'cutByGds', 'resistancePerCutOhm', 'resistancePerCutByLowerOhm', 'resistanceAreaOhmUm2', 'cutSizeUm',
              'minWidthUm',
              'minSpacingUm', 'tc1', 'tc2')


def _cut_key(layer, names):
    lows = tuple(sorted(names.get(norm_name(n), norm_name(n)) for n in layer.get('lowerLayers') or []))
    ups = tuple(sorted(names.get(norm_name(n), norm_name(n)) for n in layer.get('upperLayers') or []))
    return lows, ups


def merge(primary, secondary):
    """Fill what ``primary`` lacks from ``secondary``; record provenance and disagreements."""
    out = copy.deepcopy(primary)
    sec = copy.deepcopy(secondary)
    src = ', '.join('%s:%s' % (s.get('format'), s.get('file')) for s in sec.get('importedFrom') or []) or 'second file'
    out.setdefault('importedFrom', []).extend(sec.get('importedFrom') or [])
    notes = out.setdefault('notes', [])
    aliases = out.setdefault('aliases', {})
    layers = out.setdefault('layers', [])
    cond = dict((norm_name(l['name']), l) for l in layers if l.get('kind') not in ('via', 'contact'))
    # secondary conductor name (normalised) -> primary name, so cut endpoints can be compared
    rename = {}
    for l in sec.get('layers') or []:
        if l.get('kind') in ('via', 'contact'):
            continue
        key = norm_name(l['name'])
        target = cond.get(key)
        if target is None and l.get('gds'):
            target = next((p for p in cond.values() if p.get('gds') == l.get('gds')), None)
        if target is None:
            target = _same_z(l, cond.values())
            if target is not None:
                notes.append('%s (%s) taken as %s: same z range' % (l['name'], src, target['name']))
        if target is None:
            layers.append(l)
            cond[key] = l
            notes.append('layer %s added from %s' % (l['name'], src))
            continue
        rename[key] = norm_name(target['name'])
        if l['name'].upper() != target['name'].upper():
            aliases.setdefault(l['name'], target['name'])
        _fill(target, l, src, notes)
    names = dict((k, k) for k in cond)
    names.update(rename)
    cuts = dict((_cut_key(l, names), l) for l in layers if l.get('kind') in ('via', 'contact'))
    for l in sec.get('layers') or []:
        if l.get('kind') not in ('via', 'contact'):
            continue
        key = _cut_key(l, names)
        target = cuts.get(key)
        if target is None:
            # a merged multi-endpoint cut on one side, single endpoint on the other
            for k, c in cuts.items():
                if set(key[1]) == set(k[1]) and set(key[0]) & set(k[0]):
                    target = c
                    break
        if target is None:
            l['lowerLayers'] = [_primary_name(n, rename, layers) for n in l.get('lowerLayers') or []]
            l['upperLayers'] = [_primary_name(n, rename, layers) for n in l.get('upperLayers') or []]
            layers.append(l)
            cuts[key] = l
            notes.append('cut layer %s added from %s' % (l['name'], src))
            continue
        if l['name'] and l['name'].upper() != target['name'].upper():
            aliases.setdefault(l['name'], target['name'])
        _fill(target, l, src, notes)
    if not out.get('dielectrics') and sec.get('dielectrics'):
        out['dielectrics'] = sec['dielectrics']
        notes.append('dielectric stack taken from %s' % src)
    elif sec.get('dielectrics'):
        notes.append('dielectric stack of %s not used (the first file has one)' % src)
    for key in ('substrate', 'defaultEpsilonR'):
        if key not in out and key in sec:
            out[key] = sec[key]
    if sec.get('assumed'):
        out.setdefault('assumed', []).extend('%s (%s)' % (a, src) for a in sec['assumed'])
    for key, value in (sec.get('textLayers') or {}).items():
        out.setdefault('textLayers', {}).setdefault(key, value)
    for key, value in (sec.get('aliases') or {}).items():
        aliases.setdefault(key, value)
    return out


def _same_z(layer, candidates):
    """The one candidate conductor occupying the same z range (both ends within 3 % / 10 nm)."""
    zb, zt = layer.get('zBottomUm'), layer.get('zTopUm')
    if zb is None or zt is None:
        return None
    hits = []
    for c in candidates:
        cb, ct = c.get('zBottomUm'), c.get('zTopUm')
        if cb is None or ct is None:
            continue
        tol = max(0.01, 0.03 * (zt - zb))
        if abs(cb - zb) <= tol and abs(ct - zt) <= tol:
            hits.append(c)
    return hits[0] if len(hits) == 1 else None


def _primary_name(name, rename, layers):
    key = rename.get(norm_name(name))
    if key:
        for l in layers:
            if norm_name(l['name']) == key:
                return l['name']
    return name


def _fill(target, extra, src, notes):
    for key in _FILL_KEYS:
        if extra.get(key) is None:
            continue
        mine = target.get(key)
        if mine is None:
            if key in ('resistanceAreaOhmUm2',) and target.get('resistancePerCutOhm') is not None:
                continue
            if key == 'conductivitySPerM' and (target.get('sheetResistanceOhmSq') or target.get('rhoVsWidth')):
                continue
            if key == 'sheetResistanceOhmSq' and (target.get('conductivitySPerM') or target.get('rhoVsWidth')):
                continue
            target[key] = extra[key]
            target.setdefault('notes', []).append('%s from %s' % (key, src))
        elif key in ('zBottomUm', 'zTopUm') and isinstance(mine, (int, float)) and \
                abs(mine - extra[key]) > 0.05 * max(abs(mine), 0.05):
            notes.append('%s %s: %g kept, %s says %g' % (target['name'], key, mine, src, extra[key]))
    if target.get('kindInferred') and not extra.get('kindInferred') and extra.get('kind'):
        if extra['kind'] != target.get('kind'):
            target.setdefault('notes', []).append('kind %s from %s (was inferred %s)' % (extra['kind'], src,
                                                                                       target.get('kind')))
        target['kind'] = extra['kind']
        target.pop('kindInferred', None)
