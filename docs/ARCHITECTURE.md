# Architecture: core, feature packs, plugins

| Part | What it is | Where |
|---|---|---|
| the core | Python: layout reader, geometry, index, connectivity, technology files and importers, sheet-network solver, layout session, jobs, HTTP service, pack loader, environment check | `probecore/` in this repository |
| feature packs | Python: the analyses, their routes and command lines | `rcprobe/` in [vl3d-rcprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe), `iprobe/` in [vl3d-iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe) |
| plugins | browser: `vl3d-extension.json` and `web/`, self-contained | the root of those two repositories and of [vl3d-emprobe](https://github.com/chloeyntu-byte/vl3d-emprobe), which has no Python part |

Rules that keep them apart:

* The core never imports a pack (a test imports every core module and checks). If two packs need something,
  it belongs in the core; if one does, it belongs in that pack.
* A pack never imports another pack.
* A plugin imports only its own files: the viewer serves each plugin separately. Tables, forms and states
  come from the viewer's kit (`api.ui.kit`), layer data from `api.tech`, coils from `api.passives`; there is no
  code shared between plugins.
* Nothing branches on a process, layer, cell or circuit name.

## The core

| Module | Role |
|---|---|
| `layout.py`, `digest.py`, `layoutcache.py` | schema-v2 layout JSON, a later version of a file read as an edit; content digest (key of result caches); decoded layouts on disk |
| `stream.py` | GDSII and OASIS files as layouts, for command lines without the viewer (needs gdstk) |
| `geom.py`, `spatial.py`, `index.py` | rectangles and unions; grid index and connected components; the per-layout index with nets, pins and device instances |
| `follow.py` | new versions of a layout file indexed as soon as they appear, for packs that look at it |
| `apart.py` | nets that only a coil's metal joins |
| `tech.py`, `techio/` | technology model; importers, checks, layer-map suggestions |
| `rnet.py`, `solver.py` | finite-volume sheet network of a conductor, terminals on it; sparse solver (scipy or numpy) |
| `aliases.py`, `netnames.py` | what the schematic calls the nets: a table every pack uses; reading it from a netlist, an LVS run or an extraction |
| `terminals.py` | pins / labels of a net and where it meets ideal-device instances |
| `edits.py` | a new version of a layout from a list of changes instead of its file; making such a list; checking it against the file |
| `memory.py` | giving memory back after a session was dropped |
| `session.py` | `Session` (one layout + technology, indexed once) and `Feature` (one pack's queries on it) |
| `jobs.py` | background jobs with cancellation |
| `progress.py` | what long work says about itself: stage, amount, time left |
| `packs.py`, `service.py`, `serve.py` | pack registration; the HTTP service; `python -m probecore.serve` |
| `errors.py` | `ProbeError(code, message)`; the four digits of a code decide the HTTP status |
| `dists.py` | installed feature packs and whether they go with this core |
| `cli.py`, `cliutil.py`, `doctor.py`, `paths.py` | `probecore serve / doctor / plugins / tech`; helpers for the packs' command lines; where the plugins are |
| `suite.py` | `vl3d-probes ui / serve / doctor / plugins`, one entry point for the whole suite |

## Names and versions

Each package has its own `__version__`, which its plugin's manifest repeats (a test compares them). A pack says in its
package requirements which `vl3d-probecore` it was made for; pip checks that when installing, and the service again when it
starts: a pack that does not go with the core is listed as unavailable with both versions. The manifest's
`minViewerVersion` is the oldest viewer the plugin works with.

## One service, one session

```bash
python -m probecore.serve --port 5188
```

Every installed feature pack is mounted (`--packs a,b` picks some). One process holds all layout sessions; all packs work on them. A layout is read and indexed once
per *(file, size, modification time; technology; labels; options)*, however many plugins ask and however
simultaneously: a second identical `POST /session` waits for the first and gets the same `sessionId`
(`reused: true`). An inline layout is recognised by the content of the request. A file that was written
again is read, and when its **content** is the same (shapes, pins, labels, instances, layer table; `probecore/digest.py`) it gets the
session it already has: an automatic reload without a change costs no indexing. Four layouts are kept open, and two earlier versions of them; the least
recently used one goes first. `GET /health` shows `indexBuilds`, so sharing can be checked, and how many of them were
`indexEdits` (next section).

Plugins share a session only when they send the same technology and options, so every probe plugin builds the
body of `POST /session` the same way (`sessionRequest` in `vl3d-rcprobe/web/modes/common.js` and
`vl3d-iprobe/web/host.js`; a test compares the bodies):

| Field | Value |
|---|---|
| `layoutPath` | `api.layout.sourcePath()`; without one, `layout: api.layout.data()` |
| `techPath` | the file a deep link names or the user gave in Iprobe's *Layer data* (it then holds for every probe plugin of the page), else `api.stack.profileSource().path`; without one, `tech` built from `api.stack` |
| `options` | `{deviceMode: 'ideal'}` plus the device conventions of a deep link (`globalThis[Symbol.for('vl3d.probes.page')].linked`) |

What the user edits in the Technology window is **not** part of it. It goes with the requests that need it: limits to `/iprobe/…`,
conductivities, resistances and thicknesses as `tech` to the queries. `Session.with_electrical(doc)` lays them
over the session's technology in a view that shares the index: an edited resistance costs neither an
index nor a capacitance, an edited thickness costs the capacitances (they are kept per stack). The user's values win over the technology file; what the viewer merely assumed only replaces what the
backend would have to assume, too.

A client that gets `RCP-E4004 unknown session` (the service was restarted, or keeps newer layouts) opens the session again and repeats
the request (`table/client.js`).

### An edited layout

When the file of an open session (or a copy of it) comes back with a few shapes changed, `POST /session` gives a new
session that is made as a **change of the earlier one** (`Session.reindex`): the text of the unchanged shapes is
recognised and not decoded again (`LayoutText`), only the geometry the edit touches is taken apart and connected
again, and the packs take over the results that still hold. The index is the one a full build gives, array for array
(tested on random edits); an edit of more than a fifth of the shapes is built from scratch. On a 180 000-shape layout
an edited rectangle costs about 1.2 s of one core instead of 7, and 0.3 s when a list of the changes comes with the request or lies
beside the file (`edits.py`, [API.md](SERVICE.md#an-edited-layout-without-reading-it)): reading the file is most of it. (Decoded layouts are
kept on disk for the next start; an edited one is written when no other edit followed for a minute.)

A version shares with the one before whatever the edit left alone: columns of shapes and rectangles, grids of untouched layers, edge
tables. The service drops all but the last few versions (`Session.close`, `memory.py`), so a hundred edits need no more memory
than three.

The caller does nothing for it. The base is the latest used session with the same technology, labels and options whose
shapes are mostly the same; `baseSessionId` prefers one. For a layout that cannot be compared as text (sent inline, or
pretty-printed) shapes are matched by content, or by `changed: {shapes: {added: [new numbers], removed: [earlier
numbers]}}` when the caller knows; a statement that does not fit is corrected, not trusted.

The reply (and `GET /session/<id>/change`) has

```jsonc
"change": {
  "baseSessionId": "…", "sameTechnology": true,
  "shapes": { "added": [29884],            // numbers in the new layout
              "removed": [29884],          // numbers in the earlier one; a moved shape is in both lists
              "runs": [[0, 0, 29884], [29885, 29885, 149412]] },   // unchanged: [new number, earlier number, how many]
  "nets": { "changed": ["VDC"], "gone": [] } }                     // new or different metal; names no longer there
```

**Ahead of the question** (`probecore/follow.py`). A viewer notices a new version of the file, reads it and draws it before a plugin
asks. A plugin whose mode is on says `follow: "<pack>"` in any `POST` on the session; from then on the service looks at the file
every 0.2 s, indexes a new version as soon as it is there and lets the pack `adopt`. The later `POST /session` (or a pack's request
with `session`) finds it done, or waits for the rest. `POST /follow {sessionId, pack, stop: true}` ends it when the mode is switched off; without
a request on the layout it ends after 15 minutes. Files are never followed unasked. Versions made ahead count among those that are kept (above);
the ones nobody asked for go first, so the version a client shows stays while the file is saved again and again.

A pack sees the same as `session.change` (`probecore.session.Change`, `None` for an ordinary session):

| Member | Meaning |
|---|---|
| `shape_map`, `shape_src` | arrays: new number of every earlier shape / earlier number of every shape; -1 = gone / new |
| `pieces.same`, `pieces.follows` | per earlier component of `session.ix`: the component that is the very same metal now, or -1; the component what is left of it belongs to (grown, shrunk, merged), or -1 when it is gone or fell apart |
| `pieces.near(um)` | the present components with metal within `um` of anything that came or went |
| `nets` | the same three for the components of `session.net_ix` |
| `edit.rect_map`, `edit.rects` | new number of every earlier rectangle (-1: made anew); the rectangles that came or went |
| `changed_nets`, `gone_nets`, `same_tech` | names as above; `False` when the layout changed what the technology resolves to |

To keep results, a `Feature` defines `adopt(earlier, change)`. It is called once, before the first query, when the earlier
session had this feature in use:

```python
def adopt(self, earlier, change):
    if not change.same_tech:
        return
    near = change.pieces.near(20.0)                    # leave out when the result depends on the net's own metal only
    for old, new in enumerate(change.pieces.same.tolist()):
        if new >= 0 and new not in near and old in earlier.results:
            self.results[new] = earlier.results[old]   # renumber components, rectangles and shapes inside it
```

Component, rectangle and shape numbers belong to one session. Anything a result stores by number has to be mapped, and must
not keep a reference to `earlier`.

### Metal and nets

`session.ix` is about metal: one component per connected conductor. `session.net_ix` is the same index with circuit nets: where
a cell gives two names to one piece of metal and the metal of one instance below it is what joins them (a tank coil between
OUTP and OUTN), the two are kept apart (`probecore/apart.py`), without a device list or cell names. The coil's metal
becomes the interior of an ideal device, hanging on the nearer end. Names, `nets()`, `target()`, `net_shapes()` and RCprobe use `net_ix`;
currents use `ix`. Rectangle numbers are the same in both. The session option `joinedNets: "together"`, or a `deviceMode` other than `ideal`, turns
it off; `warnings` lists what was separated (`nets-joined-by-device`). In `net_ix` all pieces of fill are one component, the net `floating metal`
(`probecore/fill.py`; `ix.r_fill` marks their rectangles, `floatingMetal: "separate"` turns it off).

Which layers conduct, and what a cut lands on, is decided once, while the technology is loaded (`probecore/tech.py`, `probecore/plates.py`): the plugins cannot
have different ideas of it.

### Routing

| Path | Answered by |
|---|---|
| `/health`, `/session`, `/session/<id>`, `/jobs/<id>`, `/nets`, `/pins`, `/net-shapes`, `/terminals` | the service |
| `/<pack>/<route>` | the pack; if it has no such route, the service's route of that name |
| `/<route>` with header `X-VL3D-Extension: <pack>` | same as `/<pack>/<route>` |
| `/r`, `/c`, `/table`, … without either | RC Probe (paths from before the packs) |

A front end therefore always writes unprefixed paths (`/session`, `/table`) and lets the proxy say which plugin
is calling. A pack that is missing or fails to import does not stop the service: `/health` gives
`packs.<name> = {state: "unavailable", reason}`, its routes answer 503 `RCP-E4010`, everything else works.

`python -m rcprobe serve` is the same service with the `rcprobe` pack alone.

## Adding a feature pack

1. A Python package with a `pack.py`:

```python
# mypack/pack.py
from probecore.session import Feature, content_key

class MyQueries(Feature):                    # one object per layout session, built on first use
    def area(self, net, cancelled=None):
        def run():
            rects, selection = self.target(net)            # everything of the Session is available
            r = self.ix.R[rects]
            um2 = float(((r[:, 2] - r[:, 0]) * (r[:, 3] - r[:, 1])).sum())
            return dict(selection, areaUm2=um2)
        return self.cached(content_key(['mypack.area', net]), run)

def register(pack):
    pack.feature(MyQueries)
    pack.route('POST', '/area', lambda req: req.feature().area(req.body.get('net')))
    pack.route('POST', '/areas', lambda req: _start(req))
    pack.route('GET', '/report/*', lambda req: _report(req.feature(), req.tail))

def _start(req):                             # long work: reply 202 {jobId}, poll /jobs/<id>
    q = req.feature()
    return req.job('areas', lambda job: [q.area(n['name'], job.cancelled) for n in q.nets()])
```

| In a handler | Meaning |
|---|---|
| `req.body`, `req.query`, `req.tail` | JSON object, query string, what `/*` matched |
| `req.session([id])` | the layout session (`sessionId` of the body or query) |
| `req.feature([id])` | this pack's `Feature` on it |
| `req.job(kind, fn)` | run `fn(job)` in the background; `job.cancelled()`; what it does is told with `job.progress(done, total)` or, from anywhere below it, `probecore.progress.stage(id)` / `.count(done, total)` |
| return a dict | 200 JSON (numpy values are converted) |
| return `probecore.packs.Reply(payload, status, content_type, headers)` | anything else; `payload` may be bytes |
| raise `ProbeError(code, message)` | `…E4004` → 404, `…E4009` → 409, `…E4010` → 503, else 400; a pack may use its own prefix |

   Handlers run in one thread per request. State belongs in the `Feature`; guard what a query changes. Prefix the
   keys given to `cached` with the pack name.
   `pack.doctor(fn)` adds checks to `probecore doctor`. `pack.route(..., root=True)` keeps an old unprefixed path.
2. Register it in the package's `setup.cfg`, which is all the service needs to find it:

```ini
[options]
install_requires =
    vl3d-probecore>=1.0,<2
[options.entry_points]
vl3d_probecore.packs =
    mypack = mypack.pack
```

3. Tests go into `tests/test_*.py` and `tests/*.test.mjs` (found by name); both interpreters of `tests/run_all.sh`
   (with and without scipy, Python 3.6 and current) must pass.

## Adding a plugin

1. `vl3d-extension.json` and `web/plugin.js` in the plugin's folder. With a Python backend the plugin's id **is** the
   pack name. Copy the `backend` block of RCprobe unchanged: all plugins of the service must describe the
   same process, because whichever is used first starts it. A plugin without a backend leaves it out.
2. `web/plugin.js` registers modes that are imported on first activation; a mode removes everything it created when it is
   switched off, and returns what a reload of the layout should bring back from `capture()`.
3. The version in the manifest is the package's `__version__`; a test compares them.
4. `shared_service.test.mjs` mounts the plugins in a real viewer server and checks one process and one index; it needs
   `VL3D_ROOT`, and `VL3D_SUITE` where the plugins are repositories of their own.

## Mounting

The viewer (1.3 or later) looks for plugins in the folders registered with `vl3d plugins add`, in its own plugin folder and in what
`--plugins` names. An installed package puts its plugin under `<prefix>/share/vl3d/plugins/<id>`, one folder for all of them;
`python -m probecore plugins` prints it, or the repository when the package runs from a checkout (`pip install -e`).

The first plugin that needs the backend starts `{python} -m probecore.serve`, `{python}` being the viewer's interpreter
(`VL3D_PYTHON`); the packages have to be installed there. A plugin whose package is missing gets `RCP-E4010` with the interpreter
that was used.
