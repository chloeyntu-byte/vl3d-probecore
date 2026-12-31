"""Technology description: conductor / cut layers, dielectric stack and substrate.

Three sources are accepted (see docs/SERVICE.md, "Inputs"):

* ``rcprobe.tech.v1`` JSON (this project's own format);
* a VL3D layer profile (schemaVersion 1) carrying the optional electrical
  fields of the extension contract (``conductivitySPerM``,
  ``sheetResistanceOhmSq``, ``resistancePerCutOhm``, ``cutSizeUm``, top-level
  ``dielectrics`` / ``substrate``);
* nothing: the layer table embedded in the layout JSON (kind, z, endpoints) plus
  generic textbook defaults, every one of which is reported as *assumed*.

All lengths are micrometres.
"""
from __future__ import division

import bisect
import copy
import math
import os

from . import plates
from .errors import ProbeError
from .jsonutil import read_json_file

TECH_SCHEMA = 'rcprobe.tech.v1'
EPS0_F_PER_UM = 8.8541878128e-18  # vacuum permittivity in F/um

CONDUCTOR_KINDS = ('metal', 'poly', 'diffusion')
CUT_KINDS = ('via', 'contact')

# Generic textbook fallbacks (not process data). Each use is reported.
DEFAULTS = {
    'metalConductivitySPerM': 5.8e7,      # copper, bulk
    'polySheetOhmSq': 10.0,
    'diffusionSheetOhmSq': 10.0,
    'viaCutOhm': 2.0,
    'contactCutOhm': 20.0,
    'epsilonR': 3.9,                       # SiO2
    'substrateEpsilonR': 11.9,             # silicon
    'diffusionThicknessUm': 0.05,          # nominal sheet thickness when no z is given (geometry only)
    'thicknessUm': 0.4,                    # of a layer that only has its place in the order of layers, and what lies between two of them
    'gapUm': 0.6,
}


def _upper(name):
    return str(name or '').strip().upper()


def _names(value):
    if value is None:
        return []
    if isinstance(value, str):
        return [_upper(value)] if value.strip() else []
    return [_upper(v) for v in value if isinstance(v, str) and v.strip()]


def _num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def gds_key(value):
    """Normalise a stream layer reference ("61/0", "61:0", "L61T0", "L61_D0", [61, 0]) to "61/0"."""
    import re
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        try:
            return '%d/%d' % (int(value[0]), int(value[1]))
        except (TypeError, ValueError):
            return None
    m = re.match(r'^\s*L?(\d+)\s*(?:[/:]|_D|T|D)\s*(\d+)\s*$', str(value), re.I)
    return '%d/%d' % (int(m.group(1)), int(m.group(2))) if m else None


class WidthSpacing(object):
    """A quantity tabulated over drawn width and spacing (um): bilinear inside, constant outside."""

    def __init__(self, widths, spacings, values):
        import numpy as np
        self.w, self.s = np.asarray(widths, dtype=float), np.asarray(spacings, dtype=float)
        self.v = np.asarray(values, dtype=float).reshape(len(self.w), len(self.s))
        if (np.diff(self.w) <= 0).any() or (np.diff(self.s) <= 0).any():
            raise ValueError('widths and spacings must increase')

    @classmethod
    def read(cls, info):
        """From a number, or ``{widthsUm, spacingsUm, values}``; None when there is nothing usable."""
        if isinstance(info, dict):
            try:
                return cls(info['widthsUm'], info['spacingsUm'], info['values'])
            except (KeyError, TypeError, ValueError):
                return None
        value = _num(info)
        return cls([1.0], [1.0], [value]) if value else None

    def __call__(self, width, spacing):
        import numpy as np
        w, s = np.asarray(width, dtype=float), np.asarray(spacing, dtype=float)
        w, s = np.clip(w, self.w[0], self.w[-1]), np.clip(s, self.s[0], self.s[-1])
        i = np.clip(np.searchsorted(self.w, w) - 1, 0, max(len(self.w) - 2, 0))
        j = np.clip(np.searchsorted(self.s, s) - 1, 0, max(len(self.s) - 2, 0))
        i1, j1 = np.minimum(i + 1, len(self.w) - 1), np.minimum(j + 1, len(self.s) - 1)
        with np.errstate(divide='ignore', invalid='ignore'):
            f = np.where(i1 > i, (w - self.w[i]) / (self.w[i1] - self.w[i]), 0.0)
            g = np.where(j1 > j, (s - self.s[j]) / (self.s[j1] - self.s[j]), 0.0)
        v = self.v
        return (1 - f) * ((1 - g) * v[i, j] + g * v[i, j1]) + f * ((1 - g) * v[i1, j] + g * v[i1, j1])

    def to_dict(self):
        return {'widthsUm': self.w.tolist(), 'spacingsUm': self.s.tolist(), 'values': self.v.tolist()}

    def scaled(self, factor):
        return WidthSpacing(self.w, self.s, self.v * factor)

    @property
    def far(self):
        """The spacing from which on the values do not change any more."""
        import numpy as np
        moving = np.nonzero((np.abs(self.v - self.v[:, -1:]) > 1e-12).any(axis=0))[0]
        return float(self.s[min(moving[-1] + 1, len(self.s) - 1)]) if len(moving) else 0.0


