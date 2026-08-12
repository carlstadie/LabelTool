"""Supertile extraction.

Two sources, one output contract: a (tile_px, tile_px, 3) uint8 RGB array
plus the affine transform and CRS that map its pixels to the world.

  Uploaded imagery -- a decimated rasterio window. Level L reads
  tile_px * 2**L native pixels and resamples to tile_px. Origins are snapped
  to a grid so two workers in the same area produce the same cache key.

  Basemap -- a 4x4 block of 256 px slippy tiles stitched to 1024 px. Bounds
  come straight from the Web Mercator formula, so the transform is exact and
  the cache key is canonical (basemap/z/bx/by).
"""

from __future__ import annotations

import io
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np

from .config import BasemapSpec, SAMConfig
from image_utils import stretch_to_uint8

log = logging.getLogger(__name__)

MERC_HALF = 20037508.342789244


@dataclass
class Supertile:
    rgb: np.ndarray          # (H, W, 3) uint8
    transform: object        # affine.Affine, pixel -> CRS
    crs: object              # rasterio CRS
    spec: dict               # cache key material
    meta: dict               # anything the client should echo back


# --------------------------------------------------------------------------
# Uploaded imagery
# --------------------------------------------------------------------------

def snap_origin(px: int, side: int) -> int:
    """Snap a native-pixel coordinate down to the supertile grid."""
    return (px // side) * side


def level_for_zoom(map_zoom: int, native_zoom: int, max_level: int) -> int:
    """Derive the decimation level from how far the worker has zoomed out.

    native_zoom is the Leaflet zoom at which one screen pixel is one image
    pixel -- your tile server already computes this to build the pyramid.
    ADAPT: if your tile route names it differently, pass that value.
    """
    return max(0, min(max_level, native_zoom - map_zoom))


def read_geotiff_supertile(
    cfg: SAMConfig,
    path: str,
    image_id: int,
    level: int,
    col_native: int,
    row_native: int,
    band_indices: tuple[int, int, int],
    stretch: tuple[float, float],
) -> Supertile:
    """Read one decimated, grid-snapped window as RGB.

    Requires overviews on the source for this to be fast:
        rio overviews --build 2,4,8,16 image.tif
    Without them a level-3 read still touches every underlying byte, which
    is painful over a network share.
    """
    import rasterio
    from affine import Affine
    from rasterio.windows import Window

    side = cfg.tile_px * (2 ** level)
    col_off = snap_origin(col_native, side)
    row_off = snap_origin(row_native, side)

    with rasterio.open(path) as src:
        if src.crs is None:
            raise ValueError(
                f"image {image_id} has no CRS; wand output would be "
                "unreferenced. Fix at upload time."
            )
        win = Window(col_off, row_off, side, side)
        arr = src.read(
            band_indices,
            window=win,
            out_shape=(3, cfg.tile_px, cfg.tile_px),
            boundless=True,
            fill_value=0,
        )
        # window_transform already accounts for the offset; the extra scale
        # accounts for the decimation.
        transform = src.window_transform(win) * Affine.scale(side / cfg.tile_px)
        crs = src.crs

    rgb = _stretch_to_uint8(arr, stretch)

    lo, hi = _quantise_stretch(stretch, cfg.stretch_quantum)
    spec = {
        "source": "image",
        "image_id": image_id,
        "level": level,
        "col": col_off,
        "row": row_off,
        "bands": list(band_indices),
        "stretch": [lo, hi],
    }
    meta = {"level": level, "col": col_off, "row": row_off, "side_native": side}
    return Supertile(rgb, transform, crs, spec, meta)


def _quantise_stretch(stretch: tuple[float, float], quantum: float):
    """Round percentiles so a continuous contrast slider doesn't generate
    unbounded cache entries. The wand still sees what the worker sees --
    just snapped to the nearest half percent."""
    return (round(stretch[0] / quantum) * quantum,
            round(stretch[1] / quantum) * quantum)


def _stretch_to_uint8(arr: np.ndarray, stretch: tuple[float, float]) -> np.ndarray:
    return stretch_to_uint8(arr, stretch=stretch)


# --------------------------------------------------------------------------
# Basemap
# --------------------------------------------------------------------------

def lonlat_to_tile(lon: float, lat: float, z: int) -> tuple[int, int]:
    n = 2 ** z
    x = int((lon + 180.0) / 360.0 * n)
    lat_r = math.radians(max(min(lat, 85.05112878), -85.05112878))
    y = int((1.0 - math.log(math.tan(lat_r) + 1 / math.cos(lat_r)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def tile_bounds_merc(x: int, y: int, z: int, block: int = 1) -> tuple[float, float, float, float]:
    """EPSG:3857 bounds of a block x block group with top-left tile (x, y)."""
    n = 2 ** z
    size = 2 * MERC_HALF / n
    x0 = -MERC_HALF + x * size
    y0 = MERC_HALF - y * size
    return x0, y0 - block * size, x0 + block * size, y0  # minx, miny, maxx, maxy


def fetch_basemap_supertile(
    cfg: SAMConfig,
    basemap: BasemapSpec,
    z: int,
    lon: float,
    lat: float,
) -> Supertile:
    """Stitch the 4x4 tile block containing (lon, lat) into 1024 px.

    Fetched server-side rather than scraped from the DOM: canvas taint on
    tile servers without permissive CORS makes the browser route unreliable,
    and we already hold the URL templates.
    """
    import requests
    from affine import Affine
    from PIL import Image
    from rasterio.crs import CRS

    block = cfg.basemap_block
    tx, ty = lonlat_to_tile(lon, lat, z)
    bx, by = (tx // block) * block, (ty // block) * block

    def one(dx: int, dy: int):
        url = basemap.url_template.format(z=z, x=bx + dx, y=by + dy,
                                          s=_subdomain(basemap, bx + dx, by + dy))
        r = requests.get(url, timeout=cfg.tile_fetch_timeout,
                         headers={"User-Agent": cfg.user_agent})
        r.raise_for_status()
        return dx, dy, Image.open(io.BytesIO(r.content)).convert("RGB")

    canvas = Image.new("RGB", (block * 256, block * 256))
    with ThreadPoolExecutor(max_workers=cfg.tile_fetch_workers) as pool:
        futures = [pool.submit(one, dx, dy)
                   for dy in range(block) for dx in range(block)]
        for f in futures:
            dx, dy, img = f.result()
            if img.size != (256, 256):
                img = img.resize((256, 256))
            canvas.paste(img, (dx * 256, dy * 256))

    if canvas.size != (cfg.tile_px, cfg.tile_px):
        canvas = canvas.resize((cfg.tile_px, cfg.tile_px))

    minx, miny, maxx, maxy = tile_bounds_merc(bx, by, z, block)
    res = (maxx - minx) / cfg.tile_px
    transform = Affine(res, 0, minx, 0, -res, maxy)

    spec = {"source": "basemap", "basemap": basemap.id, "z": z, "bx": bx, "by": by}
    meta = {"z": z, "bx": bx, "by": by,
            "ground_res_m": round(res, 3),
            "supertile_width_m": round(maxx - minx, 1)}
    return Supertile(np.asarray(canvas, dtype=np.uint8), transform,
                     CRS.from_epsg(3857), spec, meta)


def _subdomain(basemap: BasemapSpec, x: int, y: int) -> str:
    if not basemap.subdomains:
        return ""
    return basemap.subdomains[(x + y) % len(basemap.subdomains)]
