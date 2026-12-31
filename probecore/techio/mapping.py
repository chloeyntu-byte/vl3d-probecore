"""Layer-name mapping between a layout and a technology: suggestion and stream layer maps.

``suggest_map(layout, tech)`` proposes ``{layout layer: {tech, role, confidence, reasons}}``
from, in order of strength:

1. the stream layer/datatype a technology layer declares (``gds``);
2. the layer name (exact, then a normalised comparison such as ``metal1`` ~ ``M1``), also
   through a Cadence stream layer map file (``name purpose layer datatype`` lines) when the
   layout only has numbers;
3. geometry: a layer whose shapes are mostly identical small squares is a cut; the two layers
   its cuts land on, and the technology cut joining the corresponding layers, identify each
   other; iterated so a chain of vias orders a stack of unnamed metals;
4. among unnamed layers under a contact, the one with the narrower shapes is taken as poly
   (gates), the other as diffusion.

Nothing in here knows a particular process. Every suggestion carries a confidence and the
reasons; the user confirms (or edits) the map before it is used (``--layer-map``).
"""
from __future__ import division

import collections
import io

import numpy as np

from ..tech import gds_key, load_tech
from .stack import guess_conductor_kind, norm_name

# Generic words in layer names that mark layers which are never conductors or cuts
# (implants, wells, dummies, blockages, markers, text) - not process data.
NON_CONDUCTOR_WORDS = ('IMP', 'IMPLANT', 'WELL', 'DUM', 'DUMMY', 'BLK', 'BLOCK', 'MARK', 'MARKER', 'TXT', 'TEXT',
                       'BOUND', 'PRBOUND', 'EXCL', 'EXCLUDE', 'NOFILL', 'LOGO', 'ID', 'DMY', 'FILL',
                       # usual abbreviations of wells and implants
                       'NW', 'PW', 'DNW', 'NP', 'PP', 'SN', 'SP', 'NIMP', 'PIMP', 'NPLUS', 'PPLUS')

CUT_FRACTION = 0.6      # share of a layer's boxes that must have the same size to look like cuts
CUT_MAX_UM = 4.0        # cuts are small


TEXT_PURPOSES = ('pin', 'text', 'label', 'net', 'txt')


class StreamMap(dict):
    """{"L/D": layer name} plus ``purpose`` {"L/D": purpose} from a Cadence stream layer map."""

    def __init__(self, *args, **kwargs):
        dict.__init__(self, *args, **kwargs)
        self.purpose = {}


def read_stream_map(path):
    """Cadence-style stream layer map -> {"L/D": name}. Lines: ``name purpose layer datatype``."""
    out = StreamMap()
    with io.open(path, 'r', encoding='latin-1') as handle:
        for line in handle:
            line = line.split('#', 1)[0].split(';', 1)[0].strip()
            toks = line.split()
            if len(toks) < 4:
                continue
            name, purpose, num, dt = toks[0], toks[1], toks[2], toks[3]
            if not (num.isdigit() and dt.isdigit()):
                continue
            key = '%d/%d' % (int(num), int(dt))
            if purpose.lower() in ('drawing', 'drw', 'dg') or key not in out:
                out[key] = name
                out.purpose[key] = purpose.lower()
    return out


def _root(name):
    """Letters of a name without trailing digits (POLY1 -> POLY); '' for one- or two-letter roots."""
    letters = ''.join(ch for ch in str(name).upper() if ch.isalpha())
    return letters if len(letters) >= 3 else ''


def _layer_stats(layout):
    stats = collections.OrderedDict()
    info = dict((str(l.get('name') or '').upper(), l) for l in layout.layers_info if isinstance(l, dict))
    idx = collections.defaultdict(list)
    for i, name in enumerate(layout.shape_layer):
        if layout.shape_purpose[i] in ('pin', 'label', 'text', 'boundary'):
            continue
        idx[name].append(i)
    for name, ids in idx.items():
        ids = np.asarray(ids, dtype=np.int64)
        bb = layout.shape_bbox[ids]
        ok = np.isfinite(bb).all(axis=1)
        ids, bb = ids[ok], bb[ok]
        if not len(ids):
            continue
        w = bb[:, 2] - bb[:, 0]
        h = bb[:, 3] - bb[:, 1]
        short = np.minimum(w, h)
        isbox = layout.shape_isbox[ids]
        sizes = collections.Counter((round(float(a), 3), round(float(b), 3))
                                    for a, b in zip(np.minimum(w, h)[isbox], np.maximum(w, h)[isbox]))
        modal, count = sizes.most_common(1)[0] if sizes else ((0, 0), 0)
        cut_like = bool(isbox.sum() and count >= CUT_FRACTION * len(ids) and 0 < modal[1] <= CUT_MAX_UM
                        and modal[1] <= 3 * modal[0])
        li = info.get(name, {})
        gk = None
        if li.get('layerNumber') is not None and li.get('datatype') is not None:
            gk = gds_key([li['layerNumber'], li['datatype']])
        stats[name] = {'name': name, 'shapes': int(len(ids)), 'gds': gk or gds_key(name), 'bbox': bb,
                       'ids': ids, 'cutLike': cut_like, 'modalSize': list(modal), 'medianShortUm':
                       float(np.median(short)) if len(short) else 0.0,
                       'kind': str(li.get('kind') or '').lower(),
                       'z': None if li.get('approximate', True) else li.get('zBottomUm')}
    return stats


