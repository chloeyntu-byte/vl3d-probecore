"""Pieces the command lines of the core and of the packs share."""
from __future__ import print_function

import contextlib
import json
import os
import sys
import threading
import time

import numpy as np

from .errors import ProbeError


def parse_terminal(text):
    """pin:NAME | shape:IDX | point:X,Y[@LAYER] | box:X0,Y0,X1,Y1[@LAYER] | device:X,Y | device:PATH"""
    kind, _, rest = text.partition(':')
    kind = kind.strip().lower()
    layer = None
    if kind in ('point', 'box') and '@' in rest:
        rest, layer = rest.rsplit('@', 1)
    if kind == 'pin':
        return {'pin': rest}
    if kind == 'shape':
        return {'shape': int(rest)}
    if kind in ('point', 'box'):
        vals = [float(v) for v in rest.split(',')]
        spec = {kind: vals}
        if layer:
            spec['layer'] = layer
        return spec
    if kind == 'device':
        try:
            vals = [float(v) for v in rest.split(',')]
            if len(vals) == 2:
                return {'device': vals}
        except ValueError:
            pass
        return {'device': rest}
    if not rest:
        return {'pin': text}
    raise ProbeError('RCP-E4001', 'bad terminal %r (pin:/shape:/point:/box:/device:)' % text)


def default_port():
    return int(os.environ.get('RCPROBE_PORT') or 5188)


def load_options(value):
    """Session options from the command line: inline JSON or a file."""
    if not value:
        return {}
    if value.strip().startswith('{'):
        return json.loads(value)
    from .jsonutil import read_json_file
    return read_json_file(value)


def add_layout_arguments(p):
    """``LAYOUT`` and the switches that define a layout session."""
    p.add_argument('layout', help='layout: JSON of the viewer (.json, .json.gz), or GDSII / OASIS (.gds, .oas; needs gdstk)')
    p.add_argument('--cell', help='cell of a GDSII / OASIS file that has several at the top')
    p.add_argument('--tech', help='rcprobe.tech.v1 JSON or VL3D layer profile')
    p.add_argument('--labels', help='labels sidecar JSON {labels:[{text,layer,x,y}]}')
    p.add_argument('--options', help='options JSON (file or inline), e.g. {"idealCells":["dev*"]}')
    p.add_argument('--device-mode', choices=('ideal', 'exclude', 'conductor'),
                   help='device interiors: ideal (default), exclude, or treat as conductor')
    p.add_argument('--device-patterns', help='comma-separated instance-master globs marking devices')
    p.add_argument('--ideal-cells', help='comma-separated instance-master globs whose inside is left to their model, e.g. "cap*,res_rf*"')
    p.add_argument('--xcell', help='the list of ideal cells of your sign-off extraction (its first column: layout cells): counts the same ones')
    p.add_argument('--convention', choices=('physical', 'signoff'), help='what counts as whose capacitance: as a field solution has it (default), or as rule-based extractors count')
    p.add_argument('--names', action='append', metavar='FILE', help='names of the schematic: its netlist (CDL, SPICE), an LVS result folder (svdb), a DSPF with coordinates, or a table '
                                                                    '"layout name, schematic name"; may be repeated')
    p.add_argument('--virtual-connect', choices=('all', 'none'), help='join same-named pieces (default all)')
    p.add_argument('--layer-map', help='role-based layer map JSON (see probecore tech suggest-map)')


def open_session(args, factory=None):
    """The session those switches describe; ``factory`` defaults to ``probecore.session.Session``."""
    if factory is None:
        from .session import Session as factory
    opts = load_options(args.options)
    if getattr(args, 'device_mode', None):
        opts['deviceMode'] = args.device_mode
    if getattr(args, 'device_patterns', None):
        opts['devicePatterns'] = [p for p in args.device_patterns.split(',') if p]
    if getattr(args, 'virtual_connect', None):
        opts['virtualConnect'] = args.virtual_connect == 'all'
    if getattr(args, 'layer_map', None):
        opts['layerMap'] = args.layer_map
    if getattr(args, 'ideal_cells', None):
        opts['idealCells'] = [c.strip() for c in args.ideal_cells.split(',') if c.strip()]
    if getattr(args, 'xcell', None):
        opts['idealCells'] = sorted(set((opts.get('idealCells') or []) + read_xcells(args.xcell)))
        opts.setdefault('deviceMode', 'conductor')                 # a transistor that is not on the list is extracted as drawn
    if getattr(args, 'convention', None):
        opts['convention'] = args.convention
    from .layout import load_layout
    from .netnames import names_for, read
    layout = load_layout(args.layout, labels=args.labels, top=getattr(args, 'cell', None))
    sources, notes = [read(path) for path in getattr(args, 'names', None) or []], []
    if not opts.get('idealCells') and not layout.device_scopes:       # nothing says which cells are devices, except the netlist
        cells = cells_with_wiring(layout, [m for source in sources for m in source.models()], args.tech, opts.get('layerMap'))
        if cells:
            opts['idealCells'] = sorted(cells)
            notes.append('devices with wiring of their own, by the netlist: %s; it is left to their models (--ideal-cells, --xcell: others)' % ', '.join(sorted(set(cells.values()))))
    session = factory(layout, tech=args.tech, options=opts)
    session.schematic, session.notes = {}, notes
    if sources:
        from .aliases import aliases
        session.schematic, report = names_for(session, sources, getattr(args, 'cell', None))
        aliases(session).set('file', session.schematic)
        notes += ['%d nets have their names from %s (%s)' % (r['nets'], r['file'], r['how']) for r in report]
    return session


