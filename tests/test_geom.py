import math

import numpy as np

from probecore import geom


def _raster_area(rects, lo=-10, hi=10, n=801):
    xs = np.linspace(lo, hi, n)
    X, Y = np.meshgrid(xs, xs)
    inside = np.zeros_like(X, dtype=bool)
    for a in rects:
        inside |= (X >= a[0]) & (X <= a[2]) & (Y >= a[1]) & (Y <= a[3])
    return inside.mean() * (hi - lo) ** 2


def test_union_random_matches_raster_and_is_disjoint():
    rng = np.random.RandomState(1)
    for _ in range(5):
        r = rng.uniform(-10, 10, (30, 4))
        r = np.stack([np.minimum(r[:, 0], r[:, 2]), np.minimum(r[:, 1], r[:, 3]),
                      np.maximum(r[:, 0], r[:, 2]), np.maximum(r[:, 1], r[:, 3])], axis=1)
        u = geom.union(r)
        assert abs(geom.area(u) - _raster_area(r)) / geom.area(u) < 0.01
        ov = geom.overlap_matrix_area(u, u)
        np.fill_diagonal(ov, 0)
        assert ov.max() < 1e-9


def test_polygon_with_hole_and_lshape():
    r, exact = geom.polygon_to_rects([[(0, 0), (5, 0), (5, 5), (0, 5)], [(1, 1), (4, 1), (4, 4), (1, 4)]])
    assert exact and abs(geom.area(r) - 16.0) < 1e-12
    r, exact = geom.polygon_to_rects([[(0, 0), (4, 0), (4, 1), (1, 1), (1, 4), (0, 4)]])
    assert exact and abs(geom.area(r) - 7.0) < 1e-12


def test_slanted_strip_area_preserved():
    s = math.sqrt(2) / 2
    r, exact = geom.polygon_to_rects([[(0, 0), (s, -s), (10 + s, 10 - s), (10, 10)]])
    assert not exact
    assert abs(geom.area(r) - 10 * math.sqrt(2)) < 1e-9


def test_difference_and_intersection():
    d = geom.slab_boolean([[0, 0, 4, 4]], [[1, 1, 2, 2]], 'not')
    assert abs(geom.area(d) - 15) < 1e-12
    i = geom.slab_boolean([[0, 0, 4, 4]], [[1, 1, 6, 2]], 'and')
    assert abs(geom.area(i) - 3) < 1e-12


def test_exposed_edges_perimeter():
    u = geom.union(np.array([[0, 0, 2, 2], [0, 2, 4, 3]]))
    e = geom.exposed_edges(u)
    perim = np.hypot(e[:, 2] - e[:, 0], e[:, 3] - e[:, 1]).sum()
    assert abs(perim - 14.0) < 1e-12
