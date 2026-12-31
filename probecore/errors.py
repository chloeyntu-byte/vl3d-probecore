"""Coded errors shared by the core, the feature packs, the CLIs and the HTTP service.

The core and RCprobe use ``RCP-E####``; another pack may use its own prefix. The four digits decide the
HTTP status (``http_status``), whatever the prefix.
"""
import re


class ProbeError(Exception):
    """An expected, user-facing failure with a stable code."""

    def __init__(self, code, message, **details):
        Exception.__init__(self, '%s: %s' % (code, message))
        self.code = code
        self.message = message
        self.details = details

    def to_dict(self):
        result = {'code': self.code, 'message': self.message}
        if self.details:
            result['details'] = self.details
        return result


RcProbeError = ProbeError       # former name, the same class


class Cancelled(ProbeError):
    def __init__(self):
        ProbeError.__init__(self, 'RCP-E0499', 'cancelled by caller')


# Catalogue (kept short and stable; see docs/SERVICE.md)
CODES = {
    'RCP-E1001': 'layout file not found or unreadable',
    'RCP-E1002': 'layout JSON is not schema-v2 / has unsupported units',
    'RCP-E1101': 'technology file invalid',
    'RCP-E1102': 'layer has no usable z / thickness',
    'RCP-E2001': 'unknown net or empty shape selection',
    'RCP-E2002': 'terminal does not touch the selected conductor',
    'RCP-E2003': 'terminals are not connected through the selected conductor',
    'RCP-E2004': 'need at least two distinct terminals',
    'RCP-E2005': 'terminals on different pieces of a net joined only by virtual connect',
    'RCP-E3001': 'problem too large for the selected accuracy (limit hit)',
    'RCP-E4001': 'bad request',
    'RCP-E4003': 'loopback clients only',
    'RCP-E4004': 'unknown session, job or route',
    'RCP-E4009': 'Layout 3D Viewer not available',
    'RCP-E4010': 'feature pack not available in this service',
    'RCP-E0499': 'cancelled by caller',
}

_STATUS = {'4003': 403, '4004': 404, '4009': 409, '4010': 503, '5000': 500}


def http_status(code):
    """HTTP status of an error code: 403 / 404 / 409 / 503 / 500 for the codes above, else 400."""
    m = re.search(r'E(\d{4})$', str(code or ''))
    return _STATUS.get(m.group(1), 400) if m else 400
