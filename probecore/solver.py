"""Symmetric positive-definite solves for resistor networks.

Backends (picked automatically, reported in results):
* ``scipy-splu``   sparse LU (SuperLU) when scipy is importable;
* ``numpy-dense``  Cholesky for small systems (<= DENSE_LIMIT unknowns);
* ``numpy-elimination``  without scipy: many independent nodes at a time (``eliminate``).
"""
from __future__ import division

import numpy as np

from .errors import Cancelled, ProbeError
from .spatial import components

try:
    import scipy.sparse as _sp
    import scipy.sparse.linalg as _spla
except Exception:  # pragma: no cover
    _sp = None
    _spla = None

DENSE_LIMIT = 200  # some numpy builds ship a slow reference LAPACK
# ``eliminate``: seconds per unknown cubed of a dense solution, and per resistor of a round; the most unknowns there are for one, and from how
# many resistors per node on taking out more of them does not pay when there are more unknowns
DENSE_COST, ROW_COST, LARGEST, WIDE = 3e-10, 3e-7, 2600, 25


def fast():
    """There is a sparse solver for networks of any size (scipy); without one, more than some ten thousand unknowns take long."""
    return _sp is not None


def backend_name(n, force=None):
    if force:
        return force
    if _sp is not None:
        return 'scipy-splu'
    return 'numpy-dense' if n <= DENSE_LIMIT else 'numpy-elimination'


class _Csr(object):
    def __init__(self, rows, cols, vals, n):
        order = np.lexsort((cols, rows))
        self.rows, self.cols, self.vals = rows[order], cols[order], vals[order]
        self.n = n

    def dot(self, x):
        return np.bincount(self.rows, weights=self.vals * x[self.cols], minlength=self.n)


def _pcg(A, diag, b, tol=1e-9, maxiter=None, cancelled=None, report=None):
    """``report(part)``: how many of the digits that are wanted are there."""
    n = len(b)
    maxiter = maxiter or max(1000, 20 * int(np.sqrt(n)) * 50)
    x = np.zeros(n)
    r = b.copy()
    minv = 1.0 / diag
    z = minv * r
    p = z.copy()
    rz = float(r.dot(z))
    bnorm = float(np.linalg.norm(b)) or 1.0
    it = 0
    for it in range(1, maxiter + 1):
        Ap = A.dot(p)
        alpha = rz / float(p.dot(Ap))
        x += alpha * p
        r -= alpha * Ap
        if np.linalg.norm(r) <= tol * bnorm:
            break
        if report is not None and it % 50 == 0:
            report(min(max(np.log(bnorm / max(np.linalg.norm(r), 1e-300)) / -np.log(tol), 0.0), 1.0))
        if cancelled is not None and it % 200 == 0 and cancelled():
            raise Cancelled()
        z = minv * r
        rz_new = float(r.dot(z))
        p = z + (rz_new / rz) * p
        rz = rz_new
    return x, it


