"""Command line: probecore {serve,doctor,plugins,tech}."""
from __future__ import print_function

import argparse
import json
import sys

from . import __version__
from .cliutil import emit, report_error
from .errors import ProbeError


def main(argv=None):
    from . import serve as serve_mod
    ap = argparse.ArgumentParser(prog='probecore', description='Shared base of the layout probes: the HTTP service, '
                                                              'the environment check and technology files.')
    ap.add_argument('--version', action='version', version=__version__)
    sub = ap.add_subparsers(dest='cmd')
    serve_mod.add_arguments(sub.add_parser('serve', help='HTTP service with the feature packs, on loopback'))
    add_doctor_parser(sub).add_argument('--packs', help='packs to check (default: every installed one)')
    sub.add_parser('plugins', help='print the folders to give to "vl3d plugins add", one per line')
    add_tech_parsers(sub)
    args = ap.parse_args(argv)
    try:
        if args.cmd == 'serve':
            from .service import serve
            serve(args.host, args.port, serve_mod.chosen(args.packs))
            return 0
        if args.cmd == 'doctor':
            from .doctor import doctor, format_doctor
            rep = doctor(port=args.port, viewer=args.viewer, packs=serve_mod.chosen(args.packs))
            emit(args, rep, lambda r: print(format_doctor(r)))
            return 0 if rep['ok'] else 1
        if args.cmd == 'plugins':
            return print_plugins()
        if args.cmd == 'tech':
            return run_tech(args, ap)
    except ProbeError as error:
        return report_error(args, error)
    ap.print_help()
    return 2


def print_plugins():
    """``vl3d plugins add "$(python -m probecore plugins)"``."""
    from .paths import plugin_paths
    paths = plugin_paths()
    print('\n'.join(paths) if paths else 'no plugin found: install vl3d-rcprobe or vl3d-iprobe into %s' % sys.executable,
          file=sys.stdout if paths else sys.stderr)
    return 0 if paths else 1


def add_doctor_parser(sub):
    p = sub.add_parser('doctor', help='check the environment (Python, numpy/scipy/gdstk, writable dirs, port)')
    p.add_argument('--json', action='store_true')
    p.add_argument('--port', type=int, help='port to test (default: RCPROBE_PORT or 5188)')
    p.add_argument('--viewer', help='Layout 3D Viewer checkout to report (default: VL3D_HOME)')
    return p


# ---------------------------------------------------------------- tech convert | check | suggest-map
def add_tech_parsers(sub):
    from .techio import FORMATS
    tp = sub.add_parser('tech', help='technology files: convert, check, suggest a layer map')
    ts = tp.add_subparsers(dest='tech_cmd')
    p = ts.add_parser('convert', help='convert process files (EMX .proc, ITF, ICT, Calibre xRC rules, VL3D '
                                      'profile) to rcprobe.tech.v1; several files are merged, the first wins')
    p.add_argument('files', nargs='+', help='source files (in priority order)')
    p.add_argument('--from', dest='formats', action='append', choices=FORMATS + ('auto',),
                   help='format of the files (once for all, or once per file; default: auto-detect)')
    p.add_argument('-o', '--output', help='write the tech JSON here (default: stdout)')
    p.add_argument('--name', help='technology name in the output')
    p.add_argument('--layer-map', help='confirmed layer map to embed (layerMap) and to key the VL3D profile')
    p.add_argument('--emit-vl3d-profile', help='also write a VL3D layer-profile fragment with the same numbers')
    p.add_argument('--profile', help='Calibre rules: header profile to read (default: field)')
    p.add_argument('--rho-spacing', type=float, help='rho(width) tables: spacing column to use (um; default: '
                                                     'the widest, i.e. an isolated wire)')
    p.add_argument('--ict-resistivity', choices=('ohm-um', 'sheet'), help='ICT "resistivity" unit (default ohm-um)')
    p = ts.add_parser('check', help='completeness / plausibility report (never stops at the first problem)')
    p.add_argument('tech')
    p.add_argument('layout', nargs='?', help='optional layout JSON to compare layers with')
    p.add_argument('--layer-map')
    p.add_argument('--json', action='store_true')
    p.add_argument('--strict', action='store_true', help='exit 1 on errors')
    p = ts.add_parser('suggest-map', help='propose layout-layer -> technology-layer mapping with confidence')
    p.add_argument('layout')
    p.add_argument('tech')
    p.add_argument('--stream-map', help='Cadence stream layer map (name purpose layer datatype) to name numbers')
    p.add_argument('--min-confidence', type=float, default=0.3,
                   help='only write suggestions at or above this (default: %(default)s; the listing shows all of them)')
    p.add_argument('-o', '--output', help='write the layer-map JSON (for --layer-map) here')
    p.add_argument('--json', action='store_true')


def _write_json(path, payload):
    from .jsonutil import write_json_file
    write_json_file(path, payload)


def run_tech(args, ap):
    cmd = getattr(args, 'tech_cmd', None)
    if cmd == 'convert':
        from .techio import convert
        from .techio.vl3d import emit_profile
        fmts = args.formats or ['auto']
        if len(fmts) == 1:
            fmts = fmts * len(args.files)
        if len(fmts) != len(args.files):
            raise ProbeError('RCP-E4001', 'give --from once, or once per file')
        opts = {'name': args.name, 'profile': args.profile, 'rhoSpacingUm': args.rho_spacing,
                'ictResistivity': args.ict_resistivity}
        doc = convert(list(zip(fmts, args.files)), opts)
        lmap = None
        if args.layer_map:
            from .jsonutil import read_json_file
            lmap = read_json_file(args.layer_map)
            doc['layerMap'] = lmap
        if args.output:
            _write_json(args.output, doc)
            print('wrote %s (%d layers, %d dielectric slabs, %d assumption(s))' % (
                args.output, len(doc['layers']), len(doc.get('dielectrics') or []), len(doc.get('assumed') or [])),
                file=sys.stderr)
        else:
            json.dump(doc, sys.stdout, indent=1)
            sys.stdout.write('\n')
        if args.emit_vl3d_profile:
            _write_json(args.emit_vl3d_profile, emit_profile(doc, layer_map=lmap))
            print('wrote %s' % args.emit_vl3d_profile, file=sys.stderr)
        return 0
    if cmd == 'check':
        from .layout import load_layout
        from .techio.check import check, format_check
        layout = load_layout(args.layout) if args.layout else None
        rep = check(args.tech, layout, layer_map=args.layer_map)
        emit(args, rep, lambda r: print(format_check(r)))
        return 1 if (args.strict and rep['summary']['errors']) else 0
    if cmd == 'suggest-map':
        from .layout import load_layout
        from .techio.mapping import format_suggestion, map_file, read_stream_map, suggest_map
        names = read_stream_map(args.stream_map) if args.stream_map else None
        sug = suggest_map(load_layout(args.layout), args.tech, stream_map=names)
        if args.output:
            _write_json(args.output, map_file(sug, args.min_confidence))
            low = [n for n, s in sug['layers'].items() if s['confidence'] < args.min_confidence]
            print('wrote %s - review it, then pass it with --layer-map%s'
                  % (args.output, '; not in it, too uncertain: ' + ', '.join(low) if low else ''), file=sys.stderr)
        emit(args, sug, lambda r: print(format_suggestion(r)))
        return 0
    ap.parse_args(['tech', '--help'])
    return 2


if __name__ == '__main__':
    sys.exit(main())
