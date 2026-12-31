"""Format-neutral process stack builder shared by every importer.

An importer feeds conductors, cuts and dielectric slabs (bottom-up z in micrometres,
substrate top at z = 0 after :meth:`StackBuilder.finish`) and the builder produces a
``rcprobe.tech.v1`` dictionary. Everything the importer had to assume is recorded in
``assumed`` (global) or in the layer's ``assumed`` / ``notes`` lists so that results
computed from the file can repeat it.

Nothing here knows any particular process: layer kinds come from the source format,
from generic name tokens (``poly``, ``diff``...) or from position in the stack, and every
inference is labelled as such.
"""
from __future__ import division

import math
import re

TECH_SCHEMA = 'rcprobe.tech.v1'

# Generic name tokens (not process data): used only when the source format does not
# say what a conductor is. The result is always marked as inferred.
_POLY_TOKENS = ('POLY', 'PO', 'GATE', 'GT', 'GC')
_DIFF_TOKENS = ('DIFF', 'OD', 'ACTIVE', 'AA', 'RX', 'SUB', 'PSUB', 'NSUB', 'TAP', 'NPLUS', 'PPLUS',
                'NDIFF', 'PDIFF', 'TNDIFF', 'TPDIFF', 'NWELL', 'PWELL')


def norm_name(name):
    """Canonical comparison key for layer names of different files ("metal1" ~ "M1")."""
    key = re.sub(r'[^A-Z0-9]', '', str(name or '').upper())
    m = re.match(r'^(?:METAL|MET|MTL|ME|M)(\d+)$', key)
    if m:
        return 'M%d' % int(m.group(1))
    m = re.match(r'^(?:VIA|VI|V)(\d+)$', key)
    if m:
        return 'V%d' % int(m.group(1))
    return key


def guess_conductor_kind(name):
    """'poly' | 'diffusion' | 'metal' from generic tokens in the name (an inference)."""
    key = re.sub(r'[^A-Z0-9]', ' ', str(name or '').upper()).split()
    flat = ''.join(key)
    for tok in key + [flat]:
        if tok in _POLY_TOKENS or tok.startswith('POLY'):
            return 'poly'
        if tok in _DIFF_TOKENS or 'DIFF' in tok:
            return 'diffusion'
    return 'metal'


def _r(v, nd=6):
    if v is None:
        return None
    return float('%.*g' % (nd + 3, v))


