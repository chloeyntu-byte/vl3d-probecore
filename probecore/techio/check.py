"""``probecore tech check``: completeness and plausibility of a technology description.

Missing data never stops the check; each finding says what the engine will assume instead.
Levels: ``error`` (the value is very likely wrong and results will be meaningless for that
layer), ``warning`` (suspicious or missing; a stated assumption is used), ``info``.
"""
from __future__ import division

import collections
import re

from ..tech import CONDUCTOR_KINDS, CUT_KINDS, DEFAULTS, gds_key, load_tech
from .stack import norm_name

# Plausibility windows (generic orders of magnitude for integrated-circuit stacks, not process data)
METAL_RS = (1e-3, 2.0)           # ohm/sq
POLY_DIFF_RS = (0.5, 5000.0)     # ohm/sq
METAL_SIGMA = (3e5, 1e8)         # S/m (bulk copper 5.8e7, aluminium 3.5e7)
RHO_OHM_UM = (5e-3, 2.0)         # ohm*um for metal rho(width) tables
CUT_R = (5e-3, 500.0)            # ohm per cut
THICK = (1e-3, 20.0)             # um
Z_MAX = 100.0                    # um above the substrate
EPS = (1.0, 15.0)
THIN = 0.5                       # um: on thicker metal the difference between drawn and printed lines is small


def _f(level, code, message, layer=None, assumption=None):
    out = {'level': level, 'code': code, 'message': message}
    if layer:
        out['layer'] = layer
    if assumption:
        out['assumption'] = assumption
    return out


DRAWN_ONLY = ('no tables of what lines are like in silicon (their width, thickness and resistivity by drawn width and spacing)',
              'Narrow lines are more accurate with them: convert the rules file of your extraction tool along with the stack, "tech convert STACK RULES -o tech.json" (docs/PORTING.md)')


def drawn_only(tech):
    """Thin metals whose lines are taken as drawn, because the technology has no tables."""
    return [l.name for l in tech.layers.values() if l.kind == 'metal' and l.zb is not None and l.thickness and l.thickness < THIN
            and l.bias is None and l.rho_ws is None and l.thick_ws is None and not l.rho_table]