class Layer(object):
    """One process layer. Conductors carry sheet resistance, cuts carry per-cut R."""

    __slots__ = ('name', 'kind', 'zb', 'zt', 'sigma', 'rs', 'rho_table', 'r_cut',
                 'cut_size', 'lower', 'upper', 'cut_by', 'assumed', 'source', 'gds', 'r_area', 'notes',
                 'cut_by_gds', 'bias', 'rho_ws', 'thick_ws', 'r_on')

    def __init__(self, name, kind):
        self.name = _upper(name)
        self.kind = kind
        self.zb = None
        self.zt = None
        self.sigma = None          # S/m
        self.rs = None             # ohm/sq (explicit sheet resistance)
        self.rho_table = None      # [(width_um, rho_ohm_um)] width-dependent resistivity
        self.r_cut = None          # ohm per cut
        self.cut_size = None       # (w, h) um
        self.lower = []
        self.upper = []
        self.cut_by = []           # layers that cut this one (gate poly cuts diffusion)
        self.assumed = []          # list of field names filled from DEFAULTS
        self.source = ''
        self.gds = None            # stream layer "L/D" this layer is drawn on (optional)
        self.r_area = None         # ohm*um^2 area-specific cut resistance (per-cut R = r_area / cut area)
        self.notes = []
        self.cut_by_gds = []       # stream layers ("L/D") whose regions cut this layer
        self.bias = None           # WidthSpacing: actual minus drawn width (um)
        self.rho_ws = None         # WidthSpacing: resistivity (ohm*um)
        self.thick_ws = None       # WidthSpacing: actual thickness relative to the nominal one
        self.r_on = {}             # cuts: ohm per cut by the lower layer they land on, where it is not r_cut

    @property
    def thickness(self):
        if self.zb is None or self.zt is None:
            return None
        return self.zt - self.zb

    @property
    def is_conductor(self):
        return self.kind in CONDUCTOR_KINDS

    @property
    def is_cut(self):
        return self.kind in CUT_KINDS

    def width_bias(self, width, spacing):
        """Actual minus drawn width (um) of lines of this drawn width and spacing (both edges together)."""
        import numpy as np
        if self.bias is None:
            return np.zeros(np.shape(width))
        return self.bias(width, spacing)

    def wire_resistance(self, width, spacings):
        """Ohm/sq (of the drawn width) of pieces of wire. ``spacings``: distance of what is next to them on their two sides (inf:
        nothing near, 0: they go on there, so that side is no edge)."""
        import numpy as np
        width = np.asarray(width, dtype=float)
        once, back = np.unique(width, return_inverse=True)
        rs = np.array([self.sheet_resistance(float(w)) or np.nan for w in once])[back.reshape(-1)]
        if self.rho_ws is not None and self.thickness:
            rs = 0.5 * sum(self.rho_ws(width, np.where(s > 0, s, np.inf)) for s in spacings) / self.thickness
        if self.thick_ws is not None:
            rs = rs / (0.5 * sum(self.thick_ws(width, np.where(s > 0, s, np.inf)) for s in spacings))
        if self.bias is not None:
            wider = 0.5 * sum(np.where(s > 0, self.bias(width, s), 0.0) for s in spacings)
            rs = rs * width / np.maximum(width + wider, 0.3 * width)
        return rs

    def cut_resistance(self, lower=None):
        """Ohm per cut that lands on the layer ``lower``."""
        return self.r_on.get(lower, self.r_cut)

    def sheet_resistance(self, width=None):
        """Ohm/sq; width-dependent when a rho(width) table is present."""
        t = self.thickness
        if self.rho_table and t:
            rho = _interp_table(self.rho_table, width)
            return rho / t
        if self.rs is not None:
            return self.rs
        if self.sigma is not None and t:
            return 1.0 / (self.sigma * t * 1e-6)
        return None

    def to_dict(self):
        result = {'name': self.name, 'kind': self.kind, 'zBottomUm': self.zb, 'zTopUm': self.zt}
        if self.is_conductor:
            result['sheetResistanceOhmSq'] = self.sheet_resistance()
            if self.rho_table:
                result['rhoVsWidth'] = [list(p) for p in self.rho_table]
            if self.rho_ws is not None:
                result['rhoVsWidthSpacing'] = self.rho_ws.to_dict()
            if self.thick_ws is not None:
                result['thicknessVsWidthSpacing'] = self.thick_ws.to_dict()
        if self.is_cut:
            result.update({'resistancePerCutOhm': self.r_cut, 'lowerLayers': self.lower,
                           'upperLayers': self.upper})
            if self.cut_size:
                result['cutSizeUm'] = list(self.cut_size)
            if self.r_on:
                result['resistancePerCutByLowerOhm'] = dict(self.r_on)
            if self.r_area is not None:
                result['resistanceAreaOhmUm2'] = self.r_area
        if self.bias is not None:
            result['widthBiasUm'] = self.bias.to_dict()
        if self.gds:
            result['gds'] = self.gds
        if self.cut_by:
            result['cutBy'] = list(self.cut_by)
        if self.assumed:
            result['assumed'] = list(self.assumed)
        return result


def _interp_table(table, width):
    if width is None:
        return table[-1][1]
    if width <= table[0][0]:
        return table[0][1]
    for (w0, r0), (w1, r1) in zip(table, table[1:]):
        if width <= w1:
            return r0 + (r1 - r0) * (width - w0) / (w1 - w0)
    return table[-1][1]


