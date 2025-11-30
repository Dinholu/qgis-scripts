# ==================== USER PARAMETERS ====================
XML_OR_DIR   = r""  # folder OR .xml file you can add yourself to auto-detect .pvd
PVD_PATH     = None    # leave None -> auto-detect .pvd in the folder
VTU_SRC_EPSG = ""      # e.g. "EPSG:32620" if VTUs are NOT lon/lat. Leave "" if already lon/lat.
LAYER_NAME   = "VTU_POINTS_ANIM"  # output layer name
FPS          = 20                 # playback speed (Temporal Controller)
# =========================================================

import os, glob
import numpy as np
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta

from qgis.core import (
    QgsProject, QgsVectorLayer, QgsFeature, QgsGeometry, QgsPointXY, QgsField,
    QgsCoordinateReferenceSystem, QgsCoordinateTransform,
    QgsDateTimeRange, QgsInterval, QgsVectorLayerTemporalProperties
)
from qgis.PyQt.QtCore import QVariant, QDateTime, Qt

# Try to get iface (QGIS GUI). If you run from the Python console, iface exists.
try:
    from qgis.utils import iface  # type: ignore
except Exception:
    iface = None

# ---------- optional UI overrides: pick base folder and FPS (no change in headless mode) ----------
try:
    from qgis.PyQt.QtWidgets import QFileDialog, QInputDialog
except Exception:
    QFileDialog = None
    QInputDialog = None

def _ask_folder_and_fps(default_folder, default_fps):
    """Open a folder picker + FPS input. Falls back silently when no GUI is available."""
    if iface is None or QFileDialog is None or QInputDialog is None:
        return default_folder, default_fps  # no GUI available -> keep defaults

    # 1) Pick base folder (the script already locates .xml/.pvd within it)
    folder = QFileDialog.getExistingDirectory(
        iface.mainWindow(),
        "Choose base folder (containing .xml/.pvd)",
        default_folder if isinstance(default_folder, str) and default_folder else ""
    )
    if folder:  # if user cancels, keep existing value
        default_folder = folder

    # 2) Ask for FPS
    fps, ok = QInputDialog.getInt(
        iface.mainWindow(),
        "Temporal playback settings",
        "Frames per second (FPS):",
        int(default_fps) if isinstance(default_fps, (int, float)) else 20,
        1, 240, 1
    )
    if ok:
        default_fps = int(fps)

    return default_folder, default_fps

# Apply overrides if GUI is available (no-op otherwise)
XML_OR_DIR, FPS = _ask_folder_and_fps(XML_OR_DIR, FPS)

# ---------- small helper: pick first file matching patterns ----------
def _pick_one(patterns, folder, ext):
    files = []
    for pat in patterns:
        files += glob.glob(os.path.join(folder, pat))
    files = [f for f in files if f.lower().endswith(ext)]
    files.sort()
    return files[0] if files else None

# ---------- resolve XML + PVD ----------
if os.path.isdir(XML_OR_DIR):
    case_dir = XML_OR_DIR
    xml_file = _pick_one(["*.xml", "*/*.xml"], case_dir, ".xml")
    if not xml_file:
        raise FileNotFoundError(f"No .xml found in {case_dir}")
else:
    xml_file = XML_OR_DIR
    case_dir = os.path.dirname(xml_file)
    if not os.path.isfile(xml_file) or not xml_file.lower().endswith(".xml"):
        raise FileNotFoundError("XML_OR_DIR must point to a valid .xml file")

pvd_file = PVD_PATH or _pick_one(["*.pvd", "*/*.pvd"], case_dir, ".pvd")
if not pvd_file:
    raise FileNotFoundError(f"No .pvd found in {case_dir}")

print("XML:", xml_file)
print("PVD:", pvd_file)

# ---------- read XML: Start + OutputWriteTime + sources (if available) ----------
root = ET.parse(xml_file).getroot()
params = {p.get("key"): p.get("value") for p in root.findall(".//parameter")}

start_dt = None
if "Start" in params:
    try:
        start_dt = datetime.strptime(params["Start"], "%Y %m %d %H %M %S")
    except Exception:
        start_dt = None

ow_seconds = None
if "OutputWriteTime" in params:
    try:
        ow_seconds = float(params["OutputWriteTime"]) * 86400.0  # days -> seconds
    except Exception:
        ow_seconds = None

# id -> name mapping from XML (if defined)
sid2name = {}
for src in root.findall(".//source"):
    ss = src.find("setsource")
    if ss is not None and ss.get("id") is not None:
        try:
            sid = int(ss.get("id"))
            sid2name[sid] = ss.get("name") or f"Source_{sid}"
        except Exception:
            pass