class StackBuilder(object):
    def __init__(self, fmt, source_name=''):
        self.fmt = fmt
        self.source = source_name
        self.name = ''
        self.conductors = []   # dicts with name, kind, zb, zt, ...
        self.cuts = []
        self.dielectrics = []  # (zb, zt, eps, name)
        self.substrate = None  # {'zTopUm', 'epsilonR', 'resistivityOhmCm'}
        self.assumed = []
        self.notes = []
        self.default_eps = None
        self.text_layers = {}

    # ------------------------------------------------------------------ input
    def conductor(self, name, zb, zt, kind=None, **fields):
        entry = {'name': str(name), 'zb': zb, 'zt': zt, 'kind': kind, 'assumed': [], 'notes': []}
        entry.update(fields)
        self.conductors.append(entry)
        return entry

    def cut(self, name, lower, upper, **fields):
        entry = {'name': str(name) if name else '', 'lower': list(lower or []), 'upper': list(upper or []),
                 'assumed': [], 'notes': []}
        entry.update(fields)
        self.cuts.append(entry)
        return entry

    def dielectric(self, zb, zt, eps, name=''):
        if zb is None or zt is None or eps is None or zt <= zb or eps <= 0:
            return
        self.dielectrics.append((float(zb), float(zt), float(eps), str(name or '')))

    def find(self, name):
        key = norm_name(name)
        for c in self.conductors:
            if norm_name(c['name']) == key or c['name'].upper() == str(name).upper():
                return c
        return None

    # ------------------------------------------------------------------ output
    def finish(self, shift_to_substrate=True):
        notes, assumed = list(self.notes), list(self.assumed)
        shift = 0.0
        if shift_to_substrate and self.substrate and self.substrate.get('zTopUm') is not None:
            shift = -float(self.substrate['zTopUm'])
        sub_top = 0.0 if shift_to_substrate else float((self.substrate or {}).get('zTopUm') or 0.0)
        layers = []
        for c in self.conductors:
            zb = None if c['zb'] is None else c['zb'] + shift
            zt = None if c['zt'] is None else c['zt'] + shift
            kind = c.get('kind')
            if not kind:
                kind = guess_conductor_kind(c['name'])
                if zb is not None and zb < sub_top + 1e-9 and kind == 'metal':
                    kind = 'diffusion'
                c['kindInferred'] = True
            if zb is not None and zt is not None and zb < sub_top - 1e-9:
                t = zt - zb
                c['notes'].append('lies inside the substrate in the source (z %.4g..%.4g); lifted to start at '
                                  'the substrate top' % (zb, zt))
                zb, zt = sub_top, sub_top + max(t, 1e-3)
            out = {'name': c['name'], 'kind': kind, 'zBottomUm': _r(zb), 'zTopUm': _r(zt)}
            if c.get('kindInferred'):
                out['kindInferred'] = True
            for key in ('conductivitySPerM', 'sheetResistanceOhmSq', 'rhoVsWidth', 'rhoVsWidthSpacing', 'thicknessVsWidthSpacing', 'widthBiasUm', 'gds', 'gdsExpression',
                        'cutBy', 'cutByGds', 'minWidthUm', 'minSpacingUm', 'tc1', 'tc2'):
                if c.get(key) is not None:
                    out[key] = c[key]
            if c['assumed']:
                out['assumed'] = list(c['assumed'])
            if c['notes']:
                out['notes'] = list(c['notes'])
            layers.append(out)
        by_norm = dict((norm_name(l['name']), l) for l in layers)
        by_name = dict((l['name'].upper(), l) for l in layers)

        def resolve(n):
            return by_name.get(str(n).upper()) or by_norm.get(norm_name(n))
        for c in self.cuts:
            lows = [resolve(n) for n in c['lower']]
            ups = [resolve(n) for n in c['upper']]
            missing = [n for n, l in zip(c['lower'] + c['upper'], lows + ups) if l is None]
            lows = [l for l in lows if l]
            ups = [l for l in ups if l]
            kind = c.get('kind')
            if not kind:
                kind = 'contact' if any(l['kind'] in ('poly', 'diffusion') for l in lows) else 'via'
            name = c['name'] or ('%s_%s' % ('+'.join(l['name'] for l in lows) or '?',
                                            '+'.join(l['name'] for l in ups) or '?'))
            out = {'name': name, 'kind': kind,
                   'lowerLayers': [l['name'] for l in lows], 'upperLayers': [l['name'] for l in ups]}
            zb = c.get('zb')
            zt = c.get('zt')
            if zb is not None and zt is not None:
                zb, zt = zb + shift, zt + shift
            elif lows and ups and all(l['zTopUm'] is not None for l in lows) and \
                    all(u['zBottomUm'] is not None for u in ups):
                zb = max(l['zTopUm'] for l in lows)
                zt = min(u['zBottomUm'] for u in ups)
            if zb is not None and zt is not None and zt > zb:
                out['zBottomUm'], out['zTopUm'] = _r(zb), _r(zt)
            for key in ('resistancePerCutOhm', 'resistancePerCutByLowerOhm', 'resistanceAreaOhmUm2', 'conductivitySPerM', 'cutSizeUm', 'gds',
                        'gdsExpression', 'tc1', 'tc2'):
                if c.get(key) is not None:
                    out[key] = c[key]
            if out.get('resistancePerCutOhm') is None and out.get('resistanceAreaOhmUm2') is None:
                sig = c.get('conductivitySPerM')
                cs = c.get('cutSizeUm')
                if sig and cs and zb is not None and zt is not None and zt > zb:
                    # R = rho * h / A with rho in ohm*um
                    out['resistancePerCutOhm'] = _r((1e6 / sig) * (zt - zb) / (cs[0] * cs[1]))
                    c['notes'].append('per-cut R computed from bulk conductivity, cut size and height')
                elif sig and zb is not None and zt is not None and zt > zb:
                    out['resistanceAreaOhmUm2'] = _r((1e6 / sig) * (zt - zb))
                    c['notes'].append('given as bulk conductivity: stored as area-specific resistance '
                                      '(rho * height); per-cut R needs the cut size')
            if missing:
                c['notes'].append('endpoint(s) not defined as conductors: %s' % ', '.join(missing))
            if c['assumed']:
                out['assumed'] = list(c['assumed'])
            if c['notes']:
                out['notes'] = list(c['notes'])
            layers.append(out)
        inferred = [l['name'] for l in layers if l.get('kindInferred')]
        if inferred:
            assumed.append('layer kind inferred from generic name tokens / stack position (confirm, or override '
                           'with a layer-map role): %s' % ', '.join('%s=%s' % (l['name'], l['kind'])
                                                                     for l in layers if l.get('kindInferred')))
        diel = [(a + shift, b + shift, e, n) for a, b, e, n in self.dielectrics]
        diel = _flatten_dielectrics(diel)
        filled = _fill_conductor_gaps(diel, [l for l in layers if l['kind'] in ('metal', 'poly', 'diffusion')])
        if filled:
            assumed.append('dielectric around %d conductor(s) not given; used the permittivity of the slab directly '
                           'above (%s)' % (len(filled), ', '.join(filled)))
        doc = {'schema': TECH_SCHEMA, 'name': self.name or '', 'importedFrom': [{'format': self.fmt,
                                                                                  'file': self.source}],
               'layers': layers,
               'dielectrics': [{'name': n, 'zBottomUm': _r(a), 'zTopUm': _r(b), 'epsilonR': _r(e)}
                               for a, b, e, n in diel]}
        if self.substrate:
            sub = dict(self.substrate)
            sub['zTopUm'] = sub_top
            doc['substrate'] = dict((k, v) for k, v in sub.items() if v is not None)
        if self.default_eps:
            doc['defaultEpsilonR'] = self.default_eps
        if self.text_layers:
            doc['textLayers'] = dict(self.text_layers)
        if assumed:
            doc['assumed'] = assumed
        if notes:
            doc['notes'] = notes
        return doc


