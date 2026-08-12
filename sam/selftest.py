"""Local smoke test: python -m sam.selftest

Verifies that the session builds, times a real encode, and round-trips a
mask through the vectoriser. Run this on each machine you deploy to -- the
encode timing it prints is the number that decides whether the wand feels
instant or sluggish there.
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
from pathlib import Path

import numpy as np

from .config import SAMConfig
from .service import WandService
from .tiles import Supertile


def synthetic_tile(cfg: SAMConfig) -> Supertile:
    """A 1024 px scene with a bright blob on a dark background, georeferenced
    to a plausible UTM zone. High contrast on purpose: if SAM cannot segment
    this, the install is broken rather than the imagery being hard."""
    from affine import Affine
    from rasterio.crs import CRS

    n = cfg.tile_px
    rgb = np.full((n, n, 3), 30, dtype=np.uint8)
    yy, xx = np.mgrid[0:n, 0:n]
    blob = ((xx - 512) ** 2 / 180 ** 2 + (yy - 512) ** 2 / 90 ** 2) < 1
    rgb[blob] = (230, 210, 180)
    rgb = rgb + np.random.randint(-8, 8, rgb.shape).astype(np.int16)
    rgb = np.clip(rgb, 0, 255).astype(np.uint8)

    transform = Affine(0.05, 0, 500000.0, 0, -0.05, 7200000.0)
    return Supertile(rgb, transform, CRS.from_epsg(32603),
                     {"source": "selftest", "v": 1}, {"level": 0})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", default="models/sam")
    ap.add_argument("--device", default="auto")
    ap.add_argument("--backend", default="auto")
    ap.add_argument("--encoder", default="auto")
    ap.add_argument("--repeats", type=int, default=3)
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    cfg = SAMConfig(
        model_dir=Path(args.model_dir),
        device=args.device,
        backend=args.backend,
        encoder=args.encoder,
        cache_dir=Path("cache/selftest"),
    )
    wand = WandService(cfg)

    status = wand.status()
    print("\n--- status ---")
    for k, v in status.items():
        print(f"  {k}: {v}")
    if not wand.available:
        print("\nFAIL: wand did not initialise.")
        return 1

    tile = synthetic_tile(cfg)

    print("\n--- encode ---")
    for i in range(args.repeats):
        wand.cache.clear()
        t0 = time.perf_counter()
        wand._embedding_for(tile)
        print(f"  cold encode {i + 1}: {(time.perf_counter() - t0) * 1000:.0f} ms")

    t0 = time.perf_counter()
    wand._embedding_for(tile)
    print(f"  warm (cache hit): {(time.perf_counter() - t0) * 1000:.1f} ms")

    print("\n--- decode + vectorise ---")
    t0 = time.perf_counter()
    result = wand.predict(tile, [(512.0, 512.0)], [1])
    dt = (time.perf_counter() - t0) * 1000
    feats = result["features"]
    print(f"  click -> polygon: {dt:.0f} ms")
    print(f"  score: {result['score']}  clipped: {result['clipped']}")
    print(f"  features: {len(feats)}")
    for f in feats:
        print(f"    vertices={f['n_vertices']}  area_m2={f['area_m2']}")

    if not feats:
        print("\nFAIL: no polygon produced from a high-contrast blob.")
        return 1

    area = feats[0]["area_m2"]
    expected = np.pi * (180 * 0.05) * (90 * 0.05)
    ratio = area / expected if expected else 0
    print(f"\n  area ratio vs ground truth ellipse: {ratio:.2f} (want ~0.9-1.1)")

    print("\n--- box prompt ---")
    result = wand.predict(tile, None, None, box_px=(300.0, 400.0, 720.0, 620.0))
    print(f"  features: {len(result['features'])}  score: {result['score']}")

    print("\nOK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
