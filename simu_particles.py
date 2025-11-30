# -*- coding: utf-8 -*-
# Simu Particles → Frames/CSV/Video/Excel
# Optimized: vector drawing, precomputed overlay, raster masks for counting, background decode once, LUT colors.
# Now with persistent last-used parameters via QgsSettings.

from qgis.PyQt import QtGui
from qgis.PyQt.QtCore import QSize, QCoreApplication, QBuffer, QByteArray, QVariant
from qgis.core import (
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingParameterFile,
    QgsProcessingParameterVectorLayer,
    QgsProcessingParameterField,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterNumber,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterFolderDestination,
    QgsProcessingParameterFileDestination,
    QgsProcessingOutputFile,
    QgsProcessingOutputString,
    QgsProject,
    QgsCoordinateReferenceSystem,
    QgsCoordinateTransform,
    QgsMapSettings,
    QgsMapRendererCustomPainterJob,
    QgsRectangle,
    QgsGeometry,
    QgsVectorLayer,
    QgsFeature,
    QgsPointXY,
    QgsField,
    QgsSettings,
)

import os, io, glob, time, subprocess, math, xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from concurrent.futures import ThreadPoolExecutor, as_completed

import numpy as np
import pandas as pd

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

from PIL import Image, ImageDraw, ImageFont

# =====================================================================
# Config / Globals
# =====================================================================

class Config:
    CASE_NAME = "Case"
    OUTPUT_DIR = "out"
    IMG_HEIGHT = 800
    USE_RECTANGLE = False
    KM_FROM_COAST = 100.0
    FPS = 20
    CACHE_SIZE = 20
    FONT_SIZE = 14
    GRID_STEP = 10.0
    MAX_POINTS_TO_DRAW = 250_000
    PNG_COMPRESSION = 0
    THREADS = max(2, (os.cpu_count() or 4) - 1)
    FFMPEG_PATH = r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"

    DIR_FRAMES = "frames"
    DIR_COUNTS = "counts"
    DIR_PLOTS  = "plots"

pv = None
cv2 = None
Workbook = None

# =====================================================================
# Settings helpers (persistent)
# =====================================================================

SETTINGS_PREFIX = "SimuParticles/"

def sget(key, default):
    s = QgsSettings()
    try:
        return s.value(SETTINGS_PREFIX + key, default, type=type(default))
    except Exception:
        return default

def sset(key, value):
    s = QgsSettings()
    s.setValue(SETTINGS_PREFIX + key, value)

# =====================================================================
# VTU cache
# =====================================================================

class VTUCache:
    def __init__(self, max_size=20):
        self.cache = {}
        self.order = []
        self.max_size = max_size
    def get(self, vtu_path):
        if vtu_path in self.cache:
            self.order.remove(vtu_path)
            self.order.append(vtu_path)
            return self.cache[vtu_path]
        data = self._load_vtu(vtu_path)
        self._put(vtu_path, data)
        return data
    def _load_vtu(self, vtu_path):
        if pv is None:
            raise RuntimeError("pyvista/VTK unavailable: please install pyvista and vtk.")
        mesh = pv.read(vtu_path)
        pts = mesh.points
        src = mesh.point_data["source"]
        return pts[:,0].astype(np.float32), pts[:,1].astype(np.float32), src.astype(np.int32)
    def _put(self, key, value):
        if len(self.cache) >= self.max_size:
            oldest = self.order.pop(0)
            del self.cache[oldest]
        self.cache[key] = value
        self.order.append(key)

vtu_cache = VTUCache(max_size=Config.CACHE_SIZE)

# =====================================================================
# Utilities
# =====================================================================

def read_simulation_metadata(xml_path):
    root = ET.parse(xml_path).getroot()
    params = {
        param.get("key"): param.get("value")
        for param in root.findall(".//parameter")
        if param.get("key") in {"Start","End","OutputWriteTime"}
    }
    sources = [{
        "sourceId": src.find("setsource").get("id"),
        "sourceName": src.find("setsource").get("name"),
        "sourceLon": src.find("point").get("x"),
        "sourceLat": src.find("point").get("y"),
    } for src in root.findall(".//source")]
    return {
        "Start": datetime.strptime(params["Start"], "%Y %m %d %H %M %S"),
        "End": datetime.strptime(params["End"], "%Y %m %d %H %M %S"),
        "OutputWriteTime": float(params["OutputWriteTime"]),
        "BoundingBoxMin": [float(root.find(".//BoundingBoxMin").get("x")),
                           float(root.find(".//BoundingBoxMin").get("y"))],
        "BoundingBoxMax": [float(root.find(".//BoundingBoxMax").get("x")),
                           float(root.find(".//BoundingBoxMax").get("y"))],
        "sources": sources
    }

def parse_pvd_file(pvd_path, case_folder, start_time):
    root = ET.parse(pvd_path).getroot()
    base = os.path.basename(case_folder)
    time_steps = {0: (os.path.join(case_folder, f"{base}_00000.vtu"), start_time)}
    offset_days = None
    for dataset in root.findall(".//DataSet"):
        filename = dataset.get("file")
        step_number = int(filename.split("_")[-1].split(".")[0])
        vtu_path = os.path.join(case_folder, filename)
        timestep_val = float(dataset.get("timestep"))
        if offset_days is None:
            offset_days = -timestep_val + 1
        timestamp = start_time + timedelta(days=timestep_val + offset_days)
        time_steps[step_number] = (vtu_path, timestamp)
    return time_steps

