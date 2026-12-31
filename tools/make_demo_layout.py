#!/usr/bin/env python3
"""Write examples/demo-layout.json: a small synthetic layout (no process data).

Net OUT: an M4 strip -> via stack -> M1 meander towards a POLY gate finger.
Net VSS: M1 ground bars and an M2 shield strap. Net IN: a neighbour M3 line.
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def box(layer, x0, y0, x1, y1, net):
    return {'layer': layer, 'type': 'box', 'purpose': 'drawing', 'net': net, 'hierPath': 'DEMO', 'ownerCell': 'DEMO',
            'points': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]], 'bbox': {'min': [x0, y0], 'max': [x1, y1]}}


def via_array(layer, x0, y0, nx, ny, size, pitch, net):
    return [box(layer, x0 + i * pitch, y0 + j * pitch, x0 + i * pitch + size, y0 + j * pitch + size, net)
            for i in range(nx) for j in range(ny)]


def main(out):
    s = []
    s.append(box('M4', 0, 0, 40, 4, 'OUT'))
    s += via_array('V3', 36.4, 0.6, 3, 5, 0.4, 0.7, 'OUT')
    s.append(box('M3', 36, 0, 40, 4, 'OUT'))
    s += via_array('V2', 36.4, 0.6, 5, 5, 0.2, 0.6, 'OUT')
    s.append(box('M2', 36, 0, 40, 4, 'OUT'))
    s += via_array('V1', 36.4, 0.6, 5, 5, 0.2, 0.6, 'OUT')
    s.append(box('M1', 36, 0, 40, 4, 'OUT'))
    # M1 meander 0.4 wide
    s.append(box('M1', 38, -20, 38.4, 0, 'OUT'))
    s.append(box('M1', 30, -20.4, 38.4, -20, 'OUT'))
    s.append(box('M1', 30, -30, 30.4, -20, 'OUT'))
    s.append(box('M1', 30, -30.4, 34, -30, 'OUT'))
    s += via_array('CONT', 33.6, -30.35, 1, 1, 0.15, 0.3, 'OUT')
    s.append(box('POLY', 33.5, -34, 33.9, -29.9, 'OUT'))
    # ground
    s.append(box('M1', 36.8, -19, 37.4, -0.6, 'VSS'))
    s.append(box('M1', 39.0, -19, 39.6, -0.6, 'VSS'))
    s.append(box('M2', 28, -24, 42, -22, 'VSS'))
    s.append(box('M1', 28, -24, 29, -22, 'VSS'))
    s += via_array('V1', 28.2, -23.8, 2, 3, 0.2, 0.6, 'VSS')
    # neighbour line
    s.append(box('M3', 0, 5.0, 40, 5.4, 'IN'))
    def pin(i, name, net, layer, x0, y0, x1, y1):
        return {'id': i, 'terminal': name, 'name': name, 'net': net, 'layer': layer, 'purpose': 'pin',
                'ownerCell': 'DEMO', 'hierPath': 'DEMO', 'source': 'synthetic',
                'worldBBox': {'min': [x0, y0], 'max': [x1, y1]},
                'points': [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}
    pins = [pin(0, 'OUT', 'OUT', 'M4', 0, 0, 2, 4), pin(1, 'G', 'OUT', 'POLY', 33.5, -34, 33.9, -33.6),
            pin(2, 'VSS', 'VSS', 'M2', 40, -24, 42, -22), pin(3, 'IN', 'IN', 'M3', 0, 5.0, 1, 5.4)]
    tech = json.load(open(os.path.join(HERE, 'examples', 'generic.tech.json')))
    layers = []
    for k, l in enumerate(sorted(tech['layers'], key=lambda l: l['zBottomUm'])):
        kind = l['kind']
        entry = {'index': k, 'name': l['name'], 'kind': kind, 'semantic': kind, 'routing': True,
                 'defaultVisible': True, 'zBottomUm': l['zBottomUm'], 'zTopUm': l['zTopUm'],
                 'thickness': round(l['zTopUm'] - l['zBottomUm'], 4), 'approximate': False}
        if kind == 'metal':
            entry['metal'] = int(l['name'][1:])
        if kind in ('via', 'contact'):
            entry.update({'lowerLayer': l['lowerLayer'], 'upperLayer': l['upperLayer'],
                          'connectivitySource': 'explicit'})
        layers.append(entry)
    payload = {'schemaVersion': 2, 'units': 'um', 'library': 'DEMO', 'cell': 'DEMO', 'view': 'layout',
               'description': 'Synthetic RC Probe demo layout (fictional geometry).',
               'technology': {'profile': 'generic', 'source': 'synthetic', 'approximate': True},
               'deviceScopes': {}, 'deviceMetadataComplete': True, 'exportStatus': {'complete': True, 'truncated': False},
               'layers': layers, 'shapes': s, 'pins': pins, 'instances': [], 'connections': [],
               'shapeCount': len(s), 'pinCount': len(pins), 'instanceCount': 0, 'connectionCount': 0,
               'bbox': {'min': [0, -34], 'max': [42, 5.4]}}
    with open(out, 'w') as handle:
        json.dump(payload, handle, separators=(',', ':'))
    print('wrote', out, len(s), 'shapes')


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, 'examples', 'demo-layout.json'))
