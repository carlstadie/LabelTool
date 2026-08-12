#!/usr/bin/env python
from __future__ import annotations

import argparse
import os
import shutil
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

MODELS = {
    "mobile_sam": {
        "filename": "mobile_sam.pt",
        "url": (
            "https://raw.githubusercontent.com/ChaoningZhang/MobileSAM/"
            "master/weights/mobile_sam.pt"
        ),
        "min_bytes": 30 * 1024 * 1024,          # ~39 MB
        "magic": b"PK",
        "note": "MobileSAM — default. Fast on CPU, the one the laptop uses.",
        "default": True,
    },
    "vit_b": {
        "filename": "sam_vit_b_01ec64.pth",
        "url": "https://dl.fbaipublicfiles.com/segment_anything/sam_vit_b_01ec64.pth",
        "min_bytes": 300 * 1024 * 1024,         # ~375 MB
        "magic": b"PK",
        "note": "SAM ViT-B — middle ground. Needs a GPU to feel responsive.",
        "default": False,
    },
    "vit_h": {
        "filename": "sam_vit_h_4b8939.pth",
        "url": "https://dl.fbaipublicfiles.com/segment_anything/sam_vit_h_4b8939.pth",
        "min_bytes": 2_000 * 1024 * 1024,       # ~2.4 GB
        "magic": b"PK",
        "note": "SAM ViT-H — best quality, GPU only. What `auto` picks on the DGX.",
        "default": False,
    },
}

DEFAULT_DEST = Path("models") / "sam"


# ── Helpers ──────────────────────────────────────────────────────────────────

def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def looks_valid(path: Path, spec: dict) -> bool:
    """Cheap integrity check: big enough, and starts with the right magic."""
    try:
        if path.stat().st_size < spec["min_bytes"]:
            return False
        with path.open("rb") as fh:
            return fh.read(len(spec["magic"])) == spec["magic"]
    except OSError:
        return False


def progress(done: int, total: int, started: float) -> None:
    if not sys.stderr.isatty():
        return
    elapsed = max(time.time() - started, 1e-6)
    rate = done / elapsed
    if total > 0:
        pct = done / total
        bar = "#" * int(pct * 28)
        sys.stderr.write(
            f"\r    [{bar:<28}] {pct:5.1%}  {human(done)}/{human(total)}"
            f"  {human(rate)}/s "
        )
    else:
        sys.stderr.write(f"\r    {human(done)} downloaded  {human(rate)}/s ")
    sys.stderr.flush()


def download(url: str, target: Path, spec: dict, timeout: int = 60) -> None:
    """Download to `<target>.part`, verify, then rename into place."""
    part = target.with_suffix(target.suffix + ".part")
    part.parent.mkdir(parents=True, exist_ok=True)
    if part.exists():
        part.unlink()

    req = urllib.request.Request(url, headers={"User-Agent": "PermafrostLabel/fetch_models"})
    started = time.time()

    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        done = 0
        with part.open("wb") as out:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                out.write(chunk)
                done += len(chunk)
                progress(done, total, started)

    if sys.stderr.isatty():
        sys.stderr.write("\n")

    if not looks_valid(part, spec):
        size = part.stat().st_size if part.exists() else 0
        part.unlink(missing_ok=True)
        raise RuntimeError(
            f"downloaded file failed the integrity check "
            f"(got {human(size)}, expected at least {human(spec['min_bytes'])} "
            f"and a checkpoint header) — the URL may be redirecting to an error page"
        )

    part.replace(target)


def fetch_one(key: str, dest: Path, force: bool) -> bool:
    """Return True on success (including 'already there'), False on failure."""
    spec = MODELS[key]
    target = dest / spec["filename"]

    if target.exists() and not force:
        if looks_valid(target, spec):
            print(f"  ok      {spec['filename']:<28} already present "
                  f"({human(target.stat().st_size)})")
            return True
        print(f"  stale   {spec['filename']:<28} present but invalid — re-downloading")

    print(f"  fetch   {spec['filename']:<28} {spec['note']}")
    try:
        download(spec["url"], target, spec)
    except (urllib.error.URLError, urllib.error.HTTPError, OSError, RuntimeError) as exc:
        print(f"  FAILED  {spec['filename']:<28} {exc}")
        return False

    print(f"  done    {spec['filename']:<28} {human(target.stat().st_size)}")
    return True


# ── Entry point ──────────────────────────────────────────────────────────────

def main() -> int:
    ap = argparse.ArgumentParser(
        description="Download PermafrostLabel segmentation checkpoints.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument(
        "--model", "-m", default="default",
        help="'default' (mobile_sam), 'all', or a comma-separated list: "
             + ", ".join(MODELS),
    )
    ap.add_argument("--dest", "-d", type=Path, default=DEFAULT_DEST,
                    help=f"target directory (default: {DEFAULT_DEST})")
    ap.add_argument("--force", "-f", action="store_true",
                    help="re-download even if a valid file is present")
    ap.add_argument("--strict", action="store_true",
                    help="exit non-zero if any download fails")
    ap.add_argument("--list", "-l", action="store_true",
                    help="list known checkpoints and exit")
    args = ap.parse_args()

    dest = args.dest
    if args.list:
        print(f"Checkpoint directory: {dest.resolve()}\n")
        for key, spec in MODELS.items():
            path = dest / spec["filename"]
            state = "present" if path.exists() and looks_valid(path, spec) else "missing"
            tag = " (default)" if spec["default"] else ""
            print(f"  {key:<12} {state:<8} {spec['filename']}{tag}")
            print(f"  {'':<12} {spec['note']}")
        return 0

    if args.model == "all":
        keys = list(MODELS)
    elif args.model == "default":
        keys = [k for k, v in MODELS.items() if v["default"]]
    else:
        keys = [k.strip() for k in args.model.split(",") if k.strip()]
        unknown = [k for k in keys if k not in MODELS]
        if unknown:
            print(f"Unknown model(s): {', '.join(unknown)}", file=sys.stderr)
            print(f"Known: {', '.join(MODELS)}", file=sys.stderr)
            return 2

    dest.mkdir(parents=True, exist_ok=True)
    print(f"Segmentation checkpoints → {dest.resolve()}")

    failures = [k for k in keys if not fetch_one(k, dest, args.force)]

    if failures:
        usable = any(
            (dest / spec["filename"]).exists() and looks_valid(dest / spec["filename"], spec)
            for spec in MODELS.values()
        )
        print()
        if usable:
            print("  Some checkpoints are missing, but a usable one is present — "
                  "the wand still works.")
        else:
            print("  The magic wand will be unavailable; everything else works normally.")
        print("  Retry with:  pixi run fetch-models")
        print("  Or download by hand:")
        for k in failures:
            print(f"    {MODELS[k]['url']}")
            print(f"    → {dest / MODELS[k]['filename']}")
        if args.strict:
            return 1

    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)