def render_background_from_qgis(bbox_4326, width, height, layer_ids=None, grid_step=10.0,
                                fallback_poly_layer=None):
    crs = QgsCoordinateReferenceSystem("EPSG:4326")
    rect = QgsRectangle(*bbox_4326)
    ms = QgsMapSettings()
    ms.setOutputSize(QSize(width, height))
    ms.setDestinationCrs(crs)
    ms.setExtent(rect)

    if layer_ids:
        layers = [QgsProject.instance().mapLayer(i) for i in layer_ids
                  if QgsProject.instance().mapLayer(i)]
    else:
        raw = QgsProject.instance().layerTreeRoot().checkedLayers()
        layers = []
        for obj in raw:
            lyr_attr = getattr(obj, "layer", None)
            lyr = lyr_attr() if callable(lyr_attr) else obj
            if lyr is not None:
                layers.append(lyr)
    ms.setLayers(layers)

    image = QtGui.QImage(width, height, QtGui.QImage.Format_ARGB32)
    image.fill(QtGui.QColor(255,255,255,0))
    if layers:
        painter = QtGui.QPainter(image)
        job = QgsMapRendererCustomPainterJob(ms, painter)
        job.start(); job.waitForFinished(); painter.end()

    ba = QByteArray()
    qbuf = QBuffer(ba); qbuf.open(QBuffer.WriteOnly)
    image.save(qbuf, "PNG"); qbuf.close()
    buf = io.BytesIO(ba.data())
    pil = Image.open(buf).convert("RGBA")
    draw = ImageDraw.Draw(pil)

    if not layers and isinstance(fallback_poly_layer, QgsVectorLayer):
        rings = extract_area_polygons_from_layer(
            fallback_poly_layer, bbox_4326, buffer_km=0.0, use_rectangle=False
        )
        def geo_to_px(lon, lat):
            x = int((lon - bbox_4326[0]) / (bbox_4326[2] - bbox_4326[0]) * width)
            y = int((bbox_4326[3] - lat) / (bbox_4326[3] - bbox_4326[1]) * height)
            return x, y
        for ring in rings:
            pix = [geo_to_px(x, y) for (x, y) in ring]
            draw.polygon(pix, fill=(211,211,211,255))

    step = grid_step
    minx, miny, maxx, maxy = bbox_4326
    def geo_to_px(lon, lat):
        x = int((lon - minx) / (maxx - minx) * width)
        y = int((maxy - lat) / (maxy - miny) * height)
        return x,y
    try: font = ImageFont.truetype("arial.ttf", 10)
    except Exception: font = ImageFont.load_default()
    lon_lines = np.arange(math.floor(minx/step)*step, maxx+step, step)
    lat_lines = np.arange(math.floor(miny/step)*step, maxy+step, step)
    for lon in lon_lines:
        if minx <= lon <= maxx:
            x0,y0 = geo_to_px(lon,miny); x1,y1 = geo_to_px(lon,maxy)
            draw.line([(x0,y0),(x1,y1)], width=1, fill=(0,0,0,80))
            draw.text((x0, y0+2), f"{lon:.0f}°", fill=(0,0,0,200), font=font, anchor="ms")
    for lat in lat_lines:
        if miny <= lat <= maxy:
            x0,y0 = geo_to_px(minx,lat); x1,y1 = geo_to_px(maxx,lat)
            draw.line([(x0,y0),(x1,y1)], width=1, fill=(0,0,0,80))
            draw.text((x0+3, y0), f"{lat:.0f}°", fill=(0,0,0,200), font=font, anchor="ls")

    out = io.BytesIO(); pil.save(out, format="PNG", optimize=True)
    return out.getvalue()

def _rings_to_geometry(rings_wgs84):
    polys = []
    for ring in rings_wgs84:
        if len(ring) < 4:
            continue
        pts = [QgsPointXY(x, y) for (x, y) in ring]
        if pts[0] != pts[-1]:
            pts.append(pts[0])
        polys.append([pts])
    if not polys:
        return None
    return QgsGeometry.fromMultiPolygonXY(polys) if len(polys) > 1 else QgsGeometry.fromPolygonXY(polys[0])

def _geometry_to_rings_wgs84(geom):
    if not geom or geom.isEmpty():
        return []
    rings = []
    if geom.isMultipart():
        polys = geom.asMultiPolygon()
    else:
        p = geom.asPolygon()
        polys = [p] if p else []
    for poly in polys:
        if not poly:
            continue
        outer = poly[0]
        rings.append([(pt.x(), pt.y()) for pt in outer])
    return rings

def extract_area_polygons_from_layer(layer, bbox_4326, buffer_km=0.0, use_rectangle=False):
    if use_rectangle:
        minx, miny, maxx, maxy = bbox_4326
        return [[(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy), (minx, miny)]]

    crs_wgs = QgsCoordinateReferenceSystem("EPSG:4326")
    crs_layer = layer.crs()
    tr_to_layer = QgsCoordinateTransform(crs_wgs, crs_layer, QgsProject.instance())
    tr_to_wgs   = QgsCoordinateTransform(crs_layer, crs_wgs,   QgsProject.instance())

    rect_wgs = QgsRectangle(*bbox_4326)
    rect_layer = QgsGeometry.fromRect(QgsRectangle(rect_wgs))
    try: rect_layer.transform(tr_to_layer)
    except Exception: pass

    parts = []
    for f in layer.getFeatures(rect_layer.boundingBox()):
        g = QgsGeometry(f.geometry())
        if g and not g.isEmpty() and g.intersects(rect_layer):
            gi = g.intersection(rect_layer)
            if gi and not gi.isEmpty():
                parts.append(gi)
    if not parts:
        return []

    geom = parts[0]
    for g in parts[1:]:
        geom = geom.combine(g)

    if (buffer_km or 0) > 0:
        tr_to_merc = QgsCoordinateTransform(crs_layer, QgsCoordinateReferenceSystem("EPSG:3857"), QgsProject.instance())
        tr_back    = QgsCoordinateTransform(QgsCoordinateReferenceSystem("EPSG:3857"), crs_wgs, QgsProject.instance())
        g2 = QgsGeometry(geom)
        try:
            g2.transform(tr_to_merc)
            g2 = g2.buffer(buffer_km*1000.0, 8)
            g2.transform(tr_back)
            geom = g2
        except Exception:
            geom.transform(tr_to_wgs)
    else:
        geom.transform(tr_to_wgs)

    rings = []
    if geom.isMultipart():
        polys = geom.asMultiPolygon()
    else:
        p = geom.asPolygon()
        polys = [p] if p else []
    for poly in polys:
        if not poly: continue
        rings.append([(pt.x(), pt.y()) for pt in poly[0]])
    return rings

# ---------------------------------------------------------------------
# CSV helpers & robust parsing (areas)
# ---------------------------------------------------------------------

def _coerce_bool(v):
    if isinstance(v, (bool, np.bool_)): return bool(v)
    if v is None: return False
    s = str(v).strip().lower()
    return s in {"1","true","yes","y","oui","on"}

def _coerce_float(v, default=None):
    try: return float(str(v).replace(",", "."))
    except Exception: return default

def _first_present(d, keys, default=None):
    for k in keys:
        if k in d and pd.notna(d[k]):
            return d[k]
    return default