def _flatten_dielectrics(diel):
    """Sort; where slabs overlap the later-listed one wins on the overlap (no double counting)."""
    out = []
    for zb, zt, eps, name in diel:
        pieces = []
        for a, b, e, n in out:
            if b <= zb or a >= zt:
                pieces.append((a, b, e, n))
                continue
            if a < zb:
                pieces.append((a, zb, e, n))
            if b > zt:
                pieces.append((zt, b, e, n))
        pieces.append((zb, zt, eps, name))
        out = pieces
    return sorted(out)


def _fill_conductor_gaps(diel, conductors):
    """Fill conductor z ranges no dielectric covers with the slab directly above (else below)."""
    filled = []
    for layer in sorted(conductors, key=lambda l: l['zBottomUm'] or 0):
        zb, zt = layer.get('zBottomUm'), layer.get('zTopUm')
        if zb is None or zt is None:
            continue
        covered = 0.0
        for a, b, e, n in diel:
            covered += max(0.0, min(b, zt) - max(a, zb))
        if covered >= (zt - zb) * 0.999 or not diel:
            continue
        above = [d for d in diel if d[0] >= zt - 1e-9]
        below = [d for d in diel if d[1] <= zb + 1e-9]
        ref = min(above, key=lambda d: d[0]) if above else (max(below, key=lambda d: d[1]) if below else None)
        if ref is None:
            continue
        gaps = []
        z = zb
        for a, b, e, n in sorted(diel):
            if b <= z or a >= zt:
                continue
            if a > z:
                gaps.append((z, a))
            z = max(z, b)
        if z < zt:
            gaps.append((z, zt))
        for a, b in gaps:
            if b - a > 1e-9:
                diel.append((a, b, ref[2], 'fill:%s' % layer['name']))
        filled.append(layer['name'])
    diel.sort()
    return filled


def parse_float(text):
    try:
        v = float(text)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None
