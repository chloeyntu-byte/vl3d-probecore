# Porting to a new process or layout

This is the checklist for "I have a new PDK / a new layout — how do I get trustworthy numbers
out of RCprobe and Iprobe". Nothing in them knows a particular process: layers are identified by
role (metal, via, contact, poly, diffusion, marker, text), stack order and the numbers in
*your* technology files. Every value that had to be assumed is listed in the results under
`approximations`.

## 0. Environment (once per machine)

```bash
python -m pip install --only-binary :all: numpy scipy "gdstk<1"    # optional: scipy for large supply nets, gdstk to read GDSII / OASIS
probecore doctor                                         # Python, numpy/scipy, writable dirs, port, a built-in self-test, the installed packs
```

Checkpoint: `probecore doctor` says `environment: OK`. It also says whether scipy is there; without it
a large supply net takes a second or two longer with the same values, and the very largest (a resistance mesh of more than 120 000 cells, such as the supply of an
array of a thousand units) get the reason instead of a resistance. Python ≥ 3.6 and numpy ≥ 1.19 are enough.
Directories and the port come from `RCPROBE_TMPDIR`, `RCPROBE_CACHE_DIR`, `RCPROBE_PORT`. Layouts of more than 20 000 shapes are
kept decoded in the cache directory (12 files at most), so opening one again is faster; `RCPROBE_LAYOUT_CACHE=0` turns that off.
Each process uses up to 3 GB of memory for results, or half of what the machine has if that is less, so several at once add up; `RCPROBE_MEMORY_MB` sets another limit. The
commands say on stderr what they are doing when it takes longer than two seconds; `RCPROBE_PROGRESS=0` turns that off.

## 1. Collect what you already have

Any of these describe the stack; more than one can be combined. Capacitances of narrow lines need the difference between drawn and
actual width (tens of percent in fine processes) and the height of the silicon surface next to the poly; the rule file has both:

| Source | Gives | Typical location |
|---|---|---|
| EMX process file (`.proc`) | metal/via heights, conductivity or sheet R, via R, **stream layer numbers** | the EMX setup of your PDK |
| Calibre xRC rule file | full stack table (header comments), height of the silicon surface, sheet R, rho(width), actual minus drawn width, contact R | the PDK's RCX directory (only the plain-text parts are read) |
| Synopsys ITF / Cadence ICT | stack, sheet R or resistivity, via R and size | StarRC / Quantus setup |
| VL3D layer profile | whatever electrical fields it carries | your viewer setup |
| Cadence stream layer map (`name purpose layer datatype`) | names for stream numbers, pin/text purposes | the PDK's tech library |

## 2. Convert

This one command gives the most accurate technology file there is for RCprobe; it needs the stack (EMX, ITF or ICT) and the **rules file of the parasitic
extraction** of the same PDK and metal option:

```bash
probecore tech convert my.proc my_xrc.rules -o tech.json --emit-vl3d-profile profile.json
```

The first file wins; later files only fill what is missing (here: the rule file adds poly and
diffusion sheet resistance and rho(width) tables to the EMX metals). Formats are detected from
the content; force one with `--from emx|itf|ict|calibre|vl3d|rcprobe` (once, or once per file).

The rules file brings what the others do not have: the actual minus the drawn width of a line, its resistivity and its thickness, each over drawn width and spacing.
In a fine process that is worth tens of percent in the C and R of narrow lines. When a technology file has none of it, the command line says so on stderr and
`tech check` lists it as `drawn-only`. The file is made from your PDK's data: keep it where the PDK is.

Checkpoint: the summary line reports layers, dielectric slabs and the number of assumptions.

## 3. Check the technology

```bash
probecore tech check tech.json
```

Checkpoint: **0 errors**. Errors point at unit mistakes (nm or Å typed as µm, Ω·cm typed as S/m,
rho tables not in Ω·µm), missing cut endpoints and similar. Warnings are stated assumptions
(textbook values, nominal z, a cut size that will be measured from the layout).

## 4. Get the layout

GDSII and OASIS files can be given to every command as they are when gdstk is installed (`rcprobe table chip.gds …`; `--cell NAME` when the file has several cells at
the top). For the viewer, or from OpenAccess, a VL3D JSON:

From GDS/OASIS: `python3 <viewer>/tools/import_stream_layout.py chip.gds --output chip.json`
(add `--pdk-profile profile.json` from step 2 to get named layers right away). From OA: the
viewer's OA export. Without a profile the layers are called `L<layer>_D<datatype>` — that is fine.

## 5. Map layout layers to technology layers

```bash
probecore tech suggest-map chip.json tech.json --stream-map streams.map -o map.json
```

Suggestions come from stream numbers in the technology (`gds`), names (`metal1` ~ `M1`), the
stream layer map, and geometry (square cuts and the layers they land on). Each line has a
confidence and the reasons; what is under 0.3 (a layer that cuts land on, but cuts of other levels just as
much: probably a marker) is listed and not written (`--min-confidence`). Review `map.json`; entries look like

```json
{ "L17_D0": {"tech": "POLY", "role": "poly"},
  "139/0":  {"tech": "M9", "role": "text"},
  "29/0":   {"tech": "RES_MARK", "role": "marker", "cuts": ["POLY"]},
  "L58_D0": {"tech": "CAP_TOP", "role": "metal", "zBottomUm": 7.2, "zTopUm": 7.4},
  "L99_D0": {"role": "ignore"} }
```

