"""
geo_utils.py – CRS presets, reprojection, UTM-zone splitting and ROI
clipping shared by the vector export (export_utils.py) and the TorchGeo
raster export (torchgeo_export.py).
"""
import math

try:
    import geopandas as gpd
    from shapely.geometry import shape
    HAS_GEO = True
except ImportError:
    HAS_GEO = False


# ── CRS presets ─────────────────────────────────────────────────────────────
# Shown in the export "CRS" dropdown. 'utm' is a virtual entry: it is not a
# single CRS but a split-by-zone mode handled separately (see
# split_by_utm_zone below) — every export format still ends up zipped, one
# file per UTM zone actually touched by the data.
CRS_PRESETS = {
    "wgs84": {
        "label": "WGS 84 (EPSG:4326) — geographic, lat/lon",
        "epsg": 4326,
    },
    "arctic_polar_stereo": {
        "label": "Arctic Polar Stereographic (EPSG:3995)",
        "epsg": 3995,
    },
    "nsidc_sea_ice_north": {
        "label": "NSIDC Sea Ice Polar Stereographic North (EPSG:3413)",
        "epsg": 3413,
    },
    "alaska_polar_stereo": {
        "label": "Alaska Polar Stereographic (EPSG:5936)",
        "epsg": 5936,
    },
    "ups_north": {
        "label": "Universal Polar Stereographic North (EPSG:32661)",
        "epsg": 32661,
    },
    "utm": {
        "label": "UTM, split by zone (.zip, one file per zone)",
        "epsg": None,  # resolved per-feature
    },
    "custom": {
        "label": "Custom EPSG code…",
        "epsg": None,  # supplied by the user
    },
}


def resolve_target_crs(crs_choice: str, custom_epsg=None):
    """Return an EPSG int for a non-UTM preset, or None for 'utm' (handled
    by split_by_utm_zone) or an unrecognised choice."""
    preset = CRS_PRESETS.get(crs_choice or "wgs84")
    if preset is None:
        return 4326
    if crs_choice == "custom":
        try:
            return int(str(custom_epsg).strip().replace("EPSG:", "").replace("epsg:", ""))
        except (TypeError, ValueError):
            raise ValueError("Custom CRS must be a valid EPSG code, e.g. 32607")
    return preset["epsg"]


def reproject_gdf(gdf, target_crs):
    """Reproject a GeoDataFrame to an EPSG code (int) or CRS string."""
    if gdf is None or gdf.empty or target_crs is None:
        return gdf
    return gdf.to_crs(epsg=target_crs) if isinstance(target_crs, int) else gdf.to_crs(target_crs)


def utm_epsg_for_lonlat(lon: float, lat: float) -> int:
    """EPSG code of the UTM zone containing a WGS84 lon/lat point."""
    zone = int(math.floor((lon + 180) / 6) % 60) + 1
    return (32600 if lat >= 0 else 32700) + zone


def split_by_utm_zone(gdf):
    """Group a WGS84 GeoDataFrame by the UTM zone its features' centroids
    fall into, reprojecting each group. Returns {epsg: gdf}."""
    if not HAS_GEO or gdf is None or gdf.empty:
        return {}

    src = gdf if gdf.crs is not None else gdf.set_crs("EPSG:4326")
    wgs84 = src.to_crs("EPSG:4326")
    centroids = wgs84.geometry.centroid
    zones = [utm_epsg_for_lonlat(pt.x, pt.y) for pt in centroids]

    groups = {}
    for epsg in sorted(set(zones)):
        mask = [z == epsg for z in zones]
        sub = gdf.loc[mask].to_crs(epsg=epsg)
        groups[epsg] = sub
    return groups


def utm_zone_label(epsg: int) -> str:
    hemi = "N" if epsg < 32700 else "S"
    zone = epsg - (32600 if hemi == "N" else 32700)
    return f"utm{zone:02d}{hemi}"


def parse_roi_geojson(roi_raw):
    """Parse a ROI polygon supplied as a GeoJSON string / dict / Feature(Collection).
    Returns a shapely geometry in WGS84, or None if empty/absent."""
    if not roi_raw or not HAS_GEO:
        return None
    import json as _json
    obj = _json.loads(roi_raw) if isinstance(roi_raw, str) else roi_raw
    if not obj:
        return None
    if obj.get("type") == "FeatureCollection":
        feats = obj.get("features") or []
        if not feats:
            return None
        obj = feats[0]["geometry"]
    elif obj.get("type") == "Feature":
        obj = obj["geometry"]
    return shape(obj)


def clip_to_roi(gdf, roi_geom):
    """Keep only features that intersect the ROI (WGS84). No-op if roi_geom is None."""
    if gdf is None or gdf.empty or roi_geom is None:
        return gdf
    wgs84 = gdf if (gdf.crs is None or str(gdf.crs).endswith("4326")) else gdf.to_crs("EPSG:4326")
    keep = wgs84.geometry.intersects(roi_geom)
    return gdf.loc[keep.values]
