#!/bin/sh
# Every test of the suite: the ones of each repository beside this one, then those that need several plugins at once.
#   suite/run_all.sh [--browser]
#   PYTHON=...      interpreter with the packages installed (pip install -e ./vl3d-probecore …)
#   PYTHONS="..."   further ones (tests of the packages only)
#   VL3D_ROOT=...   Layout 3D Viewer checkout
#   VL3D_SUITE=...  directory with the repositories (default: the one this repository is in)
# With --browser also the browser tests: PLAYWRIGHT_CORE (directory of playwright-core) and CHROMIUM_BIN.
cd "$(dirname "$0")/.." || exit 1
export VL3D_SUITE="${VL3D_SUITE:-$(cd .. && pwd)}"
PYTHON=${PYTHON:-python3}
NODE=${NODE:-node}
export VL3D_PYTHON="$PYTHON" PYTHONDONTWRITEBYTECODE=1
status=0
step() {
  echo "==== $1"
  shift
  "$@" || { status=1; echo "FAILED: $*"; }
}
have() { [ -d "$VL3D_SUITE/$1" ]; }
have vl3d-rcprobe && have vl3d-iprobe && export REQUIRE_PACKS=1
for name in vl3d-probecore vl3d-rcprobe vl3d-iprobe vl3d-emprobe; do
  if have $name; then step "$name" env PYTHON="$PYTHON" PYTHONS="$PYTHONS" "$VL3D_SUITE/$name/tests/run_all.sh"; else echo "==== $name is not here"; fi
done
step "several plugins together" "$NODE" --test suite/*.test.mjs
if [ "$1" = --browser ]; then
  export VL3D_VIEWER="$VL3D_ROOT"
  have vl3d-rcprobe && step "browser: RCprobe" "$NODE" "$VL3D_SUITE/vl3d-rcprobe/tests/browser_integration.mjs"
  have vl3d-iprobe && step "browser: Iprobe" "$NODE" "$VL3D_SUITE/vl3d-iprobe/tests/browser.test.mjs"
  have vl3d-emprobe && step "browser: EMprobe" "$NODE" "$VL3D_SUITE/vl3d-emprobe/tests/browser.test.mjs"
fi
[ $status = 0 ] && echo "==== all passed"
exit $status