def eliminate(n, a, b, g, rhs, cancelled=None, report=None):
    """Potentials of the nodes ``0 .. n-1`` of a resistor network over the node ``n`` with numpy only. ``a``, ``b``, ``g``: the ends of every
    resistor and its conductance; ``rhs``: currents into the nodes, a column per case.

    A node is taken out by putting resistors between its neighbours (star to mesh). Nodes that are not neighbours can go at the same
    time, so every round takes the ones with the fewest neighbours all over the network with a handful of array operations; what is
    left in the end is dense and small. Only sums of positive numbers are formed, so nothing is lost to rounding. A wide plate with a
    fine mesh leaves more than that: conjugate gradients then, on the few nodes that are left."""
    cases = range(rhs.shape[1])
    x = np.concatenate([rhs, np.zeros((1, rhs.shape[1]))])
    lot, rounds, all_, ready = np.random.RandomState(1).permutation(n + 1), [], max(float(n), 2.0), 0.0
    while True:
        if report is not None:                                              # each round takes about the same part of what is left
            ready = 0.95 * (1.0 - np.log(max(n, 1.0)) / np.log(all_))
            report(ready)
        if cancelled is not None and cancelled():
            raise Cancelled()
        N = n + 1
        a, b = np.minimum(a, b), np.maximum(a, b)
        code = a * N + b                                                    # parallel resistors are one
        order = np.argsort(code, kind='mergesort')
        code = code[order]
        first = np.nonzero(np.concatenate([[True], code[1:] != code[:-1]]))[0] if len(code) else np.zeros(0, dtype=np.int64)
        g = np.add.reduceat(g[order], first) if len(first) else g
        order = order[first]
        a, b = a[order], b[order]
        if n <= DENSE_LIMIT:
            break
        degree = np.bincount(a, minlength=N) + np.bincount(b, minlength=N)
        out = degree <= max(3, np.partition(degree[:n], int(0.4 * n))[int(0.4 * n)])
        out[n] = False
        both = np.nonzero(out[a] & out[b])[0]
        i, j = a[both], b[both]
        rank = degree * N + lot
        out[np.where(rank[i] > rank[j], i, j)] = False
        nodes = np.nonzero(out)[0]
        d = degree[nodes].astype(float)
        if len(a) > WIDE * n if n > LARGEST else DENSE_COST * float(n) ** 3 < ROW_COST * (len(a) + 0.5 * float((d * (d - 1)).sum())) * n / len(d):
            break
        stay = np.nonzero(~out)[0]
        now = np.empty(N, dtype=np.int64)                                   # number of a node among those of its kind
        now[nodes], now[stay] = np.arange(len(nodes)), np.arange(len(stay))
        ea, eb = np.nonzero(out[a])[0], np.nonzero(out[b])[0]
        rest = np.ones(len(a), dtype=bool)
        rest[ea] = rest[eb] = False
        i, o, w = now[np.concatenate([a[ea], b[eb]])], now[np.concatenate([b[ea], a[eb]])], np.concatenate([g[ea], g[eb]])
        order = np.argsort(i, kind='mergesort')
        i, o, w = i[order], o[order], w[order]
        total = np.bincount(i, weights=w, minlength=len(nodes))
        total[total == 0] = 1.0                                            # connected to nothing
        share = w / total[i]
        mine = x[nodes]
        rounds.append((nodes, stay, i, o, share, mine / total[:, None]))
        x = x[stay]
        for k in cases:
            x[:, k] += np.bincount(o, weights=share * mine[i, k], minlength=len(stay))
        # every pair of neighbours of the same node
        at = np.arange(len(i))
        reps = np.cumsum(np.bincount(i, minlength=len(nodes)))[i] - at - 1
        p = np.repeat(at, reps)
        q = p + 1 + np.arange(len(p)) - np.repeat(np.cumsum(reps) - reps, reps)
        a, b, g = np.concatenate([now[a[rest]], o[p]]), np.concatenate([now[b[rest]], o[q]]), np.concatenate([g[rest], share[p] * w[q]])
        n, lot = len(stay) - 1, lot[stay]
    v = np.zeros_like(x)
    if n > LARGEST:
        inner = b < n
        r, c, w = np.concatenate([a[inner], b[inner]]), np.concatenate([b[inner], a[inner]]), -np.concatenate([g[inner], g[inner]])
        diag = np.bincount(np.concatenate([a, b]), weights=np.concatenate([g, g]), minlength=n + 1)[:n]
        A = _Csr(np.concatenate([r, np.arange(n)]), np.concatenate([c, np.arange(n)]), np.concatenate([w, diag]), n)
        for k in cases:
            v[:n, k] = _pcg(A, diag, x[:n, k], cancelled=cancelled)[0]
            if report is not None:
                report(ready + (0.95 - ready) * (k + 1.0) / len(cases))
    elif n:
        A = np.zeros((n + 1, n + 1))
        A[a, b] = A[b, a] = -g
        np.fill_diagonal(A, -A.sum(axis=1))
        v[:n] = np.linalg.solve(A[:n, :n], x[:n])
    for nodes, stay, i, o, share, part in reversed(rounds):
        for k in cases:
            part[:, k] += np.bincount(i, weights=share * v[o, k], minlength=len(nodes))
        whole = np.empty((len(nodes) + len(stay), len(cases)))
        whole[stay], whole[nodes] = v, part
        v = whole
    return v[:-1]


