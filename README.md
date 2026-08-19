# RESPONSELabel

A small web app for colaborative labelling on remote sensing imagery.

One person runs it on a laptop or a lab machine, everyone else opens a link in their
browser and **nothing needs to be installed on the labellers' computers**. Upload
GeoTIFFs, define the classes you want marked, let people draw, export proper GIS files
at the end. Built for the Permafrost Remote Sensing section at the Alfred Wegener
Institute.

- **Two portals**: an admin side for project setup and export, a worker side for labelling.
- **Six drawing tools**: point, rectangle, polygon, freehand stream, delete, and a
  SAM-powered magic wand that outlines objects from a single click.
- **Free labelling**: annotate directly on ESRI / Google / Bing / OSM basemaps with no
  upload at all, optionally against a coverage grid.
- **Exports**: GeoPackage, GeoJSON, GeoParquet, Shapefile or CSV, for labels or image
  footprints, all in WGS 84.
- **Local and self-contained**: Flask plus SQLite in one folder. No cloud account, no
  data leaving your network.

## Install

Requires [pixi](https://pixi.sh). It reads `pixi.toml`, pulls exactly the right versions
of Python, GDAL, rasterio and everything else into a local folder, and leaves the rest of
your system alone.

```bash
# 1. install pixi, once per machine
curl -fsSL https://pixi.sh/install.sh | bash      # Windows: iwr -useb https://pixi.sh/install.ps1 | iex

# 2. get the code and build the environment
git clone https://github.com/carlstadie/LabelTool.git LabelTool
cd LabelTool
pixi install

# 3. run it
pixi run start
```

That's it. `start` also downloads the MobileSAM checkpoint (~39 MB) on first launch. If
that download fails, the app still starts — it just hides the magic wand button.

| Portal | URL |
| --- | --- |
| Admin | <http://localhost:5000/admin> |
| Worker | <http://localhost:5000/worker> |
| **Documentation** | <http://localhost:5000/help> |

The terminal prints the LAN address to hand out to other people — send them that, not
`localhost`. Leave that window open; it *is* the server.

### AMD GPUs (ROCm)

The default environment runs the magic wand on the CPU, which is usable but makes the first
click on each area take about a second. On Linux with an AMD card, build the `rocm`
environment instead — it swaps in AMD's build of PyTorch (~3 GB):

```bash
pixi install -e rocm
pixi run -e rocm rocm-info    # should print cuda.is_available True and your card's name
pixi run -e rocm selftest     # times a real wand round trip on the GPU
pixi run -e rocm start
```

Every other command works the same way with `-e rocm` in front of it. Notes:

- Needs the `amdgpu` kernel driver loaded and read access to `/dev/kfd` and
  `/dev/dri/renderD*` — usually membership of the `video` and `render` groups. A
  system-wide ROCm install is *not* required; the wheels bring their own.
- `cuda.is_available True` is the correct output on AMD. A ROCm build of PyTorch keeps the
  `torch.cuda` API and `cuda:0` device names, so that is not a sign it picked the wrong card.
- **The first click is slow, then it isn't.** ROCm compiles and tunes its kernels on first
  use, so the very first encode after installing can take ten seconds or more. It caches the
  result under `~/.cache/miopen` and settles after a run or two. Running `selftest` once
  before handing the tool to labellers gets that out of the way.
- If `rocm-info` reports `cuda.is_available False`, check `rocminfo` sees the card at all, and
  compare its `gfx` name against the architecture list `rocm-info` prints. If your card isn't
  in that list, point ROCm at the nearest supported target, e.g.
  `HSA_OVERRIDE_GFX_VERSION=11.0.0 pixi run -e rocm start`. Confirm with `selftest` under the
  same variable — an area ratio near 1.0 means the override is sound.
- If anything about the GPU misbehaves, set **Use GPU** to *No* in `/admin/config`; the wand
  falls back to the CPU and keeps working.

Measured on a Radeon 890M (gfx1150) laptop: ~145 ms per encode against ~610 ms on the CPU of
the same machine, with identical mask geometry.

NVIDIA machines need no separate environment — install a CUDA build of PyTorch into the
default one and the wand picks it up.

## Documentation

**Everything else is in the app: <http://localhost:5000/help>**

It covers configuration, the admin workflow (groups, uploads, classes and examples, the
free-label grid), the worker workflow (drawing tools, class assignment, close vs.
complete), keyboard shortcuts, export formats, the label schema and troubleshooting.
There's a role switcher at the top so you can hide the half that isn't yours.

## Common commands

```
pixi run start          # development server, fine for a handful of labellers
pixi run serve-prod     # gunicorn, for a workshop or a busy campaign (Linux)
pixi run list-models    # which SAM checkpoints are present
pixi run selftest       # end-to-end magic wand check with timings
pixi run backup         # timestamped copy of the label database
pixi task list          # everything else

pixi run -e rocm start  # any of the above, on an AMD GPU (Linux) — see Install
pixi run -e rocm rocm-info   # what PyTorch sees of your AMD card
```

## Notes

- **Windows:** don't run it from a network share. Native libraries won't load over SMB
  and you'll get a cryptic numpy DLL error. Put the project on a local drive.
- **macOS:** the manifest lists `win-64` and `linux-64` only. Add your platform with
  `pixi project platform add osx-arm64` — untested.
- **Backups:** `labeller.db` is the campaign. `pixi run backup` takes five seconds and is
  safe to run while the server is live.
- **Security:** no per-user authentication and no HTTPS. This is a trusted-LAN tool —
  don't port-forward it. Change `admin_token` before anyone else joins.

## Stack

Flask · SQLite (WAL) · rasterio · GeoPandas · Leaflet · MobileSAM