def _landing(stats, cut, others, sample=300):
    """{layer: hits} of other layers containing the centres of a sample of the cut's shapes."""
    bb = cut['bbox']
    if len(bb) > sample:
        pick = np.linspace(0, len(bb) - 1, sample).astype(np.int64)
        bb = bb[pick]
    eps = 1e-6
    hits = {}
    for name, st in others.items():
        if name == cut['name'] or st['cutLike'] or st.get('nonConductor'):
            continue
        b = st['bbox']
        n = 0
        for x0, y0, x1, y1 in bb:
            # a cut lies entirely inside a shape of each layer it connects (an implant or well
            # encloses the cut's landing layers instead)
            if np.any((b[:, 0] <= x0 + eps) & (b[:, 2] >= x1 - eps) & (b[:, 1] <= y0 + eps) & (b[:, 3] >= y1 - eps)):
                n += 1
        if n:
            hits[name] = n / float(len(bb))
    return hits


def _non_conductor_name(name):
    import re
    words = [w for w in re.split(r'[^A-Z]+', str(name or '').upper()) if w]
    flat = ''.join(words)
    ends = ('IMP', 'WELL', 'DUMMY', 'BLOCK', 'MARK', 'EXCL', 'DMY', 'BLK', 'TXT', 'TEXT')
    starts = ('DUM', 'DMY', 'DM', 'EXCL', 'BLK')
    return any(w in NON_CONDUCTOR_WORDS or w.endswith(ends) or w.startswith(starts) for w in words) or \
        flat.endswith(ends)


