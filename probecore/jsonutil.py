"""JSON helpers."""
import contextlib
import gc


_AS_THEY_ARE = {int, str, bool, type(None)}


def plain(obj):
    """Recursively convert numpy scalars/arrays to plain JSON types."""
    try:
        import numpy as np
    except ImportError:  # pragma: no cover
        np = None
    if isinstance(obj, dict):
        return dict((str(k), plain(v)) for k, v in obj.items())
    if isinstance(obj, (list, tuple)):
        kinds = set(map(type, obj))                  # long lists are numbers of one kind
        if kinds <= _AS_THEY_ARE:
            return list(obj)
        if kinds == {float}:
            return [v if v - v == 0.0 else None for v in obj]
        return [plain(v) for v in obj]
    if np is not None:
        if isinstance(obj, np.ndarray):
            return plain(obj.tolist())
        if isinstance(obj, np.integer):
            return int(obj)
        if isinstance(obj, np.floating):
            v = float(obj)
            return v if v == v and abs(v) != float('inf') else None
        if isinstance(obj, np.bool_):
            return bool(obj)
    if isinstance(obj, float) and (obj != obj or abs(obj) == float('inf')):
        return None
    return obj




def read_bytes(path):
    """Content of a file, uncompressed when it is a ``.gz``."""
    import gzip
    path = str(path)
    with (gzip.open(path, 'rb') if path.endswith('.gz') else open(path, 'rb')) as handle:
        return handle.read()


def read_json_file(path):
    """Load a ``.json`` / ``.json.gz`` file as UTF-8 (BOM tolerated) whatever the locale is."""
    return parse_json(read_bytes(path))


def parse_json(raw):
    """Decode JSON bytes (BOM tolerated)."""
    import json
    with no_gc():
        return json.loads(raw.decode('utf-8-sig'))


@contextlib.contextmanager
def no_gc():
    """Without the cyclic garbage collector: building hundreds of thousands of small objects triggers it again and
    again for nothing, which more than doubles the time a large file takes."""
    was = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was:
            gc.enable()


def write_json_file(path, payload, indent=1):
    import io
    import json
    with io.open(str(path), 'w', encoding='utf-8') as handle:
        handle.write(json.dumps(payload, indent=indent, ensure_ascii=False))
        handle.write(u'\n')