def check(tech_source, layout=None, layer_map=None):
    """Return {'findings': [...], 'summary': {...}, 'layers': [...]}.

    ``tech_source``: path or dict (rcprobe.tech.v1 or VL3D profile); ``layout``: optional parsed
    Layout, to compare its layers with the technology.
    """
    raw = tech_source if isinstance(tech_source, dict) else None
    tech = load_tech(tech_source, layout.layers_info if layout is not None else None, layer_map=layer_map,
                     layout=layout)
    if raw is None:
        from ..jsonutil import read_json_file
        raw = read_json_file(str(tech_source))
    findings = []
    conductors = [l for l in tech.layers.values() if l.is_conductor]
    cuts = [l for l in tech.layers.values() if l.is_cut]
    # ------------------------------------------------------------ conductors
    for l in conductors:
        t = l.thickness
        if l.zb is None or l.zt is None:
            findings.append(_f('warning', 'no-z', 'conductor has no z / thickness', l.name,
                               'the layer is left out of R and C (or uses the layout\'s approximate z if any)'))
            continue
        if t is not None and t > THICK[1]:
            findings.append(_f('error', 'unit-thickness', 'thickness %.4g um is implausibly large - a value in '
                               'nm or angstrom read as um?' % t, l.name))
        elif t is not None and t < THICK[0] and l.kind != 'diffusion':
            findings.append(_f('warning', 'thin', 'thickness %.4g um is very small - metres or mm read as um, or a '
                               'numerical sheet?' % t, l.name))
        if l.zt is not None and l.zt > Z_MAX:
            findings.append(_f('error', 'unit-z', 'z %.4g um above the substrate is implausible (unit?)' % l.zt,
                               l.name))
        if l.zb is not None and l.zb < tech.substrate_top() - 1e-6:
            findings.append(_f('warning', 'below-substrate', 'bottom z %.4g below the substrate top %.4g'
                               % (l.zb, tech.substrate_top()), l.name, 'area capacitance to the substrate uses '
                               'a zero/negative gap: treat as approximate'))
        rs = l.sheet_resistance()
        if l.rs is not None and l.sigma is not None and t:
            rs_sigma = 1.0 / (l.sigma * t * 1e-6)
            if abs(rs_sigma - l.rs) > 0.25 * l.rs:
                findings.append(_f('warning', 'rs-sigma', 'sheet resistance %.4g ohm/sq and conductivity %.4g S/m '
                                   '(-> %.4g ohm/sq at t=%.4g um) disagree' % (l.rs, l.sigma, rs_sigma, t), l.name,
                                   'the rho(width) table, else the explicit sheet resistance, is used'))
        if l.kind == 'metal':
            if l.sigma is not None and not (METAL_SIGMA[0] <= l.sigma <= METAL_SIGMA[1]):
                findings.append(_f('error', 'unit-sigma', 'conductivity %.4g S/m is outside %g..%g (ohm*cm or '
                                   'ohm*m given as S/m?)' % (l.sigma, METAL_SIGMA[0], METAL_SIGMA[1]), l.name))
            if rs is not None and not (METAL_RS[0] <= rs <= METAL_RS[1]):
                findings.append(_f('warning', 'metal-rs', 'sheet resistance %.4g ohm/sq unusual for a metal' % rs,
                                   l.name))
            if l.rho_table:
                bad = [r for _, r in l.rho_table if not (RHO_OHM_UM[0] <= r <= RHO_OHM_UM[1])]
                if bad:
                    findings.append(_f('error', 'unit-rho', 'rho(width) values %s are not ohm*um-like (%g..%g)'
                                       % (bad[:3], RHO_OHM_UM[0], RHO_OHM_UM[1]), l.name))
        elif rs is not None and not (POLY_DIFF_RS[0] <= rs <= POLY_DIFF_RS[1]):
            findings.append(_f('warning', 'rs-range', '%s sheet resistance %.4g ohm/sq unusual' % (l.kind, rs),
                               l.name))
        if l.assumed:
            findings.append(_f('warning', 'assumed', 'assumed: %s' % ', '.join(l.assumed), l.name,
                               'textbook default / inferred value (see DEFAULTS); results list it'))
    without = drawn_only(tech)
    if without:
        findings.append(_f('info', 'drawn-only', '%s: %s' % (DRAWN_ONLY[0], ', '.join(without)), None, DRAWN_ONLY[1]))
    # stack order: metals ordered by z vs. numbering in their names
    metals = sorted([l for l in conductors if l.kind == 'metal' and l.zb is not None], key=lambda l: l.zb)
    nums = []
    for l in metals:
        m = re.match(r'^M(\d+)$', norm_name(l.name))
        nums.append(int(m.group(1)) if m else None)
    known = [n for n in nums if n is not None]
    if known and known != sorted(known):
        findings.append(_f('warning', 'z-order', 'metal numbering is not monotonic in z: %s'
                           % ', '.join('%s@%.3g' % (l.name, l.zb) for l in metals)))
    for a, b in zip(metals, metals[1:]):
        if b.zb < a.zt - 1e-6 and gds_key(a.gds) != gds_key(b.gds):
            findings.append(_f('warning', 'z-overlap', 'metals %s (%.4g..%.4g) and %s (%.4g..%.4g) overlap in z'
                               % (a.name, a.zb, a.zt, b.name, b.zb, b.zt), b.name))
    # ------------------------------------------------------------ cuts
    for c in cuts:
        miss = [n for n in c.lower + c.upper if n not in tech.layers]
        if not c.lower or not c.upper:
            findings.append(_f('error', 'cut-endpoints', 'cut layer without lower/upper layers', c.name,
                               'it connects nothing; vertical connectivity through it is lost'))
        elif miss:
            findings.append(_f('error', 'cut-endpoint-missing', 'endpoint layer(s) %s not defined' % ', '.join(miss),
                               c.name, 'connections to the missing layer are lost'))
        if c.r_cut is not None and not (CUT_R[0] <= c.r_cut <= CUT_R[1]):
            findings.append(_f('warning', 'cut-r', 'per-cut resistance %.4g ohm unusual' % c.r_cut, c.name))
        if c.r_area is not None and any('no cut size' in a for a in c.assumed):
            findings.append(_f('warning', 'cut-size', 'area-specific resistance %g ohm*um^2 but no cut size'
                               % c.r_area, c.name, 'with a layout the most common cut rectangle is measured at '
                               'run time (check TECH LAYOUT shows it); without one %g ohm per cut is used'
                               % c.r_cut))
        elif c.assumed:
            findings.append(_f('warning', 'assumed', 'assumed: %s' % ', '.join(c.assumed), c.name,
                               'default %g ohm (via) / %g ohm (contact) per cut unless stated'
                               % (DEFAULTS['viaCutOhm'], DEFAULTS['contactCutOhm'])))
        lows = [tech.layers[n] for n in c.lower if n in tech.layers]
        ups = [tech.layers[n] for n in c.upper if n in tech.layers]
        if lows and ups and all(l.zt is not None for l in lows) and all(u.zb is not None for u in ups):
            if max(l.zt for l in lows) > min(u.zb for u in ups) + 1e-6:
                findings.append(_f('warning', 'cut-order', 'lower layer(s) sit above the upper layer(s)', c.name))
    # ------------------------------------------------------------ dielectrics / substrate
    if not tech.dielectrics:
        findings.append(_f('warning', 'no-dielectric', 'no dielectric stack', None,
                           'uniform epsilon_r %.2f everywhere' % tech.default_eps))
    else:
        for zb, zt, eps, name in tech.dielectrics:
            if not (EPS[0] <= eps <= EPS[1]):
                findings.append(_f('warning', 'eps', 'dielectric %s epsilon_r %.4g unusual' % (name or '', eps)))
        top = max([l.zt for l in conductors if l.zt is not None] or [0])
        covered, z = 0.0, tech.substrate_top()
        for zb, zt, eps, name in sorted(tech.dielectrics):
            lo, hi = max(zb, z), min(zt, top)
            if hi > lo:
                covered += hi - lo
                z = hi
        span = top - tech.substrate_top()
        if span > 0 and covered < 0.98 * span:
            findings.append(_f('info', 'dielectric-gaps', 'dielectric table covers %.0f%% of substrate..top conductor'
                               % (100 * covered / span), None, 'gaps use epsilon_r %.2f' % tech.default_eps))
    if not isinstance(raw.get('substrate'), dict):
        findings.append(_f('info', 'no-substrate', 'no substrate entry', None,
                           'ideal ground plane at z = 0, epsilon_r %.1f' % DEFAULTS['substrateEpsilonR']))
    for a in tech.assumed:
        findings.append(_f('info', 'tech-assumed', a))
    # ------------------------------------------------------------ against a layout
    if layout is not None:
        counts = collections.Counter(layout.shape_layer)
        known = set(l.name for l in tech.layers.values() if l.kind in CONDUCTOR_KINDS + CUT_KINDS + ('marker',))
        for name, n in sorted(counts.items(), key=lambda kv: -kv[1]):
            canon = tech.canonical(name)
            if canon.startswith('__IGNORED__'):
                continue
            if canon not in known:
                findings.append(_f('warning', 'layout-layer-unknown', 'layout layer %s (%d shapes) is not in the '
                                   'technology' % (name, n), name, 'left out of connectivity, R and C (map it '
                                   'with --layer-map, or role "ignore" to silence)'))
        for m in tech.mapped:
            findings.append(_f('info', 'mapped', 'layout layer %s -> %s (%s)' % (m['layout'], m['tech'], m['how'])))
    order = {'error': 0, 'warning': 1, 'info': 2}
    findings.sort(key=lambda f: (order[f['level']], f.get('layer') or '', f['code']))
    summary = collections.Counter(f['level'] for f in findings)
    return {'schema': 'rcprobe.techcheck.v1', 'technology': tech.name or tech.source,
            'summary': {'errors': summary.get('error', 0), 'warnings': summary.get('warning', 0),
                        'info': summary.get('info', 0)},
            'layers': tech.summary(), 'findings': findings}