def suggest_map(layout, tech_source, stream_map=None):
    """Return {'layers': {layout name: suggestion}, 'unmapped': [...], 'techUnused': [...]}."""
    tech = load_tech(tech_source) if not hasattr(tech_source, 'layers') else tech_source
    stats = _layer_stats(layout)
    names = stream_map if stream_map is not None else StreamMap()
    purposes = getattr(names, 'purpose', {})
    numbers = dict((n.upper(), g) for g, n in names.items() if purposes.get(g) in ('drawing', 'drw', 'dg'))
    for lname, st in stats.items():
        if not st['gds']:                                # an exported layout has names only: the map gives the numbers
            st['gds'] = numbers.get(lname.upper())
        label = names.get(st['gds']) if st['gds'] else None
        st['textPurpose'] = bool(st['gds'] and purposes.get(st['gds']) in TEXT_PURPOSES)
        st['nonConductor'] = (_non_conductor_name(label or lname) or st['textPurpose']) and \
            lname.upper() not in tech.layers and not (st['gds'] and st['gds'] in tech.gds_index())
        if st['nonConductor']:
            st['cutLike'] = False
    tlayers = dict((l.name, l) for l in tech.layers.values())
    gidx = tech.gds_index()
    norm_index = collections.defaultdict(list)
    for t in tlayers.values():
        norm_index[norm_name(t.name)].append(t.name)
    for a, t in tech.aliases.items():
        if t in tlayers:
            norm_index[norm_name(a)].append(t)
    out = collections.OrderedDict()

    def put(lname, tname, conf, reason):
        cur = out.get(lname)
        if cur and cur.get('create'):
            return
        if cur and cur['confidence'] >= conf:
            if cur['tech'] == tname and reason not in cur['reasons']:
                cur['reasons'].append(reason)
            return
        t = tlayers[tname]
        out[lname] = {'tech': tname, 'role': t.kind, 'confidence': round(conf, 2), 'reasons': [reason]}
    # 1-2: stream numbers and names
    for lname, st in stats.items():
        g = st['gds']
        if g and g in gidx:
            put(lname, gidx[g], 0.99, 'stream layer %s matches the technology layer %s' % (g, gidx[g]))
        if st.get('nonConductor'):
            continue
        if lname in tlayers:
            put(lname, lname, 0.95, 'same name')
        elif tech.aliases.get(lname) in tlayers:
            put(lname, tech.aliases[lname], 0.95, 'technology alias')
        cands = norm_index.get(norm_name(lname), [])
        if len(set(cands)) == 1:
            put(lname, cands[0], 0.85, 'name %s ~ %s' % (lname, cands[0]))
        if g and g in names:
            nm = names[g]
            hit = [t for t in tlayers if t == nm.upper()] or list(set(norm_index.get(norm_name(nm), [])))
            if len(hit) == 1:
                put(lname, hit[0], 0.8, 'stream map names %s "%s" ~ %s' % (g, nm, hit[0]))
            else:
                root = [t for t in tlayers if _root(t) and _root(t) == _root(nm)]
                if len(root) == 1:
                    put(lname, root[0], 0.6, 'stream map name "%s" resembles %s' % (nm, root[0]))
        if lname not in out:
            root = [t for t in tlayers if _root(t) and _root(t) == _root(lname)]
            if len(root) == 1:
                put(lname, root[0], 0.6, 'name %s resembles %s' % (lname, root[0]))
    # role sanity: a cut-looking layer mapped to a conductor (or the reverse) loses confidence
    for lname, sug in out.items():
        t = tlayers[sug['tech']]
        if stats[lname]['cutLike'] != t.is_cut and stats[lname]['shapes'] >= 20:
            sug['confidence'] = round(sug['confidence'] * 0.6, 2)
            sug['reasons'].append('geometry looks like %s but the technology layer is a %s'
                                  % ('cuts' if stats[lname]['cutLike'] else 'wiring', t.kind))
    def _other_cuts(lname, cut, becomes=None):
        """Cut layers that land on ``lname`` a fifth as much as ``cut`` does or more, though the technology layer it would be
        is no end of theirs. The metal of a plate or a wire meets the cuts next to it; a marker covers whole devices."""
        mine = _landing(stats, stats[cut], {lname: stats[lname]}).get(lname, 0.0)
        found = []
        for n, st in stats.items():
            if not st['cutLike'] or n == cut or st['shapes'] < 4:
                continue
            t = tlayers.get(out[n]['tech']) if n in out else None
            if t is not None and becomes is not None and becomes in t.lower + t.upper:
                continue
            if _landing(stats, st, {lname: stats[lname]}).get(lname, 0.0) > 0.2 * mine:
                found.append(n)
        return found

    # 3-4: geometry, iterated so newly identified layers help the next round
    for _ in range(4):
        changed = False
        for lname, st in stats.items():
            if not st['cutLike']:
                continue
            hits = _landing(stats, st, stats)
            top = sorted(hits.items(), key=lambda kv: -kv[1])[:3]
            land = [n for n, f in top if f >= 0.3]
            if len(land) < 2:
                continue
            mapped = [(n, out[n]['tech']) for n in land if n in out and tlayers[out[n]['tech']].is_conductor]
            unm = [n for n in land if n not in out and not stats[n].get('nonConductor')]
            if lname not in out and len(mapped) == 1 and unm:
                # one side known: the technology cut on that conductor whose other side has as many
                # (still unassigned) layers as there are unknown landing layers
                known = mapped[0][1]
                taken = set(s['tech'] for s in out.values())
                cands = []
                for t in tlayers.values():
                    if not t.is_cut or t.name in taken or known not in t.lower + t.upper:
                        continue
                    other = [n for n in (t.lower if known in t.upper else t.upper) if n not in taken]
                    if len(other) == len(unm):
                        cands.append(t.name)
                if len(cands) == 1:
                    put(lname, cands[0], 0.6, 'its cuts land on %s and %d unidentified layer(s)'
                        % (mapped[0][0], len(unm)))
                    changed = True
            if lname not in out and len(mapped) >= 2:
                # stacked vias land on every metal of the stack: only a cut that stands out is one
                fits = []
                metal = [(f, n, out[n]['tech']) for n, f in hits.items() if f >= 0.3 and n in out and n in stats]
                for t in tlayers.values():
                    ends = [[(f, n) for f, n, m in metal if m in side] for side in (t.lower, t.upper)] if t.is_cut else [[]]
                    if all(ends):
                        fits.append((min(max(e) for e in ends)[0], t.name, [max(e)[1] for e in ends]))
                fits.sort(key=lambda f: -f[0])
                if fits and (len(fits) == 1 or fits[1][0] < 0.9 * fits[0][0]):
                    put(lname, fits[0][1], 0.75, 'its cuts land on %s' % ' and '.join(fits[0][2]))
                    changed = True
            if lname in out and tlayers[out[lname]['tech']].is_cut and unm:
                cut_t = tlayers[out[lname]['tech']]
                have = set(t for _, t in mapped)
                missing = [n for n in cut_t.lower + cut_t.upper if n not in have and n in tlayers]
                if len(unm) == 1 and len(missing) == 1:
                    others = _other_cuts(unm[0], lname, missing[0])
                    if others:
                        put(unm[0], missing[0], 0.2, 'the %s cuts land on it, but so do those of %s: rather a marker'
                            % (lname, ', '.join(others)))
                    else:
                        put(unm[0], missing[0], 0.7, 'the %s cuts land on it' % lname)
                    changed = True
                elif len(unm) >= 2 and len(missing) >= 2:
                    kinds = dict((n, tlayers[n].kind) for n in missing)
                    poly = [n for n in missing if kinds[n] == 'poly']
                    diff = [n for n in missing if kinds[n] == 'diffusion']
                    if poly and diff:
                        a, b = sorted(unm[:2], key=lambda n: stats[n]['medianShortUm'])
                        put(a, poly[0], 0.5, 'under the %s contacts, narrower shapes (gates)' % lname)
                        put(b, diff[0], 0.5, 'under the %s contacts, wider shapes' % lname)
                        changed = True
        if not changed:
            break
    # layers the technology does not describe at all (an EMX file without front-end layers, say):
    # propose creating them by role, with nominal geometry that is reported as assumed
    new = collections.OrderedDict()
    metals = sorted([t for t in tlayers.values() if t.kind == 'metal' and t.zb is not None], key=lambda t: t.zb)
    floor = metals[0].zb if metals else None
    taken = set(sv['tech'] for sv in out.values())
    for want_cut in (False, True):
        for lname, st in stats.items():
            if lname in out or lname in new or st.get('nonConductor') or st['shapes'] < 1 or \
                    st['cutLike'] != want_cut:
                continue
            label = names.get(st['gds']) if st['gds'] else None
            word = label or lname
            kind = guess_conductor_kind(word)
            if st['cutLike']:
                hits = _landing(stats, st, stats)
                land = [n for n, f in sorted(hits.items(), key=lambda kv: -kv[1]) if f >= 0.05]
                often = max([0.8] + [0.95 * f for f in hits.values()])
                ups = [out[n]['tech'] for n in land if hits[n] >= often and n in out and
                       tlayers[out[n]['tech']].kind == 'metal']
                lows = [n for n in land if (n in new or n not in out) and not stats[n]['cutLike'] and
                        guess_conductor_kind(names.get(stats[n]['gds']) or n) in ('poly', 'diffusion')]
                # (a via above has metal on both sides, and a gate or active area under it only now and then)
                known = any(tlayers[v['tech']].kind == 'contact' for v in out.values())
                if len(ups) == 1 and not known and sum(hits[n] for n in lows) >= 0.8 and floor is not None:
                    up = ups[0]
                    new[lname] = {'tech': str(word).upper(), 'role': 'contact', 'lowerLayers': lows,
                                  'upperLayers': [up],
                                  'confidence': 0.4, 'create': True,
                                  'reasons': ['not in the technology; small square cuts from %s down to %s'
                                              % (up, ', '.join(lows))]}
                continue
            if kind == 'metal' and not st['cutLike']:
                # an unknown plate that mapped cuts land on from above (a capacitor top plate between
                # two metals): create it inside the gap of that cut, which then also lands on it
                for cl, cs in out.items():
                    ct = tlayers.get(cs['tech'])
                    if ct is None or not ct.is_cut or not stats[cl]['cutLike'] or not ct.lower or not ct.upper:
                        continue
                    f = _landing(stats, stats[cl], {lname: st}).get(lname, 0.0)
                    if f < 0.02:
                        continue
                    # a top plate sits on its bottom plate: most of its shapes lie inside the lower metal
                    # (device-marker regions do not)
                    lower_l = [n for n, sv in out.items() if sv['tech'] in ct.lower and n in stats]
                    inside = max([_landing(stats, dict(st, cutLike=False), {n: dict(stats[n], cutLike=False,
                                                                                     nonConductor=False)}).get(n, 0.0)
                                  for n in lower_l] or [0.0])
                    if inside < 0.5 or _other_cuts(lname, cl):
                        continue
                    lo = max((tlayers[n].zt for n in ct.lower if n in tlayers and tlayers[n].zt is not None),
                             default=None)
                    hi = min((tlayers[n].zb for n in ct.upper if n in tlayers and tlayers[n].zb is not None),
                             default=None)
                    if lo is None or hi is None or hi <= lo:
                        continue
                    zb, zt = round(lo + 0.35 * (hi - lo), 4), round(lo + 0.5 * (hi - lo), 4)
                    new[lname] = {'tech': str(word).upper(), 'role': 'metal', 'zBottomUm': zb, 'zTopUm': zt,
                                  'confidence': 0.35, 'create': True,
                                  'reasons': ['not in the technology; %d%% of the %s cuts land on it: a plate inside '
                                              'the %s gap, nominal z %g..%g um (assumed); %s also lands on it'
                                              % (round(100 * f), cl, ct.name, zb, zt, ct.name)],
                                  'extendCut': (cl, ct.name)}
                    break
                if lname in new:
                    continue
            if kind in ('poly', 'diffusion') and floor is not None and str(word).upper() not in taken:
                if kind == 'poly':
                    zb, zt = round(0.35 * floor, 4), round(0.5 * floor, 4)
                else:
                    zb, zt = 0.0, round(min(0.05, 0.1 * floor), 4)
                new[lname] = {'tech': str(word).upper(), 'role': kind, 'zBottomUm': zb, 'zTopUm': zt,
                              'confidence': 0.4, 'create': True,
                              'reasons': ['not in the technology; name "%s" reads as %s; nominal z %g..%g um under the '
                                          'lowest metal (assumed)' % (word, kind, zb, zt)]}
    for lname, spec in new.items():
        ext = spec.pop('extendCut', None)
        if ext and ext[0] in out:
            cut_t = tlayers[ext[1]]
            out[ext[0]]['lowerLayers'] = list(cut_t.lower) + [spec['tech']]
            out[ext[0]]['upperLayers'] = list(cut_t.upper)
            out[ext[0]]['reasons'].append('also lands on %s (created plate)' % spec['tech'])
        if spec['role'] == 'contact':
            spec['lowerLayers'] = [new[n]['tech'] if n in new else n for n in spec['lowerLayers']]
            if not all(n in [v['tech'] for v in new.values()] for n in spec['lowerLayers']):
                continue
        out[lname] = spec
    # mapped cut layers whose cuts also land on mapped conductors the technology cut does not list
    for lname, sug in out.items():
        t = tlayers.get(sug['tech'])
        if t is None or not t.is_cut or not stats[lname]['cutLike']:
            continue
        hits = _landing(stats, stats[lname], stats)
        extra = []
        for n, f in sorted(hits.items(), key=lambda kv: -kv[1]):
            if f >= 0.02 and n in out and out[n]['tech'] in tlayers and tlayers[out[n]['tech']].is_conductor:
                tn = out[n]['tech']
                if tn not in t.lower + t.upper and tn not in extra:
                    extra.append(tn)
        if extra:
            ends = set(t.lower + t.upper)
            lows = list(t.lower)
            ups = list(t.upper)
            zl = [tlayers[n] for n in lows if n in tlayers and tlayers[n].zb is not None]
            zu = [tlayers[n] for n in ups if n in tlayers and tlayers[n].zb is not None]
            kept = []
            for tn in extra:
                x = tlayers[tn]
                if x.zb is None or not zl or not zu:
                    continue
                tol = 1e-3
                # a cut cannot reach past its own endpoints: an extra lower layer lies between the lowest
                # lower endpoint and the upper ones, an extra upper layer between the lower ones and the top
                if min(l.zb for l in zl) - tol <= x.zb and x.zt <= min(u.zb for u in zu) + tol:
                    lows.append(tn)
                    kept.append(tn)
                elif x.zb >= max(l.zt for l in zl) - tol and x.zt <= max(u.zt for u in zu) + tol:
                    ups.append(tn)
                    kept.append(tn)
            extra = kept
        if extra:
            sug['lowerLayers'], sug['upperLayers'] = lows, ups
            sug['reasons'].append('its cuts also land on %s, which the technology cut %s does not list (%s); '
                                  'endpoints extended' % (', '.join(extra), t.name, ', '.join(sorted(ends))))
    # text-label layers: a label layer the stream map declares as the pin/text purpose of a layer
    text = collections.OrderedDict()
    purposes = getattr(names, 'purpose', {})
    drawn = dict((v.upper(), k) for k, v in names.items() if purposes.get(k, 'drawing') in ('drawing', 'drw', 'dg'))
    label_layers = collections.Counter(str(l.get('layer')) for l in layout.labels if isinstance(l, dict))
    for key, count in label_layers.items():
        g = gds_key(key)
        target = None
        if g and g in gidx:
            continue                                  # labels drawn on a conductor's own layer
        text_name = None
        if g and g in names:
            import re
            m = re.match(r'^(.+?)[_]?(TXT|TEXT|LBL|LABEL)$', names[g].upper())
            if m:
                text_name = m.group(1)
        if g and g in names and (purposes.get(g) in TEXT_PURPOSES or text_name):
            base = drawn.get(text_name or names[g].upper())
            target = gidx.get(base) if base else None
            if target is None:
                for lname, sug in out.items():
                    if stats[lname]['gds'] == base:
                        target = sug['tech']
            if target is None:
                hit = list(set(norm_index.get(norm_name(text_name or names[g]), [])))
                target = hit[0] if len(hit) == 1 else None
        if target:
            text[key] = {'tech': target, 'labels': count,
                         'reason': ('stream map: %s is the %s purpose of %s' % (g, purposes.get(g), names[g]))
                         if not text_name else 'stream map name %s = text of %s' % (names[g], text_name)}
    unmapped = [{'layer': n, 'shapes': st['shapes'],
                 'looksLike': 'pin/text purpose (by stream map)' if st.get('textPurpose') else
                 'implant/well/marker (by name)' if st.get('nonConductor') else
                 ('cut' if st['cutLike'] else 'wiring'),
                 'gds': st['gds'], 'streamMapName': names.get(st['gds'])}
                for n, st in stats.items() if n not in out]
    used = set(sv['tech'] for sv in out.values())
    unused = [t.name for t in tlayers.values() if t.name not in used and t.kind != 'marker']
    for lname, sug in out.items():
        sug['shapes'] = stats[lname]['shapes']
        if stats[lname]['cutLike']:
            sug['cutSizeUm'] = stats[lname]['modalSize']
    return {'layers': out, 'textLayers': text, 'unmapped': unmapped, 'techUnused': unused}


