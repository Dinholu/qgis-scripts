# ====================== CONFIGURE HERE ======================
# If CSV_AREAS is empty or invalid, a file picker dialog will open.
CSV_AREAS      = r""   # leave "" to choose at runtime
LAND_LAYER     = "ne_10m_land"
POINTS_LAYER   = "VTU_POINTS_ANIM"
OUT_LAYER_NAME = "ISLAND_AREAS_LIVE"
ASK_FOR_CSV_IF_MISSING = True  # set to False to fail if path is invalid
# ============================================================

import os
import csv
from bisect import bisect_left
from qgis.core import (
    QgsProject, QgsVectorLayer, QgsField, QgsFeature, QgsGeometry, QgsPointXY, QgsRectangle,
    QgsCoordinateReferenceSystem, QgsCoordinateTransform, QgsDateTimeRange
)
from qgis.PyQt.QtCore import QVariant, QDateTime, Qt
from qgis.PyQt.QtGui import QColor
from qgis.PyQt.QtWidgets import QFileDialog

# ---------- small helpers ----------
def _b(v): 
    """Parse a boolean-like string ('1','true','yes','y','oui','on') -> True."""
    return str(v).strip().lower() in {"1","true","yes","y","oui","on"}

def _f(v, d=None):
    """Parse float from string, accepting comma decimals. Return d on failure."""
    try: return float(str(v).replace(",", "."))
    except Exception: return d

def _rect(minx, miny, maxx, maxy):
    """Build a rectangular polygon from bbox coordinates (WGS84 expected)."""
    ring=[QgsPointXY(minx,miny),QgsPointXY(maxx,miny),QgsPointXY(maxx,maxy),QgsPointXY(minx,maxy),QgsPointXY(minx,miny)]
    return QgsGeometry.fromPolygonXY([ring])

def _tr(geom, src, dst):
    """Transform geometry between CRS (no-op if authid matches)."""
    if src.authid()==dst.authid(): return QgsGeometry(geom)
    g=QgsGeometry(geom); g.transform(QgsCoordinateTransform(src,dst,QgsProject.instance())); return g

def _buffer_km(geom_wgs84, km):
    """Buffer a WGS84 geometry by km using WebMercator for metric buffer."""
    if not km: return QgsGeometry(geom_wgs84)
    g=_tr(geom_wgs84, QgsCoordinateReferenceSystem("EPSG:4326"), QgsCoordinateReferenceSystem("EPSG:3857"))
    g=g.buffer(km*1000.0, 8)
    return _tr(g, QgsCoordinateReferenceSystem("EPSG:3857"), QgsCoordinateReferenceSystem("EPSG:4326"))

def _clip_land_by_bbox(land_layer, bbox_wgs84):
    """Clip the land layer with a WGS84 bbox and return result in WGS84."""
    crsL=land_layer.crs(); rect=_tr(QgsGeometry.fromRect(QgsRectangle(*bbox_wgs84)),
                                    QgsCoordinateReferenceSystem("EPSG:4326"), crsL)
    parts=[]
    for f in land_layer.getFeatures(rect.boundingBox()):
        g=f.geometry()
        if g and not g.isEmpty() and g.intersects(rect):
            gi=g.intersection(rect)
            if gi and not gi.isEmpty(): parts.append(gi)
    if not parts: return None
    u=parts[0]
    for g in parts[1:]: u=u.combine(g)
    return _tr(u, crsL, QgsCoordinateReferenceSystem("EPSG:4326"))