class Tech(object):
    def __init__(self):
        self.name = ''
        self.layers = {}          # canonical upper name -> Layer
        self.aliases = {}         # layout layer name (upper) -> canonical name
        self.dielectrics = []     # [(zb, zt, eps, name)] sorted by zb
        self.substrate = {'zTopUm': 0.0, 'epsilonR': DEFAULTS['substrateEpsilonR'],
                          'resistivityOhmCm': None}
        self.assumed = []         # global assumptions (e.g. dielectric fallback)
        self.source = ''
        self.default_eps = DEFAULTS['epsilonR']
        self.background_eps = None    # above the declared dielectrics (None: air)
        self.text_layers = {}     # label layer (name or 'L/D') -> conductor layer name
        self.notes = []           # informational (not assumptions)
        self.mapped = []          # [{layout, tech, how}] layout layers resolved by stream number / layer map
        self.hints = []           # [{code, message, ...}] for the user: what was concluded about layers without a role

    # ------------------------------------------------------------------ lookup
    def layer(self, name):
        key = _upper(name)
        key = self.aliases.get(key, key)
        return self.layers.get(key)

    def canonical(self, name):
        key = _upper(name)
        return self.aliases.get(key, key)

    def text_layer(self, name):
        """Conductor layer a text label on ``name`` refers to (textLayers map, a stream layer drawn
        with the same number, else itself)."""
        if name is None:
            return None
        key = str(name).strip()
        if key in self.text_layers:
            return self.text_layers[key]
        if key.upper() in self.text_layers:
            return self.text_layers[key.upper()]
        gkey = gds_key(key)
        if gkey:
            hit = self.gds_index().get(gkey)
            if hit:
                return hit
            # a stream layer imported without a name ("L61_D0") and mapped to a technology layer
            alias = self.aliases.get('L%s_D%s' % tuple(gkey.split('/')))
            if alias:
                return alias
        return key

    def gds_index(self):
        """{"L/D": canonical layer name} for layers that declare the stream layer they are drawn on."""
        out = {}
        for layer in self.layers.values():
            for g in (layer.gds if isinstance(layer.gds, list) else [layer.gds]):
                k = gds_key(g)
                if k and k not in out:
                    out[k] = layer.name
        return out

    def conductors(self):
        return [l for l in self.layers.values() if l.is_conductor and l.zb is not None]

    def cuts(self):
        return [l for l in self.layers.values() if l.is_cut]

    # ------------------------------------------------------------- dielectrics
    def _segments(self, z0, z1):
        """[(dz, eps)] covering [z0, z1] from the dielectric table (gaps: the default; over its top: ``eps_above``)."""
        if z1 <= z0:
            return []
        out = []
        z = z0
        for zb, zt, eps, _ in self.dielectrics:
            if zt <= z:
                continue
            if zb >= z1:
                break
            if zb > z:
                out.append((zb - z, self.default_eps))
                z = zb
            top = min(zt, z1)
            if top > z:
                out.append((top - z, eps))
                z = top
            if z >= z1:
                break
        if z < z1:
            over = bool(self.dielectrics) and z >= max(d[1] for d in self.dielectrics) - 1e-9
            out.append((z1 - z, self.eps_above(z) if over else self.default_eps))
        return out

    def eps_series(self, z0, z1):
        """Effective relative permittivity for a vertical field between z0 and z1."""
        if z1 < z0:
            z0, z1 = z1, z0
        segs = self._segments(z0, z1)
        if not segs:
            return self.default_eps
        total = sum(dz for dz, _ in segs)
        return total / sum(dz / eps for dz, eps in segs)

    def eps_mean(self, z0, z1):
        """Thickness-weighted mean permittivity (lateral field across [z0, z1])."""
        if z1 < z0:
            z0, z1 = z1, z0
        if z1 - z0 < 1e-9:
            z1 = z0 + 1e-3
        segs = self._segments(z0, z1)
        total = sum(dz for dz, _ in segs)
        return sum(dz * eps for dz, eps in segs) / total

    def eps_above(self, z):
        """Relative permittivity above height ``z`` when ``z`` is at or over the top of the declared dielectrics: what
        ``backgroundEpsilonR`` says, else air on top of a declared stack, else the default."""
        if self.background_eps is not None:
            return self.background_eps
        return 1.0 if self.dielectrics else self.default_eps

    def substrate_top(self):
        return float(self.substrate.get('zTopUm') or 0.0)

    # ---------------------------------------------------------------- export
    def to_dict(self):
        return {
            'schema': TECH_SCHEMA, 'name': self.name, 'source': self.source,
            'layers': [l.to_dict() for l in sorted(self.layers.values(), key=lambda l: (l.zb or 0, l.name))],
            'aliases': dict(self.aliases),
            'dielectrics': [{'name': n, 'zBottomUm': a, 'zTopUm': b, 'epsilonR': e}
                            for a, b, e, n in self.dielectrics],
            'substrate': dict(self.substrate), 'assumed': list(self.assumed),
            'textLayers': dict((k, v) for k, v in self.text_layers.items()),
            'defaultEpsilonR': self.default_eps, 'backgroundEpsilonR': self.background_eps,
        }

    def summary(self):
        rows = []
        for l in sorted(self.layers.values(), key=lambda l: (l.zb if l.zb is not None else -1, l.name)):
            row = {'name': l.name, 'kind': l.kind, 'zBottomUm': l.zb, 'zTopUm': l.zt}
            if l.is_conductor:
                rs = l.sheet_resistance()
                row['sheetResistanceOhmSq'] = None if rs is None else round(rs, 6)
            if l.is_cut:
                row['resistancePerCutOhm'] = l.r_cut
                row['connects'] = [l.lower, l.upper]
            if l.assumed:
                row['assumed'] = list(l.assumed)
            rows.append(row)
        return rows


# ---------------------------------------------------------------------- loading
def _read_json(path):
    if not os.path.isfile(path):
        raise ProbeError('RCP-E1101', 'technology file not found: %s' % os.path.basename(path))
    try:
        return read_json_file(path)
    except (ValueError, OSError, EOFError) as error:
        raise ProbeError('RCP-E1101', 'technology file is not valid JSON: %s' % error)


def _kind_of(info):
    kind = str(info.get('kind') or info.get('semantic') or '').lower()
    if kind in ('metal', 'poly', 'via', 'contact'):
        return kind
    if kind in ('diffusion', 'active', 'od', 'diff'):
        return 'diffusion'
    return kind or 'other'


def _apply_props(layer, info, source):
    extra = info.get('electrical')
    if isinstance(extra, dict):          # VL3D free-form per-layer electrical object
        merged = dict(extra)
        merged.update(dict((k, v) for k, v in info.items() if k != 'electrical'))
        info = merged
    zb, zt = _num(info.get('zBottomUm')), _num(info.get('zTopUm'))
    thick = _num(info.get('thicknessUm', info.get('thickness')))
    if zb is not None:
        layer.zb = zb
    if zt is not None:
        layer.zt = zt
    elif zb is not None and thick is not None:
        layer.zt = zb + thick
    sigma = _num(info.get('conductivitySPerM'))
    if sigma is not None and sigma > 0:
        layer.sigma = sigma
    rs = _num(info.get('sheetResistanceOhmSq'))
    if rs is not None and rs > 0:
        layer.rs = rs
    table = info.get('rhoVsWidth') or info.get('resistivityVsWidthOhmUm')
    scale = 1.0
    if not table and info.get('rhoVsWidthOhmM'):
        table, scale = info.get('rhoVsWidthOhmM'), 1e6
    layer.rho_table = _width_table(table, scale) or layer.rho_table
    if info.get('widthBiasUm') is not None:
        layer.bias = WidthSpacing.read(info['widthBiasUm'])
    if info.get('rhoVsWidthSpacing') is not None:
        layer.rho_ws = WidthSpacing.read(info['rhoVsWidthSpacing'])
    if info.get('thicknessVsWidthSpacing') is not None:
        layer.thick_ws = WidthSpacing.read(info['thicknessVsWidthSpacing'])
    by = info.get('resistancePerCutByLowerOhm')
    if isinstance(by, dict):
        layer.r_on = dict((_upper(k), _num(v)) for k, v in by.items() if (_num(v) or 0) > 0)
    rc = _num(info.get('resistancePerCutOhm'))
    if rc is not None and rc > 0:
        layer.r_cut = rc
    ra = _num(info.get('resistanceAreaOhmUm2'))
    if ra is not None and ra > 0:
        layer.r_area = ra
    cs = info.get('cutSizeUm')
    if isinstance(cs, (list, tuple)) and len(cs) >= 2:
        layer.cut_size = (float(cs[0]), float(cs[1]))
    lower = _names(info.get('lowerLayer')) + _names(info.get('lowerLayers'))
    upper = _names(info.get('upperLayer')) + _names(info.get('upperLayers'))
    if lower:
        layer.lower = sorted(set(lower))
    if upper:
        layer.upper = sorted(set(upper))
    cut_by = _names(info.get('cutBy'))
    if cut_by:
        layer.cut_by = cut_by
    cbg = info.get('cutByGds')
    if cbg:
        layer.cut_by_gds = [g for g in (gds_key(x) for x in (cbg if isinstance(cbg, list) else [cbg])) if g]
    if info.get('gds') is not None:
        layer.gds = info.get('gds')
    for a in info.get('assumed') or []:
        if isinstance(a, str) and a not in layer.assumed:
            layer.assumed.append(a)
    layer.source = source


