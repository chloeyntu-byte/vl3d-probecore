"""Calibre xRC rule file reader (plain-text parts only).

What is read:

* the process-profile table that calibration tools write into the header comments
  (``// Profile = field`` followed by ``--- z ---`` lines and ``| name TYPE thickness diel ...``
  rows; ``B`` base, ``D`` dielectric, ``C`` conductor, ``V`` via with its two endpoint
  layers). The ``field`` profile is used unless ``options['profile']`` names another;
* ``RESISTANCE SHEET <layer> [value ...]`` (ohm/sq);
* ``RESISTANCE CONNECTION <layer> <layer> [value ...]``: read as an area-specific contact
  resistance in ohm*um^2 (per-cut R = value / cut area; the cut size comes from the profile
  table, the layout, or stays unknown and is reported);
* ``PEX TABLE STEPWISE NOM_RSH_<layer>`` / ``RSH_<layer>`` (ohm/sq), ``NOM_RHO_<layer>``
  (ohm*um), ``NOM_THICKNESS_<layer>`` (um) and ``PEX TABLE PIECEWISE RHO_<layer>``
  (rho vs width and spacing, ohm*um): the width table is taken at one spacing column
  (``options['rhoSpacingUm']``, default: the widest tabulated spacing, i.e. an isolated wire);
* ``PEX TABLE PIECEWISE DELTA_<layer>`` (actual minus drawn width vs width and spacing, um);
* ``PEX TABLE FUNCTION THICKNESS_<layer>`` (thickness from the width and the density of the metal around): tabulated relative to
  the nominal thickness over width and spacing, with the density of evenly spaced lines, ``width / (width + spacing)``.

A profile over field oxide has no diffusion in it. Its height follows from a profile over active silicon (``active``)
with the same metals: those start as much lower there as the silicon surface is higher.

Encrypted sections (``#DECRYPT`` ... ``#ENDCRYPT``) cannot be read and are counted in the
notes. Capacitance tables are not used (RCprobe computes capacitance from the stack).
"""
from __future__ import division

import re

from .deckfunction import DeckFunction
from .stack import StackBuilder, guess_conductor_kind, norm_name, parse_float

_Z_LINE = re.compile(r'^//\s*---\s*([-+0-9.eE]+)\s*-*\s*$')
_ROW = re.compile(r'^//\s*\|\s*(?:([-+0-9.eE]+)\s+)?([A-Za-z_]\S*)\s+([BDCV])\s+([-+0-9.eE]+)(.*)$')


def _profiles(lines):
    """{profile name: [(kind, name, zb, zt, eps, extra tokens)]} from the header comments."""
    out = {}
    order = []
    current = None
    last_z = None
    pending = None
    for line in lines:
        if not line.startswith('//'):
            if current is not None and line.strip() and not line.startswith('//'):
                # the header ends at the first non-comment statement
                if pending is None and out.get(current):
                    current = None
            continue
        m = re.match(r'^//\s*Profile\s*=\s*(\S+)', line)
        if m:
            current = m.group(1)
            out[current] = []
            order.append(current)
            last_z, pending = None, None
            continue
        if current is None:
            continue
        mz = _Z_LINE.match(line)
        if mz:
            z = parse_float(mz.group(1))
            if pending is not None and z is not None:
                kind, name, top, thick, rest = pending
                out[current].append((kind, name, z, top, thick, rest))
                pending = None
            last_z = z
            continue
        mr = _ROW.match(line)
        if mr and last_z is not None:
            base = parse_float(mr.group(1)) if mr.group(1) else None
            thick = parse_float(mr.group(4))
            rest = mr.group(5).split()
            if base is not None:
                # non-planar (conformal) dielectric measured from ``base``: planar slab approximation
                if thick and thick > 0 and mr.group(3) == 'D':
                    out[current].append(('D', mr.group(2), base, base + thick, thick, rest + ['conformal']))
                pending = None
                continue
            pending = (mr.group(3), mr.group(2), last_z, thick, rest)
    return out, order


def _tables(text):
    """PEX TABLE <kind> <name> [ ... ] blocks -> [(name, {'kind', 'widths', 'spacings', 'values'})]."""
    out = []
    for m in re.finditer(r'PEX\s+TABLE\s+(STEPWISE|PIECEWISE|FUNCTION)\s+(\S+)\s*\[(.*?)\]', text, re.S):
        kind, name, body = m.group(1).upper(), m.group(2), m.group(3)
        body = re.sub(r'//[^\n]*', '', body)

        def arr(label):
            mm = re.search(label + r'\(\d+\)\s*=\s*\{([^}]*)\}', body)
            if not mm:
                return None
            vals = [parse_float(v) for v in mm.group(1).split()]
            return [v for v in vals if v is not None]
        out.append((name, {'kind': kind, 'widths': arr('WIDTHS'), 'spacings': arr('SPACINGS'),
                           'values': arr('VALUE')}))
    return out


