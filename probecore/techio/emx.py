"""EMX process file (``.proc``) reader.

Implemented subset (EMX user manual, "Layers, conductors, and vias"):

* ``assume <unit>`` / ``assume <context> <unit>`` (lengths: meters default, microns/um,
  nm, angstroms, kA; conductor ``ohm/sq``; ``ohm-cm`` / ``S/m`` conductivities);
* ``define NAME = <region expression>``: a bare ``L<layer>T<datatype>`` becomes the layer's
  GDS key (``"61/0"``); any other expression is kept verbatim in ``gdsExpression`` together
  with its candidate stream layers (derived layers are not evaluated);
* ``layer <thickness> <eps> [<mu> [<sigma> [unit]]] [name N]`` stacked bottom-up, ``infinity``
  for the last one; a layer with conductivity at the bottom of the stack is the substrate;
* ``offset`` / ``position`` (relative to the start of the last layer) and
  ``conductor <thickness> <value> [ohm/sq|S/m|ohm-cm] <region> [name N]``: default unit S/m;
* ``via <cond A> <cond B> <value> [ohms/via|S/m] <region>`` and the multi-size
  ``via A B { size => R ohms/via, ... } region`` form (first entry used, noted).

z = 0 of the result is the top of the conductive substrate (EMX itself measures from the
bottom of the stack).
"""
from __future__ import division

import re

from .stack import StackBuilder, parse_float

_LEN = {'m': 1e6, 'meter': 1e6, 'meters': 1e6, 'micron': 1.0, 'microns': 1.0, 'um': 1.0,
        'nm': 1e-3, 'nanometer': 1e-3, 'nanometers': 1e-3, 'angstrom': 1e-4, 'angstroms': 1e-4, 'a': 1e-4,
        'ka': 0.1, 'kiloangstrom': 0.1, 'kiloangstroms': 0.1, 'mm': 1e3, 'cm': 1e4}
_LAYER_TOKEN = re.compile(r'\bL(\d+)T(\d+)\b', re.I)


def _strip(line):
    return line.split('#', 1)[0].strip()


def _expand(expr, defines, depth=0):
    """Replace defined names by their expressions (for candidate-layer listing)."""
    if depth > 8:
        return expr

    def sub(m):
        name = m.group(0)
        if name.lower() in defines:
            return '(' + _expand(defines[name.lower()], defines, depth + 1) + ')'
        return name
    return re.sub(r'[A-Za-z_][A-Za-z0-9_]*', sub, expr)