def _load_native(payload, tech):
    tech.name = str(payload.get('name') or '')
    for info in payload.get('layers') or []:
        if not isinstance(info, dict) or not info.get('name'):
            continue
        layer = Layer(info['name'], _kind_of(info))
        if layer.kind == 'ignore':
            tech.aliases[layer.name] = '__IGNORED__' + layer.name
            continue
        _apply_props(layer, info, 'tech')
        if info.get('approximate') and layer.zb is not None and not any(a.split(' (')[0] == 'z' for a in layer.assumed):
            layer.assumed.append('z')
        tech.layers[layer.name] = layer
    for key, value in (payload.get('aliases') or {}).items():
        tech.aliases[_upper(key)] = _upper(value)
    _load_stack(payload, tech)
    _load_text_layers(payload.get('textLayers'), tech)
    for a in payload.get('assumed') or []:
        if isinstance(a, str):
            tech.assumed.append(a)
    tech.notes.extend(str(n) for n in payload.get('notes') or [])


def _load_text_layers(mapping, tech):
    for key, value in (mapping or {}).items():
        tech.text_layers[str(key).strip()] = _upper(value)
        tech.text_layers[str(key).strip().upper()] = _upper(value)


def _width_table(table, scale=1.0):
    """``[(width, resistivity)]`` in um and ohm*um, or ``None``."""
    if not isinstance(table, list) or not table:
        return None
    pairs = sorted((float(a), float(b) * scale) for a, b in table)
    # ohm*um is the documented unit; values below 1e-4 can only be ohm*m (copper is
    # 1.7e-8 ohm*m = 0.017 ohm*um), so convert them
    if scale == 1.0 and max(b for _, b in pairs) < 1e-4:
        pairs = [(a, b * 1e6) for a, b in pairs]
    return pairs


def _slabs(items):
    out = []
    for item in items or []:
        zb, zt, eps = _num(item.get('zBottomUm')), _num(item.get('zTopUm')), _num(item.get('epsilonR'))
        if zb is None or zt is None or eps is None or zt <= zb or eps <= 0:
            continue
        out.append((zb, zt, eps, str(item.get('name') or '')))
    return sorted(out)


def _load_stack(payload, tech):
    tech.dielectrics = _slabs(payload.get('dielectrics')) or tech.dielectrics
    sub = payload.get('substrate')
    if isinstance(sub, dict):
        merged = dict(tech.substrate)
        for key in ('zTopUm', 'epsilonR', 'resistivityOhmCm'):
            if _num(sub.get(key)) is not None:
                merged[key] = float(sub[key])
        tech.substrate = merged
    if _num(payload.get('defaultEpsilonR')):
        tech.default_eps = float(payload['defaultEpsilonR'])
    if _num(payload.get('backgroundEpsilonR')):
        tech.background_eps = float(payload['backgroundEpsilonR'])


def _load_vl3d_profile(payload, tech):
    tech.name = str(payload.get('id') or '')
    for key, info in (payload.get('streamLayers') or {}).items():
        if not isinstance(info, dict) or not info.get('name'):
            continue
        name = _upper(info['name'])
        layer = tech.layers.get(name) or Layer(name, _kind_of(info))
        _apply_props(layer, info, 'vl3d-profile')
        layer.gds = key
        tech.layers[name] = layer
    for rule in payload.get('rules') or []:
        props = rule.get('properties') or {}
        for name in _names(rule.get('layers')):
            layer = tech.layers.get(name)
            if layer is None:
                if 'kind' not in props:
                    continue
                layer = Layer(name, _kind_of(props))
                tech.layers[name] = layer
            _apply_props(layer, dict(props, kind=layer.kind), 'vl3d-profile')
    _load_stack(payload, tech)
    extras = payload.get('electricalExtras') or {}
    _load_text_layers(extras.get('textLayers'), tech)
    for key, value in (extras.get('aliases') or {}).items():
        tech.aliases[_upper(key)] = _upper(value)


ROLES = ('metal', 'poly', 'diffusion', 'via', 'contact', 'marker', 'ignore', 'text')


def _layout_gds(info):
    if info.get('layerNumber') is not None and info.get('datatype') is not None:
        return gds_key([info.get('layerNumber'), info.get('datatype')])
    return gds_key(info.get('name'))


def map_by_stream_number(tech, layout_layers):
    """Alias layout layers that the technology does not know by name to the technology layer drawn on
    the same stream layer/datatype (``gds`` field). Generic: works for any process that states it."""
    index = tech.gds_index()
    if not index:
        return
    for info in layout_layers or []:
        if not isinstance(info, dict) or not info.get('name'):
            continue
        if tech.layer(info['name']) is not None:
            continue
        key = _layout_gds(info)
        target = index.get(key) if key else None
        if target:
            tech.aliases[_upper(info['name'])] = target
            tech.mapped.append({'layout': info['name'], 'tech': target, 'how': 'stream number %s' % key})