def _split(geom_wgs, _bbox_ignored, axis, cut_val, name, la, lb):
    """
    Robust split:
      - lat/y: cut at geometry's actual vertical middle (or provided value)
      - lon/x: if there is no split, SEARCH a 'cut' that splits area ~50/50 (bisection)
    """
    if geom_wgs is None or geom_wgs.isEmpty():
        return []

    g = QgsGeometry(geom_wgs)
    try:
        g = g.makeValid()
    except Exception:
        pass
    try:
        g = g.buffer(0, 1)
    except Exception:
        pass

    bb = g.boundingBox()
    minx, miny, maxx, maxy = bb.xMinimum(), bb.yMinimum(), bb.xMaximum(), bb.yMaximum()

    def pieces_from_cut_lon(cut):
        west_hp = QgsGeometry.fromRect(QgsRectangle(-180.0, -90.0, cut, 90.0))
        east_hp = QgsGeometry.fromRect(QgsRectangle(cut, -90.0,  180.0, 90.0))
        gW = g.intersection(west_hp)
        gE = g.intersection(east_hp)
        out = []
        if gW and not gW.isEmpty(): out.append(gW)
        if gE and not gE.isEmpty(): out.append(gE)
        return out

    if axis in ("lat", "y"):
        mid = (miny + maxy) / 2.0
        cut = max(min(cut_val if cut_val is not None else mid, maxy), miny)
        north = QgsGeometry.fromRect(QgsRectangle(minx, cut, maxx, maxy))
        south = QgsGeometry.fromRect(QgsRectangle(minx, miny, maxx, cut))
        pcs = [g.intersection(north), g.intersection(south)]
        lab = lambda pg: f"{name}_{(la or 'north') if pg.centroid().asPoint().y() >= cut else (lb or 'south')}"
    else:  # lon/x
        # 1) try provided value (or bbox middle)
        if cut_val is None:
            cut_try = (minx + maxx) / 2.0
        else:
            cut_try = max(min(cut_val, 180.0), -180.0)

        pcs = pieces_from_cut_lon(cut_try)

        # 2) if it does not split -> search a cut that splits area ~50/50
        if len(pcs) < 2:
            total_area = abs(g.area())
            target = 0.5 * total_area
            L = max(minx + 1e-8, -179.999999)
            R = min(maxx - 1e-8,  179.999999)

            # invalid bounds → return original geometry
            if L >= R:
                pcs = [g]
                cut_try = (minx + maxx) / 2.0
            else:
                for _ in range(40):  # bisection
                    mid = (L + R) / 2.0
                    west_area = 0.0
                    gw = g.intersection(QgsGeometry.fromRect(QgsRectangle(-180.0, -90.0, mid, 90.0)))
                    if gw and not gw.isEmpty():
                        west_area = abs(gw.area())
                    if west_area < target:
                        L = mid
                    else:
                        R = mid
                cut_try = (L + R) / 2.0
                pcs = pieces_from_cut_lon(cut_try)

        cut = cut_try
        lab = lambda pg: f"{name}_{(la or 'west') if pg.centroid().asPoint().x() <= cut else (lb or 'east')}"

    out = [(lab(pg), pg) for pg in pcs if pg and not pg.isEmpty()]
    if not out:
        out = [(lab(g), g)]
    return out

def _pick_csv_path(default_path):
    """Resolve CSV path: use provided path if valid, otherwise open a file picker (if allowed)."""
    path = (default_path or "").strip()
    if path and os.path.isfile(path):
        return path
    if not ASK_FOR_CSV_IF_MISSING:
        raise RuntimeError(f"CSV file not found or invalid: {default_path!r}")
    dlg_dir = os.path.dirname(path) if path else ""
    sel, _ = QFileDialog.getOpenFileName(
        None, "Select areas CSV", dlg_dir, "CSV files (*.csv);;All files (*.*)"
    )
    if not sel:
        raise RuntimeError("No CSV selected.")
    return sel

# ---------- get layers ----------
land = next((lyr for lyr in QgsProject.instance().mapLayers().values() if lyr.name()==LAND_LAYER), None)
ptsL = next((lyr for lyr in QgsProject.instance().mapLayers().values() if lyr.name()==POINTS_LAYER), None)
if land is None: raise RuntimeError(f"Land layer '{LAND_LAYER}' not found.")
if ptsL is None: raise RuntimeError(f"Points layer '{POINTS_LAYER}' not found.")

# ---------- build areas layer + labels ----------
vlz = QgsVectorLayer("Polygon?crs=EPSG:4326", OUT_LAYER_NAME, "memory")
prz = vlz.dataProvider()
prz.addAttributes([QgsField("name", QVariant.String), QgsField("count", QVariant.Int)])
vlz.updateFields()

csv_path = _pick_csv_path(CSV_AREAS)

areas=[]
with open(csv_path, "r", encoding="utf-8") as f:
    for row in csv.DictReader(f):
        r={k.strip().lower(): v for k,v in row.items()}
        if not _b(r.get("enabled","1")): continue
        name=(r.get("area") or r.get("name") or "").strip()
        if not name: continue
        minx=_f(r.get("bbox_minx")); miny=_f(r.get("bbox_miny"))
        maxx=_f(r.get("bbox_maxx")); maxy=_f(r.get("bbox_maxy"))
        if None in (minx,miny,maxx,maxy): continue
        areas.append({
            "name":name, "bbox":(minx,miny,maxx,maxy),
            "buffer": _f(r.get("buffer_km"),0.0) or 0.0,
            "use_rect": _b(r.get("use_rectangle","0")),
            "axis": (r.get("split_axis") or "").strip().lower(),
            "cut": _f(r.get("split_value")),
            "la": (r.get("label_a") or "").strip(),
            "lb": (r.get("label_b") or "").strip(),
        })

