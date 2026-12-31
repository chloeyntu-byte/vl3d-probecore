"""Two-way bridge between ``rcprobe.tech.v1`` and a VL3D layer profile (schemaVersion 1).

* :func:`profile_to_tech` reads a profile's electrical fields into a tech document (the same
  reader the engine uses at run time);
* :func:`emit_profile` writes a profile fragment from a tech document so the viewer and RC
  Probe use one set of numbers: ``streamLayers`` entries for layers that declare their
  stream layer (``gds``), ``rules`` entries (matched by name) for the others, plus
  ``dielectrics``, ``substrate`` and ``electricalExtras``. Only fields documented in the
  VL3D layer-profile format are written (the viewer refuses a file with any other one);
  rho(width) and ``cutBy`` go into the free-form ``electrical`` object.
"""
from __future__ import division

import re

from ..tech import gds_key, load_tech

_VL3D_KIND = {'metal': 'metal', 'poly': 'poly', 'diffusion': 'active', 'via': 'via', 'contact': 'contact',
              'marker': 'marker'}


def profile_to_tech(profile, source_name=''):
    tech = load_tech(profile)
    doc = tech.to_dict()
    doc['importedFrom'] = [{'format': 'vl3d', 'file': source_name}]
    for layer in doc['layers']:
        layer.pop('assumed', None)
    doc['assumed'] = []
    return doc


def _profile_id(name):
    """The viewer takes letters, digits and ``_.:+-``; a name may come from a file name."""
    return re.sub(r'[^A-Za-z0-9_.:+-]+', '-', str(name or '')).strip('-') or 'rcprobe-tech'


def _names(layer, field):
    """``lowerLayer`` / ``lowerLayers`` of a cut: a technology document may have either form, each a name or a list."""
    value = layer.get(field + 's') or layer.get(field) or []
    return [str(n).upper() for n in ([value] if isinstance(value, str) else value)]


def emit_profile(doc, profile_id=None, layer_map=None):
    """VL3D profile dict for ``doc`` (an rcprobe.tech.v1 dict). ``layer_map`` (optional) adds
    stream keys for layers whose drawn stream layer comes from a confirmed map."""
    layers = [dict(l) for l in doc.get('layers') or [] if l.get('kind') in _VL3D_KIND]
    text_layers = dict(doc.get('textLayers') or {})
    if layer_map:
        # layers created, re-typed or re-wired by the confirmed map: kinds, z and cut endpoints come
        # from the map; electrical values stay those of the technology file (defaults are not written)
        mapped = load_tech(doc, None, layer_map=layer_map)
        known = dict((l['name'].upper(), l) for l in layers)
        for t in mapped.layers.values():
            if t.name.startswith('__IGNORED__') or t.kind not in _VL3D_KIND:
                continue
            entry = known.get(t.name)
            if entry is None:
                entry = {'name': t.name, 'kind': t.kind, 'zBottomUm': t.zb, 'zTopUm': t.zt}
                if t.assumed:
                    entry['assumed'] = list(t.assumed)
                layers.append(entry)
                known[t.name] = entry
            entry['kind'] = t.kind
            if t.is_cut:
                entry['lowerLayers'], entry['upperLayers'] = list(t.lower), list(t.upper)
            if t.cut_by:
                entry['cutBy'] = list(t.cut_by)
        for key, value in mapped.text_layers.items():
            g = gds_key(key)
            if g:
                text_layers.setdefault(g, value)
    order = sorted(layers, key=lambda l: (l.get('zBottomUm') if l.get('zBottomUm') is not None else -1, l['name']))
    gds_from_map = {}
    for key, spec in (layer_map or {}).items():
        g = gds_key(key)
        tname = spec.get('tech') if isinstance(spec, dict) else spec
        if g and tname:
            gds_from_map.setdefault(str(tname).upper(), g)
    stream, rules = {}, []
    metal_no = 0
    for idx, layer in enumerate(order):
        kind = layer['kind']
        entry = {'name': layer['name'].upper(), 'purpose': 'drawing', 'kind': _VL3D_KIND[kind],
                 'semantic': _VL3D_KIND[kind], 'stackIndex': float(idx)}
        if kind == 'marker':
            entry.update({'routing': False, 'defaultVisible': False})
        else:
            entry.update({'routing': kind != 'diffusion', 'defaultVisible': kind != 'diffusion'})
        if kind == 'metal':
            metal_no += 1
            entry['metal'] = metal_no
        zb, zt = layer.get('zBottomUm'), layer.get('zTopUm')
        if zb is not None and zt is not None and zt > zb:
            entry.update({'zBottomUm': zb, 'zTopUm': zt, 'thicknessUm': round(zt - zb, 6),
                          'thicknessSource': 'rcprobe-tech', 'approximate': False})
        for key in ('conductivitySPerM', 'sheetResistanceOhmSq', 'resistancePerCutOhm', 'cutSizeUm'):
            if layer.get(key) is not None:
                entry[key] = layer[key]
        if kind in ('via', 'contact'):
            lows, ups = _names(layer, 'lowerLayer'), _names(layer, 'upperLayer')
            if len(lows) == 1:
                entry['lowerLayer'] = lows[0]
            elif lows:
                entry['lowerLayers'] = lows
            if len(ups) == 1:
                entry['upperLayer'] = ups[0]
            elif ups:
                entry['upperLayers'] = ups
        free = {}
        if layer.get('rhoVsWidth'):
            free['rhoVsWidth'] = layer['rhoVsWidth']
        for key in ('rhoVsWidthSpacing', 'thicknessVsWidthSpacing', 'widthBiasUm', 'resistancePerCutByLowerOhm'):
            if layer.get(key) is not None:
                free[key] = layer[key]
        if layer.get('cutBy'):
            free['cutBy'] = layer['cutBy']
        if layer.get('resistanceAreaOhmUm2') is not None:
            free['resistanceAreaOhmUm2'] = layer['resistanceAreaOhmUm2']
        if kind == 'diffusion':
            free['kind'] = 'diffusion'
        if free:
            entry['electrical'] = free
        g = gds_key(layer.get('gds')) or gds_from_map.get(layer['name'].upper())
        if g:
            stream[g] = entry
        else:
            props = dict((k, v) for k, v in entry.items() if k not in ('name', 'purpose'))
            rules.append({'layers': [entry['name']], 'properties': props})
    profile = {'schemaVersion': 1, 'id': _profile_id(profile_id or doc.get('name')), 'version': 1,
               'extends': 'generic',
               'match': {'technologyLibraries': [], 'aliases': [], 'designLibraries': [], 'layerSignatures': []},
               'streamLayers': stream, 'rules': rules}
    if doc.get('dielectrics'):
        profile['dielectrics'] = [dict((k, d[k]) for k in ('name', 'zBottomUm', 'zTopUm', 'epsilonR') if k in d)
                                  for d in doc['dielectrics'] if d.get('zTopUm', 0) - d.get('zBottomUm', 0) < 500]
    sub = doc.get('substrate') or {}
    sub = dict((k, sub[k]) for k in ('zTopUm', 'epsilonR', 'resistivityOhmCm') if sub.get(k) is not None)
    if sub:
        profile['substrate'] = sub
    extras = {}
    if text_layers:
        extras['textLayers'] = text_layers
    if doc.get('aliases'):
        extras['aliases'] = doc['aliases']
    if doc.get('assumed'):
        extras['assumed'] = list(doc['assumed'])
    if extras:
        profile['electricalExtras'] = extras
    return profile
