"""Configuration for the magic wand (SAM) feature.

Everything is a dataclass field; there are no CLI flags. Instantiate one
SAMConfig in your app config module and pass it to WandService.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class SAMConfig:
    # --- feature gate -----------------------------------------------------
    enabled: bool = True
    """If False, no model is loaded, no weights are downloaded, and the
    blueprint reports enabled=false so the UI hides the wand button."""

    # --- model / runtime --------------------------------------------------
    backend: str = "auto"
    """auto | onnx | torch.  auto -> torch when a GPU is usable, else onnx."""

    encoder: str = "auto"
    """auto | mobile_sam | vit_b | vit_l | vit_h.
    auto -> vit_h on a GPU, mobile_sam on CPU."""

    device: str = "auto"
    """auto | cpu | cuda | cuda:N.

    'cuda' covers AMD too: a ROCm build of torch exposes its GPUs through the
    torch.cuda API and the same cuda:N strings. There is no separate 'rocm'
    spelling to configure."""

    strict_device: bool = False
    """If True, raise at startup when a GPU device was requested but the
    runtime silently fell back to CPU. Recommended on the DGX."""

    model_dir: Path = Path("models/sam")
    """Where checkpoints / .onnx files live. Not created automatically."""

    intra_op_threads: int = 0
    """ONNX Runtime intra-op threads. 0 = let ORT decide. Cap this on a
    shared box so one wand click cannot eat every core."""

    # --- embedding cache --------------------------------------------------
    cache_dir: Path = Path("cache/embeddings")
    cache_max_gb: float = 5.0
    embedding_dtype: str = "float16"
    """float16 halves the on-disk size (2 MB vs 4 MB per supertile) at no
    measurable quality cost. float32 if you want bit-exact reproducibility."""

    # --- tiling -----------------------------------------------------------
    tile_px: int = 1024
    """SAM's native input size. Do not change unless you re-export the model."""

    basemap_block: int = 4
    """4 x 4 block of 256 px basemap tiles == 1024 px supertile."""

    max_wand_level: int = 4
    """Max decimation level for uploaded imagery. Level L covers
    tile_px * 2**L native pixels."""

    stretch_quantum: float = 0.5
    """Percentile rounding for cache keys, in percent. Prevents a continuous
    contrast slider from generating unbounded cache entries."""

    # --- geometry ---------------------------------------------------------
    simplify_px: float = 1.5
    """Douglas-Peucker tolerance in supertile pixels. 1.5 keeps the polygon
    draggable; drop to 0.5 if you ship accept-or-discard instead."""

    min_area_px: int = 32
    """Discard mask components smaller than this (specks)."""

    seam_margin_px: int = 2
    """A mask touching within this many px of the supertile edge is reported
    as clipped, so the client can offer a recentred retry."""

    # --- basemap policy ---------------------------------------------------
    basemap_denylist: tuple[str, ...] = ("google_satellite", "google_hybrid")
    """Basemap ids where the wand is refused. Server-side fetching of tiles
    to feed a model is a bigger ToS stretch than browser display; keep the
    unofficial Google endpoints out of it."""

    tile_fetch_timeout: float = 10.0
    tile_fetch_workers: int = 8
    user_agent: str = "PermafrostLabel/wand"

    # --- concurrency ------------------------------------------------------
    encode_workers: int = 0
    """0 = derive from device: 1 on CPU (serialise, don't thrash cores),
    2 on a GPU (keep the device fed)."""

    def resolved_encode_workers(self, on_gpu: bool) -> int:
        if self.encode_workers > 0:
            return self.encode_workers
        return 2 if on_gpu else 1


# Basemap registry used by the free-labelling wand. Mirror whatever your
# existing catalogue holds; only entries present here are wand-eligible.
# ADAPT: point these at your own catalogue rather than duplicating it.
@dataclass
class BasemapSpec:
    id: str
    url_template: str
    """Slippy template with {z}/{x}/{y} and optional {s} subdomain."""
    subdomains: tuple[str, ...] = ()
    max_zoom: int = 19
    attribution: str = ""


DEFAULT_BASEMAPS: dict[str, BasemapSpec] = {
    "esri_world_imagery": BasemapSpec(
        id="esri_world_imagery",
        url_template=(
            "https://server.arcgisonline.com/ArcGIS/rest/services/"
            "World_Imagery/MapServer/tile/{z}/{y}/{x}"
        ),
        max_zoom=19,
        attribution="Esri, Maxar, Earthstar Geographics",
    ),
    "sentinel2_cloudless": BasemapSpec(
        id="sentinel2_cloudless",
        url_template=(
            "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2020_3857/"
            "default/g/{z}/{y}/{x}.jpg"
        ),
        max_zoom=14,
        attribution="Sentinel-2 cloudless by EOX",
    ),
}