for a in areas:
    rect=_rect(*a["bbox"])
    base = rect if a["use_rect"] else (_clip_land_by_bbox(land, a["bbox"]) or rect)
    base = _buffer_km(base, a["buffer"])
    feats=[]
    if a["axis"] in ("lat","y","lon","x"):
        for nm,g in _split(base, a["bbox"], a["axis"], a["cut"], a["name"], a["la"], a["lb"]):
            if g and not g.isEmpty():
                f=QgsFeature(vlz.fields()); f.setGeometry(g); f["name"]=nm; f["count"]=0; feats.append(f)
    else:
        f=QgsFeature(vlz.fields()); f.setGeometry(base); f["name"]=a["name"]; f["count"]=0; feats.append(f)
    if feats: prz.addFeatures(feats)

vlz.updateExtents(); QgsProject.instance().addMapLayer(vlz)

# style: outline + labels "name: count"
try:
    sym = vlz.renderer().symbol()
    sl = sym.symbolLayer(0)
    sl.setStrokeColor(QColor(200,0,0)); sl.setStrokeWidth(0.8)
    if hasattr(sl,"setFillColor"): sl.setFillColor(QColor(0,0,0,0))
    vlz.triggerRepaint()
    from qgis.core import QgsPalLayerSettings, QgsTextFormat, QgsVectorLayerSimpleLabeling
    pls = QgsPalLayerSettings(); pls.enabled=True; pls.fieldName="\"name\" || ': ' || \"count\""
    tf = QgsTextFormat(); tf.setSize(9); pls.setFormat(tf)
    vlz.setLabeling(QgsVectorLayerSimpleLabeling(pls)); vlz.setLabelsEnabled(True); vlz.triggerRepaint()
except Exception:
    pass

# ---------- time index for points ----------
time_points={}  # {ms_epoch: [QgsPointXY,...]}
for f in ptsL.getFeatures():
    qdt=f["time"]
    if not isinstance(qdt, QDateTime): continue
    ms=int(qdt.toMSecsSinceEpoch())
    g=f.geometry(); pts=[]
    if g and not g.isEmpty():
        try:
            for p in g.asMultiPoint(): pts.append(QgsPointXY(p.x(), p.y()))
        except Exception:
            for v in g.vertices(): pts.append(QgsPointXY(v.x(), v.y()))
    time_points.setdefault(ms, []).extend(pts)

if not time_points: raise RuntimeError("No points indexed by time (field 'time' missing/empty).")
time_keys=sorted(time_points.keys())
def _nearest_ms(ms):
    i=bisect_left(time_keys, ms)
    cand=[]
    if i<len(time_keys): cand.append(time_keys[i])
    if i>0: cand.append(time_keys[i-1])
    return min(cand, key=lambda k: abs(k-ms)) if cand else None

def _inclusif(poly_geom, pt_xy):
    """Inclusive border check for older QGIS (contains OR touches)."""
    p = QgsGeometry.fromPointXY(pt_xy)
    return poly_geom.contains(p) or poly_geom.touches(p)

def _count_in(poly_geom, points):
    """Count points within (or touching) a polygon, with bbox pre-filter."""
    if poly_geom is None or poly_geom.isEmpty() or not points: return 0
    bb=poly_geom.boundingBox(); c=0
    for p in points:
        if not bb.contains(p): continue
        if _inclusif(poly_geom, p): c+=1
    return c

# ---------- safe callback (no global disconnect) ----------
_last_key = None

def on_temporal_change_safe(t_range):
    """Update 'count' by nearest time slice when the temporal range changes."""
    global _last_key
    try:
        b=t_range.begin()
        if not b.isValid(): return
        key=_nearest_ms(int(b.toMSecsSinceEpoch()))
        if key is None or key == _last_key: return
        _last_key = key

        pts=time_points.get(key, [])
        idx=vlz.fields().indexOf("count")
        if idx<0: return

        # Universal update via edit session (reliable across QGIS versions)
        vlz.startEditing()
        for f in vlz.getFeatures():
            vlz.changeAttributeValue(f.id(), idx, int(_count_in(f.geometry(), pts)))
        vlz.commitChanges()
        vlz.triggerRepaint()
    except Exception as e:
        print("update error (safe):", e)

tc = iface.mapCanvas().temporalController()
# Do not touch other connections; connect ours uniquely.
try:
    tc.updateTemporalRange.disconnect(on_temporal_change_safe)
except Exception:
    pass
tc.updateTemporalRange.connect(on_temporal_change_safe, type=Qt.UniqueConnection)
print("Callback 'on_temporal_change_safe' connected (UniqueConnection).")

# zoom to result
iface.mapCanvas().setExtent(vlz.extent()); iface.mapCanvas().refresh()
print(f"Layer '{OUT_LAYER_NAME}' ready. Enable Temporal Controller → Full Range → ▶︎.")
# End of script.