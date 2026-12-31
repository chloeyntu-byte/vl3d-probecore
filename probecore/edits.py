"""An edit of a layout as data: enough to make the session of the new version without reading its file.

What ``POST /session`` takes as ``changed`` (docs/SERVICE.md)::

    {"shapes": {"added":   [numbers in the new layout, ascending],
                "removed": [numbers in the earlier one, ascending],
                "content": [the added shapes, as in the layout JSON, in the order of "added"]},
     "runs": [[earlier number, new number, how many], ...],                  optional: the others, when they changed places
     "rest": {top-level fields of the layout JSON that are not as they were: pins, instances, ...},
     "exportId": "..."}                                                      optional

A list of changes the exporter wrote beside a layout (``<name>.delta.json``, schema ``vl3d.layout-delta.v1``) says the same in its
own words and is taken as well, sent as ``changed`` or found on disk.

``between`` makes the request from the file of the new version and the earlier layout: what a client has to send, and what the
tests compare with. ``verify`` looks at the file afterwards.
"""
from __future__ import division

import json
import os

import numpy as np

from .digest import _side_digest, shape_digests
from .errors import ProbeError
from .jsonutil import no_gc, parse_json
from .layout import EXPORT_ID, Layout, LayoutText, match

DELTA = 'vl3d.layout-delta.v1'
MOST_SIDECAR = 64 << 20               # bytes of a list of changes worth reading
HEAD = 1 << 20                        # of a layout file, in which its exportId is looked for
# field of the layout JSON -> attribute of Layout: what a computation can depend on, besides the shapes
FIELDS = {'cell': 'cell', 'library': 'library', 'layers': 'layers_info', 'instances': 'instances', 'deviceScopes': 'device_scopes',
          'pins': 'pins', 'labels': 'labels', 'texts': 'labels', 'technology': 'technology'}


def standard(changed):
    """``changed`` in the words of the header above: ``(shapes, rest, export id, id of the version it starts from)``, or ``None`` when it does
    not say everything (a client that knows the numbers only)."""
    if not isinstance(changed, dict):
        return None
    control = changed.get('vl3dDelta')
    if isinstance(control, dict):
        if control.get('schema') != DELTA:
            return None
        known = set(control.get('same') or []) | {'shapes', 'vl3dDelta'}
        rest = dict((k, v) for k, v in changed.items() if k not in known)
        if [k for k in control.get('keys') or [] if k not in known and k not in rest]:
            return None                                                      # a field changed and is not in it
        gone = [k for k in FIELDS if k != 'texts' and k not in (control.get('keys') or [])]
        rest.update((k, None) for k in gone)                             # a field the new file does not have at all
        return dict(control, content=changed.get('shapes') or []), rest, control.get('to'), control.get('from')
    shapes = changed.get('shapes')
    if not isinstance(shapes, dict) or not isinstance(shapes.get('content'), list) or not isinstance(changed.get('rest'), dict):
        return None
    return dict(shapes, runs=changed.get('runs')), changed['rest'], changed.get('exportId') or changed['rest'].get('exportId'), None


def _numbers(values):
    out = np.asarray(values if values is not None else [], dtype=np.int64).reshape(-1)
    if len(out) and (out[0] < 0 or (np.diff(out) <= 0).any()):
        raise ValueError('not ascending')
    return out


def source_numbers(shapes, n_old):
    """Earlier number of every shape of the new layout, -1 = new. ``ValueError`` when the lists contradict each other."""
    added, removed = _numbers(shapes.get('added')), _numbers(shapes.get('removed'))
    n_new = n_old - len(removed) + len(added)
    if shapes.get('shapeCount') not in (None, n_new) or len(added) and added[-1] >= n_new or len(removed) and removed[-1] >= n_old:
        raise ValueError('counts')
    src = np.full(n_new, -1, dtype=np.int64)
    if shapes.get('runs') is not None:
        runs = np.asarray(shapes['runs'], dtype=np.int64).reshape(-1, 3)
        old, new, n = runs.T
        if len(runs) and ((runs < 0).any() or (old + n > n_old).any() or (new + n > n_new).any()):
            raise ValueError('runs')
        step = np.arange(n.sum()) - np.repeat(np.cumsum(n) - n, n)
        to, came = np.repeat(new, n) + step, np.repeat(old, n) + step
        src[to] = came
        if len(np.unique(to)) != len(to) or len(np.unique(came)) != len(came) or len(to) != n_new - len(added):
            raise ValueError('runs')
    else:
        stay_new, stay_old = np.ones(n_new, dtype=bool), np.ones(n_old, dtype=bool)
        stay_new[added], stay_old[removed] = False, False
        src[stay_new] = np.nonzero(stay_old)[0]
    if (src[added] >= 0).any() or np.isin(removed, src).any():
        raise ValueError('a shape is both')
    return src