def apply_layer_map(tech, mapping, layout_layers=None):
    """Apply a role-based layer map ``{layout name | "L/D": {"tech": name, "role": kind}}``.

    * ``tech`` names the technology layer (default: the key itself);
    * ``role`` (metal|poly|diffusion|via|contact|marker|ignore|text) sets or overrides the layer kind;
      ``text`` declares a label layer (e.g. a pin/text purpose) naming nets on the layer ``tech``;
    * ``cuts: [layer, ...]`` (usually with role ``marker``): the marker's area is removed from those
      layers (a resistor body marker over poly, a slot marker in a metal);
      a layer the technology does not define is created with that role and textbook values
      (reported as assumed); ``ignore`` drops the layout layer from the analysis;
    * cut layers may carry ``lowerLayers`` / ``upperLayers`` (technology or layout names).
    """
    if not mapping:
        return
    if isinstance(mapping, str):
        mapping = _read_json(mapping)
    mapping = mapping.get('layers', mapping) if isinstance(mapping, dict) and 'layers' in mapping \
        and isinstance(mapping.get('layers'), dict) else mapping
    by_gds = {}
    pending_cuts = []
    for info in layout_layers or []:
        if isinstance(info, dict) and info.get('name'):
            k = _layout_gds(info)
            if k:
                by_gds.setdefault(k, []).append(info['name'])
    for key, spec in mapping.items():
        if str(key).startswith('_'):
            continue
        if isinstance(spec, str):
            spec = {'tech': spec}
        if not isinstance(spec, dict):
            continue
        role = str(spec.get('role') or '').lower() or None
        if role and role not in ROLES:
            raise ProbeError('RCP-E1101', 'layer map %s: unknown role %r (one of %s)' % (key, role, ', '.join(ROLES)))
        tname = _upper(spec.get('tech') or key)
        gkey = gds_key(key)
        names = by_gds.get(gkey, []) if gkey else []
        if not names:
            names = [key]
        if role == 'text':
            # labels on this (text / pin purpose) layer name nets of the technology layer ``tech``
            tech.text_layers[str(key).strip()] = tname
            tech.text_layers[str(key).strip().upper()] = tname
            if gkey:
                tech.text_layers[gkey] = tname
            tech.mapped.append({'layout': key, 'tech': tname, 'how': 'layer map: text labels'})
            continue
        if role == 'ignore':
            for n in names:
                tech.aliases[_upper(n)] = '__IGNORED__' + _upper(n)
                tech.mapped.append({'layout': n, 'tech': None, 'how': 'layer map: ignore'})
            continue
        layer = tech.layer(tname)
        if layer is None:
            layer = Layer(tname, role or 'metal')
            layer.source = 'layer-map'
            tech.layers[layer.name] = layer
            if not role:
                layer.assumed.append('kind metal (layer map gave no role)')
        elif role and role != layer.kind:
            tech.notes.append('layer %s: kind %s overridden to %s by the layer map' % (layer.name, layer.kind, role))
            layer.kind = role
        lows = _names(spec.get('lowerLayers')) + _names(spec.get('lowerLayer'))
        ups = _names(spec.get('upperLayers')) + _names(spec.get('upperLayer'))
        if lows:
            layer.lower = sorted(set(lows))
        if ups:
            layer.upper = sorted(set(ups))
        # a marker (resistor body, slot ...) removes its area from the layers it ``cuts``
        for victim in _names(spec.get('cuts')):
            pending_cuts.append((victim, layer.name))
        _apply_props(layer, dict((k, v) for k, v in spec.items() if k not in ('tech', 'role', 'lowerLayers',
                                                                              'lowerLayer', 'upperLayers',
                                                                              'upperLayer', 'cuts')),
                     layer.source or 'layer-map')
        for n in names:
            if _upper(n) != layer.name:
                tech.aliases[_upper(n)] = layer.name
            tech.mapped.append({'layout': n, 'tech': layer.name, 'how': 'layer map'})
    for victim, marker in pending_cuts:
        target = tech.layer(victim)
        if target is None:
            tech.notes.append('layer map: %s cuts %s, which is not defined' % (marker, victim))
            continue
        if marker not in target.cut_by:
            target.cut_by.append(marker)
    # cut endpoints given with layout names resolve through the aliases
    for layer in tech.layers.values():
        if layer.is_cut:
            layer.lower = sorted(set(tech.canonical(n) for n in layer.lower))
            layer.upper = sorted(set(tech.canonical(n) for n in layer.upper))


def _resolve_cut_by_gds(tech, layout_layers):
    """``cutByGds`` (stream layers) -> layer names, through the technology's own ``gds`` and the
    layout layers drawn on those numbers (after mapping)."""
    index = tech.gds_index()
    by_num = {}
    for info in layout_layers or []:
        if isinstance(info, dict) and info.get('name'):
            k = _layout_gds(info)
            if k:
                by_num.setdefault(k, tech.canonical(info['name']))
    for layer in tech.layers.values():
        for g in layer.cut_by_gds:
            name = index.get(g) or by_num.get(g)
            if name and name in tech.layers and name not in layer.cut_by and name != layer.name:
                layer.cut_by.append(name)
                layer.notes.append('cut by %s (stream layer %s)' % (name, g))


def measure_cut_sizes(tech, layout):
    """Per-cut resistance for cut layers given as area-specific resistance (ohm*um^2): the cut
    size is the most common rectangle of that layer in the layout (reported)."""
    if layout is None:
        return
    need = dict((l.name, l) for l in tech.cuts() if l.r_cut is None and l.r_area is not None)
    if not need:
        return
    import collections
    sizes = dict((n, collections.Counter()) for n in need)
    for i, lname in enumerate(layout.shape_layer):
        canon = tech.canonical(lname)
        if canon in sizes and layout.shape_isbox[i]:
            x0, y0, x1, y1 = layout.shape_bbox[i]
            w, h = sorted((round(float(x1 - x0), 4), round(float(y1 - y0), 4)))
            if w > 0:
                sizes[canon][(w, h)] += 1
    for name, layer in need.items():
        if layer.cut_size:
            w, h = layer.cut_size
            layer.r_cut = layer.r_area / (w * h)
            layer.notes.append('per-cut R = %g ohm*um^2 / (%g x %g um)' % (layer.r_area, w, h))
            continue
        if sizes[name]:
            (w, h), count = sizes[name].most_common(1)[0]
            layer.cut_size = (w, h)
            layer.r_cut = layer.r_area / (w * h)
            layer.assumed.append('cut size %gx%g um measured from the layout (%d of %d cuts)'
                                 % (w, h, count, sum(sizes[name].values())))


