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
git clone [<repository-url> ](https://github.com/carlstadie/LabelTool.git) LabelTool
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
