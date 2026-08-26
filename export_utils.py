"""
export_utils.py – Export labels, image footprints and label areas to
GeoJSON, Shapefile, GPKG, GeoParquet or CSV, with optional CRS reprojection
(incl. UTM-zone-split) and ROI clipping. All formats bundle the three layers
together (when present) so it's easy to reconstruct training data:
labels/footprints/label_areas are always joinable on `image_id`, and labels
are additionally joinable to footprints on that same key to always recover
the exact source image for a label.
"""
import io
import json
import zipfile
import tempfile
import os
from pathlib import Path
from datetime import datetime

try:
    import geopandas as gpd
    from shapely.geometry import MultiPolygon, shape, box
    import pandas as pd
    HAS_GEO = True
except ImportError:
    HAS_GEO = False

import geo_utils as gu

VECTOR_FORMATS = ("geojson", "shapefile", "gpkg", "geoparquet", "csv")


# ── GeoDataFrame builders ───────────────────────────────────────────────────

def labels_to_geodataframe(labels: list):
    """Convert label dicts (from DB) into a GeoDataFrame."""
    if not HAS_GEO:
        raise RuntimeError("geopandas and shapely required")

    records = []
    geometries = []
    for lbl in labels:
        try:
            geom = shape(json.loads(lbl['geojson']))
        except Exception:
            continue
        records.append({
            'label_id':    lbl['id'],
            'image_id':    lbl['image_id'],
            'image_file':  lbl.get('original_filename', ''),
            'group':       lbl.get('group_name', ''),
            'worker':      lbl['worker_name'],
            'class_id':    lbl.get('class_id'),
            'class_name':  lbl.get('class_name', ''),
            'class_no':    lbl.get('class_number'),
            'class_color': lbl.get('class_color', ''),
            'label_type':  lbl['label_type'],
            'basemap':     lbl.get('basemap', ''),
            'source':      lbl.get('source', 'manual'),
            'sam_score':   lbl.get('sam_score'),
            'tile_size_m': lbl.get('tile_size_m'),
            'image_crs':   lbl.get('image_crs', ''),
            'created_at':  lbl['created_at'],
        })
        geometries.append(geom)

    if not records:
        return None
    return gpd.GeoDataFrame(records, geometry=geometries, crs="EPSG:4326")


def footprints_to_geodataframe(images: list):
    """images: list of dicts with wgs84 bounds and label summary attrs."""
    if not HAS_GEO:
        raise RuntimeError("geopandas required")

    records, geometries = [], []
    for img in images:
        if any(img.get(k) is None for k in ("wgs84_west", "wgs84_south", "wgs84_east", "wgs84_north")):
            continue
        geom = box(img['wgs84_west'], img['wgs84_south'], img['wgs84_east'], img['wgs84_north'])
        records.append({
            'image_id':    img['id'],
            'filename':    img.get('original_filename', ''),
            'group':       img.get('group_name', ''),
            'status':      img.get('status', ''),
            'label_count': img.get('label_count', 0),
            'area_count':  img.get('area_count', 0),
            'classes':     img.get('classes', ''),
            'workers':     img.get('workers', ''),
            'image_crs':   img.get('crs', ''),
            'width':       img.get('width'),
            'height':      img.get('height'),
            'resolution_x':img.get('resolution_x'),
            'resolution_y':img.get('resolution_y'),
        })
        geometries.append(geom)

    if not records:
        return None
    return gpd.GeoDataFrame(records, geometry=geometries, crs="EPSG:4326")


def label_areas_to_geodataframe(areas: list):
    """areas: list of label_area dicts (from DB), each with image_id + geojson."""
    if not HAS_GEO:
        raise RuntimeError("geopandas required")

    records, geometries = [], []
    for a in areas:
        try:
            geom = shape(json.loads(a['geojson']))
        except Exception:
            continue
        records.append({
            'area_id':    a['id'],
            'image_id':   a['image_id'],
            'image_file': a.get('original_filename', ''),
            'name':       a.get('name') or '',
            'created_by': a.get('created_by') or '',
            'created_at': a.get('created_at', ''),
        })
        geometries.append(geom)

    if not records:
        return None
    return gpd.GeoDataFrame(records, geometry=geometries, crs="EPSG:4326")


# ── Low-level single-layer writers ──────────────────────────────────────────

def _write_layer_files(gdf, layer_name: str, fmt: str, out_dir: Path):
    """Write one layer to out_dir in the given format. Returns list of paths written."""
    fmt = fmt.lower()
    if fmt == "geojson":
        p = out_dir / f"{layer_name}.geojson"
        p.write_text(gdf.to_json(indent=2))
        return [p]
    if fmt in ("shapefile", "shp"):
        out = out_dir / layer_name
        shp_gdf = gdf.copy()
        if shp_gdf.geom_type.isin(["Polygon", "MultiPolygon"]).all():
            shp_gdf["geometry"] = shp_gdf.geometry.apply(
                lambda geom: MultiPolygon([geom]) if geom.geom_type == "Polygon" else geom
            )
        shp_gdf.to_file(str(out), driver="ESRI Shapefile")
        return sorted(out_dir.glob(f"{layer_name}.*"))
    if fmt == "gpkg":
        # Caller writes all layers into one shared .gpkg — see _write_gpkg().
        raise ValueError("gpkg layers must go through _write_gpkg()")
    if fmt == "geoparquet":
        p = out_dir / f"{layer_name}.parquet"
        gdf.to_parquet(p, index=False)
        return [p]
    if fmt == "csv":
        p = out_dir / f"{layer_name}.csv"
        df = gdf.copy()
        df['geometry_wkt'] = df.geometry.apply(lambda g: g.wkt)
        df = df.drop(columns=['geometry'])
        df.to_csv(p, index=False)
        return [p]
    raise ValueError(f"Unknown export format: {fmt}")