def map_file(suggestion, min_confidence=0.0):
    """The ``--layer-map`` file content for the suggestions at or above ``min_confidence``."""
    out = collections.OrderedDict()
    for lname, sug in suggestion['layers'].items():
        if sug['confidence'] >= min_confidence:
            out[lname] = {'tech': sug['tech'], 'role': sug['role']}
            if sug.get('create'):
                out[lname]['assumed'] = ['layer not in the technology: created from the layer map with textbook '
                                         'values' + (' and nominal z' if 'zBottomUm' in sug else '')]
                for key in ('zBottomUm', 'zTopUm'):
                    if key in sug:
                        out[lname][key] = sug[key]
            for key in ('lowerLayers', 'upperLayers'):
                if sug.get(key):
                    out[lname][key] = sug[key]
    for key, t in (suggestion.get('textLayers') or {}).items():
        out[key] = {'tech': t['tech'], 'role': 'text'}
    return out


def format_suggestion(sug):
    lines = ['%-14s %-14s %-9s %5s  %s' % ('layout layer', 'tech layer', 'role', 'conf', 'reasons')]
    for lname, s in sug['layers'].items():
        lines.append('%-14s %-14s %-9s %5.2f  %s' % (lname, s['tech'], s['role'], s['confidence'],
                                                    '; '.join(s['reasons'])))
    if sug.get('textLayers'):
        lines.append('')
        lines.append('text-label layers:')
        for key, t in sug['textLayers'].items():
            lines.append('  %-12s -> %-10s (%d labels; %s)' % (key, t['tech'], t['labels'], t['reason']))
    if sug['unmapped']:
        lines.append('')
        lines.append('not mapped (left out of the analysis unless you map them):')
        for u in sug['unmapped']:
            lines.append('  %-14s %6d shapes, looks like %s%s' % (
                u['layer'], u['shapes'], u['looksLike'],
                (', stream map name "%s"' % u['streamMapName']) if u.get('streamMapName') else ''))
    if sug['techUnused']:
        lines.append('')
        lines.append('technology layers with no layout layer: %s' % ', '.join(sug['techUnused']))
    return '\n'.join(lines)

