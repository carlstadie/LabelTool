"""
image_utils.py – GeoTIFF reading, preview rendering, metadata extraction
"""
import io
import json
import numpy as np
from pathlib import Path

try:
    import rasterio
    from rasterio.warp import transform_bounds
    from rasterio.enums import Resampling
    from pyproj import Transformer
    HAS_RASTERIO = True
except ImportError:
    HAS_RASTERIO = False

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:
    HAS_PIL = False


def stretch_to_uint8(arr: np.ndarray, stretch=(2, 98)) -> np.ndarray:
    if arr.dtype == np.uint8 and stretch == (0.0, 100.0):
        return np.transpose(arr[:3], (1, 2, 0))

    rgb = []
    for band in arr[:3]:
        data = band.astype(np.float32)
        valid = data[~np.isnan(data)]
        if valid.size > 0:
            lo, hi = np.percentile(valid, stretch)
            rng = hi - lo if hi != lo else 1.0
            data = (data - lo) / rng
        data = np.clip(np.nan_to_num(data, nan=0.0), 0, 1)
        rgb.append((data * 255).astype(np.uint8))

    while len(rgb) < 3:
        rgb.append(rgb[-1] if rgb else np.zeros(arr.shape[1:], np.uint8))

    return np.stack(rgb[:3], axis=-1)


def read_metadata(filepath: str) -> dict:
    """Extract full metadata from a GeoTIFF."""
    if not HAS_RASTERIO:
        raise RuntimeError("rasterio not installed")

    with rasterio.open(filepath) as src:
        crs_str = src.crs.to_string() if src.crs else "EPSG:4326"
        bounds  = src.bounds
        nodata  = src.nodata

        # Convert to WGS84 for Leaflet
        try:
            wgs84 = transform_bounds(src.crs, "EPSG:4326",
                                     bounds.left, bounds.bottom,
                                     bounds.right, bounds.top)
            w84_west, w84_south, w84_east, w84_north = wgs84
        except Exception:
            w84_west, w84_south = bounds.left, bounds.bottom
            w84_east, w84_north = bounds.right, bounds.top

        band_descriptions = []
        for i in range(src.count):
            desc = src.descriptions[i]
            band_descriptions.append(desc if desc else f"Band {i+1}")

        res_x = abs(src.transform.a)
        res_y = abs(src.transform.e)

        return {
            "crs":              crs_str,
            "width":            src.width,
            "height":           src.height,
            "band_count":       src.count,
            "resolution_x":     res_x,
            "resolution_y":     res_y,
            "nodata":           nodata,
            "bbox_minx":        bounds.left,
            "bbox_miny":        bounds.bottom,
            "bbox_maxx":        bounds.right,
            "bbox_maxy":        bounds.top,
            "wgs84_west":       w84_west,
            "wgs84_south":      w84_south,
            "wgs84_east":       w84_east,
            "wgs84_north":      w84_north,
            "band_descriptions": json.dumps(band_descriptions),
        }


def render_preview(filepath: str, bands=(1, 2, 3),
                   max_px: int = 3000,
                   stretch=(2, 98)) -> bytes:
    """
    Read selected bands from a GeoTIFF, apply percentile stretch,
    and return a PNG byte string.
    """
    if not HAS_RASTERIO or not HAS_PIL:
        raise RuntimeError("rasterio and Pillow required")

    with rasterio.open(filepath) as src:
        n_bands = src.count
        bands = [max(1, min(b, n_bands)) for b in bands]

        scale = min(max_px / src.width, max_px / src.height, 1.0)
        out_w = max(1, int(src.width  * scale))
        out_h = max(1, int(src.height * scale))

        rgb = []
        for band_num in bands[:3]:
            data = src.read(
                band_num,
                out_shape=(out_h, out_w),
                resampling=Resampling.bilinear,
            ).astype(np.float32)

            nodata = src.nodata
            if nodata is not None:
                data = np.where(data == nodata, np.nan, data)
            rgb.append(data)

        # Pad to 3 bands if fewer selected
        while len(rgb) < 3:
            rgb.append(rgb[-1] if rgb else np.zeros((out_h, out_w), np.float32))

        img_arr = stretch_to_uint8(np.stack(rgb[:3], axis=0), stretch=stretch)
        img = Image.fromarray(img_arr, "RGB")

        buf = io.BytesIO()
        img.save(buf, format="PNG", optimize=True)
        buf.seek(0)
        return buf.read()