def parse_emx(text, source_name='', options=None):
    options = dict(options or {})
    b = StackBuilder('emx', source_name)
    length_unit = 1e6   # EMX default: metres
    conductor_unit = None
    values = {}         # define NAME = number
    defines = {}        # define NAME = region expression
    z = 0.0             # bottom of the current layer
    layer_bottom = 0.0
    layer_index = -1
    pos = 0.0           # position inside the current layer
    substrate_top = None
    in_substrate = True
    last_conductor = None
    last_cut = None
    lines = text.splitlines()
    i = 0
    multi_via = None

    def num(tok, unit=None):
        """Number in micrometres (for lengths) or raw (unit None)."""
        if tok is None:
            return None
        t = tok.strip()
        mu = re.match(r'^([0-9.]+(?:[eE][+-]?\d+)?)\s*([A-Za-z]+)$', t)
        if mu and mu.group(2).lower() in _LEN and unit:
            return float(mu.group(1)) * _LEN[mu.group(2).lower()]
        if t.lower() in values:
            v = values[t.lower()]
        else:
            # simple arithmetic with defined names: a - b, a + b
            expr = re.sub(r'[A-Za-z_][A-Za-z0-9_]*', lambda m: repr(values.get(m.group(0).lower(), float('nan')))
                          if m.group(0).lower() not in _LEN else m.group(0), t)
            if re.match(r'^[0-9eE+\-*/(). ]+$', expr):
                try:
                    v = float(eval(expr, {'__builtins__': {}}, {}))  # numbers and operators only
                except Exception:
                    v = parse_float(t)
            else:
                v = parse_float(t)
        if v is None:
            return None
        return v * unit if unit else v

    while i < len(lines):
        raw = lines[i]
        i += 1
        line = _strip(raw)
        if not line:
            continue
        if multi_via is not None:
            multi_via['text'] += ' ' + line
            if '}' in line:
                _finish_multi_via(b, multi_via, defines)
                multi_via = None
            continue
        toks = line.split()
        key = toks[0].lower()
        if key == 'assume':
            words = [t.lower() for t in toks[1:]]
            ctx = words[0] if words and words[0] in ('layer', 'conductor', 'via', 'region') else None
            unit = words[-1] if words else ''
            if unit in _LEN and ctx in (None, 'layer'):
                length_unit = _LEN[unit]
            elif unit.replace('ohms', 'ohm') in ('ohm/sq',):
                conductor_unit = 'ohm/sq'
            continue
        if key == 'define':
            m = re.match(r'define\s+([A-Za-z_][A-Za-z0-9_]*)\s*=?\s*(.+)$', line, re.I)
            if m:
                name, expr = m.group(1).lower(), m.group(2).strip()
                words = [w.lower() for w in re.findall(r'[A-Za-z_][A-Za-z0-9_]*', re.sub(r'\d[eE][+-]?\d', '', expr))]
                numeric = not _LAYER_TOKEN.search(expr) and all(w in values for w in words)
                v = num(expr) if numeric else None
                if v is not None:
                    values[name] = v
                else:
                    defines[name] = expr
            continue
        if key == 'layer':
            layer_index += 1
            thick_tok = toks[1] if len(toks) > 1 else '0'
            if thick_tok.lower() in ('infinity', 'inf'):
                thick = None
            else:
                thick = num(thick_tok, length_unit)
            eps = num(toks[2]) if len(toks) > 2 else None
            rest = [t.lower() for t in toks[3:]]
            name = ''
            if 'name' in rest:
                k = rest.index('name')
                name = toks[3 + k + 1] if 3 + k + 1 < len(toks) else ''
                rest = rest[:k]
            sigma = None
            if 'tan' in rest:
                rest = rest[:rest.index('tan')]
            if len(rest) >= 2:
                sval = num(rest[1])
                unit = rest[2] if len(rest) > 2 else 's/m'
                if sval:
                    sigma = 1.0 / (sval * 1e-2) if 'ohm' in unit else sval
            layer_bottom = z
            pos = 0.0
            if thick is None:
                # last (infinite) layer: a top dielectric slab of nominal height for the table
                b.dielectric(z, z + 1000.0, eps, name or 'top')
                b.notes.append('top layer "infinity" (epsilon %.3g) represented as a 1000 um slab' % (eps or 1))
                continue
            if sigma and in_substrate:
                substrate_top = z + thick
                rho = 1.0 / sigma * 100.0  # ohm*cm
                b.substrate = {'zTopUm': substrate_top, 'epsilonR': eps, 'resistivityOhmCm': round(rho, 6)}
            else:
                in_substrate = False
                if sigma:
                    b.notes.append('conductive dielectric layer above the substrate (sigma %.3g S/m) treated as a '
                                   'plain dielectric' % sigma)
                b.dielectric(z, z + thick, eps, name or 'layer%d' % layer_index)
            z += thick
            continue
        if key == 'offset':
            pos += num(toks[1], length_unit) or 0.0
            continue
        if key == 'position':
            pos = num(' '.join(toks[1:]), length_unit) or 0.0
            continue
        if key == 'conductor':
            # conductor <thickness> [unit] <value> [unit] <region>
            rest = toks[1:]
            thick = num(rest[0], length_unit)
            rest = rest[1:]
            if rest and rest[0].lower() in _LEN:
                thick = num(toks[1], _LEN[rest[0].lower()])
                rest = rest[1:]
            val = num(rest[0]) if rest else None
            rest = rest[1:]
            unit = conductor_unit or 's/m'
            if rest and ('/' in rest[0] or rest[0].lower() in ('ohm-cm', 'ohmcm', 'cm')):
                unit = rest[0].lower().replace('ohms', 'ohm')
                rest = rest[1:]
            region = ' '.join(rest).strip()
            name = region
            if 'name' in [r.lower() for r in rest]:
                k = [r.lower() for r in rest].index('name')
                name = rest[k + 1] if k + 1 < len(rest) else region
                region = ' '.join(rest[:k])
            zb = layer_bottom + pos
            fields = {}
            if unit == 'ohm/sq':
                fields['sheetResistanceOhmSq'] = val
            elif unit in ('ohm-cm', 'ohmcm', 'cm'):
                fields['conductivitySPerM'] = 1.0 / (val * 1e-2) if val else None
            else:
                fields['conductivitySPerM'] = val
            _gds(fields, region, defines)
            last_conductor = b.conductor(name, zb, zb + (thick or 0.0), **fields)
            last_cut = None
            continue
        if key == 'name' and len(toks) > 1:
            if last_conductor is not None:
                last_conductor['name'] = toks[1]
            elif last_cut is not None:
                last_cut['name'] = toks[1]
            continue
        if key in ('bias', 'color', 'internal'):
            if key == 'bias' and last_conductor is not None:
                last_conductor['notes'].append('EMX bias %s ignored' % ' '.join(toks[1:]))
            continue
        if key == 'via':
            if '{' in line and '}' not in line:
                multi_via = {'text': line}
                continue
            if '{' in line:
                _finish_multi_via(b, {'text': line}, defines)
                continue
            if len(toks) < 5:
                continue
            a, c, val = toks[1], toks[2], num(toks[3])
            rest = toks[4:]
            unit = 's/m'
            if rest and ('/' in rest[0] or rest[0].lower() in ('ohm-cm', 'ohmcm')):
                unit = rest[0].lower().replace('ohms', 'ohm')
                rest = rest[1:]
            region = ' '.join(rest)
            fields = {}
            if 'via' in unit:
                fields['resistancePerCutOhm'] = val
            elif unit in ('ohm-cm', 'ohmcm'):
                fields['conductivitySPerM'] = 1.0 / (val * 1e-2) if val else None
            else:
                fields['conductivitySPerM'] = val
            _gds(fields, region, defines)
            if a.lower() == 'backside' or c.lower() == 'backside':
                b.notes.append('via to the backside ground (%s) ignored' % region)
                continue
            last_cut = b.cut(_via_name(region, defines), [a], [c], **fields)
            last_conductor = None
            continue
        if key in ('emxmask', 'geometry', 'capacitor', 'resistor'):
            b.notes.append('statement "%s" ignored' % key)
            continue
    if b.substrate is None:
        b.substrate = {'zTopUm': 0.0}
        b.assumed.append('no conductive bottom layer: substrate top placed at the bottom of the stack')
    _merge_shared_cuts(b)
    return b


