"""WandService -- the object your Flask app holds.

Owns the backend, the embedding cache, and the encode queue. One instance
per process; it is thread-safe.

The encode semaphore is the important piece of housekeeping: on CPU,
several workers clicking at once would otherwise each spawn a full-core
ONNX run and thrash. Serialising is strictly faster in wall-clock terms.
"""

from __future__ import annotations

import logging
import threading

import numpy as np

from .cache import EmbeddingCache, Timings, spec_key
from .config import DEFAULT_BASEMAPS, BasemapSpec, SAMConfig
from .geometry import (
    mask_to_features,
    mask_to_features_overlay_wgs84,
    pick_mask,
    touches_edge,
)
from .runtime import build_backend
from .tiles import (
    Supertile,
    fetch_basemap_supertile,
    lonlat_to_tile,
    read_geotiff_supertile,
)

log = logging.getLogger(__name__)


class WandDisabled(RuntimeError):
    pass


class WandService:
    def __init__(self, cfg: SAMConfig, basemaps: dict[str, BasemapSpec] | None = None):
        self.cfg = cfg
        self.basemaps = basemaps or DEFAULT_BASEMAPS
        self.timings = Timings()
        self.backend = None
        self.cache = None
        self._sem = None
        self._init_error: str | None = None
        self._lock = threading.Lock()

        if not cfg.enabled:
            log.debug("SAM wand: disabled by config")
            return

        try:
            self.backend = build_backend(cfg)
        except Exception as exc:
            # A missing checkpoint should degrade the wand, not take the whole
            # labelling app down with it.
            self._init_error = f"{type(exc).__name__}: {exc}"
            log.debug("SAM wand: failed to initialise (%s)", self._init_error)
            return

        rep = self.backend.report()
        self.cache = EmbeddingCache(cfg.cache_dir, cfg.cache_max_gb, cfg.embedding_dtype)
        workers = cfg.resolved_encode_workers(rep.on_cuda)
        self._sem = threading.Semaphore(workers)
        log.debug(
            "SAM wand: enabled (%s, %s, %s, %d encode worker(s))",
            rep.backend, rep.encoder, rep.resolved, workers,
        )

    def reconfigure(self, cfg: SAMConfig):
        self.__init__(cfg, self.basemaps)

    # -- introspection ----------------------------------------------------

    @property
    def available(self) -> bool:
        return self.backend is not None

    def status(self) -> dict:
        if not self.cfg.enabled:
            return {"enabled": False, "reason": "disabled in config"}
        if self.backend is None:
            return {"enabled": False, "reason": self._init_error}
        st = {"enabled": True}
        st.update(self.backend.report().as_dict())
        st["cache"] = self.cache.stats()
        st["encode_median_ms"] = self.timings.median_ms()
        st["denied_basemaps"] = list(self.cfg.basemap_denylist)
        st["wand_basemaps"] = [
            b for b in self.basemaps if b not in self.cfg.basemap_denylist
        ]
        return st

    # -- encoding ---------------------------------------------------------

    def _embedding_for(self, tile: Supertile) -> np.ndarray:
        key = spec_key(tile.spec)
        emb = self.cache.get(key)
        if emb is not None:
            return emb
        with self._sem:
            # Re-check: another thread may have finished the same tile while
            # we waited on the semaphore.
            emb = self.cache.get(key)
            if emb is not None:
                return emb
            t0 = Timings.now()
            emb = self.backend.encode(tile.rgb)
            self.timings.record(Timings.now() - t0)
        self.cache.put(key, emb)
        return emb

    # -- the interactive path ---------------------------------------------

    def predict(
        self,
        tile: Supertile,
        points_px: list[tuple[float, float]] | None,
        labels: list[int] | None,
        box_px: tuple[float, float, float, float] | None = None,
        mask_input: np.ndarray | None = None,
        image_meta: dict | None = None,
    ) -> dict:
        if not self.available:
            raise WandDisabled(self._init_error or "wand not available")

        emb = self._embedding_for(tile)
        masks, iou, low_res = self.backend.decode(
            emb,
            np.array(points_px, dtype=np.float32) if points_px else None,
            np.array(labels, dtype=np.float32) if labels else None,
            box_px,
            mask_input,
            (self.cfg.tile_px, self.cfg.tile_px),
        )
        mask, score = pick_mask(masks, iou)

        if image_meta is not None:
            features = mask_to_features_overlay_wgs84(
                mask, tile.meta, image_meta,
                self.cfg.simplify_px, self.cfg.min_area_px,
            )
        else:
            features = mask_to_features(
                mask, tile.transform, tile.crs,
                self.cfg.simplify_px, self.cfg.min_area_px,
            )
        return {
            "features": features,
            "score": round(score, 4),
            "clipped": touches_edge(mask, self.cfg.seam_margin_px),
            "meta": tile.meta,
        }

    # -- supertile construction -------------------------------------------

    def supertile_for_image(
        self, path: str, image_id: int, level: int,
        col_native: int, row_native: int,
        band_indices: tuple[int, int, int], stretch: tuple[float, float],
    ) -> Supertile:
        level = max(0, min(self.cfg.max_wand_level, level))
        return read_geotiff_supertile(
            self.cfg, path, image_id, level, col_native, row_native,
            band_indices, stretch,
        )

    def supertile_for_basemap(self, basemap_id: str, z: int,
                              lon: float, lat: float) -> Supertile:
        if basemap_id in self.cfg.basemap_denylist:
            raise PermissionError(
                f"wand is disabled on '{basemap_id}' (tile terms of service)"
            )
        spec = self.basemaps.get(basemap_id)
        if spec is None:
            raise KeyError(f"unknown basemap '{basemap_id}'")
        z = max(0, min(spec.max_zoom, z))
        return fetch_basemap_supertile(self.cfg, spec, z, lon, lat)

    # -- coordinate helpers -----------------------------------------------

    def lonlat_to_supertile_px(self, tile: Supertile,
                               lon: float, lat: float) -> tuple[float, float]:
        """WGS84 -> supertile pixel coordinates."""
        from rasterio.transform import rowcol
        from rasterio.warp import transform as warp_transform

        xs, ys = warp_transform("EPSG:4326", tile.crs, [lon], [lat])
        row, col = rowcol(tile.transform, xs[0], ys[0], op=float)
        return float(col), float(row)

    def basemap_block_of(self, basemap_id: str, z: int,
                         lon: float, lat: float) -> tuple[int, int]:
        spec = self.basemaps[basemap_id]
        z = max(0, min(spec.max_zoom, z))
        tx, ty = lonlat_to_tile(lon, lat, z)
        b = self.cfg.basemap_block
        return (tx // b) * b, (ty // b) * b

    def clear_cache(self) -> int:
        if self.cache is None:
            return 0
        return self.cache.clear()
