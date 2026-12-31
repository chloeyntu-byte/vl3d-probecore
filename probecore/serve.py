"""``python -m probecore.serve --port N``: the shared backend of the Python plugins, with every installed pack."""
from __future__ import print_function

import argparse
import sys

from .cliutil import default_port
from .errors import ProbeError


def chosen(packs):
    """Names given with ``--packs``, else every installed pack."""
    from .packs import installed, parse_names
    return parse_names(packs) if packs is not None else list(installed())



def add_arguments(ap):
    ap.add_argument('--port', type=int, default=default_port(),
                    help='TCP port (default RCPROBE_PORT or 5188; 0 = any free port, printed on start)')
    ap.add_argument('--host', default='127.0.0.1', help='loopback address (default 127.0.0.1)')
    ap.add_argument('--packs', help='feature packs to mount, comma-separated (default: every installed one); '
                    'one that cannot be imported is reported in /health')


def main(argv=None):
    ap = argparse.ArgumentParser(prog='probecore.serve', description='Shared loopback service of the layout probes.')
    add_arguments(ap)
    args = ap.parse_args(argv)
    from .service import serve
    try:
        serve(args.host, args.port, chosen(args.packs))
    except ProbeError as error:
        print('error: %s' % error, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