def merge_layout_layers(tech, layout_layers):
    """Fill missing kind / z / endpoints from the layout's own layer table."""
    order = {}
    for info in layout_layers or []:
        if not isinstance(info, dict) or not info.get('name'):
            continue
        name = tech.canonical(info['name'])
        if name.startswith('__IGNORED__'):
            continue
        kind = _kind_of(info)
        # an exporter without process data spaces the layers evenly for drawing: that is their order, no height
        drawn = info.get('geometryApproximate') or str(info.get('stackSource') or '').endswith('approximate')
        place = _num(info.get('stackIndex')) if _num(info.get('stackIndex')) is not None else _num(info.get('z'))
        if place is not None:
            order.setdefault(name, place)
        if info.get('routing') is False and name not in tech.layers:
            continue
        if kind not in CONDUCTOR_KINDS + CUT_KINDS and name not in tech.layers:
            continue
        layer = tech.layers.get(name)
        if layer is None:
            layer = Layer(name, kind)
            layer.source = 'layout'
            tech.layers[name] = layer
        if layer.zb is None or layer.zt is None:
            zb, zt = _num(info.get('zBottomUm')), _num(info.get('zTopUm'))
            if zb is None and not drawn:
                zb = _num(info.get('z'))
            if zt is None and zb is not None:
                thick = _num(info.get('thickness', info.get('height')))
                zt = zb + thick if thick is not None else None
            if zb is not None and zt is not None and zt > zb:
                layer.zb, layer.zt = zb, zt
                if info.get('approximate'):
                    layer.assumed.append('z')
        if layer.is_cut and not (layer.lower and layer.upper):
            lower = _names(info.get('lowerLayer')) + _names(info.get('lowerLayers'))
            upper = _names(info.get('upperLayer')) + _names(info.get('upperLayers'))
            if lower and upper:
                layer.lower = sorted(set(tech.canonical(n) for n in lower))
                layer.upper = sorted(set(tech.canonical(n) for n in upper))
        for key in ('conductivitySPerM', 'sheetResistanceOhmSq', 'resistancePerCutOhm', 'cutSizeUm'):
            if info.get(key) is not None:
                _apply_props(layer, {key: info[key]}, layer.source or 'layout')
    _place_by_order(tech, order)


def _place_by_order(tech, order):
    """Heights for the metals and poly that have none but a place in the order of layers: between those that have, evenly; else a textbook
    thickness and spacing. All of it is reported as assumed."""
    rows = sorted((order[l.name], l.name) for l in tech.layers.values() if l.kind in ('metal', 'poly') and l.name in order)
    known = lambda name: tech.layers[name].zb is not None and tech.layers[name].zt is not None
    thick, gap = DEFAULTS['thicknessUm'], DEFAULTS['gapUm']
    at, k = tech.substrate_top(), 0
    while k < len(rows):
        if known(rows[k][1]):
            at, k = max(at, tech.layers[rows[k][1]].zt), k + 1
            continue
        end = k
        while end < len(rows) and not known(rows[end][1]):
            end += 1
        scale = 1.0
        if end < len(rows):                                     # up to a layer with a height
            room = tech.layers[rows[end][1]].zb - at
            scale = min(1.0, max(room, 0.0) / ((end - k) * thick + (end - k + 1) * gap))
        for _, name in rows[k:end] if scale > 1e-6 else []:
            layer = tech.layers[name]
            layer.zb = round(at + scale * gap, 6)
            layer.zt = at = round(layer.zb + scale * thick, 6)
            layer.assumed.append('z (only the order of the layers is known)')
        k = end


def fill_defaults(tech):
    """Fill missing electrical values with textbook defaults and record each use."""
    for layer in tech.layers.values():
        if layer.kind == 'metal' and layer.sigma is None and layer.rs is None and not layer.rho_table:
            layer.sigma = DEFAULTS['metalConductivitySPerM']
            layer.assumed.append('conductivity')
        elif layer.kind == 'poly' and layer.sigma is None and layer.rs is None and not layer.rho_table:
            layer.rs = DEFAULTS['polySheetOhmSq']
            layer.assumed.append('sheetResistance')
        elif layer.kind == 'diffusion' and layer.sigma is None and layer.rs is None and not layer.rho_table:
            layer.rs = DEFAULTS['diffusionSheetOhmSq']
            layer.assumed.append('sheetResistance')
        elif layer.is_cut and layer.r_cut is None and layer.r_area is not None and layer.cut_size:
            w, h = layer.cut_size
            layer.r_cut = layer.r_area / (w * h)
            layer.notes.append('per-cut R = %g ohm*um^2 / (%g x %g um)' % (layer.r_area, w, h))
        elif layer.kind == 'via' and layer.r_cut is None:
            layer.r_cut = DEFAULTS['viaCutOhm']
            layer.assumed.append('resistancePerCut' + (' (area-specific value given but no cut size)'
                                                        if layer.r_area is not None else ''))
        elif layer.kind == 'contact' and layer.r_cut is None:
            layer.r_cut = DEFAULTS['contactCutOhm']
            layer.assumed.append('resistancePerCut' + (' (area-specific value given but no cut size)'
                                                        if layer.r_area is not None else ''))
        if layer.kind == 'diffusion' and not layer.cut_by:
            polys = sorted(l.name for l in tech.layers.values() if l.kind == 'poly')
            if polys:
                layer.cut_by = polys
                layer.assumed.append('cut by %s (gate regions are MOS channels, not conductors)' % ', '.join(polys))
        if layer.kind == 'diffusion' and (layer.zb is None or layer.zt is None):
            layer.zb = tech.substrate_top()
            layer.zt = layer.zb + DEFAULTS['diffusionThicknessUm']
            layer.assumed.append('z (diffusion sheet at the substrate top, %g um)' % DEFAULTS['diffusionThicknessUm'])
        if layer.is_cut and (layer.zb is None or layer.zt is None):
            # A cut sits between its endpoints when it has no z of its own.
            lows = [tech.layers[n] for n in layer.lower if n in tech.layers and tech.layers[n].zt is not None]
            ups = [tech.layers[n] for n in layer.upper if n in tech.layers and tech.layers[n].zb is not None]
            if lows and ups:
                layer.zb = max(l.zt for l in lows)
                layer.zt = min(u.zb for u in ups)
    if not tech.dielectrics:
        tech.assumed.append('dielectric: uniform epsilonR %.2f (no stack given)' % tech.default_eps)


