# Documentation — QGIS Tools for Particle Simulations

## Index

- [Documentation — QGIS Tools for Particle Simulations](#documentation--qgis-tools-for-particle-simulations)
  - [Index](#index)
- [Simu Particles → Frames / CSV / Video / Excel](#simu-particles--frames--csv--video--excel)
  - [QGIS Processing algorithm (SimuParticlesAlgorithm)](#qgis-processing-algorithm-simuparticlesalgorithm)
    - [What this tool does](#what-this-tool-does)
    - [Prerequisites](#prerequisites)
    - [Installation in QGIS](#installation-in-qgis)
    - [Usage (typical)](#usage-typical)
    - [Inputs at a glance (Processing parameters)](#inputs-at-a-glance-processing-parameters)
    - [Areas CSV schema (flexible column names)](#areas-csv-schema-flexible-column-names)
    - [How it works (processing logic)](#how-it-works-processing-logic)
    - [Outputs](#outputs)
    - [Field/parameter purpose cheat-sheet](#fieldparameter-purpose-cheat-sheet)
    - [Troubleshooting](#troubleshooting)
- [VTU Particles → QGIS Live Visualization](#vtu-particles--qgis-live-visualization)
  - [Overview](#overview)
  - [Prerequisites](#prerequisites-1)
  - [Script 1 — Points over Time](#script-1--points-over-time)
    - [Purpose](#purpose)
    - [Parameters (script header)](#parameters-script-header)
    - [Usage](#usage)
  - [Script 2 — Areas Live Counts](#script-2--areas-live-counts)
    - [Purpose](#purpose-1)
    - [Parameters (script header)](#parameters-script-header-1)
    - [Usage](#usage-1)
  - [Typical Workflow](#typical-workflow)
  - [Outputs](#outputs-1)

---

# Simu Particles → Frames / CSV / Video / Excel

## QGIS Processing algorithm (SimuParticlesAlgorithm)

### What this tool does

Reads a particle simulation (VTU/PVD + XML metadata), renders every timestep to a PNG frame with a QGIS background and area overlays, counts particles per area and per source, aggregates counts to a single CSV, optionally makes time-series plots (PNG), and builds an Excel workbook with charts. It can also render an MP4 video (FFmpeg).

### Prerequisites

- QGIS (Processing framework enabled).
- Python packages (QGIS’ Python environment):
  - pyvista + vtk (reading .vtu)
  - opencv-python (writing PNG frames)
  - numpy, pandas
  - matplotlib (plots)
  - Pillow (image compositing, labels)
  - openpyxl (Excel export; optional—script will continue without it)
- FFmpeg (for MP4). Either in PATH or point the algorithm to the exe. Windows example:  
  `C:\ProgramData\chocolatey\bin\ffmpeg.exe `

**Tip** (Windows/QGIS): install packages into the QGIS Python (not your system Python). From `OSGeo4W Shell`:

```bash
    python -m pip install pyvista vtk opencv-python numpy pandas matplotlib pillow openpyxl
```

⚠️ **Warning**:  
Do not force an upgrade of numpy in the QGIS Python environment — QGIS ships with its own version, and replacing it can break QGIS startup.  
If pip tries to upgrade numpy, pin the version provided by QGIS instead of upgrading.

### Installation in QGIS

In QGIS:  
`Open Processing → Toolbox.`

In the toolbox panel, use **Add Script** and choose `simu-particles.py`.  
Your script should now appear under the Scripts group.

Once installed, the algorithm is available at:  
`Simu / Export`

### Usage (typical)

1. Load your land polygon layer in QGIS (e.g., Natural Earth land).
2. Prepare an Areas CSV (see schema below).
3. Open Processing → Simu / Export → “Simu Particles → Frames/CSV/Video/Excel”.
4. Fill in Case folder, XML, PVD, Polygon layer, Areas CSV, Output root, (optional) MP4 path.
5. Run. Check `frames/`, `counts/`, `plots/`, and (optional) Excel.

### Inputs at a glance (Processing parameters)

- Case folder: folder holding VTU files referenced by the PVD.
- XML file: simulation XML.
- PVD file: ParaView data collection describing timestep → VTU file mapping.
- Polygon layer (land): polygon layer in EPSG:4326 used to clip buffered areas.
- Areas CSV: the area definitions.
- Background from visible map or explicit Background layers.
- Image height (px): output frame height (width auto-computed).
- Grid step (deg): latitude/longitude grid spacing.
- FPS: frames per second for MP4.
- Output root folder: creates 3 subfolders (`frames`, `counts`, `plots`).
- MP4 video (optional).
- Create temporal plots (PNG).
- Create Excel workbook (requires openpyxl).
- Ignore first year in charts (optional).
- FFmpeg executable (path or empty if on PATH).

### Areas CSV schema (flexible column names)

Required:

- `area` or `name`
- `bbox_minx, bbox_miny, bbox_maxx, bbox_maxy`

Optional:

- `enabled`
- `buffer_km`
- `use_rectangle`
- `split_axis`, `split_value`
- `label_a`, `label_b`

**Example row**:

```
enabled,area,bbox_minx,bbox_miny,bbox_maxx,bbox_maxy,buffer_km,use_rectangle,split_axis,split_value,label_a,label_b
1,Azores,-31.8,36.5,-24.5,40.1,80,0,lat,38.5,north,south
```

### How it works (processing logic)

1. Parses XML metadata (Start, End, sources, etc.).
2. Parses PVD to map timesteps → VTU files.
3. Renders QGIS map background with grid.
4. Reads Areas CSV → builds polygons (clip land, buffer, split if needed).
5. For each timestep:
   - Loads VTU points.
   - Draws particles on background.
   - Counts per polygon + per source.
   - Writes PNG + CSV per frame.
6. Post-process:
   - Merges CSVs.
   - Optional video, plots, Excel.

### Outputs

- `frames/*.png`
- `counts/all_counts_detailed.csv`
- `plots/*.png`
- `particles_count_detailed.xlsx` (optional)
- Processing log

### Field/parameter purpose cheat-sheet

- Sources: from XML.
- MAX_POINTS_TO_DRAW (250k cap for rendering).
- GRID_STEP: cosmetic only.
- IGNORE_FIRST_YEAR: applies to charts, not CSV.
- FFmpeg padding ensures even dimensions.

### Troubleshooting

- Missing libraries → install in QGIS Python.
- Excel skipped → install openpyxl.
- FFmpeg not found → add to PATH or specify path.
- Wrong CRS → simulation must be EPSG:4326.

---

# VTU Particles → QGIS Live Visualization

## Overview

Helper scripts to visualize particle simulation VTUs directly in QGIS with the Temporal Controller:

1. **Points over time** — temporal MultiPoint layer, animate particle clouds.
2. **Areas live counts** — polygons with live counts updated per timestep.

Intended for interactive exploration (playback, zoom, local inspection), not full batch export.

## Prerequisites

- QGIS (Processing + Temporal Controller enabled).
- Python packages:
  - pyvista, vtk

⚠️ **Warning**: do not force-upgrade numpy inside QGIS Python.

## Script 1 — Points over Time

**File**: `points_over_time_qgis.py`

### Purpose

- Reads XML + PVD metadata.
- Loads VTU timesteps.
- Creates temporal MultiPoint memory layer.
- Categorizes points by source ID/name.
- Configures QGIS Temporal Controller.

### Parameters (script header)

- `XML_OR_DIR`: path to simulation folder or XML file.
- `PVD_PATH`: optional explicit .pvd.
- `VTU_SRC_EPSG`: source CRS if not lon/lat.
- `LAYER_NAME`: output layer name.
- `FPS`: playback speed.

### Usage

1. Open QGIS.
2. Load basemap / land polygons.
3. Open Python Console.
4. Copy–paste script or use **Add Script**.
5. Run, set folder for `XML_OR_DIR` and `PVD_PATH`.
6. Layer `VTU_POINTS_ANIM` is created.
7. Use Temporal Controller → set full range → play.

## Script 2 — Areas Live Counts

**File**: `areas_live_counts_qgis.py`

### Purpose

- Reads Areas CSV + land layer.
- Builds polygon memory layer.
- Counts particles inside polygons per timestep.
- Labels update live during animation.

### Parameters (script header)

- `CSV_AREAS`: path to Areas CSV.
- `LAND_LAYER`: name of land layer.
- `POINTS_LAYER`: name of points layer (from Script 1).
- `OUT_LAYER_NAME`: name of new polygon layer.

### Usage

1. Load land layer.
2. Run Script 1 first (ensures `VTU_POINTS_ANIM` exists).
3. Run Script 2.
4. New polygon layer (`ISLAND_AREAS_LIVE`) appears with live counts.
5. Start Temporal Controller animation.

## Typical Workflow

1. Run Script 1 → particle clouds appear.
2. Run Script 2 → polygons show live counts.
3. Use Temporal Controller → animate, zoom, explore.

## Outputs

- **VTU_POINTS_ANIM**: temporal MultiPoint layer (particles per timestep & source).
- **ISLAND_AREAS_LIVE**: polygon layer with live-updating count field + labels.

_(These are memory layers, export manually if needed.)_

![ISLAND_AREAS_LIVE](source-doc/image.png)