def load_areas_from_csv(csv_path):
    """Returns a list of dicts with normalized keys for each enabled area."""
    # sep=None lets pandas sniff comma/semicolon/tab
    df = pd.read_csv(csv_path, sep=None, engine="python")
    df.columns = [c.strip().lower() for c in df.columns]
    out = []
    for _, row in df.iterrows():
        rd = {k: row.get(k) for k in df.columns}

        name = str(_first_present(rd, ["area","name"], "area")).strip()
        if not name:
            continue
        enabled = _coerce_bool(_first_present(rd, ["enabled","enable","active"], True))
        if not enabled:
            continue

        minx = _coerce_float(_first_present(rd, ["bbox_minx","minx","xmin"]))
        miny = _coerce_float(_first_present(rd, ["bbox_miny","miny","ymin"]))
        maxx = _coerce_float(_first_present(rd, ["bbox_maxx","maxx","xmax"]))
        maxy = _coerce_float(_first_present(rd, ["bbox_maxy","maxy","ymax"]))
        if None in (minx, miny, maxx, maxy):
            continue

        buffer_km = _coerce_float(_first_present(rd, ["buffer_km","buffer","bufferkm"], 0.0), 0.0)
        use_rect = _coerce_bool(_first_present(rd, ["use_rectangle","use_rect","rectangle","rect"], False))

        split_axis = str(_first_present(rd, ["split_axis","splitaxis","axis"], "") or "").strip().lower()
        split_value = _coerce_float(_first_present(rd, ["split_value","split","cut","y_split"]))
        label_a = str(_first_present(rd, ["label_a","labela","label1"], "") or "").strip() or ("north" if split_axis in ("lat","y") else "west")
        label_b = str(_first_present(rd, ["label_b","labelb","label2"], "") or "").strip() or ("south" if split_axis in ("lat","y") else "east")

        out.append({
            "name": name,
            "bbox": (minx, miny, maxx, maxy),
            "buffer_km": float(buffer_km or 0.0),
            "use_rectangle": bool(use_rect),
            "split_axis": split_axis,         # "", "lat"/"y", "lon"/"x"
            "split_value": split_value,       # None => mid of bbox on given axis
            "label_a": label_a,
            "label_b": label_b,
        })
    return out

def _rectangle_ring(bbox):
    minx, miny, maxx, maxy = bbox
    return [[(minx, miny), (maxx, miny), (maxx, maxy), (minx, maxy), (minx, miny)]]

def lon_to_pixel_x(lon, bbox, W):
    return int((lon - bbox[0]) / (bbox[2] - bbox[0]) * W)

# ---------------------------------------------------------------------
# Optimizations: preprocessing / overlay / drawing / masks
# ---------------------------------------------------------------------

def preprocess_polygons_np(polygons_dict):
    out = {}
    for name, rings in polygons_dict.items():
        pairs = []
        for ring in rings:
            xs = np.asarray([p[0] for p in ring], dtype=np.float32)
            ys = np.asarray([p[1] for p in ring], dtype=np.float32)
            pairs.append((xs, ys))
        out[name] = pairs
    return out

def build_contour_overlay(polygons_dict, bbox, img_size,
                          outline=(255,0,0,255), width=2, extra_lines=None):
    W,H = img_size
    ov = Image.new("RGBA", (W,H), (0,0,0,0))
    d = ImageDraw.Draw(ov)
    minx,miny,maxx,maxy = bbox
    def geo2px(lon, lat):
        x = int((lon-minx)/(maxx-minx)*W)
        y = int((maxy-lat)/(maxy-miny)*H)
        return x,y
    for rings in polygons_dict.values():
        for ring in rings:
            pix = [geo2px(x,y) for (x,y) in ring]
            d.line(pix + [pix[0]], fill=outline, width=width)
    if extra_lines:
        for (lon1, lat1, lon2, lat2) in extra_lines:
            p1 = geo2px(lon1, lat1); p2 = geo2px(lon2, lat2)
            d.line([p1, p2], fill=(255,0,0,180), width=1)
    buf = io.BytesIO(); ov.save(buf, format="PNG", optimize=True)
    return buf.getvalue()

def lat_to_pixel_y(lat, bbox, H):
    return int((bbox[3] - lat) / (bbox[3] - bbox[1]) * H)

def rings_bbox_ll(rings):
    xs = [x for r in rings for (x, _) in r]
    ys = [y for r in rings for (_, y) in r]
    if not xs or not ys:
        return None
    return (min(xs), min(ys), max(xs), max(ys))

def build_area_masks(polygons_dict, bbox, img_size):
    W,H = img_size
    masks = {}
    minx,miny,maxx,maxy = bbox
    def geo2px(lon, lat):
        x = int((lon-minx)/(maxx-minx)*W)
        y = int((maxy-lat)/(maxy-miny)*H)
        return x,y
    for name, rings in polygons_dict.items():
        img = Image.new("L", (W,H), 0)
        d = ImageDraw.Draw(img)
        for ring in rings:
            pix = [geo2px(x,y) for (x,y) in ring]
            d.polygon(pix, outline=1, fill=1)
        masks[name] = np.array(img, dtype=np.uint8)
    return masks

def vectorized_geo_to_pixel(lons, lats, bbox, img_size):
    min_lon, min_lat, max_lon, max_lat = bbox
    width, height = img_size
    x = ((lons - min_lon) / (max_lon - min_lon) * width).astype(np.int32)
    y = ((max_lat - lats) / (max_lat - min_lat) * height).astype(np.int32)
    valid = (x>=0)&(x<width)&(y>=0)&(y<height)
    return x[valid], y[valid], valid

def scatter_points_bgr(base_bgr, xs, ys, colors_bgr, radius=0):
    h, w, _ = base_bgr.shape
    mask = (xs>=0)&(xs<w)&(ys>=0)&(ys<h)
    if not np.any(mask): return
    xs = xs[mask]; ys = ys[mask]; cols = colors_bgr[mask]
    if radius == 0:
        base_bgr[ys, xs] = cols
    else:
        for dy in (-1,0,1):
            yy = np.clip(ys+dy, 0, h-1)
            for dx in (-1,0,1):
                xx = np.clip(xs+dx, 0, w-1)
                base_bgr[yy, xx] = cols

