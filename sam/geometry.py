"""Mask -> editable polygon.

Everything downstream of the decoder. Vectorise, drop specks, simplify to
something a human can actually drag, reproject to WGS84 for Leaflet, and
report whether the mask ran into the supertile edge.
"""

from __future__ import annotations

import logging

import numpy as np

log = logging.getLogger(__name__)


def pick_mask(masks: np.ndarray, iou: np.ndarray) -> tuple[np.ndarray, float]:
    """SAM returns three candidates for an ambiguous prompt. Take the one it
    is most confident about.

    Returning all three and letting the worker cycle with Tab is a nice
    upgrade later; it is not worth the UI complexity in v1.
    """
    m = np.asarray(masks)
    while m.ndim > 3:
        m = m[0]
    scores = np.asarray(iou).reshape(-1)
    best = int(np.argmax(scores))
    return m[best].astype(bool), float(scores[best])


def touches_edge(mask: np.ndarray, margin: int) -> bool:
    """True if the mask reaches the supertile border, i.e. is probably clipped."""
    if not mask.any():
        return False
    m = margin
    return bool(
        mask[:m, :].any() or mask[-m:, :].any()
        or mask[:, :m].any() or mask[:, -m:].any()
    )


def mask_to_features(
    mask: np.ndarray,
    transform,
    crs,
    simplify_px: float,
    min_area_px: int,
) -> list[dict]:
    """Vectorise a boolean mask into WGS84 GeoJSON geometries."""
    import rasterio.features as rfeatures
    from rasterio.warp import transform_geom
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union

    if not mask.any():
        return []

    px_area = abs(transform.a * transform.e)
    min_area_world = min_area_px * px_area
    tol_world = simplify_px * abs(transform.a)

    geoms = []
    for geom, value in rfeatures.shapes(
        mask.astype(np.uint8), mask=mask, transform=transform
    ):
        if value != 1:
            continue
        g = shape(geom)
        if not g.is_valid:
            g = g.buffer(0)
        if g.is_empty or g.area < min_area_world:
            continue
        geoms.append(g)

    if not geoms:
        return []

    merged = unary_union(geoms)
    merged = merged.simplify(tol_world, preserve_topology=True)
    if merged.is_empty:
        return []

    parts = list(merged.geoms) if merged.geom_type == "MultiPolygon" else [merged]

    out = []
    for g in parts:
        if g.is_empty or g.area < min_area_world:
            continue
        wgs = transform_geom(crs, "EPSG:4326", mapping(g), precision=7)
        out.append({
            "geometry": wgs,
            "area_m2": round(g.area, 2) if _is_metric(crs) else None,
            "n_vertices": _count_vertices(wgs),
        })
    return out


def mask_to_features_overlay_wgs84(
    mask: np.ndarray,
    tile_meta: dict,
    image_meta: dict,
    simplify_px: float,
    min_area_px: int,
) -> list[dict]:
    """Vectorise mask into WGS84 using the same image-overlay warp as the UI."""
    from shapely.geometry import mapping, shape
    from shapely.ops import transform as transform_shape, unary_union
    import rasterio.features as rfeatures
    import math

    if not mask.any():
        return []

    geoms = []
    for geom, value in rfeatures.shapes(mask.astype(np.uint8), mask=mask):
        if value != 1:
            continue
        g = shape(geom)
        if not g.is_valid:
            g = g.buffer(0)
        if g.is_empty or g.area < min_area_px:
            continue
        geoms.append(g)

    if not geoms:
        return []

    merged = unary_union(geoms)
    merged = merged.simplify(simplify_px, preserve_topology=True)
    if merged.is_empty:
        return []

    parts = list(merged.geoms) if merged.geom_type == "MultiPolygon" else [merged]

    width = max(float(image_meta.get("width") or 0.0), 1.0)
    height = max(float(image_meta.get("height") or 0.0), 1.0)
    west = float(image_meta.get("wgs84_west") or 0.0)
    south = float(image_meta.get("wgs84_south") or 0.0)
    east = float(image_meta.get("wgs84_east") or 0.0)
    north = float(image_meta.get("wgs84_north") or 0.0)

    side_native = float(tile_meta.get("side_native") or 0.0)
    col_off = float(tile_meta.get("col") or 0.0)
    row_off = float(tile_meta.get("row") or 0.0)
    mask_h, mask_w = mask.shape
    sx = side_native / max(float(mask_w), 1.0)
    sy = side_native / max(float(mask_h), 1.0)

    r = 6378137.0
    merc_w = math.radians(west) * r
    merc_e = math.radians(east) * r
    merc_n = r * math.log(math.tan(math.pi / 4 + math.radians(north) / 2))
    merc_s = r * math.log(math.tan(math.pi / 4 + math.radians(south) / 2))

    def to_overlay_lonlat(x, y, z=None):
        x = np.asarray(x, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        col_native = col_off + x * sx
        row_native = row_off + y * sy
        mx = merc_w + (col_native / width) * (merc_e - merc_w)
        my = merc_n + (row_native / height) * (merc_s - merc_n)
        lon = np.degrees(mx / r)
        lat = np.degrees(2 * np.arctan(np.exp(my / r)) - math.pi / 2)
        return lon, lat

    out = []
    for g in parts:
        if g.is_empty:
            continue
        overlay = transform_shape(to_overlay_lonlat, g)
        out.append({
            "geometry": mapping(overlay),
            "area_m2": None,
            "n_vertices": _count_vertices(mapping(overlay)),
        })
    return out


def merge_features(geojson_geoms: list[dict], eps_deg: float = 5e-7) -> dict:
    """Union several WGS84 polygons into one, closing hairline seams.

    The buffer sandwich matters: independently segmented supertiles leave
    sub-pixel gaps at the seam, and a plain union preserves them as a slit
    through the middle of the polygon.
    """
    from shapely.geometry import mapping, shape
    from shapely.ops import unary_union

    shapes = [shape(g) for g in geojson_geoms]
    shapes = [s if s.is_valid else s.buffer(0) for s in shapes]
    merged = unary_union([s.buffer(eps_deg) for s in shapes]).buffer(-eps_deg)
    if merged.is_empty:
        raise ValueError("merge produced an empty geometry")
    return mapping(merged)


def downscale_mask_for_prompt(mask: np.ndarray) -> np.ndarray:
    """Turn a mask into the 256x256 logit prompt SAM's decoder accepts.

    This is the hook for coarse-to-fine refinement: segment at a coarse
    level, feed the result back in at a fine level so the fine passes agree
    about what object they are looking at.
    """
    from PIL import Image

    img = Image.fromarray((mask.astype(np.uint8) * 255))
    img = img.resize((256, 256), Image.BILINEAR)
    arr = np.asarray(img, dtype=np.float32) / 255.0
    # The decoder wants logits, not probabilities. +-8 is comfortably
    # saturated without producing inf downstream.
    return ((arr * 2 - 1) * 8.0)[None, None].astype(np.float32)


def _is_metric(crs) -> bool:
    try:
        return crs.linear_units in ("metre", "meter", "m")
    except Exception:
        return False


def _count_vertices(geojson_geom: dict) -> int:
    def walk(coords):
        if not coords:
            return 0
        if isinstance(coords[0], (int, float)):
            return 1
        return sum(walk(c) for c in coords)
    return walk(geojson_geom.get("coordinates", []))