def _primary(fields):
    """The stream layer a (possibly derived) region is drawn on: the first L#T# of its expression."""
    gds = fields.get('gds')
    if isinstance(gds, list):
        return gds[0] if gds else None
    return gds


def _merge_shared_cuts(b):
    """Cuts drawn on one stream layer but split by masks (``cont*poly``, ``cont*diff``) become one cut
    layer with several lower (or upper) endpoints: in a layout they are one drawn layer."""
    groups = {}
    order = []
    for c in b.cuts:
        key = (_primary(c), tuple(sorted(n.lower() for n in c['upper'])))
        if key[0] is None:
            key = (id(c), key[1])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(c)
    merged = []
    for key in order:
        cs = groups[key]
        head = cs[0]
        if len(cs) > 1:
            lows = []
            for c in cs:
                lows.extend(n for n in c['lower'] if n not in lows)
            head['lower'] = lows
            head['name'] = head['name'] if head['name'] and '*' not in head['name'] else 'L%s_D%s' % tuple(
                key[0].split('/'))
            vals = sorted(set(c.get('resistancePerCutOhm') for c in cs if c.get('resistancePerCutOhm')))
            head['notes'].append('%d via statements on stream layer %s merged into one cut layer (endpoints %s)'
                                 % (len(cs), key[0], ', '.join(lows)))
            if len(vals) > 1:
                head['notes'].append('per-cut R differs by endpoint (%s ohm); the first (%s) is used'
                                     % (', '.join('%g' % v for v in vals), head.get('resistancePerCutOhm')))
            head['gds'] = key[0]
        elif isinstance(head.get('gds'), list):
            head['gds'] = _primary(head)
            head['notes'].append('derived region; stream layer %s taken as the drawn cut layer' % head['gds'])
        merged.append(head)
    b.cuts = merged
    for c in b.conductors:
        expr = c.get('gdsExpression') or ''
        # "A - B": the region of B is removed from this conductor (a gate removing diffusion)
        cut = re.findall(r'-\s*\(*\s*L(\d+)T(\d+)', expr)
        if cut:
            c['cutByGds'] = ['%s/%s' % t for t in cut]
            c['notes'].append('stream layer(s) %s removed from it in the source: used as cutBy'
                              % ', '.join(c['cutByGds']))
        if isinstance(c.get('gds'), list):
            c['gds'] = _primary(c)
            c['notes'].append('derived region (%s); stream layer %s taken as the drawn layer'
                              % (c.get('gdsExpression'), c['gds']))
    # Conductors drawn on the same stream layer at the same height (implant-split diffusion,
    # for example) are one drawn layer in a layout: keep the first, note the others.
    keep, gone = [], {}
    for c in b.conductors:
        twin = next((k for k in keep if k.get('gds') and k.get('gds') == c.get('gds')
                     and abs((k['zb'] or 0) - (c['zb'] or 0)) < 1e-6 and abs((k['zt'] or 0) - (c['zt'] or 0)) < 1e-6),
                    None)
        if twin is None:
            keep.append(c)
            continue
        gone[c['name']] = twin['name']
        rs_a = twin.get('sheetResistanceOhmSq')
        rs_b = c.get('sheetResistanceOhmSq')
        twin['notes'].append('also stands for %s (%s, same stream layer %s and height)%s'
                             % (c['name'], c.get('gdsExpression') or '', c['gds'],
                                '; its sheet resistance %g ohm/sq differs, %g used' % (rs_b, rs_a)
                                if rs_a and rs_b and rs_a != rs_b else ''))
    b.conductors = keep
    for c in b.cuts:
        for side in ('lower', 'upper'):
            names = []
            for n in c[side]:
                n = gone.get(n, n)
                if n not in names:
                    names.append(n)
            c[side] = names