def apply(base, changed):
    """``(layout, earlier number of every shape)`` of the version ``changed`` describes, made from the earlier ``base``; ``None``
    when the description is not complete or does not fit. Nothing is read."""
    got = standard(changed)
    if got is None:
        return None
    shapes, rest, export_id, _ = got
    try:
        src = source_numbers(shapes, base.n_shapes)
        content = shapes['content']
        if len(content) != int((src < 0).sum()) or not all(isinstance(s, dict) for s in content):
            return None
        payload = None
        if any(k in FIELDS or k == 'units' for k in rest):
            payload = dict((field, getattr(base, name)) for field, name in FIELDS.items() if field != 'texts')
            payload['labels'] = base.labels[:len(base.labels) - len(base.added_labels)]
            payload.update((k, v) for k, v in rest.items() if k in FIELDS or k == 'units')
            if rest.get('texts') and not rest.get('labels'):
                payload['labels'] = rest['texts']
        with no_gc():
            out = base.patched(src, content, payload)
    except (ValueError, TypeError, IndexError, KeyError, OverflowError):
        return None
    out.export_id = export_id
    out.carry_text(base, src, payload is None)
    shape_digests(out, base, src)
    return out, src


def between(base, raw):
    """The ``changed`` that makes the layout in the file ``raw`` (its bytes, uncompressed) out of the earlier layout ``base``."""
    doc = parse_json(raw)
    if not isinstance(doc, dict) or not isinstance(doc.get('shapes'), list):
        raise ProbeError('RCP-E1002', 'layout JSON has no shapes array (expected schema-v2)')
    new = Layout(doc)
    src = match(shape_digests(base), shape_digests(new))
    there = src[src >= 0]
    gone = np.ones(base.n_shapes, dtype=bool)
    gone[there] = False
    added = np.nonzero(src < 0)[0].tolist()
    out = {'shapes': {'added': added, 'removed': np.nonzero(gone)[0].tolist(), 'content': [doc['shapes'][i] for i in added]}, 'rest': {}}
    if (np.diff(there) <= 0).any():                                       # some changed places
        at = np.nonzero(src >= 0)[0]
        first = np.nonzero(np.concatenate([[True], (np.diff(there) != 1) | (np.diff(at) != 1)]))[0]
        out['runs'] = np.stack([there[first], at[first], np.diff(np.append(first, len(at)))], axis=1).tolist()
    was = dict((name, getattr(base, name)) for name in set(FIELDS.values()))
    was['labels'] = base.labels[:len(base.labels) - len(base.added_labels)]
    for field, name in FIELDS.items():
        if field != 'texts' and getattr(new, name) != was[name]:
            out['rest'][field] = getattr(new, name)
    if new.export_id:
        out['exportId'] = new.export_id
    return out


def beside(path):
    """The list of changes the exporter wrote beside the layout file ``path``: ``(from, changed)``, or ``None`` when there is none
    or it leads to another version than the one in the file."""
    text = str(path)
    plain = text[:-3] if text.endswith('.gz') else text
    side = plain[:-len('.json')] + '.delta.json' if plain.endswith('.json') else None
    try:
        if side is None or side == plain or os.path.getsize(side) > MOST_SIDECAR:
            return None
        with open(side, 'rb') as handle:
            changed = json.loads(handle.read().decode('utf-8'))
        control = changed['vl3dDelta']
        if control['schema'] != DELTA or not control['to'] or export_id_of(text) != control['to']:
            return None
        return control['from'], changed
    except (OSError, EOFError, ValueError, KeyError, TypeError):
        return None


def export_id_of(path):
    """The ``exportId`` near the beginning of a layout file, or ``None``."""
    import gzip
    with (gzip.open(path, 'rb') if str(path).endswith('.gz') else open(path, 'rb')) as handle:
        found = EXPORT_ID.search(handle.read(HEAD))
    return found.group(1).decode('ascii') if found else None


def verify(layout, raw):
    """Whether ``layout``, made without it, is what the file ``raw`` says; it then also knows the file's text, so that a later
    version can be read as an edit. ``None``: cannot be told without reading it in full."""
    text = LayoutText.of(raw)
    if text is None:
        return None
    if len(text.hashes) != layout.n_shapes:
        return False
    seen = layout.fingerprint()
    if seen is not None:
        text.learn(seen)
    todo = np.nonzero(text.hashes != seen.hashes)[0] if seen is not None else np.arange(layout.n_shapes)
    if len(todo) > 0.2 * layout.n_shapes + 1000:
        return None
    try:
        with no_gc():
            some = Layout({'shapes': json.loads('[%s]' % ','.join('{%s}' % text.parts[i].decode('utf-8') for i in todo.tolist()))})
            if (shape_digests(some) != shape_digests(layout)[todo]).any():
                return False
            if seen is None or seen.head_hash != text.head_hash:
                head = Layout(json.loads(text.head.decode('utf-8')))
                head.add_labels(layout.added_labels)
                if _side_digest(head) != _side_digest(layout) or head.layers_info != layout.layers_info or head.technology != layout.technology:
                    return False
    except (ValueError, ProbeError):
        return False
    layout.text = text.forget_text()
    return True

