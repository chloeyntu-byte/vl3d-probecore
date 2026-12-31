# probecore

The Python backend two plugins of [Layout 3D Viewer](https://github.com/chloeyntu-byte/layout-3d-viewer) share: **[RCprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe)** (parasitic R and C)
and **[Iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe)** (simulated currents and current density). It reads and indexes a layout once for both, follows its edits,
reads technology files, solves sheet networks and serves the plugins on the local machine. It has no analysis of its own: you
install it together with one of the plugins, and their READMEs say how.

[中文说明](#中文说明) · [Architecture, adding a pack](docs/ARCHITECTURE.md) · [Inputs, technology, HTTP routes](docs/SERVICE.md) · [Porting to a new PDK](docs/PORTING.md)

## The suite

![Layout 3D Viewer is the engine; RCprobe, Iprobe and EMprobe add analysis to it; RCprobe and Iprobe share the Python backend probecore; EMprobe runs in the browser only](docs/suite.svg)

| Plugin | Question | Runs in |
|---|---|---|
| **[RCprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe)** | How much R and C does this net have, to what, and where does it come from? | browser + Python |
| **[EMprobe](https://github.com/chloeyntu-byte/vl3d-emprobe)** | How far does the field of this coil reach, and how much of the line carries current? | browser |
| **[Iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe)** | Which wire or via carries more than its layer allows, with the currents of my testbench? | browser + Python |

All of them are fast estimates for layout iteration, not sign-off.

**Versions that go together**

| Package | Version | Needs |
|---|---|---|
| [vl3d-probecore](https://github.com/chloeyntu-byte/vl3d-probecore) | 0.1.1 | Python ≥ 3.6, numpy ≥ 1.19 |
| [vl3d-rcprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe) | 0.1.1 | vl3d-probecore >=0.1, <0.2; viewer ≥ 1.3.0 |
| [vl3d-iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe) | 0.1.1 | vl3d-probecore >=0.1, <0.2; viewer ≥ 1.3.0 |
| [vl3d-emprobe](https://github.com/chloeyntu-byte/vl3d-emprobe) | 0.1.1 | viewer ≥ 1.3.0 |

A pack made for another version of the core is refused with the reason, when it is installed and when the backend starts. Viewer 1.3.0 is the first one with
what the plugins build on: the task area that shows every wait, and the technology table that can be filled in by hand. An older viewer does not load them and says why.

## Everything at once

Needed: Linux with git, Node.js 18 or later and Python 3.6 or later. The commands put [Layout 3D Viewer](https://github.com/chloeyntu-byte/layout-3d-viewer), a Python environment and the three plugins into the current folder
and start the viewer. Paste them into `bash` (type `bash` first if you use csh or tcsh).

<!-- check: web rcprobe iprobe emprobe -->
```bash
git clone https://github.com/chloeyntu-byte/layout-3d-viewer
VL3D=$PWD/layout-3d-viewer/bin/vl3d
# a Python environment for the viewer and its plugins; any python3 from 3.6 on
python3 -m venv vl3d-python
PY=$PWD/vl3d-python/bin/python
$PY -m pip install --upgrade pip
$PY -m pip install --only-binary :all: numpy scipy "gdstk<1" ijson
$PY -m pip install git+https://github.com/chloeyntu-byte/vl3d-probecore git+https://github.com/chloeyntu-byte/vl3d-rcprobe git+https://github.com/chloeyntu-byte/vl3d-iprobe
$VL3D plugins add "$($PY -m probecore plugins)"
git clone https://github.com/chloeyntu-byte/vl3d-emprobe
$VL3D plugins add ./vl3d-emprobe
# remember this Python, then start
$VL3D setup --python $PY --write
$VL3D web
```

Later, start it with `layout-3d-viewer/bin/vl3d web`. `--only-binary :all:` keeps pip from compiling numpy, which fails on CentOS 7 and other systems with an old compiler. scipy is
optional: without it a large supply net takes a second or two longer, and the very largest (a resistance mesh of more than 120 000 cells, such as the supply of an array of a thousand units) get the reason instead of a resistance. gdstk and ijson are for the viewer: it opens GDSII and OASIS files and traces connections with them.

**Without internet access.** On a computer with internet access, and with the same operating system and Python version:

<!-- check: collect rcprobe iprobe emprobe -->
```bash
mkdir vl3d-offline && cd vl3d-offline
git clone https://github.com/chloeyntu-byte/layout-3d-viewer
git clone https://github.com/chloeyntu-byte/vl3d-emprobe
python3 -m venv collect
PY=$PWD/collect/bin/python
$PY -m pip install --upgrade pip
$PY -m pip download --only-binary :all: -d wheels pip numpy scipy "gdstk<1" ijson
$PY -m pip wheel --no-deps -w wheels git+https://github.com/chloeyntu-byte/vl3d-probecore git+https://github.com/chloeyntu-byte/vl3d-rcprobe git+https://github.com/chloeyntu-byte/vl3d-iprobe
rm -rf collect
```

Copy the folder `vl3d-offline` over. There, in the folder that holds it:

<!-- check: offline rcprobe iprobe emprobe -->
```bash
cd vl3d-offline
VL3D=$PWD/layout-3d-viewer/bin/vl3d
python3 -m venv vl3d-python
PY=$PWD/vl3d-python/bin/python
$PY -m pip install --no-index --find-links wheels --upgrade pip
$PY -m pip install --no-index --find-links wheels numpy scipy "gdstk<1" ijson
$PY -m pip install --no-index --find-links wheels vl3d-rcprobe vl3d-iprobe
$VL3D plugins add "$($PY -m probecore plugins)"
$VL3D plugins add ./vl3d-emprobe
$VL3D setup --python $PY --write
$VL3D web
```

### Your process data

Layer thickness, conductivity and via resistance come from the viewer's layer profile. *Layers →
Technology…* in the viewer shows every value with its origin and lets you enter it by hand: thickness, heights and gaps, dielectrics, materials, what a layer is and
what a via connects. Results follow. What is
missing is replaced by textbook values and marked *assumed*. What a PDK ships with (EMX process files, ITF, ICT, the plain-text parts of xRC rules)
is converted by one command, `python -m probecore tech convert my.proc my_xrc.rules -o tech.json`; see [PORTING.md](docs/PORTING.md). With the rules file narrow lines
are at their width, thickness and resistivity on silicon, which is what makes C and R of a fine process accurate.

## Commands

```
probecore doctor                 checks this Python, the installed packs and their versions
probecore plugins                the folders for "vl3d plugins add"
probecore tech convert | check | suggest-map        technology files, see docs/PORTING.md
probecore serve [--port N] [--packs a,b]            the service by itself (the viewer starts it on demand)
```

`python -m probecore …` is the same. `vl3d-probes ui | serve | doctor | plugins` is a second name for the most used ones, with RCprobe's result window.

## Development

Put the four repositories next to each other and install the Python ones as they are:

```bash
$PY -m pip install --no-deps -e ./vl3d-probecore -e ./vl3d-rcprobe -e ./vl3d-iprobe
PYTHON=$PY VL3D_ROOT=/path/to/layout-3d-viewer ./vl3d-probecore/suite/run_all.sh [--browser]
```

`suite/run_all.sh` runs the tests of every repository it finds beside this one, then those that need several plugins at once (`suite/*.test.mjs`): one
process and one index for all, and the same questions to it. `tests/run_all.sh` runs this repository alone; what needs a feature pack that is not installed is left out.

## 中文说明

probecore 是 Layout 3D Viewer 两个插件共用的 Python 后端：**[RCprobe](https://github.com/chloeyntu-byte/vl3d-rcprobe)**（寄生 R、C）和 **[Iprobe](https://github.com/chloeyntu-byte/vl3d-iprobe)**（仿真电流与电流密度）。
它把版图读入并索引一次供两者共用，跟随版图改动，读工艺文件，解片电阻网络，并在本机提供服务。它自己不做任何分析，随插件一起安装。

![Layout 3D Viewer 是引擎，RCprobe、Iprobe、EMprobe 三个插件往上加分析功能；RCprobe 和 Iprobe 共用 Python 后端 probecore，EMprobe 只在浏览器里运行](docs/suite.svg)

三个插件一起装：需要 Linux、git、Node.js 18 以上、Python 3.6 以上。整段粘贴到 `bash` 里执行（平时用 csh / tcsh 的先输入 `bash`），查看器、Python 环境和插件都装在当前目录里。

<!-- check: web rcprobe iprobe emprobe -->
```bash
git clone https://github.com/chloeyntu-byte/layout-3d-viewer
VL3D=$PWD/layout-3d-viewer/bin/vl3d
# a Python environment for the viewer and its plugins; any python3 from 3.6 on
python3 -m venv vl3d-python
PY=$PWD/vl3d-python/bin/python
$PY -m pip install --upgrade pip
$PY -m pip install --only-binary :all: numpy scipy "gdstk<1" ijson
$PY -m pip install git+https://github.com/chloeyntu-byte/vl3d-probecore git+https://github.com/chloeyntu-byte/vl3d-rcprobe git+https://github.com/chloeyntu-byte/vl3d-iprobe
$VL3D plugins add "$($PY -m probecore plugins)"
git clone https://github.com/chloeyntu-byte/vl3d-emprobe
$VL3D plugins add ./vl3d-emprobe
# remember this Python, then start
$VL3D setup --python $PY --write
$VL3D web
```

以后启动：`layout-3d-viewer/bin/vl3d web`。`--only-binary :all:` 让 pip 不去编译 numpy，CentOS 7 这类系统上编译会失败。scipy 可以不装：大的电源 net 的电阻会多花一两秒；特别大的（电阻网格超过 12 万个单元，例如上千单元阵列的电源）不给电阻，只写原因。gdstk 和 ijson 是给查看器用的：打开 GDSII / OASIS、追踪连接都要它们。

不能联网的机器：先在一台能联网、操作系统和 Python 版本都相同的机器上执行：

<!-- check: collect rcprobe iprobe emprobe -->
```bash
mkdir vl3d-offline && cd vl3d-offline
git clone https://github.com/chloeyntu-byte/layout-3d-viewer
git clone https://github.com/chloeyntu-byte/vl3d-emprobe
python3 -m venv collect
PY=$PWD/collect/bin/python
$PY -m pip install --upgrade pip
$PY -m pip download --only-binary :all: -d wheels pip numpy scipy "gdstk<1" ijson
$PY -m pip wheel --no-deps -w wheels git+https://github.com/chloeyntu-byte/vl3d-probecore git+https://github.com/chloeyntu-byte/vl3d-rcprobe git+https://github.com/chloeyntu-byte/vl3d-iprobe
rm -rf collect
```

把 `vl3d-offline` 整个目录拷过去，在放它的那个目录里执行：

<!-- check: offline rcprobe iprobe emprobe -->
```bash
cd vl3d-offline
VL3D=$PWD/layout-3d-viewer/bin/vl3d
python3 -m venv vl3d-python
PY=$PWD/vl3d-python/bin/python
$PY -m pip install --no-index --find-links wheels --upgrade pip
$PY -m pip install --no-index --find-links wheels numpy scipy "gdstk<1" ijson
$PY -m pip install --no-index --find-links wheels vl3d-rcprobe vl3d-iprobe
$VL3D plugins add "$($PY -m probecore plugins)"
$VL3D plugins add ./vl3d-emprobe
$VL3D setup --python $PY --write
$VL3D web
```

哪些版本能配在一起见上面的表。换新工艺见 [PORTING.md](docs/PORTING.md)，怎么加功能包或插件见 [ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## License

MIT