def _write_gpkg(layers: dict, out_path: Path):
    """layers: {layer_name: gdf}. Writes all as layers of one GeoPackage."""
    for name, gdf in layers.items():
        gdf.to_file(str(out_path), driver="GPKG", layer=name)


MANIFEST_TEMPLATE = """RESPONSELabel export
=====================
Generated: {ts} UTC
CRS mode:  {crs_desc}
ROI clip:  {roi_desc}

Layers included: {layer_list}

Join keys
---------
- labels.image_id      -> footprints.image_id   (always resolves the source image for a label)
- labels.label_id        is unique per label
- label_areas.image_id -> footprints.image_id   (admin-defined focus/crop rectangles, if any were drawn)
- label_areas.area_id    is unique per area

Every image referenced by image_id can be found in footprints, which also
carries the image's native CRS, pixel size and dimensions.
"""


def export_bundle(labels=None, footprint_images=None, label_areas=None,
                  fmt: str = "geojson", crs_choice: str = "wgs84",
                  custom_epsg=None, roi_geom=None) -> tuple[bytes, str, str]:
    """
    Build and return (bytes, filename, mimetype) for a combined export of
    whichever of labels / footprint_images / label_areas are supplied
    (each can be None or empty to omit that layer).

    fmt: geojson | shapefile | gpkg | geoparquet | csv
    crs_choice: a key from geo_utils.CRS_PRESETS ('wgs84' by default)
    roi_geom: optional shapely geometry (WGS84) to clip every layer to
    """
    if not HAS_GEO:
        raise RuntimeError("geopandas and shapely required")
    fmt = fmt.lower()
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")

    gdfs = {}
    if labels:
        g = labels_to_geodataframe(labels)
        if g is not None and not g.empty:
            gdfs["labels"] = g
    if footprint_images:
        g = footprints_to_geodataframe(footprint_images)
        if g is not None and not g.empty:
            gdfs["footprints"] = g
    if label_areas:
        g = label_areas_to_geodataframe(label_areas)
        if g is not None and not g.empty:
            gdfs["label_areas"] = g

    if not gdfs:
        return b"", "empty.txt", "text/plain"

    # ROI clip (always in WGS84, before any reprojection)
    if roi_geom is not None:
        gdfs = {name: gu.clip_to_roi(g, roi_geom) for name, g in gdfs.items()}
        gdfs = {name: g for name, g in gdfs.items() if g is not None and not g.empty}
        if not gdfs:
            return b"", "empty.txt", "text/plain"

    utm_split = (crs_choice == "utm")
    target_epsg = None if utm_split else gu.resolve_target_crs(crs_choice, custom_epsg)
    crs_desc = "UTM, split by zone" if utm_split else f"EPSG:{target_epsg}"
    roi_desc = "yes (region drawn on export map)" if roi_geom is not None else "no (full extent)"

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_root = Path(tmpdir)
        manifest = MANIFEST_TEMPLATE.format(
            ts=ts, crs_desc=crs_desc, roi_desc=roi_desc,
            layer_list=", ".join(gdfs.keys()),
        )

        if utm_split:
            # Group each layer by UTM zone, and write one zone-subfolder /
            # zone-gpkg per zone actually touched by the data.
            per_zone = {}  # epsg -> {layer_name: gdf}
            for name, gdf in gdfs.items():
                for epsg, sub in gu.split_by_utm_zone(gdf).items():
                    per_zone.setdefault(epsg, {})[name] = sub

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
                for epsg, layers in sorted(per_zone.items()):
                    zone_label = gu.utm_zone_label(epsg)
                    if fmt == "gpkg":
                        gpkg_path = tmp_root / f"{zone_label}.gpkg"
                        _write_gpkg(layers, gpkg_path)
                        zf.write(gpkg_path, gpkg_path.name)
                    else:
                        zone_dir = tmp_root / zone_label
                        zone_dir.mkdir(exist_ok=True)
                        for name, gdf in layers.items():
                            for f in _write_layer_files(gdf, name, fmt, zone_dir):
                                zf.write(f, f"{zone_label}/{f.name}")
                zf.writestr("README.txt", manifest)
            zip_buf.seek(0)
            return zip_buf.read(), f"export_{ts}_utm.zip", "application/zip"

        # Single target CRS (default WGS84 or another preset)
        gdfs = {name: gu.reproject_gdf(g, target_epsg) for name, g in gdfs.items()}

        if fmt == "gpkg":
            gpkg_path = tmp_root / f"export_{ts}.gpkg"
            _write_gpkg(gdfs, gpkg_path)
            data = gpkg_path.read_bytes()
            return data, gpkg_path.name, "application/octet-stream"

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, gdf in gdfs.items():
                for f in _write_layer_files(gdf, name, fmt, tmp_root):
                    zf.write(f, f.name)
            zf.writestr("README.txt", manifest)
        zip_buf.seek(0)
        return zip_buf.read(), f"export_{ts}.zip", "application/zip"