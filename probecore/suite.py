"""``vl3d-probes``: one entry point for the whole suite.

  vl3d-probes ui [LAYOUT ...]   RCprobe's result window            (rcprobe ui)
  vl3d-probes serve [...]       the service the viewer plugins share  (probecore serve)
  vl3d-probes doctor [...]      environment check                  (probecore doctor)
  vl3d-probes plugins           where the plugins are:       vl3d plugins add "$(vl3d-probes plugins)"

Everything else stays with the packages: ``rcprobe``, ``iprobe`` and ``probecore`` (or ``python -m ...``).
"""
from __future__ import print_function

import importlib
import sys

from . import __version__


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    cmd = argv[0] if argv else ''
    if cmd in ('serve', 'doctor'):
        from .cli import main as run
        return run(argv)
    if cmd == 'ui':                            # by name: the core does not depend on a feature pack
        try:
            window = importlib.import_module('rcprobe.cli')
        except ImportError as error:
            print('the result window belongs to RCprobe, which is not installed here (%s); see the README of vl3d-rcprobe' % error,
                  file=sys.stderr)
            return 1
        return window.main(argv)
    if cmd == 'plugins':
        from .cli import print_plugins
        return print_plugins()
    if cmd == '--version':
        print(__version__)
        return 0
    print(__doc__.strip(), file=sys.stdout if cmd in ('-h', '--help') else sys.stderr)
    return 0 if cmd in ('-h', '--help') else 2


if __name__ == '__main__':
    sys.exit(main())