def format_check(rep):
    s = rep['summary']
    lines = ['technology %s: %d error(s), %d warning(s), %d note(s)' % (rep['technology'], s['errors'],
                                                                     s['warnings'], s['info'])]
    lines.append('')
    lines.append('%-10s %-10s %9s %9s %12s  %s' % ('layer', 'kind', 'z_bot', 'z_top', 'Rs/Rcut', 'notes'))
    for row in rep['layers']:
        val = row.get('sheetResistanceOhmSq', row.get('resistancePerCutOhm'))
        lines.append('%-10s %-10s %9s %9s %12s  %s' % (
            row['name'][:10], row['kind'][:10],
            '-' if row.get('zBottomUm') is None else '%.4g' % row['zBottomUm'],
            '-' if row.get('zTopUm') is None else '%.4g' % row['zTopUm'],
            '-' if val is None else '%.4g' % val,
            ('assumed ' + ', '.join(row['assumed'])) if row.get('assumed') else ''))
    lines.append('')
    for f in rep['findings']:
        lines.append('%-7s %-22s %s%s%s' % (f['level'].upper(), f['code'], ('[%s] ' % f['layer']) if f.get('layer')
                                            else '', f['message'],
                                            ('\n%31s-> %s' % ('', f['assumption'])) if f.get('assumption') else ''))
    return '\n'.join(lines)