def _thickness_functions(text):
    """``{layer: (function, nominal)}`` of the thickness functions that can be read."""
    out = {}
    for m in re.finditer(r'PEX\s+TABLE\s+FUNCTION\s+THICKNESS_(\w+)\s*\[(.*?)\]', text, re.S):
        body = re.sub(r'//[^\n]*', '', m.group(2))
        at = re.search(r'PROPERTY\s+T\b', body)
        if not at or m.group(1).lower() in out:
            continue
        deep, end = 0, at.end()                                    # to the brace that closes the one the property is in
        while end < len(body) and deep >= 0:
            deep += {'{': 1, '}': -1}.get(body[end], 0)
            end += 1
        try:
            function = DeckFunction(body[at.end():end - 1])
            nominal = function(width=1.0, density=0.5)['TNOM']
        except (ValueError, KeyError, ZeroDivisionError, OverflowError):
            continue
        out[m.group(1).lower()] = function, nominal
    return out


def parse_calibre(text, source_name='', options=None):
    options = dict(options or {})
    b = StackBuilder('calibre', source_name)
    lines = text.splitlines()
    encrypted = text.count('#ENDCRYPT')
    if encrypted:
        b.notes.append('%d encrypted rule block(s) skipped (cannot be read; capacitance tables are not needed)'
                       % encrypted)
    m = re.search(r'Technology name:\s*(\S+)', text)
    if m:
        b.name = m.group(1)
    profiles, order = _profiles(lines)
    want = options.get('profile') or ('field' if 'field' in profiles else (order[0] if order else None))
    rows = profiles.get(want) or []
    if order:
        b.notes.append('stack from header profile "%s" (available: %s)' % (want, ', '.join(order)))
    else:
        b.assumed.append('no profile table in the header comments: no z / dielectric data in this file')
    conductors = {}
    conformal = []
    for kind, name, zb, zt, thick, rest in rows:
        if kind == 'B':
            b.substrate = {'zTopUm': zt, 'epsilonR': None}
            continue
        if kind == 'D':
            eps = parse_float(rest[0]) if rest else None
            if zt > zb and eps:
                b.dielectric(zb, zt, eps, name)
                if 'conformal' in rest:
                    conformal.append(name)
            continue
        if kind == 'C':
            c = b.conductor(name, zb, zt, guess_conductor_kind(name), kindInferred=True)
            nums = [parse_float(t) for t in rest]
            nums = [v for v in nums if v is not None]
            if len(nums) >= 2:
                c['minWidthUm'], c['minSpacingUm'] = nums[0], nums[1]
            conductors[name.lower()] = c
            continue
        if kind == 'V':
            words = [t for t in rest if parse_float(t) is None]
            nums = [parse_float(t) for t in rest if parse_float(t) is not None]
            ends = [w for w in words if w.lower() in conductors or any(r[1].lower() == w.lower() and r[0] == 'C'
                                                                       for r in rows)]
            if len(ends) >= 2:
                cut = b.cut(name, [ends[0]], [ends[1]], zb=zb, zt=zt)
                if nums and nums[0] > 0:
                    cut['cutSizeUm'] = [nums[0], nums[0]]
                    cut['notes'].append('cut size = the profile row width (min width of the via layer)')
    if conformal:
        b.assumed.append('conformal (non-planar) dielectric(s) approximated as planar slabs of their nominal '
                         'thickness: %s' % ', '.join(conformal))
    if b.substrate is None:
        b.substrate = {'zTopUm': 0.0}
        if rows:
            b.assumed.append('no base layer in the profile: substrate top at z = 0')
    b.substrate['epsilonR'] = None
    tables = _tables(text)
    rho_spacing = options.get('rhoSpacingUm')
    for line in lines:
        s = line.strip()
        ms = re.match(r'^RESISTANCE\s+SHEET\s+(\S+)\s*\[\s*([-+0-9.eE]+)', s, re.I)
        if ms:
            c = _conductor(b, conductors, ms.group(1))
            c['sheetResistanceOhmSq'] = parse_float(ms.group(2))
            continue
        mc = re.match(r'^RESISTANCE\s+CONNECTION\s+(\S+)\s+(\S+)\s*\[\s*([-+0-9.eE]+)', s, re.I)
        if mc:
            a, c2, val = mc.group(1), mc.group(2), parse_float(mc.group(3))
            ca, cb = _conductor(b, conductors, a), _conductor(b, conductors, c2)
            lower, upper = (cb, ca)
            if ca['zb'] is not None and cb['zb'] is not None and ca['zb'] < cb['zb']:
                lower, upper = ca, cb
            existing = next((k for k in b.cuts if [n.lower() for n in k['lower']] == [lower['name'].lower()]
                             and [n.lower() for n in k['upper']] == [upper['name'].lower()]), None)
            if existing is None:
                existing = b.cut('', [lower['name']], [upper['name']])
            existing['resistanceAreaOhmUm2'] = val
            existing['notes'].append('RESISTANCE CONNECTION value read as ohm*um^2 (per-cut R = value / cut area)')
    for name, tb in tables:
        m = re.match(r'^(NOM_RSH|RSH|NOM_RHO|NOM_THICKNESS|RHO|DELTA)_(.+)$', name)
        if not m or not tb['values']:
            continue
        what, lname = m.group(1), m.group(2)
        if '__' in lname:
            continue
        c = conductors.get(lname.lower())
        if c is None:
            if what in ('NOM_RSH', 'RSH', 'NOM_RHO', 'RHO'):
                c = _conductor(b, conductors, lname)
            else:
                continue
        if what in ('NOM_RSH', 'RSH') and tb['kind'] == 'STEPWISE':
            c.setdefault('sheetResistanceOhmSq', tb['values'][0])
        elif what == 'NOM_RHO' and tb['kind'] == 'STEPWISE':
            rho = tb['values'][0]
            if rho > 0:
                c['conductivitySPerM'] = 1e6 / rho
        elif what == 'NOM_THICKNESS' and tb['kind'] == 'STEPWISE' and c['zb'] is not None:
            t = tb['values'][0]
            if c['zt'] is not None and abs((c['zt'] - c['zb']) - t) > 0.02 * max(t, 1e-3):
                c['notes'].append('nominal thickness table %.4g um differs from the profile %.4g um'
                                  % (t, c['zt'] - c['zb']))
        elif what == 'RHO' and tb['kind'] == 'PIECEWISE' and tb['widths'] and tb['spacings']:
            ws, ss, vals = tb['widths'], tb['spacings'], tb['values']
            if len(vals) != len(ws) * len(ss):
                continue
            col = len(ss) - 1
            if rho_spacing is not None:
                col = min(range(len(ss)), key=lambda j: abs(ss[j] - float(rho_spacing)))
            c['rhoVsWidth'] = [[ws[i], vals[i * len(ss) + col]] for i in range(len(ws))]
            c['rhoVsWidthSpacing'] = {'widthsUm': ws, 'spacingsUm': ss, 'values': vals}
            c['notes'].append('rho(width) table taken at spacing %g um (of %s)'
                              % (ss[col], ' '.join('%g' % v for v in ss)))
        elif what == 'DELTA' and tb['kind'] == 'PIECEWISE' and tb['widths'] and tb['spacings']:
            if len(tb['values']) == len(tb['widths']) * len(tb['spacings']) and any(tb['values']):
                c['widthBiasUm'] = {'widthsUm': tb['widths'], 'spacingsUm': tb['spacings'], 'values': tb['values']}
    for lname, (function, nominal) in _thickness_functions(text).items():
        c = conductors.get(lname)
        grid = (c or {}).get('rhoVsWidthSpacing') or (c or {}).get('widthBiasUm')
        if not grid or not nominal > 0:
            continue
        try:
            values = [function(width=w, density=w / (w + s))['T'] / nominal for w in grid['widthsUm'] for s in grid['spacingsUm']]
        except (KeyError, ZeroDivisionError, OverflowError):
            continue
        if all(0.5 < v < 2.0 for v in values):
            c['thicknessVsWidthSpacing'] = {'widthsUm': list(grid['widthsUm']), 'spacingsUm': list(grid['spacingsUm']), 'values': values}
    _silicon_surface(b, conductors, rows, profiles.get('active') or [])
    for c in b.conductors:
        if c.get('rhoVsWidth') and c.get('conductivitySPerM') is None:
            c['conductivitySPerM'] = 1e6 / c['rhoVsWidth'][-1][1]
    return b


def _silicon_surface(b, conductors, rows, active):
    """Heights of the diffusions the chosen profile does not have."""
    there = dict((r[1].lower(), r[2]) for r in active if r[0] == 'C')
    steps = [r[2] - there[r[1].lower()] for r in rows if r[0] == 'C' and guess_conductor_kind(r[1]) == 'metal' and r[1].lower() in there]
    if not steps or min(steps) <= 1e-6 or max(steps) - min(steps) > 1e-3:
        return
    base = float(b.substrate.get('zTopUm') or 0.0)
    for c in conductors.values():
        if c['zb'] is None and c.get('kind') == 'diffusion':
            c['zb'], c['zt'] = base, base + steps[0]
            c['notes'].append('surface of the active silicon from the profile "active"')


def _conductor(b, conductors, name):
    c = conductors.get(name.lower())
    if c is None:
        c = b.find(name)
    if c is None:
        c = b.conductor(name, None, None, guess_conductor_kind(name), kindInferred=True)
        c['notes'].append('not in the profile table: no z in this file')
    conductors[name.lower()] = c
    return c