def draw_labels_only(base_rgba, polygons_dict, bbox, img_size, counts,
                     timestamp_str, font_size=14):
    W,H = img_size
    img = base_rgba
    draw = ImageDraw.Draw(img)
    try: font = ImageFont.truetype("arial.ttf", font_size)
    except: font = ImageFont.load_default()

    minx,miny,maxx,maxy = bbox
    def geo2px(lon, lat):
        x = int((lon-minx)/(maxx-minx)*W)
        y = int((maxy-lat)/(maxy-miny)*H)
        return x,y
    def text_size(txt):
        l,t,r,b = draw.textbbox((0,0), txt, font=font); return r-l, b-t
    def clamp(v,a,b): return max(a, min(b, v))

    forbidden = []
    items = []
    for name, rings in polygons_dict.items():
        pix_rings = [[geo2px(x,y) for (x,y) in ring] for ring in rings]
        pts = [p for r in pix_rings for p in r]
        if not pts:
            continue
        xs=[p[0] for p in pts]; ys=[p[1] for p in pts]
        xmin,xmax,ymin,ymax = min(xs),max(xs),min(ys),max(ys)
        forbidden.append((xmin-6,ymin-6,xmax+6,ymax+6))
        items.append((name,(xmin,ymin,xmax,ymax)))

    placed=[]
    def intersects(a,b):
        ax0,ay0,ax1,ay1=a; bx0,by0,bx1,by1=b
        return not (ax1<=bx0 or bx1<=ax0 or ay1<=by0 or by1<=ay0)
    def rect_clear(r):
        return all(not intersects(r,o) for o in placed) and all(not intersects(r,f) for f in forbidden)

    for name,(xmin,ymin,xmax,ymax) in items:
        txt = f"{name}: {counts.get(name,0)}"
        tw,th = text_size(txt); pad=3; marg=10
        cands = [
            ((xmin+xmax)/2 - tw/2, ymin - marg - th),
            (xmax + marg,           (ymin+ymax)/2 - th/2),
            ((xmin+xmax)/2 - tw/2, ymax + marg),
            (xmin - marg - tw,      (ymin+ymax)/2 - th/2),
        ]
        chosen=None
        for tx,ty in cands:
            x = clamp(tx,0,W-tw); y = clamp(ty,0,H-th)
            r=(x-pad,y-pad,x+tw+pad,y+th+pad)
            if rect_clear(r): chosen=(r,x,y,tw,th,txt); break
        if chosen is None:
            x = clamp(xmax+marg,0,W-tw); y = clamp(ymin,0,H-th)
            r=(x-pad,y-pad,x+tw+pad,y+th+pad)
            if not rect_clear(r):
                for y2 in range(0,H-th,8):
                    r=(x-pad,y2-pad,x+tw+pad,y2+th+pad)
                    if rect_clear(r): y=y2; break
            chosen=(r,x,y,tw,th,txt)

        placed.append(chosen[0])
        x,y,tw,th,txt = chosen[1],chosen[2],chosen[3],chosen[4],chosen[5]
        draw.rectangle([x-3,y-3,x+tw+3,y+th+3], fill=(255,255,255,200), outline=(0,0,0,120))
        draw.text((x,y), txt, fill=(0,0,0,255), font=font)

    draw.rectangle([8,8,228,8+font_size+8], fill=(255,255,255,220))
    draw.text((12,12), f"Simulation - {timestamp_str}", fill=(0,0,0,255), font=font)
    return img

# ---------------------------------------------------------------------
# Fast counting via raster masks
# ---------------------------------------------------------------------

def count_by_source_with_masks(xpix, ypix, src_valid, masks, sources_info):
    counts = {}
    id_to_name = {int(s["sourceId"]): s["sourceName"] for s in sources_info}
    all_names = [s["sourceName"] for s in sources_info]

    for name, mask in masks.items():
        inside = mask[ypix, xpix] != 0
        sel = src_valid[inside]
        d = {sn: 0 for sn in all_names}
        total = int(inside.sum())
        if sel.size:
            vals, cnts = np.unique(sel, return_counts=True)
            for v, c in zip(vals, cnts):
                d[id_to_name.get(int(v), f"Source_{int(v)}")] = int(c)
        d["Total"] = total
        counts[name] = d
    return counts

# ---------------------------------------------------------------------

def save_frame_and_counts_bgr(base_bgr, detailed_counts, key, timestamp,
                              frames_dir, counts_dir, case_name, sources_info):
    if cv2 is None:
        raise RuntimeError("opencv-python (cv2) is required to write PNGs.")
    os.makedirs(frames_dir, exist_ok=True)
    os.makedirs(counts_dir, exist_ok=True)

    # Image
    fname = f"{case_name}_{key:05d}.png"
    out_path = os.path.join(frames_dir, fname)
    cv2.imwrite(out_path, base_bgr, [cv2.IMWRITE_PNG_COMPRESSION, Config.PNG_COMPRESSION])

    # Counts CSV for this frame
    counts_path = os.path.join(counts_dir, f"counts_{key:05d}.csv")
    source_names = [s["sourceName"] for s in sources_info]
    poly_names = list(detailed_counts.keys())
    headers = ["timestamp"]
    row = [timestamp.strftime("%Y-%m-%d %H:%M:%S")]
    for pn in poly_names:
        for sn in source_names:
            headers.append(f"{pn}_{sn}")
            row.append(str(detailed_counts[pn].get(sn,0)))
        headers.append(f"{pn}_Total")
        row.append(str(detailed_counts[pn]["Total"]))
    with open(counts_path,"w", encoding="utf-8") as f:
        f.write(",".join(headers) + "\n")
        f.write(",".join(row) + "\n")

# ---------------------------------------------------------------------

def process_one_frame(args):
    (key, vtu_path, timestamp,
     bg_bgr_master, contours_bytes, bbox, img_size,
     polygons, masks, color_lut_bgr, font_size, sources_info,
     frames_dir, counts_dir, case_name) = args
    try:
        lons, lats, src_ids = vtu_cache.get(vtu_path)
        lons = np.asarray(lons, dtype=np.float32)
        lats = np.asarray(lats, dtype=np.float32)
        src_ids = np.asarray(src_ids, dtype=np.int32)

        xpix, ypix, valid = vectorized_geo_to_pixel(lons, lats, bbox, img_size)
        src_valid = src_ids[valid]

        base_bgr = bg_bgr_master.copy()

        if src_valid.size > Config.MAX_POINTS_TO_DRAW:
            keep = np.random.choice(src_valid.size, Config.MAX_POINTS_TO_DRAW, replace=False)
            xdraw = xpix[keep]; ydraw = ypix[keep]
            cols = color_lut_bgr[src_valid[keep]]
        else:
            xdraw = xpix; ydraw = ypix
            cols = color_lut_bgr[src_valid]

        scatter_points_bgr(base_bgr, xdraw, ydraw, cols, radius=1)

        base_rgba = Image.fromarray(cv2.cvtColor(base_bgr, cv2.COLOR_BGR2RGBA))
        ov = Image.open(io.BytesIO(contours_bytes)).convert("RGBA")
        base_rgba = Image.alpha_composite(base_rgba, ov)

        detailed = count_by_source_with_masks(xpix, ypix, src_valid, masks, sources_info)
        simple = {k: v["Total"] for k, v in detailed.items()}

        stamped = draw_labels_only(base_rgba, polygons, bbox, img_size,
                                   simple, timestamp.strftime("%d %m %Y"),
                                   font_size)

        out_bgr = cv2.cvtColor(np.array(stamped), cv2.COLOR_RGBA2BGR)
        save_frame_and_counts_bgr(out_bgr, detailed, key, timestamp,
                                  frames_dir, counts_dir, case_name, sources_info)
        return f"OK frame {key}"
    except Exception as e:
        return f"[ERROR] {vtu_path}: {e}"