# ---------- PVD -> list[(vtu_path, datetime)] ----------
def parse_pvd_stamps(pvd_path, start_hint, ow_secs_hint):
    r = ET.parse(pvd_path).getroot()
    base = os.path.dirname(os.path.abspath(pvd_path))
    datasets = r.findall(".//DataSet")

    if not datasets:
        vtus = sorted(glob.glob(os.path.join(base, "*.vtu")))
        if not vtus:
            return []
        t0 = start_hint or datetime(2000,1,1,0,0,0)
        return [(p, t0 + timedelta(days=i)) for i, p in enumerate(vtus)]

    times = []
    first_ts = None
    used_mode = None

    for ds in datasets:
        fn = ds.get("file")
        full = os.path.normpath(os.path.join(base, fn))
        tstamp = None

        # 1) 'timestep' in days since origin
        ts = ds.get("timestep")
        if ts is not None:
            try:
                tsf = float(ts)
                if first_ts is None:
                    first_ts = tsf
                if start_hint is None:
                    start_hint = datetime(2000,1,1,0,0,0)
                tstamp = start_hint + timedelta(days=(tsf - first_ts))
                used_mode = "timestep(days)"
            except Exception:
                tstamp = None

        # 2) 'time' (epoch / ISO / days)
        if tstamp is None:
            t_attr = ds.get("time")
            if t_attr:
                s = t_attr.strip()
                try:
                    v = float(s)
                    if v > 1e9:
                        tstamp = datetime.utcfromtimestamp(v)
                        used_mode = "time(epoch)"
                    else:
                        if start_hint is None:
                            start_hint = datetime(2000,1,1,0,0,0)
                        tstamp = start_hint + timedelta(days=v)
                        used_mode = "time(days)"
                except Exception:
                    for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d %H:%M:%S"):
                        try:
                            tstamp = datetime.strptime(s, fmt)
                            used_mode = "time(iso)"
                            break
                        except Exception:
                            pass

        times.append((full, tstamp))

    # rebuild missing timestamps with constant step (if needed)
    if any(t is None for _, t in times):
        if ow_secs_hint is None:
            ow_secs_hint = 86400.0
        t0 = start_hint or next((t for _, t in times if t is not None), datetime(2000,1,1,0,0,0))
        rebuilt = []
        cur = t0
        for p, t in times:
            rebuilt.append((p, t if t is not None else cur))
            cur = cur + timedelta(seconds=ow_secs_hint)
        times = rebuilt
        if used_mode is None:
            used_mode = f"rebuilt(step={ow_secs_hint}s)"

    times = [(p, t) for p, t in times if p and t]
    times.sort(key=lambda x: x[1])

    step = (times[1][1]-times[0][1]).total_seconds() if len(times) > 1 else (ow_secs_hint or "n/a")
    print(f"[PVD] time mode: {used_mode}; dt={step} s; steps={len(times)}")
    return times

pvd_list = parse_pvd_stamps(pvd_file, start_dt, ow_seconds)
pvd_list = [(p, t) for p, t in pvd_list if os.path.isfile(p)]
if not pvd_list:
    raise FileNotFoundError("No valid VTU reachable from the .pvd")
print(f"{len(pvd_list)} timesteps.")

# ---------- read VTU + optional reprojection + SOURCE ----------
try:
    import pyvista as pv
except Exception:
    raise RuntimeError("pyvista/VTK not available: install pyvista and vtk")

# candidate field names for source id in VTU
SOURCE_CANDIDATES = ("source","Source","SOURCE","sid","srcid","source_id","src","group")

def read_xy_sid(vtu_path):
    m = pv.read(vtu_path)
    if m.n_points == 0:
        return np.array([]), np.array([]), np.array([], dtype=np.int32)
    xs = m.points[:,0].astype("float64")
    ys = m.points[:,1].astype("float64")
    src = None
    for k in SOURCE_CANDIDATES:
        if k in m.point_data:
            src = np.asarray(m.point_data[k]).astype(np.int64, copy=False)
            break
    if src is None:
        # fallback: a single source id = 0
        src = np.zeros(xs.shape[0], dtype=np.int64)
    if src.shape[0] != xs.shape[0]:
        src = np.resize(src, xs.shape[0])
    return xs, ys, src

# optional reprojection to WGS84
tr = None
if VTU_SRC_EPSG:
    src_crs = QgsCoordinateReferenceSystem(VTU_SRC_EPSG)
    if not src_crs.isValid():
        raise RuntimeError(f"Invalid CRS: {VTU_SRC_EPSG}")
    dst_crs = QgsCoordinateReferenceSystem("EPSG:4326")
    tr = QgsCoordinateTransform(src_crs, dst_crs, QgsProject.instance())

def to_lonlat(xs, ys):
    if tr is None:
        return xs, ys
    pts = [tr.transform(QgsPointXY(float(x), float(y))) for x, y in zip(xs, ys)]
    lons = np.array([p.x() for p in pts], dtype="float64")
    lats = np.array([p.y() for p in pts], dtype="float64")
    return lons, lats

# ---------- build temporal MultiPoint layer (instant), 1 feature per (timestep, source) ----------
vl = QgsVectorLayer("MultiPoint?crs=EPSG:4326", LAYER_NAME, "memory")
pr = vl.dataProvider()
pr.addAttributes([
    QgsField("time", QVariant.DateTime),
    QgsField("sid",  QVariant.Int),
    QgsField("source", QVariant.String),
    QgsField("n", QVariant.Int),
])
vl.updateFields()

