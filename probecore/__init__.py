"""probecore: the shared base of the layout probes (no analysis feature of its own).

Layout session and index, geometry, connectivity, technology files and importers, the sheet-network
mesh and solver, caches, jobs and one loopback HTTP service that mounts feature packs (``rcprobe``,
``iprobe``). See docs/ARCHITECTURE.md.
"""
import os

# Threads of the linear algebra library cost more than they give: the matrices are small or sparse, and on a busy machine
# one net then takes many times as long. Set here, before anything imports numpy; a value of the user's own stays.
for _name in ('OPENBLAS_NUM_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS'):
    os.environ.setdefault(_name, '1')

__version__ = '0.1.1'
RESULT_SCHEMA = 'rcprobe.result.v1'     # historic name of the shared result envelope, kept for compatibility