Roles: `metal`, `poly`, `diffusion`, `via`, `contact` (with `lowerLayers` / `upperLayers`),
`marker` (with `cuts`: its area is removed from those layers — resistor bodies, slots), `text`
(labels on that layer name nets of `tech`), `ignore`. A role for a layer the technology lacks
creates it with textbook values (reported as assumed).

Checkpoint: nothing you expect to conduct is left under "not mapped".

**Things the suggestion cannot know — add them yourself:** resistor-body / salicide-block
markers (`role: marker, cuts: [poly]`), unusual cut-to-plate relations, and the z of layers the
technology files do not describe (capacitor plates, front-end layers missing from an EMX file).

## 6. Check technology and layout together

```bash
probecore tech check tech.json chip.json --layer-map map.json
```

Checkpoint: no `layout-layer-unknown` warning for a conductor; cut sizes measured from the layout
look right (`cut size ... measured from the layout`).

## 7. Choose the device convention

`--device-mode ideal` (default) keeps device interiors out of the measured conductor; give
`--device-patterns 'nmos*,pmos*,*cap*,*res*'` (instance master globs) or use a layout with device
scopes. Without any device information, gate regions (poly over diffusion) are still treated as
devices (`gateRegions: ideal`) and the diffusion's junction capacitance is left to the device
model.

Cells whose model describes the metal in them as well (capacitors, RF transistors, resistors) have to be left to it, or they are counted twice. A layout from
OpenAccess says which they are. For a GDSII file one of these does, in this order of precision:

* `--xcell FILE`: the list of ideal cells your extraction uses. The same cells are left out, everything else is extracted as drawn (`deviceMode: conductor`);
* `--names top.cdl`: the netlist of the schematic. Devices it calls like a subcircuit without defining it (`X1 a b c capacitor_model`) are left to their models when their
  cells have wiring in them, more than contacts and the first metal over poly or diffusion;
* `--ideal-cells 'cap*,res_rf*'` by hand, instead of either.

The cells have to be those of the extraction you compare with, no more and no fewer. One too few, and what is inside a capacitor counts as wiring; one too many -
a dummy capacitor that the extraction takes for metal - and its metal is missing from the net it hangs on: 33 dummies took a quarter off a ramp line that way. So let
`--xcell` or `--names` make the list, and do not copy `idealCells` from another project.

With none of them the command line lists the cells that are drawn like finger capacitors. It only asks: a dummy looks the same and is wiring.

### Names of the schematic

Nets of a GDSII file have the names of its labels and else names made from the layout. `--names FILE` (it may be repeated; *Schematic names* in the viewer) takes them from

* the **netlist** of the schematic (CDL, SPICE): nets are paired by the transistors and devices on them, starting from the names both have. Nets the
  circuit does not tell apart - the inner nodes of equal cells in parallel - keep the name of the layout;
* the folder an **LVS** run left (`svdb`, with its layout netlist `.sp` and cross reference `.nxf`);
* a **DSPF** with coordinates, or a table `layout name, schematic name`.

The tables then have the schematic's name in `net` and the layout's in `layoutNet`.

## 8. Run

With RCprobe installed:

```bash
rcprobe table chip.gds --tech tech.json --names chip.cdl --kind both -o results        # every net and every coupling, from one run
rcprobe compare results chip_v2.gds --tech tech.json --names chip_v2.cdl               # what the next version changed; sides may be layouts or results
rcprobe nets chip.json --tech tech.json --layer-map map.json --named
rcprobe c chip.json OUT --tech tech.json --layer-map map.json --to VSS
rcprobe r chip.json OUT --tech tech.json --layer-map map.json --from pin:OUT --to pin:IN
```

Checkpoint: `rcprobe info ... --json` lists `layerMapping` and `unusedLayoutLayers`; the result's
`approximations` list every assumption in force.

## 9. Sanity-check one number per module class

Before trusting a new process, compare one quantity per module class with a hand estimate or a
sign-off extraction: a straight wire (R = Rs·L/W), a MOM capacitor (lateral parallel-plate ×
roughly 1.7–1.8 for fringe), an inductor (squares × Rs on the top metal), a supply net.

## Common mistakes

| Symptom | Cause | Fix |
|---|---|---|
| Every net merges into one | a via lands on a plate *and* the layer under it (MIM top plate), or a resistor body is not cut | map the plate as its own layer (the via then lands on the nearest layer); `role: marker, cuts: [poly]` for resistor bodies |
| Nets named `_s123` only | labels sit on unmapped text layers | `role: text` entries (suggest-map proposes them from the stream map) |
| Huge capacitance to the substrate | a diffusion/surface layer placed above the substrate with a tiny gap, or z in nm | `tech check`; give diffusion z at the substrate top |
| RCP-E2003 on a net that is one piece | terminals on different pieces joined only by name, or a layer missing from the map | `rcprobe info`: `unusedLayoutLayers`; map the layer |
| Contact resistance looks like the default | area-specific value without cut size and no cut shapes on that layer | map the cut layer so its shapes are measured, or give `cutSizeUm` |
| ICT conductor resistance off by thickness | `resistivity` meant as Ω/□ in your file | `--ict-resistivity sheet` |
