"""Cadence ICT (techgen input) reader.

Implemented subset::

    process "name" { background_dielectric_constant 1.0 ... }
    dielectric "IMD1" { dielectric_constant 3.9  height 0.8  thickness 0.4 }
    conductor "M1"    { height 0.8  thickness 0.3  resistivity 0.022
                        min_width 0.2  min_spacing 0.2  temp_tc1 3e-3 }
    via "V1"          { bottom_layer "M1"  top_layer "M2"  contact_resistance 2.0  area 0.04 }

* ``height`` is the bottom z of the layer above the substrate. When it is missing for some
  layers, all layers are stacked in file order instead, bottom-up unless the via
  declarations show the file lists the stack from the top (reported).
* ``resistivity`` is read as ohm*um (options ``ictResistivity='sheet'`` reads it as
  ohm/sq); ``sheet_resistance`` is always ohm/sq. The interpretation is listed under
  ``assumed``.
* ``contact_resistance`` is ohm per cut; ``area`` (um^2) gives a square cut size.
"""
from __future__ import division

import re

from .stack import StackBuilder, guess_conductor_kind, parse_float


def _blocks(text):
    pat = re.compile(r'\b(process|dielectric|conductor|via|technology)\s+"([^"]*)"\s*\{', re.I)
    i = 0
    while True:
        m = pat.search(text, i)
        if not m:
            return
        depth, j = 1, m.end()
        while j < len(text) and depth:
            if text[j] == '{':
                depth += 1
            elif text[j] == '}':
                depth -= 1
            j += 1
        yield m.group(1).lower(), m.group(2), text[m.end():j - 1]
        i = j


def _attrs(body):
    out = {}
    flat = re.sub(r'\{[^{}]*\}', ' ', body)
    for key, value in re.findall(r'([A-Za-z_][A-Za-z_0-9]*)\s+("[^"]*"|[^\s;{}"]+)', flat):
        out.setdefault(key.lower(), value.strip('"'))
    return out


def parse_ict(text, source_name='', options=None):
    options = dict(options or {})
    b = StackBuilder('ict', source_name)
    text = re.sub(r'(#|//)[^\n]*', '', text)
    rho_mode = str(options.get('ictResistivity') or 'ohm-um').lower()
    items = list(_blocks(text))
    stack = []
    vias = []
    for kind, name, body in items:
        a = _attrs(body)
        if kind == 'process':
            b.name = b.name or name
            if parse_float(a.get('background_dielectric_constant')):
                b.default_eps = parse_float(a['background_dielectric_constant'])
        elif kind == 'technology':
            b.name = name
        elif kind in ('dielectric', 'conductor'):
            stack.append((kind, name, a))
        elif kind == 'via':
            vias.append((name, a))
    explicit = all(parse_float(a.get('height')) is not None for _, _, a in stack)
    if not explicit:
        order = [n.upper() for _, n, _ in stack]
        top_first = False
        for name, a in vias:
            lo, up = (a.get('bottom_layer') or '').upper(), (a.get('top_layer') or '').upper()
            if lo in order and up in order:
                top_first = order.index(up) < order.index(lo)
                break
        seq = list(reversed(stack)) if top_first else stack
        b.assumed.append('no explicit heights: layers stacked in file order (%s first)'
                         % ('top' if top_first else 'bottom'))
        z = 0.0
        placed = []
        for kind, name, a in seq:
            t = parse_float(a.get('thickness')) or 0.0
            if kind == 'dielectric':
                placed.append((kind, name, a, z, z + t))
                z += t
            else:
                # a conductor sits on the layer below it, embedded in the next dielectric
                placed.append((kind, name, a, z, z + t))
    else:
        placed = []
        for kind, name, a in stack:
            h = parse_float(a.get('height'))
            t = parse_float(a.get('thickness')) or 0.0
            placed.append((kind, name, a, h, h + t))
    for kind, name, a, zb, zt in placed:
        if kind == 'dielectric':
            eps = parse_float(a.get('dielectric_constant'))
            if eps and zt > zb:
                b.dielectric(zb, zt, eps, name)
            continue
        c = b.conductor(name, zb, zt, guess_conductor_kind(name), kindInferred=True)
        rho = parse_float(a.get('resistivity'))
        rs = parse_float(a.get('sheet_resistance'))
        if rs:
            c['sheetResistanceOhmSq'] = rs
        elif rho:
            if rho_mode.startswith('sheet') or rho_mode in ('ohm/sq', 'ohm-sq'):
                c['sheetResistanceOhmSq'] = rho
            else:
                c['conductivitySPerM'] = 1e6 / rho
        for key, field in (('min_width', 'minWidthUm'), ('min_spacing', 'minSpacingUm'),
                           ('temp_tc1', 'tc1'), ('temp_tc2', 'tc2')):
            if parse_float(a.get(key)) is not None:
                c[field] = parse_float(a[key])
    if any(parse_float(a.get('resistivity')) for _, _, a in stack):
        b.assumed.append('ICT conductor "resistivity" read as %s'
                         % ('ohm/sq' if rho_mode.startswith('sheet') or rho_mode in ('ohm/sq', 'ohm-sq')
                            else 'ohm*um (bulk; use ictResistivity=sheet if your file gives ohm/sq)'))
    b.substrate = {'zTopUm': 0.0}
    b.assumed.append('substrate: z = 0 is the top of silicon; permittivity and resistivity not in the file')
    for name, a in vias:
        lo, up = a.get('bottom_layer'), a.get('top_layer')
        if not lo or not up:
            b.notes.append('via %s without bottom_layer/top_layer skipped' % name)
            continue
        fields = {}
        r = parse_float(a.get('contact_resistance'))
        area = parse_float(a.get('area'))
        if r:
            fields['resistancePerCutOhm'] = r
        if area and area > 0:
            fields['cutSizeUm'] = [round(area ** 0.5, 6)] * 2
        b.cut(name, [lo], [up], **fields)
    return b