def _band_solve(n, rows, cols, vals, rhs, cancelled=None, report=None):
    """``eliminate`` for a network given as its (symmetric) matrix with every entry; the name is the one iprobe knows."""
    off, on = rows < cols, rows == cols
    a, b, g = rows[off], cols[off], -vals[off]
    diag = np.bincount(rows[on], weights=vals[on], minlength=n)
    ground = diag - np.bincount(a, weights=g, minlength=n) - np.bincount(b, weights=g, minlength=n)
    k = np.nonzero(ground > 1e-12 * diag)[0]
    return eliminate(n, np.concatenate([a, k]), np.concatenate([b, np.full(len(k), n)]), np.concatenate([g, ground[k]]), rhs, cancelled, report)


def _superlu(n, rows, cols, vals, rhs):
    # symmetric and positive definite: no pivoting. Without saying so some meshes take a hundred times as long
    lu = _spla.splu(_sp.csc_matrix((vals, (rows, cols)), shape=(n, n)), permc_spec='MMD_AT_PLUS_A', diag_pivot_thresh=0.0, options={'SymmetricMode': True})
    sol = lu.solve(rhs)
    return sol if sol.ndim == 2 else sol[:, None]


def solve_parts(n, ei, ej, g, port, group, last, cancelled=None):
    """Port impedances of many networks at once that have nothing to do with each other, as in one mesh of many nets.

    ``port[node]``: the port a node belongs to, or -1; ``group[port]``: which network a port is of; ``last[group]``: the port that is its reference.
    Every port has to be connected to its reference. Returns ``{group: Z}`` as ``solve_ports`` gives them, ports in ascending order, the reference
    left out. One factorisation, and as many cases as the network with the most ports has."""
    port, group, last = (np.asarray(v, dtype=np.int64) for v in (port, group, last))
    ground = np.zeros(len(group), dtype=bool)
    ground[last] = True
    # nodes, then ports; every reference is the same node, ``n + ports``
    m = n + len(group)
    where = np.where(port >= 0, np.where(ground[port], m, n + port), np.arange(n))
    a, b = where[ei], where[ej]
    keep = (a != b) & (g > 0)
    a, b, g = a[keep], b[keep], g[keep]
    lab = components(m + 1, a, b)
    number = np.full(m + 1, -1, dtype=np.int64)
    live = np.nonzero(lab[:m] == lab[m])[0]
    number[live] = np.arange(len(live))
    keep = number[np.minimum(a, b)] >= 0
    a, b, g = np.where(a == m, len(live), number[a])[keep], np.where(b == m, len(live), number[b])[keep], g[keep]
    # a case per place of a port within its group
    order = np.argsort(np.where(ground, len(last), group), kind='mergesort')[:len(group) - len(last)]
    of = group[order]
    first = np.nonzero(np.concatenate([[True], of[1:] != of[:-1]]))[0] if len(of) else np.zeros(0, dtype=np.int64)
    place = np.arange(len(of)) - np.repeat(first, np.diff(np.append(first, len(of))))
    at = number[n + order]
    if (at < 0).any():
        raise ProbeError('RCP-E2003', 'a terminal is not connected to the reference terminal')
    rhs = np.zeros((len(live), int(place.max()) + 1 if len(place) else 0))
    rhs[at, place] = 1.0
    N = len(live)
    if _sp is not None:
        both = (a < N) & (b < N)
        diag = np.bincount(a, weights=g, minlength=N + 1)[:N] + np.bincount(b, weights=g, minlength=N + 1)[:N]
        sol = _superlu(N, np.concatenate([a[both], b[both], np.arange(N)]), np.concatenate([b[both], a[both], np.arange(N)]),
                       np.concatenate([-g[both], -g[both], diag]), rhs)
    else:
        sol = eliminate(N, a, b, g, rhs, cancelled=cancelled)
    out = {}
    for s, e in zip(first.tolist(), np.append(first[1:], len(of)).tolist() if len(first) else []):
        out[int(of[s])] = sol[at[s:e]][:, :e - s]
    return out