def cells_with_wiring(layout, models, tech=None, layer_map=None):
    """``{layout cell: model}``: the cells drawn for ``models`` that bring metal of their own, as capacitors and RF transistors do. One that is drawn on poly or diffusion with nothing
    but its contacts and the first metal over them - a resistor, a plain transistor - is extracted as drawn: its model does not have those."""
    from .netnames import model_of
    from .tech import load_tech
    masters = {}
    for inst in layout.instances:
        cell, path = str((inst.get('master') or {}).get('cell') or inst.get('cell') or ''), inst.get('hierPath')
        if path and model_of(cell, models):
            masters.setdefault(cell, path)                      # one of each is enough
    if not masters:
        return {}
    known = load_tech(tech, layout.layers_info, layer_map=layer_map, layout=layout)
    (paths, at), (layers, on) = layout.codes('path'), layout.codes('layer')
    out = {}
    for cell, path in masters.items():
        inside = np.array([p == path or str(p).startswith(path + '/') for p in paths] or [False])[at]
        kinds = [(known.layer(layers[k]), layers[k]) for k in np.unique(on[inside])]
        metals = set(l.name for l, _ in kinds if l is not None and l.kind == 'metal')
        if len(metals) > 1 or metals and not any(l is not None and l.kind in ('poly', 'diffusion') for l, _ in kinds):
            out[cell] = model_of(cell, models)
    return out


def read_xcells(path):
    """Patterns of layout cells from the list of ideal cells an extraction uses: the first word of every line."""
    try:
        with open(path) as handle:
            lines = handle.read().splitlines()
    except OSError:
        raise ProbeError('RCP-E1001', 'list of cells not found: %s' % os.path.basename(path))
    out = [line.split()[0] for line in lines if line.strip() and line.strip()[0] not in '#/' and not line.strip().startswith('* ')]
    if not out:
        raise ProbeError('RCP-E4001', 'no cells in %s' % os.path.basename(path))
    return out


STAGES = {'shapes': 'reading the shapes', 'connect': 'what is connected', 'names': 'net names', 'prepare': 'preparing', 'nets': 'nets', 'tables': 'edge tables of the technology',
          'fields': 'capacitances', 'sums': 'adding up', 'mesh': 'resistance mesh', 'solve': 'solving', 'spacing': 'spacings', 'read': 'reading the waveforms',
          'map': 'finding the devices', 'write': 'writing'}
QUIET, LINE = 2.0, 10.0              # seconds without a word; between two lines that nobody sees as they appear (a log)


def progress_text(state, seconds):
    """One line about ``Task.to_dict()``: ``34 s  nets: 45 %, 120 of 686 nets, about 40 s left``."""
    parts = [STAGES.get(state.get('stage'), state.get('stage')) or 'working']
    more = []
    if state.get('total'):
        more.append('%d %%' % int(100.0 * state['done'] / state['total']))
    if state.get('detail'):
        more.append(str(state['detail']))
    if state.get('etaS'):
        more.append('about %.0f s left' % state['etaS'])
    return '%3.0f s  %s' % (seconds, ': '.join(parts + ([', '.join(more)] if more else [])))


class _Results(object):
    """Stands for stdout until the first result is written: then nothing more is said about progress."""

    def __init__(self, stream, stop):
        self._stream, self._stop = stream, stop

    def write(self, text):
        self._stop()
        return self._stream.write(text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


@contextlib.contextmanager
def watched(out=None, quiet=QUIET, line=LINE):
    """What the block is doing goes to stderr while it takes its time: one line that changes in a terminal, else one every ``line``
    seconds, until the first result is written to stdout. ``RCPROBE_PROGRESS=0`` turns it off."""
    from . import progress
    out = sys.stderr if out is None else out
    if os.environ.get('RCPROBE_PROGRESS') == '0':
        yield None
        return
    live, task, over = bool(getattr(out, 'isatty', lambda: False)()), progress.Task(), threading.Event()
    begun = time.time()

    def run():
        said, wait, wide = None, quiet, 0
        while not over.wait(wait):
            text = progress_text(task.to_dict(), time.time() - begun)
            if live:
                out.write('\r' + text.ljust(wide))
                wide = len(text)
            elif text != said:
                out.write(text + '\n')
            out.flush()
            said, wait = text, 0.5 if live else line
        if live and wide:
            out.write('\r' + ' ' * wide + '\r')
            out.flush()
    thread = threading.Thread(target=run)
    thread.daemon = True
    thread.start()

    def stop():
        over.set()
        if thread is not threading.current_thread():
            thread.join()
        if sys.stdout is results:
            sys.stdout = stdout
    stdout, results = sys.stdout, _Results(sys.stdout, stop)
    sys.stdout = results
    try:
        with progress.on(task):
            yield task
    finally:
        stop()


def shape_indices(args):
    """``--indices 1,2,3`` as a list, or ``None``."""
    if getattr(args, 'indices', None):
        return [int(v) for v in args.indices.replace(' ', '').split(',') if v]
    return None


def emit(args, payload, text_fn):
    """JSON with ``--json``, else ``text_fn(payload)``."""
    if args.json:
        json.dump(payload, sys.stdout, indent=1, default=float)
        sys.stdout.write('\n')
    else:
        text_fn(payload)


def report_error(args, error):
    """Print a coded error the way ``--json`` asks for; the exit status is 1."""
    if getattr(args, 'json', False):
        json.dump({'error': error.to_dict()}, sys.stdout)
        sys.stdout.write('\n')
    else:
        print('error: %s' % error, file=sys.stderr)
    return 1