def load_tech(source=None, layout_layers=None, layer_map=None, layout=None):
    """Return a Tech from a path / dict / None, completed with layout layers + defaults.

    ``layer_map``: role-based map (dict or path; see :func:`apply_layer_map`); a technology file
    may also embed one under ``layerMap``. ``layout``: a parsed :class:`~probecore.layout.Layout`,
    used to measure cut sizes of cut layers given as area-specific resistance.
    """
    tech = Tech()
    payload = None
    if isinstance(source, dict):
        payload = copy.deepcopy(source)
        tech.source = 'inline'
    elif source:
        payload = _read_json(str(source))
        tech.source = os.path.basename(str(source))
    if payload is not None:
        if payload.get('schema') == TECH_SCHEMA:
            _load_native(payload, tech)
        elif payload.get('schemaVersion') == 1 and ('streamLayers' in payload or 'rules' in payload):
            _load_vl3d_profile(payload, tech)
        else:
            raise ProbeError('RCP-E1101', 'unrecognised technology format (expected %s or a VL3D layer profile)'
                               % TECH_SCHEMA)
    else:
        tech.source = 'layout-only'
    if payload is not None and isinstance(payload.get('layerMap'), dict):
        apply_layer_map(tech, payload['layerMap'], layout_layers)
    if layer_map:
        apply_layer_map(tech, layer_map, layout_layers)
    map_by_stream_number(tech, layout_layers)
    merge_layout_layers(tech, layout_layers)
    _resolve_cut_by_gds(tech, layout_layers)
    measure_cut_sizes(tech, layout)
    fill_defaults(tech)
    if layout is not None:
        plates.add(tech, layout)
    for layer in tech.layers.values():
        if layer.is_conductor and layer.zb is not None and layer.zt is not None and layer.zt <= layer.zb:
            raise ProbeError('RCP-E1102', 'layer %s has non-positive thickness' % layer.name)
    return tech


# ---------------------------------------------------------------------- values edited in the viewer
def with_electrical(tech, doc):
    """``tech`` with the values of a ``vl3d.tech.v1`` document, as a copy; ``tech`` itself when none applies.

    A value the user edited (source ``user``, or a changed material) always wins. Any other value only fills a gap:
    it replaces a textbook default this module had to assume, never a number from the technology file. A resistivity that
    depends on the width keeps doing so: it scales with the edited value.

    Heights change only where the user edited them. A document that says which layers were pushed along (``sources.zBottomUm`` ``derived``) has
    the final heights of these and of the edited ones: they are taken as they are. In one that does not, a thickness (``thicknessUm``)
    grows or shrinks the layer upwards from its bottom face and everything above moves along, so the gaps between the layers stay - also when the
    document was made from another stack than ``tech`` - while a height (``zBottomUm``, ``zTopUm`` with source ``user``) moves nothing else.
    The resistivity stays, so the sheet resistance follows, and the dielectrics move with the layers they lie between.

    ``dielectrics`` replace the declared ones when ``dielectricsSource`` is ``user``; ``defaultEpsilonR`` (where no slab is declared) and
    ``backgroundEpsilonR`` (above the topmost one) count when ``epsilonSources`` says ``user``, ``substrate.zTopUm`` when ``substrateSources``
    does. Not used: resistivity, permittivity and grounding of the substrate - it is a grounded plane here. What is connected to what (``role``,
    ``sameAs``, ``lowerLayer``, ``upperLayer``) takes another session: its technology has to say so.
    """
    if not isinstance(doc, dict) or not isinstance(doc.get('layers'), list):
        raise ProbeError('RCP-E1101', 'tech must be a vl3d.tech.v1 document with a layers array')
    rows = []
    for row in doc['layers']:
        layer = tech.layer(row.get('name')) if isinstance(row, dict) else None
        if layer is not None and layer.name not in [name for name, _, _ in rows]:
            rows.append((layer.name, row, row.get('sources') if isinstance(row.get('sources'), dict) else {}))
    tech = _surrounded(_restacked(tech, rows), doc)
    changed = {}
    for name, row, src in rows:
        layer = tech.layers[name]
        new = _electrical_cut(layer, row, src) if layer.is_cut else _electrical_conductor(layer, row, src)
        if new is not None:
            changed[name] = new
    if not changed:
        return tech
    out = copy.copy(tech)
    out.layers = dict((n, changed.get(n, l)) for n, l in tech.layers.items())
    return out


def _restacked(tech, rows):
    """``tech`` with the heights the user edited."""
    steps, own = [], {}
    # who moved along is written down: then every height is in the document
    final = any(src.get('zBottomUm') == 'derived' and tech.layers[name].is_conductor for name, _, src in rows)
    for name, row, src in rows:
        layer = tech.layers[name]
        if layer.thickness is None:
            continue
        told = ('user', 'derived') if final else ('user',)
        zb, zt = (_num(row.get(k)) if src.get(k) in told else None for k in ('zBottomUm', 'zTopUm'))
        if final:
            if src.get('zBottomUm') in told or src.get('thicknessUm') in told:
                zb, zt = _num(row.get('zBottomUm')), _num(row.get('zTopUm'))
        else:
            t = _num(row.get('thicknessUm')) if src.get('thicknessUm') == 'user' else None
            if zb is not None and zt is None and _num(row.get('zTopUm')) is not None:
                zt, t = _num(row.get('zTopUm')), None                         # a layer set to another height with all there is of it
            if t is not None and t > 0 and abs(t - layer.thickness) > 1e-9:
                steps.append((layer.zb, max(layer.thickness, 0.0), t - layer.thickness))
        if zb is not None or zt is not None:
            own[name] = (zb, zt)
    if not steps and not own:
        return tech

    def at(z):
        """Where the height ``z`` is now."""
        return round(z + sum(delta * (min(1.0, max(0.0, (z - bottom) / height)) if height > 0 else float(z > bottom))
                             for bottom, height, delta in steps), 9)
    out = copy.copy(tech)
    out.layers = {}
    for name, layer in tech.layers.items():
        zb, zt = own.get(name, (None, None))
        if layer.thickness is not None:
            zb, zt = at(layer.zb) if zb is None else zb, at(layer.zt) if zt is None else zt
            if zt <= zb:
                raise ProbeError('RCP-E1101', 'layer %s: its top (%g um) is not above its bottom (%g um)' % (name, zt, zb))
            if (zb, zt) != (layer.zb, layer.zt):
                old, layer = layer, copy.copy(layer)
                layer.zb, layer.zt = zb, zt
                grown = layer.thickness / old.thickness if old.thickness > 0 else 1.0
                if layer.rs is not None and abs(grown - 1.0) > 1e-9:         # same material, another cross-section
                    layer.rs = old.rs / grown
        out.layers[name] = layer
    if all(out.layers[n] is l for n, l in tech.layers.items()):
        return tech
    # the dielectrics go with the faces of the layers around them
    faces = sorted((z, now) for n, l in tech.layers.items() if l.is_conductor and l.thickness is not None
                   for z, now in ((l.zb, out.layers[n].zb), (l.zt, out.layers[n].zt)))
    known = {}
    for z, now in faces:
        known[z] = max(now, known.get(z, now), max([v for u, v in known.items() if u < z] or [now]))
    old = sorted(known)

    def moved(z):
        if not old or z <= tech.substrate_top():
            return z
        k = bisect.bisect_left(old, z)
        if k < len(old) and old[k] == z:
            return known[z]
        if k == 0:                                                           # below the lowest wire, above the substrate
            low, top = tech.substrate_top(), old[0]
            return round(low + (z - low) * (known[top] - low) / (top - low), 9) if top > low else z
        if k == len(old):
            return round(z + known[old[-1]] - old[-1], 9)
        a, b = old[k - 1], old[k]
        return round(known[a] + (z - a) * (known[b] - known[a]) / (b - a), 9)
    slabs = [(moved(d[0]), moved(d[1])) + tuple(d[2:]) for d in tech.dielectrics]
    out.dielectrics = [d for d in slabs if d[1] > d[0]]
    return out


