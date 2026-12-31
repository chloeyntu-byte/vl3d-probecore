"""Where the viewer plugins of this installation are.

A plugin is a folder with ``vl3d-extension.json``. An installed package puts its plugin under
``<prefix>/share/vl3d/plugins/<id>``; in a source checkout it is the repository itself.
"""
import importlib.util
import io
import json
import os
import sys

MANIFEST = 'vl3d-extension.json'
SHARED = os.path.join('share', 'vl3d', 'plugins')


def _id(folder):
    """The id of the plugin in this folder, or ``None``."""
    try:
        with io.open(os.path.join(folder, MANIFEST), encoding='utf-8') as handle:
            return json.load(handle).get('id')
    except (OSError, IOError, ValueError, AttributeError):
        return None


def _is_folder(folder):
    """A folder of plugins."""
    return os.path.isdir(folder) and any(_id(os.path.join(folder, name)) for name in os.listdir(folder))


def folders():
    """Folders that hold plugins, best first: ``PROBECORE_PLUGINS_DIR``, ``plugins/`` beside this package, and the
    shared folder of every prefix above it (or of this interpreter)."""
    env = os.environ.get('PROBECORE_PLUGINS_DIR')
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out = [env] if env else [os.path.join(here, 'plugins')]
    above = here
    while not env and above:
        out.append(os.path.join(above, SHARED))
        above = os.path.dirname(above) if os.path.dirname(above) != above else ''
    out.append(os.path.join(sys.prefix, SHARED))
    found = []
    for path in out:
        if path not in found and _is_folder(path):
            found.append(path)
    return found


def _checkout(name):
    """The repository of package ``name`` when it runs from its sources and is a plugin itself."""
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    root = os.path.dirname(os.path.dirname(os.path.abspath(spec.origin))) if spec is not None and spec.origin else ''
    return root if root and _id(root) == name else None


def plugin_dir(name):
    """The folder of one plugin, or ``None``. Sources win over an installed copy."""
    own = _checkout(name) if not os.environ.get('PROBECORE_PLUGINS_DIR') else None
    if own:
        return own
    for folder in folders():
        if _id(os.path.join(folder, name)) == name:
            return os.path.join(folder, name)
    return None


def plugin_paths():
    """What to give the viewer (``--plugins`` or ``vl3d plugins add``, once per path) to have every plugin found here."""
    from .packs import installed
    own = [path for path in (_checkout(name) for name in installed()) if path] \
        if not os.environ.get('PROBECORE_PLUGINS_DIR') else []
    return own + folders()