def _via_name(region, defines):
    m = re.match(r'^\s*(?:count\()?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?\s*$', region)
    if m and not _LAYER_TOKEN.match(m.group(1)):
        return m.group(1)
    toks = _LAYER_TOKEN.findall(region)
    if len(toks) == 1 and re.match(r'^\s*(?:count\()?\s*L\d+T\d+\s*\)?\s*$', region, re.I):
        return 'L%s_D%s' % toks[0]
    return ''


def _gds(fields, region, defines):
    region = region.strip()
    m = re.match(r'^\s*(?:count\()?\s*([A-Za-z_][A-Za-z0-9_]*)\s*\)?\s*$', region)
    expr = region
    if m and m.group(1).lower() in defines:
        expr = defines[m.group(1).lower()]
    full = _expand(expr, defines)
    toks = _LAYER_TOKEN.findall(full)
    bare = re.match(r'^\s*\(*\s*(?:count\()?\s*\(*\s*L(\d+)T(\d+)\s*\)*\s*$', full, re.I)
    if bare:
        fields['gds'] = '%s/%s' % (bare.group(1), bare.group(2))
    elif toks:
        fields['gdsExpression'] = full
        fields['gds'] = ['%s/%s' % t for t in toks]


def _finish_multi_via(b, mv, defines):
    m = re.match(r'via\s+(\S+)\s+(\S+)\s*\{(.*)\}\s*(.*)$', mv['text'], re.I | re.S)
    if not m:
        b.notes.append('could not read multi-size via statement')
        return
    a, c, body, region = m.group(1), m.group(2), m.group(3), m.group(4)
    entries = re.findall(r'([0-9.eE+-]+)\s*=>\s*([0-9.eE+-]+)\s*ohms?/via', body)
    fields = {}
    if entries:
        size, r = float(entries[0][0]), float(entries[0][1])
        fields['resistancePerCutOhm'] = r
        fields['cutSizeUm'] = [size, size]
    cut = b.cut(_via_name(region, defines), [a], [c], **fields)
    if len(entries) > 1:
        cut['notes'].append('multi-size via: first size (%s um) used of %d' % (entries[0][0], len(entries)))
    _gds(cut, region, defines)