def combine_count_csvs(counts_dir, output_csv="all_counts_detailed.csv", cleanup=True):
    files = sorted(glob.glob(os.path.join(counts_dir, "counts_*.csv")))
    if not files: return None
    dfs = [pd.read_csv(f, parse_dates=["timestamp"]) for f in files]
    df = pd.concat(dfs, ignore_index=True).sort_values("timestamp")
    out_path = os.path.join(counts_dir, output_csv)
    df.to_csv(out_path, index=False)
    if cleanup:
        for f in files: os.remove(f)
    return out_path

def temporal_plots(csv_path, sources_info, ignore_first_year=True, prefix="particles_count_over_time", output_dir=None):
    df = pd.read_csv(csv_path, parse_dates=["timestamp"]).set_index("timestamp")
    if ignore_first_year and len(df.index)>0:
        first_year = df.index[0].year
        df = df[df.index.year > first_year]
    polys = [c[:-6] for c in df.columns if c.endswith("_Total")]
    source_names = [s["sourceName"] for s in sources_info]
    out_base = output_dir or os.path.dirname(csv_path)
    os.makedirs(out_base, exist_ok=True)
    for poly in polys:
        plt.figure(figsize=(14,10))
        for sn in source_names:
            col = f"{poly}_{sn}"
            if col in df.columns:
                plt.plot(df.index, df[col], label=sn, linewidth=2, marker="o", markersize=2)
        tot = f"{poly}_Total"
        if tot in df.columns:
            plt.plot(df.index, df[tot], label="Total", linewidth=3, linestyle="--")
        plt.title(f"Particles Count Over Time - {poly}", fontsize=16)
        plt.ylabel("Number of Particles"); plt.xlabel("Time")
        plt.grid(True, alpha=0.7)
        plt.legend(bbox_to_anchor=(1.05,1), loc="upper left")
        plt.tight_layout()
        out_png = os.path.join(out_base, f"{prefix}_{poly}.png")
        plt.savefig(out_png, dpi=300, bbox_inches="tight")
        plt.close()
    plt.figure(figsize=(14,10))
    for poly in polys:
        tot = f"{poly}_Total"
        if tot in df.columns:
            plt.plot(df.index, df[tot], label=f"{poly} Total", linewidth=2, marker="o", markersize=2)
    plt.title("Total Particles Count Over Time - All Areas", fontsize=16)
    plt.ylabel("Number of Particles"); plt.xlabel("Time")
    plt.grid(True, alpha=0.7)
    plt.legend(bbox_to_anchor=(1.05,1), loc="upper left")
    plt.tight_layout()
    out_png_comb = os.path.join(out_base, f"{prefix}_combined_totals.png")
    plt.savefig(out_png_comb, dpi=300, bbox_inches="tight"); plt.close()

def excel_with_charts(csv_path, sources_info, ignore_first_year=True, output_file="particles_count_detailed.xlsx"):
    global Workbook
    if Workbook is None:
        raise RuntimeError("openpyxl unavailable: please install openpyxl for Excel export.")
    from openpyxl import Workbook as WB
    from openpyxl.chart import LineChart, Reference
    from openpyxl.chart.axis import DateAxis
    df = pd.read_csv(csv_path, parse_dates=["timestamp"]).set_index("timestamp")
    if ignore_first_year and len(df.index)>0:
        first_year = df.index[0].year
        df = df[df.index.year > first_year]
    polys = [c[:-6] for c in df.columns if c.endswith("_Total")]
    source_names = [s["sourceName"] for s in sources_info]
    wb = WB(); ws = wb.active; ws.title = "Detailed Data"
    headers = ["timestamp"] + list(df.columns); ws.append(headers)
    for ts, row in df.iterrows():
        ws.append([ts] + list(row))
    for poly in polys:
        ws_ch = wb.create_sheet(f"{poly}_Chart")
        chart = LineChart()
        chart.title = f"Particles Count Over Time - {poly}"
        chart.y_axis.title = "Number of particles"
        chart.x_axis = DateAxis(crossAx=100); chart.x_axis.number_format = "dd-mm-yyyy"; chart.x_axis.majorTimeUnit = "days"
        chart.style = 13; chart.legend.position = "b"; chart.height = 15; chart.width = 25
        categories = Reference(ws, min_col=1, min_row=2, max_row=1+len(df)); chart.set_categories(categories)
        for sn in source_names:
            colname = f"{poly}_{sn}"
            if colname in df.columns:
                idx = df.columns.get_loc(colname) + 2
                data = Reference(ws, min_col=idx, max_col=idx, min_row=1, max_row=1+len(df))
                chart.add_data(data, titles_from_data=True)
        tot = f"{poly}_Total"
        if tot in df.columns:
            idx = df.columns.get_loc(tot) + 2
            data = Reference(ws, min_col=idx, max_col=idx, min_row=1, max_row=1+len(df))
            chart.add_data(data, titles_from_data=True)
        ws_ch.add_chart(chart, "A1")
    ws_sum = wb.create_sheet("Summary_Totals")
    ws_sum.append(["timestamp"] + [f"{p}_Total" for p in polys])
    for ts, row in df.iterrows():
        ws_sum.append([ts] + [row.get(f"{p}_Total",0) for p in polys])
    ch = LineChart()
    ch.title = "Total Particles Count Over Time - All Areas"
    ch.y_axis.title = "Number of particles"
    ch.x_axis = DateAxis(crossAx=100); ch.x_axis.number_format = "dd-mm-yyyy"; ch.x_axis.majorTimeUnit = "days"
    ch.style = 13; ch.legend.position = "b"; ch.height = 15; ch.width = 25
    data = Reference(ws_sum, min_col=2, max_col=1+len(polys), min_row=1, max_row=1+len(df))
    cats = Reference(ws_sum, min_col=1, min_row=2, max_row=1+len(df))
    ch.add_data(data, titles_from_data=True); ch.set_categories(cats)
    out_path = os.path.join(os.path.dirname(csv_path), output_file); wb.save(out_path)

# --- FFmpeg config ------------------------------------------------