def save_preview(filepath: str, preview_dir: str, image_id: int,
                 bands=(1, 2, 3)) -> str:
    """Render and save preview PNG; return absolute filesystem path."""
    png_bytes = render_preview(filepath, bands=bands)
    preview_root = Path(preview_dir)
    preview_root.mkdir(parents=True, exist_ok=True)
    out_path = preview_root / f"{image_id}.png"
    out_path.write_bytes(png_bytes)
    return str(out_path.resolve())


# ── Raster export (TorchGeo) ────────────────────────────────────────────────
# Writes real, correctly-georeferenced GeoTIFFs (not the stretched 8-bit
# preview PNGs above) — either the full source raster or cropped to a
# label-area rectangle, optionally reprojected to a target CRS. These are
# what actually go into the TorchGeo raster export.

def export_raster_to_geotiff(filepath: str, out_path: str,
                             wgs84_bounds=None, target_crs=None):
    """
    Write a GeoTIFF copy of `filepath`.

    wgs84_bounds: optional (west, south, east, north) in EPSG:4326 to crop to
                  (e.g. a label area). None = full extent.
    target_crs:   optional CRS (e.g. "EPSG:32607") to reproject into.
                  None = keep the source's native CRS.
    """
    if not HAS_RASTERIO:
        raise RuntimeError("rasterio required")

    from rasterio.warp import transform_bounds as _transform_bounds
    from rasterio.windows import Window, from_bounds as _window_from_bounds

    def _safe_intersection(window, full_window):
        """Window.intersection() raises WindowError (not a zero-size window)
        when the two windows don't overlap at all — turn that into the same
        clean, catchable message as a partial-but-too-small overlap."""
        try:
            result = window.intersection(full_window)
        except Exception:
            raise ValueError("Requested area does not overlap the raster")
        if result.width < 1 or result.height < 1:
            raise ValueError("Requested area does not overlap the raster")
        return result

    with rasterio.open(filepath) as src:
        dst_crs = target_crs or src.crs
        needs_warp = target_crs is not None and str(target_crs) != str(src.crs)

        if needs_warp:
            from rasterio.vrt import WarpedVRT
            with WarpedVRT(src, crs=dst_crs, resampling=Resampling.bilinear) as vrt:
                if wgs84_bounds:
                    left, bottom, right, top = _transform_bounds("EPSG:4326", dst_crs, *wgs84_bounds)
                    window = vrt.window(left, bottom, right, top)
                    window = window.round_offsets().round_lengths()
                    window = _safe_intersection(window, Window(0, 0, vrt.width, vrt.height))
                    data = vrt.read(window=window)
                    transform = vrt.window_transform(window)
                    profile = vrt.profile.copy()
                    profile.update(driver="GTiff", height=data.shape[1], width=data.shape[2], transform=transform)
                    with rasterio.open(out_path, "w", **profile) as dst:
                        dst.write(data)
                else:
                    profile = vrt.profile.copy()
                    profile.update(driver="GTiff")
                    with rasterio.open(out_path, "w", **profile) as dst:
                        for _, window in vrt.block_windows(1):
                            dst.write(vrt.read(window=window), window=window)
            return

        # No reprojection needed — read/write directly against the source.
        if wgs84_bounds:
            left, bottom, right, top = _transform_bounds("EPSG:4326", src.crs, *wgs84_bounds)
            window = _window_from_bounds(left, bottom, right, top, transform=src.transform)
            window = window.round_offsets().round_lengths()
            window = _safe_intersection(window, Window(0, 0, src.width, src.height))
            data = src.read(window=window)
            transform = src.window_transform(window)
            profile = src.profile.copy()
            profile.update(height=data.shape[1], width=data.shape[2], transform=transform)
            with rasterio.open(out_path, "w", **profile) as dst:
                dst.write(data)
        else:
            profile = src.profile.copy()
            with rasterio.open(out_path, "w", **profile) as dst:
                for _, window in src.block_windows(1):
                    dst.write(src.read(window=window), window=window)