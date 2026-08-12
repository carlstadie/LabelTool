"""Disk-backed LRU cache for SAM image embeddings.

One embedding is 256x64x64 = 4 MB float32, 2 MB float16. A single supertile
serves every click a worker makes inside it, so the hit rate is high and the
cache pays for itself immediately -- but it will grow without a cap, hence
the LRU sweep.

Deliberately not in SQLite: these are opaque binary blobs that never need a
transaction, and keeping them out means the labels DB stays small enough to
copy around.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)


def spec_key(spec: dict) -> str:
    """Stable hash of a supertile spec.

    The spec must contain everything that changes the pixels: source, image
    id, level, offsets, band mapping, stretch. Two workers looking at the
    same place with the same rendering share one embedding.
    """
    blob = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha1(blob.encode()).hexdigest()


class EmbeddingCache:
    def __init__(self, cache_dir: Path, max_gb: float, dtype: str = "float16"):
        self.dir = Path(cache_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.max_bytes = int(max_gb * 1024 ** 3)
        self.dtype = np.float16 if dtype == "float16" else np.float32
        self._lock = threading.Lock()
        self._hits = 0
        self._misses = 0

    def _path(self, key: str) -> Path:
        return self.dir / f"{key}.npy"

    def get(self, key: str) -> np.ndarray | None:
        p = self._path(key)
        try:
            arr = np.load(p)
        except (FileNotFoundError, ValueError, OSError):
            with self._lock:
                self._misses += 1
            return None
        # Touch for LRU. Failure here is harmless -- worst case the entry
        # gets evicted earlier than it deserves.
        try:
            os.utime(p, None)
        except OSError:
            pass
        with self._lock:
            self._hits += 1
        return arr.astype(np.float32)

    def put(self, key: str, embedding: np.ndarray) -> None:
            p = self._path(key)
            tmp = p.with_name(p.name + ".tmp")
            try:
                with open(tmp, "wb") as fh:
                    np.save(fh, embedding.astype(self.dtype))
                os.replace(tmp, p)  # atomic: concurrent readers never see a partial file
            except OSError as exc:
                log.warning("SAM cache: could not write %s (%s)", p, exc)
                tmp.unlink(missing_ok=True)
                return
            self.sweep()
            
    def sweep(self) -> None:
        """Evict least-recently-used entries until under the cap."""
        with self._lock:
            entries = []
            total = 0
            for p in self.dir.glob("*.npy"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                entries.append((st.st_atime, st.st_size, p))
                total += st.st_size
            if total <= self.max_bytes:
                return
            entries.sort()  # oldest atime first
            for _, size, p in entries:
                if total <= self.max_bytes:
                    break
                try:
                    p.unlink()
                    total -= size
                except OSError:
                    pass
            log.info("SAM cache: swept to %.1f GB", total / 1024 ** 3)

    def clear(self) -> int:
        n = 0
        with self._lock:
            for p in self.dir.glob("*.npy"):
                try:
                    p.unlink()
                    n += 1
                except OSError:
                    pass
            self._hits = self._misses = 0
        return n

    def stats(self) -> dict:
        total = 0
        count = 0
        for p in self.dir.glob("*.npy"):
            try:
                total += p.stat().st_size
                count += 1
            except OSError:
                pass
        with self._lock:
            hits, misses = self._hits, self._misses
        looked_up = hits + misses
        return {
            "entries": count,
            "bytes": total,
            "gb": round(total / 1024 ** 3, 2),
            "max_gb": round(self.max_bytes / 1024 ** 3, 2),
            "hits": hits,
            "misses": misses,
            "hit_rate": round(hits / looked_up, 3) if looked_up else None,
        }


class Timings:
    """Rolling median of encode times, for the admin panel."""

    def __init__(self, window: int = 50):
        self.window = window
        self._samples: list[float] = []
        self._lock = threading.Lock()

    def record(self, seconds: float) -> None:
        with self._lock:
            self._samples.append(seconds)
            if len(self._samples) > self.window:
                self._samples.pop(0)

    def median_ms(self) -> float | None:
        with self._lock:
            if not self._samples:
                return None
            return round(float(np.median(self._samples)) * 1000, 1)

    @staticmethod
    def now() -> float:
        return time.perf_counter()