def create_video(frames_dir, case_name, output_name, fps, ffmpeg_path=None):
    import shutil
    patt = os.path.join(frames_dir, f"{case_name}_%05d.png")
    exe = (ffmpeg_path or "").strip() or Config.FFMPEG_PATH or "ffmpeg"
    exe_on_path = shutil.which(exe) if os.path.basename(exe) == exe else None
    ffmpeg_exec = exe_on_path or exe
    if not exe_on_path and not os.path.isfile(ffmpeg_exec):
        raise RuntimeError(
            f"FFmpeg introuvable.\nChemin configuré: {exe}\n"
            f"Indique un exécutable valide dans 'FFmpeg executable' ou ajoute FFmpeg au PATH."
        )
    cmd = [
        ffmpeg_exec, "-y",
        "-framerate", str(fps),
        "-i", patt,
        "-vf", "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        "-c:v", "libx264", "-preset", "fast",
        "-crf", "23", "-pix_fmt", "yuv420p",
        output_name
    ]
    p = subprocess.run(cmd, capture_output=True, text=True)
    if p.returncode!=0:
        raise RuntimeError(f"FFmpeg error:\n{p.stderr}")

# =====================================================================
# Processing Algorithm
# =====================================================================

class SimuParticlesAlgorithm(QgsProcessingAlgorithm):
    CASE_FOLDER = 'CASE_FOLDER'
    XML_FILE = 'XML_FILE'
    PVD_FILE = 'PVD_FILE'
    POLYGON_LAYER = 'POLYGON_LAYER'
    NAME_FIELD = 'NAME_FIELD'
    AREAS_CSV = 'AREAS_CSV'
    USE_RECT = 'USE_RECT'
    BUFFER_KM = 'BUFFER_KM'
    BG_FROM_VISIBLE = 'BG_FROM_VISIBLE'
    BG_LAYERS = 'BG_LAYERS'
    IMG_H = 'IMG_H'
    GRID_STEP = 'GRID_STEP'
    FPS = 'FPS'
    FRAME_DIR = 'FRAME_DIR'    # racine de sortie
    VIDEO_OUT = 'VIDEO_OUT'
    MAKE_PLOTS = 'MAKE_PLOTS'
    MAKE_XLSX = 'MAKE_XLSX'
    IGNORE_FIRST_YEAR = 'IGNORE_FIRST_YEAR'
    FFMPEG_PATH = 'FFMPEG_PATH'
    OUT_CSV = 'OUT_CSV'
    OUT_LOG = 'OUT_LOG'

    def tr(self, s): return QCoreApplication.translate('Processing', s)
    def name(self): return 'simuparticles_to_video'
    def displayName(self): return self.tr('Simu Particles → Frames/CSV/Video/Excel')
    def group(self): return self.tr('Simu / Export')
    def groupId(self): return 'simu_export'
    def shortHelpString(self): return self.tr('Reads VTU/PVD/XML, exports PNG/CSV/MP4/Excel. Outputs organized into frames/counts/plots subfolders. FFmpeg path configurable & persistent.')

    def createInstance(self): return SimuParticlesAlgorithm()

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterFile(
            self.CASE_FOLDER, self.tr('Case folder'),
            behavior=QgsProcessingParameterFile.Folder,
            defaultValue=sget("CASE_FOLDER", "")
        ))
        self.addParameter(QgsProcessingParameterFile(
            self.XML_FILE, self.tr('XML file'),
            defaultValue=sget("XML_FILE", "")
        ))
        self.addParameter(QgsProcessingParameterFile(
            self.PVD_FILE, self.tr('PVD file'),
            defaultValue=sget("PVD_FILE", "")
        ))
        self.addParameter(QgsProcessingParameterVectorLayer(
            self.POLYGON_LAYER, self.tr('Polygon layer (land)'), [QgsProcessing.TypeVectorPolygon]
        ))
        self.addParameter(QgsProcessingParameterField(
            self.NAME_FIELD, self.tr('Name field (unused for CSV areas)'),
            parentLayerParameterName=self.POLYGON_LAYER,
            defaultValue=sget("NAME_FIELD", "featurecla")
        ))
        self.addParameter(QgsProcessingParameterFile(
            self.AREAS_CSV, self.tr('Areas CSV'),
            defaultValue=sget("AREAS_CSV", "")
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.USE_RECT, self.tr('Use rectangle (legacy, ignored with CSV)'),
            defaultValue=sget("USE_RECT", False)
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.BUFFER_KM, self.tr('Default buffer distance (km) if not rectangle (legacy fallback)'),
            QgsProcessingParameterNumber.Double, sget("BUFFER_KM", 100.0)
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.BG_FROM_VISIBLE, self.tr('Background from visible map'),
            defaultValue=sget("BG_FROM_VISIBLE", True)
        ))
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.BG_LAYERS, self.tr('Background layers (if not visible map)'),
            optional=True, layerType=QgsProcessing.TypeMapLayer
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.IMG_H, self.tr('Image height (px)'),
            QgsProcessingParameterNumber.Integer, sget("IMG_H", 800)
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.GRID_STEP, self.tr('Grid step (deg)'),
            QgsProcessingParameterNumber.Double, sget("GRID_STEP", 10.0)
        ))
        self.addParameter(QgsProcessingParameterNumber(
            self.FPS, self.tr('FPS'),
            QgsProcessingParameterNumber.Integer, sget("FPS", 20)
        ))
        self.addParameter(QgsProcessingParameterFolderDestination(
            self.FRAME_DIR, self.tr('Output root folder (frames/counts/plots will be created)'),
            defaultValue=sget("FRAME_DIR", "")
        ))
        self.addParameter(QgsProcessingParameterFileDestination(
            self.VIDEO_OUT, self.tr('MP4 video (optional)'),
            'MP4 files (*.mp4)', optional=True,
            defaultValue=sget("VIDEO_OUT", "")
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.MAKE_PLOTS, self.tr('Create temporal plots'),
            defaultValue=sget("MAKE_PLOTS", True)
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.MAKE_XLSX, self.tr('Create Excel workbook'),
            defaultValue=sget("MAKE_XLSX", True)
        ))
        self.addParameter(QgsProcessingParameterBoolean(
            self.IGNORE_FIRST_YEAR, self.tr('Ignore first year in charts'),
            defaultValue=sget("IGNORE_FIRST_YEAR", True)
        ))
        self.addParameter(QgsProcessingParameterFile(
            self.FFMPEG_PATH, self.tr('FFmpeg executable'),
            behavior=QgsProcessingParameterFile.File,
            defaultValue=sget("FFMPEG_PATH", Config.FFMPEG_PATH)
        ))

        self.addOutput(QgsProcessingOutputFile(self.OUT_CSV, self.tr('All counts CSV')))
        self.addOutput(QgsProcessingOutputString(self.OUT_LOG, self.tr('Log text')))

    def processAlgorithm(self, parameters, context, feedback):
        log_lines = []
        def log(msg):
            feedback.pushInfo(str(msg))
            log_lines.append(str(msg))

        os.environ.setdefault("OMP_NUM_THREADS", "1")
        os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
        os.environ.setdefault("MKL_NUM_THREADS", "1")

        global pv, cv2, Workbook
        try:
            import pyvista as _pv; pv = _pv
        except Exception:
            raise QgsProcessingException("Missing pyvista/VTK (required to read .vtu files).")
        try:
            import cv2 as _cv2; cv2 = _cv2
            try: cv2.setNumThreads(1)
            except Exception: pass
        except Exception:
            raise QgsProcessingException("Missing opencv-python (required to write PNG frames).")
        try:
            from openpyxl import Workbook as _WB; Workbook = _WB
        except Exception:
            Workbook = None
            log("openpyxl not found: Excel export will be skipped.")

        # Parameters
        case_folder = self.parameterAsFile(parameters, self.CASE_FOLDER, context)
        xml_file = self.parameterAsFile(parameters, self.XML_FILE, context)
        pvd_file = self.parameterAsFile(parameters, self.PVD_FILE, context)
        poly_layer = self.parameterAsVectorLayer(parameters, self.POLYGON_LAYER, context)
        areas_csv = self.parameterAsFile(parameters, self.AREAS_CSV, context)

        use_rect = self.parameterAsBool(parameters, self.USE_RECT, context)
        buffer_km_default = self.parameterAsDouble(parameters, self.BUFFER_KM, context)
        bg_from_visible = self.parameterAsBool(parameters, self.BG_FROM_VISIBLE, context)
        bg_layers = self.parameterAsLayerList(parameters, self.BG_LAYERS, context) if not bg_from_visible else None
        img_h = int(self.parameterAsInt(parameters, self.IMG_H, context))
        grid_step = float(self.parameterAsDouble(parameters, self.GRID_STEP, context))
        fps = int(self.parameterAsInt(parameters, self.FPS, context))
        output_root = self.parameterAsFile(parameters, self.FRAME_DIR, context)
        video_out = self.parameterAsFileOutput(parameters, self.VIDEO_OUT, context) if parameters.get(self.VIDEO_OUT) else None
        make_plots = self.parameterAsBool(parameters, self.MAKE_PLOTS, context)
        make_xlsx = self.parameterAsBool(parameters, self.MAKE_XLSX, context)
        ignore_first_year = self.parameterAsBool(parameters, self.IGNORE_FIRST_YEAR, context)
        ffmpeg_path_param = self.parameterAsFile(parameters, self.FFMPEG_PATH, context) or ""
        Config.FFMPEG_PATH = (ffmpeg_path_param.strip() or sget("FFMPEG_PATH", Config.FFMPEG_PATH)).strip()

        # Config
        Config.CASE_NAME = os.path.basename(os.path.normpath(case_folder))
        Config.OUTPUT_DIR = output_root
        Config.IMG_HEIGHT = img_h
        Config.USE_RECTANGLE = use_rect
        Config.KM_FROM_COAST = buffer_km_default
        Config.FPS = fps
        Config.GRID_STEP = grid_step

        # Create organized subfolders
        frames_dir = os.path.join(Config.OUTPUT_DIR, Config.DIR_FRAMES)
        counts_dir = os.path.join(Config.OUTPUT_DIR, Config.DIR_COUNTS)
        plots_dir  = os.path.join(Config.OUTPUT_DIR, Config.DIR_PLOTS)
        for d in (Config.OUTPUT_DIR, frames_dir, counts_dir, plots_dir):
            os.makedirs(d, exist_ok=True)

        t0 = time.perf_counter()
        log("Reading metadata…")
        sim = read_simulation_metadata(xml_file)
        vtu_map = parse_pvd_file(pvd_file, case_folder, sim["Start"])

        bbox = [ sim["BoundingBoxMin"][0], sim["BoundingBoxMin"][1],
                 sim["BoundingBoxMax"][0], sim["BoundingBoxMax"][1] ]
        geo_w = bbox[2]-bbox[0]; geo_h = bbox[3]-bbox[1]
        img_w = int(Config.IMG_HEIGHT * (geo_w/geo_h)); img_size = (img_w, img_h)

        cmap = plt.get_cmap("tab10")
        src_ids = sorted(set(int(s["sourceId"]) for s in sim["sources"]))
        color_map = {sid: tuple(int(255*c) for c in cmap(i%10)[:3]) for i, sid in enumerate(src_ids)}
        max_sid = max(src_ids) if src_ids else 0
        color_lut_bgr = np.zeros((max_sid+1, 3), dtype=np.uint8)
        for sid in src_ids:
            r,g,b = color_map[sid]
            color_lut_bgr[sid] = (b,g,r)

        if not poly_layer:
            raise QgsProcessingException("Missing polygon layer (land).")

        # Areas from CSV
        if not areas_csv or not os.path.isfile(areas_csv):
            raise QgsProcessingException("Missing areas CSV (AREAS_CSV).")
        log(f"Loading areas from CSV: {areas_csv}")
        area_rows = load_areas_from_csv(areas_csv)
        if not area_rows:
            raise QgsProcessingException("Areas CSV is empty or all rows are disabled.")

        polygons_overlay = {}
        polygons_labels  = {}
        extra_lines = []
        masks_to_split = []

        for rec in area_rows:
            name = rec["name"]
            bbox_area = rec["bbox"]
            use_rectangle = rec["use_rectangle"]
            buf_km = rec["buffer_km"]

            if use_rectangle:
                rings = _rectangle_ring(bbox_area)
                log(f"  • {name}: using rectangle bbox.")
            else:
                rings = extract_area_polygons_from_layer(poly_layer, bbox_area, buffer_km=buf_km, use_rectangle=False)
                if not rings:
                    rings = _rectangle_ring(bbox_area)
                    log(f"  • {name}: WARNING no land polygons found -> fallback to rectangle.")

            polygons_overlay[name] = rings
            polygons_labels[name]  = rings

            axis = rec["split_axis"]
            if axis in ("lat","y","lon","x"):
                mb = rings_bbox_ll(rings) or bbox_area
                minx, miny, maxx, maxy = mb
                if axis in ("lat","y"):
                    cut_val = rec["split_value"] if rec["split_value"] is not None else (miny+maxy)/2.0
                    cut_val = max(min(cut_val, maxy), miny)
                    extra_lines.append((minx, cut_val, maxx, cut_val))
                    polygons_labels.pop(name, None)
                    rn = [(minx, cut_val), (maxx, cut_val), (maxx, maxy), (minx, maxy), (minx, cut_val)]
                    rs = [(minx, miny), (maxx, miny), (maxx, cut_val), (minx, cut_val), (minx, miny)]
                    polygons_labels[f"{name}_{rec['label_a']}"] = [rn]
                    polygons_labels[f"{name}_{rec['label_b']}"] = [rs]
                    y_cut_px = lat_to_pixel_y(cut_val, bbox, img_h)
                    masks_to_split.append((name, "y", int(np.clip(y_cut_px, 0, img_h-1)), rec["label_a"], rec["label_b"]))
                else:
                    cut_val = rec["split_value"] if rec["split_value"] is not None else (minx+maxx)/2.0
                    cut_val = max(min(cut_val, maxx), minx)
                    extra_lines.append((cut_val, miny, cut_val, maxy))
                    polygons_labels.pop(name, None)
                    rw = [(minx, miny), (cut_val, miny), (cut_val, maxy), (minx, maxy), (minx, miny)]
                    re = [(cut_val, miny), (maxx, miny), (maxx, maxy), (cut_val, maxy), (cut_val, miny)]
                    polygons_labels[f"{name}_{rec['label_a']}"] = [rw]
                    polygons_labels[f"{name}_{rec['label_b']}"] = [re]
                    x_cut_px = lon_to_pixel_x(cut_val, bbox, img_w)
                    masks_to_split.append((name, "x", int(np.clip(x_cut_px, 0, img_w-1)), rec["label_a"], rec["label_b"]))

        contours_bytes = build_contour_overlay(polygons_overlay, bbox, (img_w, img_h), extra_lines=extra_lines)
        masks = build_area_masks(polygons_overlay, bbox, (img_w, img_h))

        for (orig_name, axis, cut_px, la, lb) in masks_to_split:
            base = masks.pop(orig_name, None)
            if base is None:
                continue
            if axis == "y":
                up = base.copy(); dn = base.copy()
                up[cut_px+1:, :] = 0
                dn[:cut_px+1, :] = 0
                def mean_row(m):
                    r = np.flatnonzero(m.any(axis=1)); return float(r.mean()) if r.size else 1e9
                if mean_row(up) > mean_row(dn):
                    up, dn = dn, up
                masks[f"{orig_name}_{la}"] = up
                masks[f"{orig_name}_{lb}"] = dn
            else:
                wl = base.copy(); er = base.copy()
                wl[:, cut_px+1:] = 0
                er[:, :cut_px+1] = 0
                def mean_col(m):
                    c = np.flatnonzero(m.any(axis=0)); return float(c.mean()) if c.size else 1e9
                if mean_col(wl) > mean_col(er):
                    wl, er = er, wl
                masks[f"{orig_name}_{la}"] = wl
                masks[f"{orig_name}_{lb}"] = er

        # Background
        layer_ids = None
        if not bg_from_visible and bg_layers:
            layer_ids = [l.id() for l in bg_layers if l]
        log("Rendering QGIS background…")
        bg_bytes = render_background_from_qgis(
            bbox, img_w, img_h,
            layer_ids, grid_step=Config.GRID_STEP,
            fallback_poly_layer=poly_layer
        )
        bg_arr = np.frombuffer(bg_bytes, dtype=np.uint8)
        bg_bgr_master = cv2.imdecode(bg_arr, cv2.IMREAD_COLOR)
        if bg_bgr_master is None:
            raise QgsProcessingException("Failed to decode background image.")

        # Exports
        valid_keys = sorted(k for k,v in vtu_map.items() if os.path.isfile(v[0]))
        tasks = [
            (k, vtu_map[k][0], vtu_map[k][1],
             bg_bgr_master, contours_bytes, bbox, (img_w,img_h),
             polygons_labels, masks, color_lut_bgr, Config.FONT_SIZE, sim["sources"],
             frames_dir, counts_dir, Config.CASE_NAME)
            for k in valid_keys
        ]
        max_workers = min(32, max(2, Config.THREADS))
        log(f"Frames to process: {len(tasks)} (workers={max_workers})")

        done = 0
        tick_log = max(1, len(tasks)//25 or 1)
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futs = [ex.submit(process_one_frame, t) for t in tasks]
            for f in as_completed(futs):
                res = f.result()
                done += 1
                if (done % tick_log) == 0:
                    feedback.setProgress(int(done/len(tasks)*80))
                    log(res)

        log("Merging count CSVs…")
        csv_path = combine_count_csvs(counts_dir, output_csv="all_counts_detailed.csv", cleanup=True)
        if not csv_path:
            raise QgsProcessingException("No count CSV generated.")

        if video_out:
            log("Creating video…")
            create_video(frames_dir, Config.CASE_NAME, video_out, Config.FPS, ffmpeg_path=Config.FFMPEG_PATH)
            log(f"Video: {video_out}")

        if make_plots:
            log("Creating temporal plots…")
            temporal_plots(csv_path, sim["sources"], ignore_first_year=bool(ignore_first_year), output_dir=plots_dir)

        if make_xlsx and Workbook is not None:
            try:
                log("Creating Excel workbook…")
                excel_with_charts(csv_path, sim["sources"], ignore_first_year=bool(ignore_first_year),
                                  output_file="particles_count_detailed.xlsx")
            except Exception as e:
                log(f"Excel not created: {e}")

        # Persist last-used params
        sset("CASE_FOLDER", case_folder)
        sset("XML_FILE", xml_file)
        sset("PVD_FILE", pvd_file)
        sset("AREAS_CSV", areas_csv)
        sset("USE_RECT", bool(use_rect))
        sset("BUFFER_KM", float(buffer_km_default))
        sset("BG_FROM_VISIBLE", bool(bg_from_visible))
        sset("IMG_H", int(img_h))
        sset("GRID_STEP", float(grid_step))
        sset("FPS", int(fps))
        sset("FRAME_DIR", output_root)
        sset("VIDEO_OUT", video_out or "")
        sset("MAKE_PLOTS", bool(make_plots))
        sset("MAKE_XLSX", bool(make_xlsx))
        sset("IGNORE_FIRST_YEAR", bool(ignore_first_year))
        sset("FFMPEG_PATH", Config.FFMPEG_PATH)

        log(f"Done in {time.perf_counter()-t0:.2f}s")
        feedback.setProgress(100)

        return {
            self.OUT_CSV: csv_path,
            self.OUT_LOG: "\n".join(log_lines)
        }

# QGIS detects the class automatically (Processing > Scripts)