added = 0
for i, (path, tstamp) in enumerate(pvd_list):
    xs, ys, sids = read_xy_sid(path)
    if xs.size == 0:
        continue

    # group by source (no filtering, no sampling)
    uniq = np.unique(sids) if sids.size else np.array([0], dtype=np.int64)

    for sid in uniq:
        mask = (sids == sid) if sids.size else np.ones(xs.size, dtype=bool)
        if not np.any(mask):
            continue
        xsel, ysel = xs[mask], ys[mask]
        lons, lats = to_lonlat(xsel, ysel)

        n = lons.size
        if n == 0:
            continue

        # keep ALL points (no sampling)
        pts = [QgsPointXY(float(x), float(y)) for x, y in zip(lons, lats)]

        f = QgsFeature(vl.fields())
        f.setGeometry(QgsGeometry.fromMultiPointXY(pts))

        # timestamp
        try:
            qdt = QDateTime(tstamp.year, tstamp.month, tstamp.day,
                            tstamp.hour, tstamp.minute, tstamp.second, Qt.UTC)
        except Exception:
            qdt = QDateTime(tstamp)  # fallback

        f["time"] = qdt
        f["sid"] = int(sid)
        f["source"] = sid2name.get(int(sid), f"Source_{int(sid)}")
        f["n"] = int(len(pts))
        pr.addFeatures([f])
        added += 1

    if (i+1) % 50 == 0:
        print(f"  … {i+1}/{len(pvd_list)} steps")

vl.updateExtents()
QgsProject.instance().addMapLayer(vl)

# ---------- enable INSTANT temporal mode (no accumulation) ----------
tprops = vl.temporalProperties()
tprops.setIsActive(True)
tprops.setMode(QgsVectorLayerTemporalProperties.ModeFeatureDateTimeInstantFromField)
tprops.setStartField("time")
# ensure no accumulation if API provides it
for attr in ("setAccumulationPeriod", "setAccumulationMode", "setCumulativeTemporalRange"):
    if hasattr(tprops, attr):
        try:
            tprops.setAccumulationPeriod(QgsInterval(0))
        except Exception:
            pass
vl.triggerRepaint()

# ---------- renderer: categorized by 'source' with a stable small palette ----------
try:
    from qgis.core import QgsCategorizedSymbolRenderer, QgsRendererCategory, QgsSymbol
    cats = sorted({f["source"] for f in vl.getFeatures() if f["source"] is not None})
    if len(cats) > 0:
        categories = []
        base_colors = [
            (31,119,180), (255,127,14), (44,160,44), (214,39,40), (148,103,189),
            (140,86,75), (227,119,194), (127,127,127), (188,189,34), (23,190,207)
        ]
        for i, s in enumerate(cats):
            sym = QgsSymbol.defaultSymbol(vl.geometryType())
            sym.setSize(1.8)
            try:
                from qgis.PyQt.QtGui import QColor
                r,g,b = base_colors[i % len(base_colors)]
                sym.symbolLayer(0).setColor(QColor(r,g,b))
            except Exception:
                pass
            categories.append(QgsRendererCategory(s, sym, s))
        vl.setRenderer(QgsCategorizedSymbolRenderer("source", categories))
except Exception as e:
    print("Categorized renderer not applied:", e)

# ---------- Temporal Controller (FPS, frame duration, project time range) ----------
if iface is not None:
    tc = iface.mapCanvas().temporalController()
    if hasattr(tc, "setFramesPerSecond"): tc.setFramesPerSecond(FPS)
    if hasattr(tc, "setLooping"): tc.setLooping(True)

    if len(pvd_list) >= 2:
        dt_sec = max(1.0, (pvd_list[1][1] - pvd_list[0][1]).total_seconds())
    else:
        dt_sec = 86400.0

    try:
        tc.setFrameDuration(QgsInterval(dt_sec))
    except Exception:
        try:
            tc.setFrameDuration(dt_sec)
        except Exception:
            pass

    # set project temporal range if available
    try:
        starts = [t for _, t in pvd_list]
        tmin, tmax = min(starts), max(starts)
        qmin = QDateTime(tmin.year, tmin.month, tmin.day, tmin.hour, tmin.minute, tmin.second, Qt.UTC)
        qmax = QDateTime(tmax.year, tmax.month, tmax.day, tmax.hour, tmax.minute, tmax.second, Qt.UTC).addSecs(int(dt_sec))
        proj_time = QgsProject.instance().timeSettings()
        proj_time.setTemporalRange(QgsDateTimeRange(qmin, qmax))
    except Exception:
        pass

    # go to start and zoom
    if hasattr(tc, "setCurrentFrameNumber"): tc.setCurrentFrameNumber(0)
    if not vl.extent().isEmpty():
        iface.mapCanvas().setExtent(vl.extent())
    iface.mapCanvas().refresh()
else:
    print("Note: 'iface' is not available (headless?). Layer created; canvas not updated.")

print(f"Layer '{LAYER_NAME}' added: {added} features (1 MultiPoint per (timestep, source)). Instant mode enabled (no accumulation).")
print("Temporal Controller panel: menu ≡ → 'Set Range' → 'Full Range', then ▶ (Space = Pause/Play).")
