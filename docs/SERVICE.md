# Layouts, technology and the local service

What every feature pack shares: the inputs, the technology tools and the HTTP routes that do not belong to one analysis. The routes of the
analyses are in the documents of [RCprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe/blob/main/docs/API.md) and [Iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe/blob/main/docs/IPROBE.md#5-routes).
How sessions are shared is in [ARCHITECTURE.md](ARCHITECTURE.md).

## Inputs

**Layout** — VL3D schema-v2 JSON (`.json` / `.json.gz`, micrometres, flattened world
coordinates; shape index = position in `shapes`). Used fields: `shapes[].layer/type/points/
holes/width/net/hierPath/purpose`, `pins[]`, `instances[]` (for ideal/excluded cells),
`deviceScopes`, `layers[]` (z, kind, via endpoints as fallback). An optional `labels` array
(or a sidecar file) `[{text, layer, x, y, hierPath?}]` names nets of GDS imports.

**Technology** — one of
* `rcprobe.tech.v1` (see `examples/generic.tech.json`):
  `layers[]` with `name`, `kind` (`metal|poly|diffusion|via|contact|marker`), `zBottomUm`,
  `zTopUm`; conductors: `conductivitySPerM` or `sheetResistanceOhmSq`, optional
  `rhoVsWidth: [[width_um, rho_ohm_um], ...]`, optional `cutBy: [layer, ...]` (gate poly
  cuts diffusion, a resistor marker cuts poly); cuts: `lowerLayer(s)`, `upperLayer(s)`,
  `resistancePerCutOhm`, `cutSizeUm`; top level `dielectrics: [{zBottomUm, zTopUm, epsilonR}]`,
  `substrate: {zTopUm, epsilonR, resistivityOhmCm}`, `defaultEpsilonR`, `aliases`
  (layout layer name → tech layer name);
* a VL3D layer profile (schemaVersion 1) with the extension contract's optional electrical
  fields (`streamLayers[...]` / `rules[].properties`: `conductivitySPerM`,
  `sheetResistanceOhmSq`, `resistancePerCutOhm`, `cutSizeUm`, plus a free-form `electrical`
  object read like a native layer: `rhoVsWidth`, `cutBy`, `kind`; `kind: "marker"` layers;
  top-level `dielectrics`, `substrate`, `electricalExtras.textLayers/aliases`). `rhoVsWidth`
  is in ohm·µm (values below 1e-4 are read as ohm·m and converted; `rhoVsWidthOhmM` is explicit);
* nothing: the layout's own layer table plus textbook defaults (copper, SiO2), every one
  reported under `approximations` as *assumed*.

**Text labels** — stream imports carry `labels: [{text, layer, x, y, hierPath, mapped}]` in the
layout JSON (VL3D ≥ the extension-API round 3); a sidecar `{labels: [...]}` file is still accepted.
A label on an unmapped text layer (`"139/0"`) is resolved through the technology's `textLayers`
map (`{"139/0": "M9"}`; in a VL3D profile: `electricalExtras.textLayers`), else attached to the
topmost conductor under it, unless the same text of the same cell names metal elsewhere already (what lies under a
repeated label may be fill). Labels with whitespace are annotations and ignored.

**Net names** come from the shapes' own `net` fields, pins and labels. A name belongs to the cell it is drawn in: the
shallowest one names the net, and a name from below the top cell that occurs on several nets carries its occurrence path
(`I1_BANK/I3_SW/G`), so equal names inside different instances never join.

**Options** (session)

| Option | Meaning |
|---|---|
| `deviceMode` | `ideal` (default): device interiors stay in connectivity and act as neighbours/shields but are never part of a measured conductor (sign-off "ideal xcell" convention); `exclude`: interiors dropped; `conductor`: interiors are ordinary wiring |
| `devicePatterns: [glob]` | instance-master globs marking devices; device scopes of the layout (`deviceScopes`, OA exports) are always used |
| `virtualConnect` | `true` (default): same-named pieces form one net (C is summed over all pieces, R needs a geometric path and reports `RCP-E2005` across pieces); `false`: pieces become `NAME`, `NAME#2`, …; a list joins only those names |
| `floatingMetal` | `together` (default): pieces of fill are one net, `floating metal`, see *Fill* in [METHOD.md](https://github.com/chloeyntu-byte/vl3d-rcprobe/blob/main/docs/METHOD.md); `separate`: every piece is a net |
| `joinedNets` | `apart` (default): two nets that only a device's own metal joins (the ends of a coil) are two nets, see *Metal and nets* in [ARCHITECTURE.md](ARCHITECTURE.md); `together`: metal decides |
| `idealCells`, `idealDeviceKinds`, `excludeCells`, `excludeDeviceKinds` | lower-level forms of the above. `idealCells` has to be the list of the extraction you compare with; on the command line `--xcell` and `--names` make it ([PORTING.md](PORTING.md) §7) |
| `layerMap` | role-based layer map (dict or path), see *Technology import* below |
| `convention` | `physical` (default): capacitances as the fields are; `signoff`: as rule-based extractors were seen to count, for comparing with one ([METHOD.md](https://github.com/chloeyntu-byte/vl3d-rcprobe/blob/main/docs/METHOD.md) §5) |
| `deviceCoupling` | what wiring has to the inside of an ideal device: `ground` (default) - it shields and counts as ground, listed as `substrate` (sign-off "ideal cell" convention); `nets` - it counts between the wire and the net the metal belongs to |
| `contactCoupling` | `count` (default): contacts on diffusion have a capacitance to the gate beside them, for transistors drawn in the open; `none` |
| `gateRegions` | `ideal` (default): where a conductor cuts a diffusion layer (poly over the channel) the overlap is a MOS gate - kept for connectivity, never part of a measured conductor; `conductor`: ordinary wiring |

Every result reports `devices: {mode, instances, ideal, excluded}`.

## Technology import (`probecore tech`)

```
probecore tech convert FILE [FILE ...] [--from emx|itf|ict|calibre|vl3d|rcprobe ...] -o tech.json
                     [--emit-vl3d-profile profile.json] [--layer-map map.json] [--profile field]
                     [--rho-spacing UM] [--ict-resistivity ohm-um|sheet]
probecore tech check TECH [LAYOUT] [--layer-map map.json] [--json] [--strict]
probecore tech suggest-map LAYOUT TECH [--stream-map streams.map] [-o map.json] [--min-confidence 0.3]
probecore doctor [--json] [--port N] [--viewer DIR]
```

Python: `probecore.techio.convert([(fmt, path), ...])`, `probecore.techio.merge(a, b)`,
`probecore.techio.check.check(tech, layout=None, layer_map=None)`,
`probecore.techio.mapping.suggest_map(layout, tech, stream_map=None)` / `map_file(...)`,
`probecore.techio.vl3d.emit_profile(doc, layer_map=None)`, `probecore.doctor.doctor()`.

Additional optional `rcprobe.tech.v1` fields written by the importers: per layer `gds` (stream
layer `"L/D"` it is drawn on; layout layers with that number map to it automatically),
`gdsExpression` (a derived region, informational), `cutByGds`, `resistanceAreaOhmUm2`
(area-specific cut resistance; per-cut R = value / cut area, the cut size from `cutSizeUm` or
measured from the layout), `resistancePerCutByLowerOhm` (`{layer: ohm}` where a contact has another resistance on some of its lower layers),
`widthBiasUm` (actual minus drawn width, µm: a number or `{widthsUm: [...], spacingsUm: [...], values: [[...]]}` with one row
per width; capacitances and resistances use the actual width), `rhoVsWidthSpacing` (Ω·µm, a table of the same form) and `thicknessVsWidthSpacing`
(thickness relative to the nominal one; both for resistances), `kindInferred`, `minWidthUm`, `minSpacingUm`, `tc1`/`tc2`
(informational), `assumed`, `notes`; top level `importedFrom`, `assumed`, `notes`, `textLayers`,
`layerMap`, `backgroundEpsilonR` (above the declared dielectrics; default: air when there are any).

Layer map (`--layer-map`, option `layerMap`, or `layerMap` inside a tech file):
`{ "<layout layer name | L/D>": {"tech": NAME, "role": metal|poly|diffusion|via|contact|marker|text|ignore,
"lowerLayers": [...], "upperLayers": [...], "cuts": [...], <any tech layer field>} }`. A role for a
layer the technology lacks creates it (textbook values, reported as assumed); `text` makes
labels on that layer name nets of `tech`; `cuts` removes a marker's area from those layers.
A cut with several lower (upper) endpoint layers connects only the nearest one under (over) it.

## Routes of the service

`python -m probecore.serve --port N` (standard library, 127.0.0.1 only) mounts every installed feature pack. These routes answer at the root and
under every pack's prefix; the packs' own routes are under `/<pack>/`.

| Route | Body / query | Reply |
|---|---|---|
| `GET /health` | | `{ok, service, version, pid, sessions, jobs, indexBuilds, indexEdits, packs: {<name>: {state: ready\|unavailable, reason?}}}` |
| `POST /session` | `{layoutPath \| layout, techPath \| tech, labelsPath \| labels, options, maxNets?, baseSessionId?, changed?}` | session info + `netList`; the same content, technology and options re-use the open session (`reused: true`); an edited version of an open layout is derived from it and the reply has `change`; with `async: true` a job (`202 {jobId}`) whose progress can be followed |
| `GET /session/<id>`, `DELETE /session/<id>` | | info / `{ok}` |
| `GET /session/<id>/change` | | what differs from the session it was derived from |
| `GET /nets?session=<id>[&named=1]` | | `{nets}` |
| `GET /pins?session=<id>&net=<name>` | | `{pins}` |
| `POST /net-shapes` | `{sessionId, net}` | `{net, indices}` |
| `POST /terminals` | `{sessionId, net}` | pins, labels and device contacts of the net |

Errors are `{"error": {"code", "message"}}` with HTTP 400 (bad input), 403 (not from this machine), 404 (unknown session, job or route), 503
(feature pack not available, `RCP-E4010`) or 500 (bug).

### An edited layout without reading it

A client that knows what an edit did can say so. The session is then made from the one before in a fraction of a second, whatever the
size of the file:

```jsonc
POST /session
{ "baseSessionId": "4f0c…",                      // the session of the version before
  "layoutPath": "/…/top.json", "techPath": "…", "options": { … },        // as always: the same technology, labels and options as that one
  "changed": {
    "shapes": { "added":   [29884],              // numbers in the new layout, ascending
                "removed": [29884],              // numbers in the version before, ascending; a widened shape is in both lists
                "content": [ { "layer": "M4", "type": "rect", "points": [[…], …], "bbox": …, "hierPath": "TOP/I1", "net": "", … } ] },
                                                 // the added shapes as in the layout JSON, in the order of "added"
    "runs": [[0, 0, 29884], [29885, 29885, 149412]],     // [number before, number now, how many]; may be left out when the shapes that
                                                 // stayed are in the same order as before
    "rest": {},                                  // top-level fields of the layout JSON that differ, with their new value
    "exportId": "9b1e…" } }                      // of the new file, if it has one
```

* `shapes.added`, `shapes.removed` and `runs` are those of `changed` in the viewer's `layout:reloaded` event (send plain arrays, not typed
  ones). `content[i]` is `api.layout.data().shapes[added[i]]`.
* `rest` has to be there, empty when nothing else differs. The fields that count are `cell`, `library`, `layers`, `technology` (the viewer's
  `parts.stack`), `instances`, `deviceScopes` (`parts.instances`), `pins` and `labels` (`parts.pins`). A client that cannot tell sends no
  `rest`: the file is read then, as without `content`.
* The changes must be complete between these two versions. After reloads that no session was made for, name the last session and describe
  all that happened since, or leave `changed` out.
* The exporter's list of changes (`vl3d.layout-delta.v1`, written beside the layout as `<name>.delta.json`) can be sent as `changed` as it is.
  Without `changed` the service looks for that file itself and uses it when it leads from an open session to the file at `layoutPath`.
* What is incomplete, contradicts itself or starts from a session that is gone is not used; the file is read. Without `layoutPath`
  (a layout the browser holds) the answer is `RCP-E4004` then: send `layout`.
* A version the service has made already - a file that is followed (`follow`, [ARCHITECTURE.md](ARCHITECTURE.md)), another client - is not made
  twice: the reply has `reused: true`, and its `change` may start from a later version than yours (`change.baseSessionId`).
* The reply is the same as for the file, with `fromChanges: true`. The file is looked at later, when no request has come for two seconds. If
  it is not what the changes led to, the session is dropped and the next request gets `RCP-E4004`: open the layout again without
  `changed`. `GET /health` counts such cases (`wrongChanges`).

`probecore.edits.between(earlier_layout, new_file_bytes)` makes this request body from two versions: the reference for a client,
and what the tests compare with a session read from the file, array for array.

### What a session warns about

`warnings` of the session info: `[{code, …}]`.

| `code` | More fields | Meaning |
|---|---|---|
| `capacitor-plate-assumed` | `layer`, `between: [below, above]`, `cut`, `message` | a layer without a role was taken for the top plate of capacitors: the cuts of one via layer lie in its shapes, those lie on the metal below, and the layout says that there are capacitors |
| `capacitor-plate-not-known` | the same | it looks like one, but the layout does not say that there are capacitors: while it has no role, both plates are one net |
| `nets-joined-by-device` | `items: [{instance, nets}]` | nets that only a coil's metal joins; they are kept apart |
| `net-name-conflict` | `items: [{component, names}]` | one piece of metal with several names |
| `layer-no-z` | `layer` | a conductor without a height: not analysed |

A layer of the technology can have `kind: "ignore"` (its shapes take no part, and it is not taken for a plate either) and `approximate: true` (its heights
are placeholders: they are used, and listed as `assumed`).

### Electrical values per request

`/r`, `/summary`, `/table` and `POST /export` take `tech`, a `vl3d.tech.v1` document (the viewer's Technology table, or any object
with these fields):

```json
"tech": { "schema": "vl3d.tech.v1", "layers": [
  { "name": "M6", "conductivitySPerM": 5.0e7, "sources": { "conductivitySPerM": "user" } },
  { "name": "M7", "thicknessUm": 0.9, "sources": { "thicknessUm": "user" } },
  { "name": "V5", "resistancePerCutOhm": 0.8, "sources": { "resistancePerCutOhm": "user" } } ] }
```

They replace conductivity, sheet resistance, `rhoVsWidth`, resistance per cut and (with an area-specific value) cut size for that request. A field whose
source is `user`, or a layer whose `material` is, always wins; any other source only replaces a textbook default
of the engine, never a number of the technology file.

*Heights.* `api.tech.export()` has the final ones: where `sources.zBottomUm` is `user` (edited) or `derived` (pushed along by a layer below) and
where the thickness was edited, `zBottomUm` and `zTopUm` are taken as they are. A document in which no layer is `derived` may leave the
rest to the service: a `thicknessUm` with source `user` makes the layer grow or shrink upwards from its bottom face and everything above moves
along, while `zBottomUm` / `zTopUm` with source `user` set the heights of that layer alone. Declared dielectrics move with the layers they lie
between, and the resistivity stays.

*Dielectrics and substrate* (top level): `dielectrics: [{zBottomUm, zTopUm, epsilonR}]` replace the declared slabs when `dielectricsSource` is `user`;
`defaultEpsilonR` (where there is no slab) and `backgroundEpsilonR` (above the topmost one) count when `epsilonSources.<field>` is `user`;
`substrate.zTopUm` when `substrateSources.zTopUm` is. The substrate is a grounded plane: its `epsilonR`, `resistivityOhmCm` and `grounded` are not used.

*Not for a request:* `role`, `sameAs`, `lowerLayer`, `upperLayer` and layers the technology does not have change what is connected. They need a
session of their own whose `tech` has them.

R and C both follow. What is connected does not depend on any of the values above, so the session and its index are kept, and the
evaluated capacitances too unless heights, dielectrics or the substrate changed; a stack that was not
seen before costs its edge tables once (METHOD §4). Python: `s.rc.with_electrical(doc).resistance(…)`.

### `GET /jobs/<id>` / `DELETE /jobs/<id>`
`{ jobId, kind, state: "running"|"done"|"cancelled"|"error", stage?, done, total, detail?, etaS?, elapsedSeconds, next?, result?, error? }`.

**Progress.** `stage` says what is being done, `done` of `total` how much of that stage, in a unit proportional to the time it takes (`total: 1`: a
share; `total: 0`: nobody knows how much there is), `detail` a few words (`"12 of 22 nets"`). All of it is counted work, none of it a clock.
`etaS`, seconds until the job is done, comes from the speed so far and is missing while that says little: in the first 10 % and the first second, and
where a later stage cannot be foreseen. Every estimate is given as it is: one alone may be far off, and who shows it should wait until a few in a row name the same end, as the
viewer's task area does. `next` is the job that goes on when this one is done (a table whose values are a draft).

`share` (0 .. 1) is there where all stages are known beforehand (`/quick`, `/r`, `/c`, `/neighbours`, `/net-row`): how much of the whole job is done, by the part of the time each stage
usually takes. It stands still where a stage cannot tell how far it is (`solve` with SciPy; without it the solver reports its digits), and never goes back.

| job | stages |
|---|---|
| `/session` | `read` (the file), `shapes`, `connect`, `names` |
| the table | `prepare`, `nets` (work left by the metal in view of every edge, not by the number of nets) |
| its final values | `tables` (values of the edge tables), `nets` |
| `/quick`, `/c`, `/neighbours` | `fields`, `sums` |
| `/quick` with `r`, `/r` | `mesh`, `solve` |
| `tables` (`c.sampling.jobId` of a `/quick` answer that is a draft) | none; values of the edge tables, of those that are owed |
| `/net-row` | `prepare`, `waiting` (an extraction is in the middle of a portion), then those of C and R |
| `/export` | those of the table it waits for, `spacing` |

DELETE requests cancellation (the job stops between components). The older async query jobs
(`/r`, `/c`, `/summary` with `async: true`) answer on the same route with the same `state` field.

### `GET /aliases`, `POST /aliases`
What the schematic calls the nets. `POST {sessionId, source, nets: [{shape | net, name | names}]}` replaces what `source` had registered; `shape` is any shape
of the metal. `GET ?sessionId=` → `{version, nets: {layout net: [schematic names]}}`. In Python `probecore.aliases.aliases(session)` with `set`, `table` and
`resolve`. RCprobe's routes that take `net` accept either name. The table follows a session derived after an edit.

### `POST /net-of`
`{sessionId, indices}` → `{nets: [{net, rects, wiring}]}`: the nets the shapes are connected to, the one with most of them first. For a
name that is drawn inside a cell and is not the name of the net (`wiring: false`: metal inside devices only).

## Error codes

| Code | Meaning |
|---|---|
| RCP-E1001 / E1002 | layout missing / not schema-v2 or wrong units |
| RCP-E1101 / E1102 | technology invalid / layer without usable z |
| RCP-E2001 | unknown net or empty selection |
| RCP-E2002 | terminal not on the selected conductor |
| RCP-E2003 | terminals not connected through the selection |
| RCP-E2004 | fewer than two distinct terminals |
| RCP-E2005 | terminals on different pieces of a net joined only by name (virtual connect) |
| RCP-E4001 / E4003 / E4004 | bad request / non-loopback client / unknown session, job or route |
| RCP-E4009 | `rcprobe ui`: Layout 3D Viewer not configured, not reachable, without RCprobe mounted, or its import failed (HTTP 409) |
| RCP-E4010 | feature pack not available in this service; the message has the reason (HTTP 503) |
| RCP-E0499 | cancelled |
