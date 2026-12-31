"""Synopsys ITF (interconnect technology format) reader.

Implemented subset:

* ``TECHNOLOGY = name``, ``BACKGROUND_ER = eps``;
* ``DIELECTRIC name { THICKNESS=t ER=eps [MEASURED_FROM=...] [SW_T=.. TW_T=..] }``;
* ``CONDUCTOR name { THICKNESS=t [RPSQ=ohm/sq] [RHO=ohm*um] [WMIN=..] [SMIN=..]
  [RHO_VS_WIDTH_AND_SPACING { WIDTH {..} SPACING {..} VALUES {..} }]
  [RPSQ_VS_WIDTH_AND_SPACING {...}] [CRT1=.. CRT2=..] }``;
* ``VIA name { FROM=a TO=b [RPV=ohm] [AREA=um^2] [RHO=ohm*um] }``.

Layers are listed from the top of the stack down. Only dielectric thicknesses add up; a
conductor is embedded in the dielectric listed directly above it, with its bottom on the top
of the layer listed below it (the usual ITF convention). Conformal dielectrics
(``SW_T`` / ``TW_T`` / ``MEASURED_FROM``) are approximated as planar slabs and reported.
The substrate (``FROM=SUBSTRATE``) is z = 0 at the bottom of the lowest dielectric.
"""
from __future__ import division

import re

from .stack import StackBuilder, guess_conductor_kind, parse_float


def _blocks(text):
    """Yield (keyword, name, body) for KEYWORD name { ... } with nested braces."""
    i = 0
    n = len(text)
    pat = re.compile(r'\b(DIELECTRIC|CONDUCTOR|VIA)\s+([A-Za-z0-9_.$\-]+)\s*\{', re.I)
    while True:
        m = pat.search(text, i)
        if not m:
            return
        depth, j = 1, m.end()
        while j < n and depth:
            if text[j] == '{':
                depth += 1
            elif text[j] == '}':
                depth -= 1
            j += 1
        yield m.group(1).upper(), m.group(2), text[m.end():j - 1]
        i = j


def _attrs(body):
    flat = re.sub(r'\b[A-Z_]+_VS_[A-Z_]+\s*\{(?:[^{}]|\{[^{}]*\})*\}', ' ', body, flags=re.I)
    return dict((k.upper(), v) for k, v in re.findall(r'([A-Za-z_0-9]+)\s*=\s*([^\s{}]+)', flat))


def _table(body, key):
    m = re.search(key + r'\s*\{((?:[^{}]|\{[^{}]*\})*)\}', body, re.I)
    if not m:
        return None
    inner = m.group(1)

    def arr(label):
        mm = re.search(label + r'\s*\{([^}]*)\}', inner, re.I)
        return [parse_float(v) for v in mm.group(1).replace(',', ' ').split()] if mm else None
    return arr('WIDTH'), arr('SPACING'), arr('VALUES')


def parse_itf(text, source_name='', options=None):
    options = dict(options or {})
    b = StackBuilder('itf', source_name)
    text = re.sub(r'\$[^\n]*', '', text)          # '$' starts a comment in ITF
    m = re.search(r'\bTECHNOLOGY\s*=\s*(\S+)', text, re.I)
    if m:
        b.name = m.group(1)
    m = re.search(r'\bBACKGROUND_ER\s*=\s*([0-9.eE+-]+)', text, re.I)
    if m:
        b.default_eps = parse_float(m.group(1))
    items = list(_blocks(text))
    stack = [(k, n, body) for k, n, body in items if k in ('DIELECTRIC', 'CONDUCTOR')]
    # z from the bottom: walk the top-down list backwards
    z = 0.0
    conformal = []
    placed = []
    for kind, name, body in reversed(stack):
        a = _attrs(body)
        t = parse_float(a.get('THICKNESS'))
        if kind == 'DIELECTRIC':
            eps = parse_float(a.get('ER'))
            if t is None or eps is None:
                b.notes.append('dielectric %s without THICKNESS/ER skipped' % name)
                continue
            if any(k in a for k in ('SW_T', 'TW_T', 'MEASURED_FROM')):
                conformal.append(name)
            b.dielectric(z, z + t, eps, name)
            z += t
            continue
        c = b.conductor(name, z, z + (t or 0.0), guess_conductor_kind(name), kindInferred=True)
        if t is None:
            c['zb'] = c['zt'] = None
            c['notes'].append('no THICKNESS')
        rpsq = parse_float(a.get('RPSQ'))
        rho = parse_float(a.get('RHO'))
        if rpsq:
            c['sheetResistanceOhmSq'] = rpsq
        if rho:
            c['conductivitySPerM'] = 1e6 / rho
        for key, field in (('WMIN', 'minWidthUm'), ('SMIN', 'minSpacingUm'), ('CRT1', 'tc1'), ('CRT2', 'tc2')):
            if parse_float(a.get(key)) is not None:
                c[field] = parse_float(a[key])
        tb = _table(body, 'RHO_VS_WIDTH_AND_SPACING')
        scale = 1.0
        if tb is None and t:
            tb = _table(body, 'RPSQ_VS_WIDTH_AND_SPACING')
            scale = t   # ohm/sq * t = ohm*um
        if tb and tb[0] and tb[1] and tb[2] and len(tb[2]) == len(tb[0]) * len(tb[1]):
            ws, ss, vals = tb
            col = len(ss) - 1
            if options.get('rhoSpacingUm') is not None:
                col = min(range(len(ss)), key=lambda j: abs(ss[j] - float(options['rhoSpacingUm'])))
            c['rhoVsWidth'] = [[ws[i], vals[i * len(ss) + col] * scale] for i in range(len(ws))]
            c['rhoVsWidthSpacing'] = {'widthsUm': list(ws), 'spacingsUm': list(ss), 'values': [v * scale for v in vals]}
            c['notes'].append('rho(width) table taken at spacing %g um' % ss[col])
        placed.append(c)
    if conformal:
        b.assumed.append('conformal dielectric(s) approximated as planar slabs: %s' % ', '.join(conformal))
    b.substrate = {'zTopUm': 0.0}
    b.assumed.append('substrate: top of silicon at the bottom of the lowest ITF dielectric; permittivity and '
                     'resistivity not in the file')
    for kind, name, body in items:
        if kind != 'VIA':
            continue
        a = _attrs(body)
        lo, up = a.get('FROM'), a.get('TO')
        if not lo or not up:
            b.notes.append('via %s without FROM/TO skipped' % name)
            continue
        fields = {}
        rpv = parse_float(a.get('RPV'))
        area = parse_float(a.get('AREA'))
        rho = parse_float(a.get('RHO'))
        if rpv:
            fields['resistancePerCutOhm'] = rpv
        if area and area > 0:
            side = area ** 0.5
            fields['cutSizeUm'] = [round(side, 6), round(side, 6)]
        if rho and not rpv:
            fields['conductivitySPerM'] = 1e6 / rho
        if lo.upper() == 'SUBSTRATE':
            sub = b.find(lo) or next((c for c in b.conductors if c['kind'] == 'diffusion'), None)
            if sub is None:
                sub = b.conductor('SUBSTRATE_DIFF', 0.0, 0.05, 'diffusion')
                sub['notes'].append('stands for FROM=SUBSTRATE contacts; z and sheet resistance assumed')
                b.assumed.append('FROM=SUBSTRATE contact: a 0.05 um diffusion sheet at the substrate top assumed')
            lo = sub['name']
        b.cut(name, [lo], [up], **fields)
    return b