def solve_ports(n, ei, ej, g, ports, backend=None, cancelled=None, report=None):
    """Port impedance matrix of a conductance network.

    ``ports``: list of integer arrays (node sets shorted together); the last
    port is the reference (ground). Returns dict with Z (k-1 x k-1, ohm),
    node potentials for each unit-current injection (n x (k-1)), backend.
    Nodes not connected to the reference float (potential = nan). ``report(part)``: how much of the solution is there, 0 .. 1,
    where the solver can tell (scipy's cannot).
    """
    k = len(ports)
    if k < 2:
        raise ProbeError('RCP-E2004', 'need at least two distinct terminals')
    ei = np.asarray(ei, dtype=np.int64)
    ej = np.asarray(ej, dtype=np.int64)
    g = np.asarray(g, dtype=float)
    node_map = np.arange(n, dtype=np.int64)
    for p, nodes in enumerate(ports):
        nodes = np.asarray(nodes, dtype=np.int64)
        if not len(nodes):
            raise ProbeError('RCP-E2002', 'terminal %d does not touch the conductor' % p)
        node_map[nodes] = n + p
    uniq, inv = np.unique(node_map, return_inverse=True)
    m = len(uniq)
    port_idx = np.searchsorted(uniq, n + np.arange(k))
    a, b = inv[ei], inv[ej]
    keep = (a != b) & (g > 0)
    a, b, gg = a[keep], b[keep], g[keep]
    # keep only the part connected to the reference
    lab = components(m, a, b)
    ref = port_idx[-1]
    live = lab == lab[ref]
    for p in range(k - 1):
        if not live[port_idx[p]]:
            raise ProbeError('RCP-E2003', 'terminal %d is not connected to the reference terminal' % p)
    # unknowns: live nodes except ref
    unk = np.nonzero(live)[0]
    unk = unk[unk != ref]
    pos = np.full(m, -1, dtype=np.int64)
    pos[unk] = np.arange(len(unk))
    pa, pb = pos[a], pos[b]
    diag = np.zeros(len(unk))
    ea = pa >= 0
    eb = pb >= 0
    np.add.at(diag, pa[ea], gg[ea])
    np.add.at(diag, pb[eb], gg[eb])
    both = ea & eb
    rows = np.concatenate([pa[both], pb[both], np.arange(len(unk))])
    cols = np.concatenate([pb[both], pa[both], np.arange(len(unk))])
    vals = np.concatenate([-gg[both], -gg[both], diag])
    rhs = np.zeros((len(unk), k - 1))
    for p in range(k - 1):
        rhs[pos[port_idx[p]], p] = 1.0
    name = backend_name(len(unk), backend)
    iters = None
    if name == 'scipy-splu':
        sol = _superlu(len(unk), rows, cols, vals, rhs)
    elif name == 'numpy-dense':
        A = np.zeros((len(unk), len(unk)))
        np.add.at(A, (rows, cols), vals)
        try:
            L = np.linalg.cholesky(A)
            y = np.linalg.solve(L, rhs)
            sol = np.linalg.solve(L.T, y)
        except np.linalg.LinAlgError:
            sol = np.linalg.solve(A, rhs)
    elif name == 'numpy-elimination':
        there = ea | eb                                                     # the others are in parts that are not connected
        ends = [np.where(p < 0, len(unk), p)[there] for p in (pa, pb)]
        sol = eliminate(len(unk), ends[0], ends[1], gg[there], rhs, cancelled=cancelled, report=report)
    else:
        A = _Csr(rows, cols, vals, len(unk))
        sol = np.zeros_like(rhs)
        iters = []
        for p in range(k - 1):
            sol[:, p], it = _pcg(A, diag, rhs[:, p], cancelled=cancelled,
                                 report=None if report is None else lambda part, p=p: report((p + part) / (k - 1.0)))
            iters.append(it)
    Z = np.zeros((k - 1, k - 1))
    for p in range(k - 1):
        Z[:, p] = sol[pos[port_idx[:k - 1]], p]
    # potentials on original nodes
    pot_m = np.full((m, k - 1), np.nan)
    pot_m[unk] = sol
    pot_m[ref] = 0.0
    potentials = pot_m[inv]
    return {'Z': Z, 'potentials': potentials, 'backend': name, 'unknowns': int(len(unk)),
            'iterations': iters, 'merged': inv, 'live': live[inv]}


def pair_resistance(Z):
    """Pairwise resistance matrix between all k ports from the (k-1)x(k-1) Z."""
    k = Z.shape[0] + 1
    full = np.zeros((k, k))
    full[:k - 1, :k - 1] = Z
    d = np.diag(full)
    return d[:, None] + d[None, :] - 2.0 * full