def _surrounded(tech, doc):
    """``tech`` with the dielectrics and the substrate the user edited."""
    says = lambda key: doc.get(key) if isinstance(doc.get(key), dict) else {}
    out, epsilon, below = copy.copy(tech), says('epsilonSources'), says('substrateSources')
    if doc.get('dielectricsSource') == 'user' and isinstance(doc.get('dielectrics'), list):
        out.dielectrics = _slabs(doc['dielectrics'])
    for field, name in (('defaultEpsilonR', 'default_eps'), ('backgroundEpsilonR', 'background_eps')):
        value = _num(doc.get(field))
        if epsilon.get(field) == 'user' and value:
            if value < 1.0:
                raise ProbeError('RCP-E1101', '%s must be 1 or more' % field)
            setattr(out, name, value)
    top = _num(says('substrate').get('zTopUm'))
    if below.get('zTopUm') == 'user' and top is not None:
        out.substrate = dict(tech.substrate, zTopUm=top)
    same = (out.dielectrics, out.default_eps, out.background_eps, out.substrate) == (tech.dielectrics, tech.default_eps, tech.background_eps, tech.substrate)
    return tech if same else out


def _filled(layer, field):
    """True when ``field`` of the layer is a textbook default ('conductivity (…)' counts as 'conductivity')."""
    return any(a.split(' (')[0] == field for a in layer.assumed)


def _derive(layer, field, note, **values):
    new = copy.copy(layer)
    for key, value in values.items():
        setattr(new, key, value)
    new.assumed = [a for a in layer.assumed if a.split(' (')[0] != field] + ([note] if note else [])
    new.notes = list(layer.notes)
    return new


def _electrical_conductor(layer, row, src):
    table = _width_table(row.get('rhoVsWidth')) if src.get('rhoVsWidth') == 'user' else None
    if table:                                          # what the file says about spacings stays, relative to the values of the table
        by = layer.rho_ws
        if by is not None:
            before = [_interp_table(layer.rho_table, w) if layer.rho_table else by.v[k, -1] for k, w in enumerate(by.w)]
            by = WidthSpacing(by.w, by.s, [[v * _interp_table(table, w) / old for v in row_] for w, old, row_ in zip(by.w, before, by.v)])
        return _derive(layer, 'conductivity' if _filled(layer, 'conductivity') else 'sheetResistance', None,
                       rs=None, sigma=1e6 / table[-1][1], rho_table=table, rho_ws=by)
    sigma, rs = _num(row.get('conductivitySPerM')), _num(row.get('sheetResistanceOhmSq'))
    # one of the two is given, the other follows from it through the thickness
    use_rs = bool(rs) and (not sigma or src.get('sheetResistanceOhmSq') in ('user', 'profile') or layer.kind == 'poly')
    if not (rs if use_rs else sigma):
        return None
    values = {'rs': rs, 'sigma': None} if use_rs else {'rs': None, 'sigma': sigma}
    values.update(rho_table=None, rho_ws=None)
    material = src.get('material') or row.get('materialSource')
    if 'user' in (src.get('conductivitySPerM'), src.get('sheetResistanceOhmSq'), material):
        if layer.rho_table and layer.thickness and (layer.rs or layer.sigma):
            # the value edited is the one for wide lines; the file's dependence on the width stays and scales with it
            t = layer.thickness * 1e-6
            factor = (rs if use_rs else 1.0 / (sigma * t)) / (layer.rs or 1.0 / (layer.sigma * t))
            values['rho_table'] = [(w, rho * factor) for w, rho in layer.rho_table]
            values['rho_ws'] = layer.rho_ws.scaled(factor) if layer.rho_ws is not None else None
        field = 'conductivity' if _filled(layer, 'conductivity') else 'sheetResistance'
        return _derive(layer, field, None, **values)
    for field in ('conductivity', 'sheetResistance'):
        if _filled(layer, field):
            if (use_rs and rs == layer.rs) or (not use_rs and sigma == layer.sigma):
                return None
            what = 'conductivity' if not use_rs else 'sheetResistance'
            return _derive(layer, field, '%s (viewer technology%s)' % (
                what, ', %s' % row['material'] if row.get('material') else ''), **values)
    return None


def _electrical_cut(layer, row, src):
    ohm = _num(row.get('resistancePerCutOhm'))
    if ohm and src.get('resistancePerCutOhm') == 'user':
        return _derive(layer, 'resistancePerCut', None, r_cut=ohm, r_area=None, r_on={})
    if ohm and _filled(layer, 'resistancePerCut') and layer.r_area is None and ohm != layer.r_cut:
        return _derive(layer, 'resistancePerCut', 'resistancePerCut (viewer technology)', r_cut=ohm)
    cut = row.get('cutSizeUm')
    if layer.r_area is not None and src.get('cutSizeUm') == 'user' and isinstance(cut, (list, tuple)) and len(cut) == 2 \
            and _num(cut[0]) and _num(cut[1]):
        size = (float(cut[0]), float(cut[1]))
        return _derive(layer, 'resistancePerCut', None, cut_size=size, r_cut=layer.r_area / (size[0] * size[1]))
    return None
