"""
app.py – AWI PermafrostLabel · Main Flask Application
Run:  python app.py
Admin:  http://localhost:5000/admin
Worker: http://localhost:5000/worker
"""
import os
import io
import json
import uuid
import base64
import math
import tempfile
import traceback
import socket
import warnings
from pathlib import Path
from datetime import datetime

from PIL import Image
from flask import (Flask, render_template, request, jsonify, redirect,
                   url_for, session, send_file, abort, flash)
from werkzeug.serving import is_running_from_reloader

import database as db
import image_utils as iu
import export_utils as eu
import geo_utils as gu
import torchgeo_export as tge


def _configure_warning_filters():
    """Silence known third-party startup warnings that don't affect runtime."""
    warnings.filterwarnings(
        "ignore",
        message=r"Importing from timm\.models\.layers is deprecated, please import via timm\.layers",
        category=FutureWarning,
    )
    warnings.filterwarnings(
        "ignore",
        message=r"Importing from timm\.models\.registry is deprecated, please import via timm\.models",
        category=FutureWarning,
    )
    warnings.filterwarnings(
        "ignore",
        message=r"Overwriting tiny_vit_.* in registry with mobile_sam\.modeling\.tiny_vit_sam\..*",
        category=UserWarning,
    )


_configure_warning_filters()

from sam import SAMConfig, WandService
from sam_routes import make_wand_blueprint

try:
    import geopandas as gpd
except ImportError:
    gpd = None

#===================== APP SETUP ===================

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "awi-pfl-secret-change-in-production")
# Allow arbitrarily large GeoTIFF uploads (set in env to override, e.g. "2147483648" = 2 GB)
app.config["MAX_CONTENT_LENGTH"] = int(os.environ.get("MAX_UPLOAD_BYTES", 2 * 1024 ** 3))

BASE_DIR    = Path(__file__).resolve().parent
UPLOAD_DIR  = BASE_DIR / "uploads"
PREVIEW_DIR = BASE_DIR / "previews"
EXPORT_DIR  = BASE_DIR / "exports"
EXAMPLE_DIR = BASE_DIR / "class_examples"
for d in (UPLOAD_DIR, PREVIEW_DIR, EXPORT_DIR, EXAMPLE_DIR):
    d.mkdir(exist_ok=True)

# Initialise DB on startup
with app.app_context():
    db.init_db()


def _default_rgb_bands(img):
    band_count = max(int(img.get("band_count") or 0), 1)
    green = 2 if band_count > 1 else 1
    blue = 3 if band_count > 2 else 1
    return (1, green, blue)


def _native_zoom_for_image(img):
    width = max(int(img.get("width") or 0), 1)
    height = max(int(img.get("height") or 0), 1)
    west = float(img.get("wgs84_west") or 0.0)
    east = float(img.get("wgs84_east") or 0.0)
    south = max(float(img.get("wgs84_south") or 0.0), -85.05112878)
    north = min(float(img.get("wgs84_north") or 0.0), 85.05112878)
    if east == west or north == south:
        return 0
    merc_x = lambda lon: math.radians(lon) * 6378137.0
    merc_y = lambda lat: 6378137.0 * math.log(math.tan(math.pi / 4 + math.radians(lat) / 2))
    mpp_x = abs(merc_x(east) - merc_x(west)) / width
    mpp_y = abs(merc_y(north) - merc_y(south)) / height
    center_lat = max(min((south + north) / 2, 85.05112878), -85.05112878)
    world_mpp = 156543.03392804097 * max(math.cos(math.radians(center_lat)), 1e-6)
    return max(0, int(round(math.log2(world_mpp / max(mpp_x, mpp_y, 1e-9)))))


def resolve_image(image_id: int) -> dict | None:
    """Return the source path and render settings for an uploaded image."""
    img = db.get_image(image_id)
    if not img or not img.get("filepath") or img["filepath"] == "free_label":
        return None
    return {
        "path": str(Path(img["filepath"]).resolve()),
        "bands": _default_rgb_bands(img),
        "stretch": (2.0, 98.0),
        "native_zoom": _native_zoom_for_image(img),
        "width": int(img.get("width") or 0),
        "height": int(img.get("height") or 0),
        "wgs84_west": float(img.get("wgs84_west") or 0.0),
        "wgs84_south": float(img.get("wgs84_south") or 0.0),
        "wgs84_east": float(img.get("wgs84_east") or 0.0),
        "wgs84_north": float(img.get("wgs84_north") or 0.0),
    }


def _sam_config_from_settings(settings):
    use_gpu = _cfg_bool(settings.get("sam_use_gpu"), True)
    gpu_index = max(0, _cfg_int(settings.get("sam_gpu_index"), 0))
    return SAMConfig(
        enabled=app.config.get("SAM_ENABLED", True),
        model_dir=Path(app.config.get("SAM_MODEL_DIR", "models/sam")),
        cache_dir=Path(app.config.get("SAM_CACHE_DIR", "cache/embeddings")),
        cache_max_gb=max(0.1, _cfg_float(settings.get("sam_cache_max_gb"), 5.0)),
        device=f"cuda:{gpu_index}" if use_gpu else "cpu",
        backend="torch",
        encoder="mobile_sam",
    )
# helpers

def cfg():
    return db.get_config()


def _cfg_bool(value, default=False):
    if value is None or value == "":
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def _cfg_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _cfg_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


sam_cfg = _sam_config_from_settings(cfg())
wand = WandService(sam_cfg)
app.register_blueprint(make_wand_blueprint(wand, resolve_image))
sam_status = wand.status()
app.logger.info("SAM wand   -> %s", sam_status.get("resolved_device", "disabled"))





def get_lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def print_startup_banner():
    lan_ip = get_lan_ip()
    sam_enabled = bool(sam_status.get("enabled"))
    if sam_enabled:
        vendor = sam_status.get("gpu_vendor")
        vendor_tag = f" [{vendor.upper()}]" if vendor else ""
        sam_summary = f"{sam_status.get('resolved_device', 'disabled')}{vendor_tag}"
    else:
        sam_summary = "unavailable"
    lines = [
        "",
        "═" * 60,
        "  AWI PermafrostLabel",
        "  Admin  → http://localhost:5000/admin",
        "  Worker → http://localhost:5000/worker",
        f"  Share  → http://{lan_ip}:5000/admin",
        f"  Share  → http://{lan_ip}:5000/worker",
        f"  SAM    → {sam_summary}",
    ]
    if sam_status.get("note"):
        lines.append(f"  Note   → {sam_status['note']}")
    elif sam_status.get("reason"):
        lines.append(f"  Note   → {sam_status['reason']}")
    lines.extend([
        "  Multi-user: threaded=True (up to ~8 concurrent workers)",
        "  Production: gunicorn -w 4 --bind 0.0.0.0:5000 app:app",
        "═" * 60,
        "",
    ])
    print("\n".join(lines), flush=True)


def require_admin():
    if not session.get("is_admin"):
        return redirect(url_for("admin_login"))
    return None


def require_worker():
    if not session.get("worker_name"):
        return redirect(url_for("worker_login"))
    return None


def _parse_bands(value):
    if isinstance(value, (list, tuple)):
        vals = [int(v) for v in value[:3]]
        return tuple(vals) if vals else (1, 2, 3)
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",") if p.strip()]
        vals = [int(v) for v in parts[:3]]
        return tuple(vals) if vals else (1, 2, 3)
    return (1, 2, 3)


def _serialize_class_example(row):
    if not row:
        return None
    item = dict(row)
    item["image_url"] = url_for("api_class_example_file", example_id=item["id"])
    item["source_type"] = item.get("source_type") or "image"
    try:
        item["bands"] = json.loads(item.get("bands") or "[1,2,3]")
    except Exception:
        item["bands"] = [1, 2, 3]
    return item


def _save_class_example_bytes(class_id, image_bytes):
    out_path = EXAMPLE_DIR / f"class_{class_id}_{uuid.uuid4().hex}.png"
    Path(out_path).write_bytes(image_bytes)
    return str(out_path)


def _save_class_example_crop(class_id, image_id, crop, bands):
    img = db.get_image(image_id)
    if not img or not img.get("filepath") or img["filepath"] == "free_label":
        raise ValueError("A valid uploaded image is required")

    max_px = int(db.get_config().get("max_preview_px", 3000))
    png_bytes = iu.render_preview(img["filepath"], bands=bands, max_px=max_px)

    with Image.open(io.BytesIO(png_bytes)) as preview_img:
        preview_img = preview_img.convert("RGB")
        width, height = preview_img.size

        x = int(crop.get("x", 0))
        y = int(crop.get("y", 0))
        size = int(crop.get("size", 0))

        if size < 16:
            raise ValueError("Selection is too small")
        if x < 0 or y < 0 or x + size > width or y + size > height:
            raise ValueError("Selection is outside the preview")

        excerpt = preview_img.crop((x, y, x + size, y + size))
        resample = getattr(Image, "Resampling", Image).LANCZOS
        excerpt = excerpt.resize((256, 256), resample)

        out_path = EXAMPLE_DIR / f"class_{class_id}_{uuid.uuid4().hex}.png"
        excerpt.save(out_path, format="PNG")
        return str(out_path)


def _load_uploaded_vector(upload):
    """
    read path and return gdf for grid file upload (guided free label)

    Args:
        - upload: Path 

    returns:
        - gdf: GeoDataFrame of grid
        - crs: CRS of uploaded grid
    """
    
    if gpd is None:
        raise RuntimeError("geopandas is required for free-label grid uploads")
    if not upload or not upload.filename:
        raise ValueError("Grid file is required")

    suffix = Path(upload.filename).suffix or ".dat"
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tmp:
            upload.save(tmp.name)
            tmp_path = tmp.name
        gdf = gpd.read_file(tmp_path)
    finally:
        if tmp_path:
            Path(tmp_path).unlink(missing_ok=True)

    if gdf is None or gdf.empty:
        raise ValueError("Uploaded grid layer is empty")

    gdf = gdf[gdf.geometry.notnull()].copy()
    if gdf.empty:
        raise ValueError("Uploaded grid layer does not contain geometries")

    geom_types = {str(gt) for gt in gdf.geom_type.dropna().unique().tolist()}
    invalid = sorted(gt for gt in geom_types if gt not in {"Polygon", "MultiPolygon"})
    if invalid:
        raise ValueError(f"Grid layer must contain polygons only, found: {', '.join(invalid)}")

    if gdf.crs is None:
        gdf = gdf.set_crs("EPSG:4326")
        source_crs = "EPSG:4326"
    else:
        source_crs = str(gdf.crs)

    return gdf, source_crs


def _grid_columns_from_gdf(gdf):
    return [str(col) for col in gdf.columns if col != gdf.geometry.name]


def _build_free_grid_cells(gdf, id_column=None):
    gdf_wgs84 = gdf.to_crs("EPSG:4326")
    cells = []
    used_labels = set()

    for idx, row in gdf_wgs84.reset_index(drop=True).iterrows():
        geom = row.geometry
        if geom is None or geom.is_empty:
            continue

        if id_column:
            raw_label = row.get(id_column)
            label = str(raw_label).strip() if raw_label is not None else ""
        else:
            label = ""
        if not label:
            label = f"Cell {idx + 1:04d}"

        unique_label = label
        suffix = 2
        while unique_label in used_labels:
            unique_label = f"{label} ({suffix})"
            suffix += 1
        used_labels.add(unique_label)

        cells.append({
            "cell_key": uuid.uuid4().hex,
            "cell_label": unique_label,
            "geojson": json.dumps(geom.__geo_interface__),
        })

    if not cells:
        raise ValueError("Uploaded grid layer does not contain usable polygon features")
    return cells



# ── Root ──────────────────────────────────────────────────────────────────────

@app.route("/")
def root():
    return render_template("home.html", cfg=cfg())


# ═══════════════════════════════════════════════════════════════════════════════
#  ADMIN
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/admin/login", methods=["GET", "POST"])
def admin_login():
    if request.method == "POST":
        token = request.form.get("token", "")
        if token == cfg().get("admin_token", "roffltrollisttoll"):
            session["is_admin"] = True
            return redirect(url_for("admin_dashboard"))
        flash("Invalid admin token", "error")
    return render_template("admin_login.html", cfg=cfg())


@app.route("/admin/logout")
def admin_logout():
    session.pop("is_admin", None)
    return redirect(url_for("admin_login"))


@app.route("/admin")
@app.route("/admin/dashboard")
def admin_dashboard():
    redir = require_admin()
    if redir: return redir
    stats = db.get_stats()
    groups = db.get_groups()
    return render_template("admin_dashboard.html", cfg=cfg(),
                           stats=stats, groups=groups)


# ── Groups ────────────────────────────────────────────────────────────────────

@app.route("/admin/groups", methods=["GET", "POST"])
def admin_groups():
    redir = require_admin()
    if redir: return redir

    if request.method == "POST":
        action = request.form.get("action")
        if action == "create":
            db.create_group(
                request.form["name"],
                request.form.get("type", "project"),
                request.form.get("description", "")
            )
            flash("Group created", "success")
        elif action == "delete":
            db.delete_group(request.form["group_id"])
            flash("Group deleted", "success")
        return redirect(url_for("admin_groups"))

    groups = db.get_groups()
    return render_template("admin_groups.html", cfg=cfg(), groups=groups)


# ── Upload ────────────────────────────────────────────────────────────────────

@app.route("/admin/upload", methods=["GET", "POST"])
def admin_upload():
    redir = require_admin()
    if redir: return redir

    if request.method == "POST":
        # Tags/projects an image belongs to — an image can carry any number
        # of them (see image_groups). Accepts either repeated group_ids[]
        # values or a legacy single group_id for backward compatibility.
        group_ids = request.form.getlist("group_ids") or request.form.getlist("group_ids[]")
        if not group_ids:
            legacy = request.form.get("group_id") or None
            group_ids = [legacy] if legacy else []
        files = request.files.getlist("images")
        results = []
        for f in files:
            if not f.filename:
                continue
            try:
                safe_name = f"{uuid.uuid4().hex}_{Path(f.filename).name}"
                dest = UPLOAD_DIR / safe_name
                f.save(str(dest))

                meta = iu.read_metadata(str(dest))
                img_id = db.add_image({
                    "filename":           safe_name,
                    "original_filename":  f.filename,
                    "filepath":           str(dest),
                    "preview_path":       None,
                    "crs":                meta["crs"],
                    "bbox_minx":          meta["bbox_minx"],
                    "bbox_miny":          meta["bbox_miny"],
                    "bbox_maxx":          meta["bbox_maxx"],
                    "bbox_maxy":          meta["bbox_maxy"],
                    "wgs84_west":         meta["wgs84_west"],
                    "wgs84_south":        meta["wgs84_south"],
                    "wgs84_east":         meta["wgs84_east"],
                    "wgs84_north":        meta["wgs84_north"],
                    "width":              meta["width"],
                    "height":             meta["height"],
                    "band_count":         meta["band_count"],
                    "resolution_x":       meta["resolution_x"],
                    "resolution_y":       meta["resolution_y"],
                    "nodata":             meta["nodata"],
                    "band_descriptions":  meta["band_descriptions"],
                }, group_ids=group_ids)
                # Generate preview
                preview_path = iu.save_preview(str(dest), str(PREVIEW_DIR), img_id)
                conn = db.get_db()
                conn.execute("UPDATE images SET preview_path=? WHERE id=?",
                             (preview_path, img_id))
                conn.commit()
                conn.close()
                results.append({"file": f.filename, "status": "ok", "id": img_id})
            except Exception as e:
                results.append({"file": f.filename, "status": "error", "msg": str(e)})
        return jsonify(results)

    groups = db.get_groups()
    return render_template("admin_upload.html", cfg=cfg(), groups=groups)


@app.route("/admin/images")
def admin_images():
    redir = require_admin()
    if redir: return redir
    group_id = request.args.get("group_id")
    images = db.get_images(group_id=group_id)
    groups = db.get_groups()
    return render_template("admin_images.html", cfg=cfg(),
                           images=images, groups=groups,
                           selected_group=group_id)


@app.route("/api/images/<int:image_id>/groups", methods=["GET", "PUT"])
def api_image_groups(image_id):
    """Get or replace the project/group tags on an image."""
    redir = require_admin()
    if redir: return redir
    img = db.get_image(image_id)
    if not img:
        abort(404)
    if request.method == "GET":
        return jsonify(db.get_image_groups(image_id))
    data = request.get_json(silent=True) or {}
    db.set_image_groups(image_id, data.get("group_ids") or [])
    return jsonify(db.get_image_groups(image_id))


# ── Label Areas ───────────────────────────────────────────────────────────────
# Admin-defined rectangles marking the part(s) of an image workers should
# focus on. Multiple per image; also usable as crop regions for the
# TorchGeo raster export.

@app.route("/admin/images/<int:image_id>/areas")
def admin_image_areas(image_id):
    redir = require_admin()
    if redir: return redir
    img = db.get_image(image_id)
    if not img or not img.get("filepath") or img["filepath"] == "free_label":
        abort(404)
    areas = db.get_label_areas(image_id=image_id)
    return render_template("admin_image_areas.html", cfg=cfg(), img=img, areas=areas)


@app.route("/api/images/<int:image_id>/label-areas", methods=["GET", "POST"])
def api_label_areas(image_id):
    if request.method == "GET":
        if not session.get("is_admin") and not session.get("worker_name"):
            return jsonify({"error": "Login required"}), 401
        return jsonify(db.get_label_areas(image_id=image_id))

    redir = require_admin()
    if redir: return jsonify({"error": "Admin login required"}), 401
    data = request.get_json(silent=True) or {}
    geometry = data.get("geometry")
    if not geometry:
        return jsonify({"error": "geometry is required"}), 400
    area_id = db.add_label_area(
        image_id, json.dumps(geometry),
        name=data.get("name"), created_by=session.get("is_admin") and "admin",
    )
    return jsonify({"id": area_id, "status": "created"}), 201


@app.route("/api/label-areas/<int:area_id>", methods=["DELETE"])
def api_delete_label_area(area_id):
    redir = require_admin()
    if redir: return jsonify({"error": "Admin login required"}), 401
    db.delete_label_area(area_id)
    return jsonify({"status": "deleted"})


@app.route("/api/label-areas/geojson")
def api_label_areas_geojson():
    """All label areas, for the worker map overlay or export preview."""
    image_id = request.args.get("image_id", type=int)
    areas = db.get_label_areas(image_id=image_id)
    features = []
    for a in areas:
        try:
            geom = json.loads(a["geojson"])
        except Exception:
            continue
        features.append({
            "type": "Feature",
            "geometry": geom,
            "properties": {
                "id": a["id"], "image_id": a["image_id"],
                "name": a.get("name") or "",
                "image_file": a.get("original_filename", ""),
            }
        })
    return jsonify({"type": "FeatureCollection", "features": features})


@app.route("/admin/images/<int:image_id>/delete", methods=["POST"])
def admin_delete_image(image_id):
    redir = require_admin()
    if redir: return redir
    img = db.get_image(image_id)
    if img:
        db.delete_image(image_id)
        # Optionally remove files
        try:
            Path(img["filepath"]).unlink(missing_ok=True)
            if img.get("preview_path"):
                Path(img["preview_path"]).unlink(missing_ok=True)
        except Exception:
            pass
    flash("Image deleted", "success")
    return redirect(url_for("admin_images"))


# ── Classes ───────────────────────────────────────────────────────────────────

@app.route("/admin/classes", methods=["GET", "POST"])
def admin_classes():
    redir = require_admin()
    if redir: return redir

    if request.method == "POST":
        action = request.form.get("action")
        if action in ("create", "update"):
            class_id = db.upsert_class({
                "id":          request.form.get("class_id") or None,
                "number":      int(request.form["number"]),
                "name":        request.form["name"],
                "color":       request.form["color"],
                "description": request.form.get("description", ""),
                "active":      1 if request.form.get("active") else 0,
                "sort_order":  int(request.form.get("sort_order", 0)),
            })
            flash("Class saved", "success")
            return redirect(url_for("admin_classes", edit_class_id=class_id))
        elif action == "delete":
            db.delete_class(int(request.form["class_id"]))
            flash("Class deleted", "success")
            return redirect(url_for("admin_classes"))

    edit_class_id = request.args.get("edit_class_id", type=int)
    classes = db.get_classes(active_only=False)
    selected_class = next((c for c in classes if c["id"] == edit_class_id), None)
    return render_template(
        "admin_classes.html",
        cfg=cfg(),
        classes=classes,
        selected_class=selected_class,
        edit_class_id=edit_class_id,
    )


@app.route("/admin/classes/<int:class_id>/examples")
def admin_class_examples(class_id):
    redir = require_admin()
    if redir: return redir

    class_row = next((c for c in db.get_classes(active_only=False) if c["id"] == class_id), None)
    if not class_row:
        abort(404)

    images = db.get_images()
    return render_template(
        "admin_class_examples.html",
        cfg=cfg(),
        class_row=class_row,
        images=images,
        max_examples=6,
    )


# ── Config ────────────────────────────────────────────────────────────────────

@app.route("/admin/config", methods=["GET", "POST"])
def admin_config():
    redir = require_admin()
    if redir: return redir

    if request.method == "POST":
        keys = ["app_name","app_subtitle","organization","logo_url",
                "admin_token","max_preview_px","default_tile_size_m","contact_email",
                "sam_cache_max_gb","sam_gpu_index"]
        data = {k: request.form.get(k, "") for k in keys}
        data["sam_use_gpu"] = "1" if request.form.get("sam_use_gpu") else "0"
        db.set_config_bulk(data)
        wand.reconfigure(_sam_config_from_settings(cfg()))
        flash("Configuration saved", "success")
        return redirect(url_for("admin_config"))

    return render_template("admin_config.html", cfg=cfg())


@app.route("/admin/free-label", methods=["GET"])
def admin_free_label():
    redir = require_admin()
    if redir: return redir
    grid_meta = db.get_free_label_grid_meta()
    grid_progress = db.get_free_label_progress()
    return render_template("admin_free_label.html", cfg=cfg(),
                           grid_meta=grid_meta, grid_progress=grid_progress)


@app.route("/admin/free-label/inspect", methods=["POST"])
def admin_free_label_inspect():
    redir = require_admin()
    if redir: return redir

    upload = request.files.get("grid")
    try:
        gdf, source_crs = _load_uploaded_vector(upload)
        return jsonify({
            "columns": _grid_columns_from_gdf(gdf),
            "feature_count": int(len(gdf.index)),
            "source_crs": source_crs,
            "filename": upload.filename,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/admin/free-label/upload", methods=["POST"])
def admin_free_label_upload():
    redir = require_admin()
    if redir: return redir

    upload = request.files.get("grid")
    id_column = (request.form.get("id_column") or "").strip()
    try:
        gdf, source_crs = _load_uploaded_vector(upload)
        columns = _grid_columns_from_gdf(gdf)
        if id_column and id_column not in columns:
            raise ValueError("Selected ID column does not exist in the uploaded grid")

        cells = _build_free_grid_cells(gdf, id_column=id_column or None)
        db.replace_free_label_grid({
            "name": Path(upload.filename or "grid").stem,
            "id_column": id_column,
            "source_crs": source_crs,
            "feature_count": len(cells),
            "uploaded_at": datetime.utcnow().isoformat(timespec="seconds"),
            "uploaded_filename": upload.filename or "",
        }, cells)
        flash(f"Free-label grid loaded with {len(cells)} cells", "success")
    except Exception as e:
        flash(f"Grid upload failed: {e}", "error")

    return redirect(url_for("admin_free_label"))


@app.route("/admin/free-label/clear", methods=["POST"])
def admin_free_label_clear():
    redir = require_admin()
    if redir: return redir
    db.clear_free_label_grid()
    flash("Free-label grid cleared", "success")
    return redirect(url_for("admin_free_label"))


# ── Admin Export ──────────────────────────────────────────────────────────────

@app.route("/admin/export", methods=["GET"])
def admin_export():
    redir = require_admin()
    if redir: return redir
    groups  = db.get_groups()
    classes = db.get_classes(active_only=False)
    return render_template("admin_export.html", cfg=cfg(),
                           groups=groups, classes=classes,
                           crs_presets=gu.CRS_PRESETS)


@app.route("/admin/export/download", methods=["POST"])
def admin_export_download():
    redir = require_admin()
    if redir: return redir
    return _do_export(request.form)


# ═══════════════════════════════════════════════════════════════════════════════
#  WORKER
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/worker")
@app.route("/worker/login", methods=["GET", "POST"])
def worker_login():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if name:
            session["worker_name"] = name
            return redirect(url_for("worker_queue"))
        flash("Please enter your name", "error")
    return render_template("worker_login.html", cfg=cfg())


@app.route("/worker/logout")
def worker_logout():
    session.pop("worker_name", None)
    return redirect(url_for("worker_login"))


@app.route("/worker/queue")
def worker_queue():
    redir = require_worker()
    if redir: return redir
    group_id = request.args.get("group_id")
    images   = db.get_images(group_id=group_id, status="available")
    groups   = db.get_groups()
    leaderboard = db.get_worker_leaderboard(limit=10)
    return render_template("worker_queue.html", cfg=cfg(),
                           images=images, groups=groups,
                           worker=session["worker_name"],
                           leaderboard=leaderboard,
                           selected_group=group_id)


@app.route("/worker/label/<int:image_id>")
def worker_label(image_id):
    redir = require_worker()
    if redir: return redir
    img = db.get_image(image_id)
    if not img:
        abort(404)
    classes = db.get_classes()
    worker  = session["worker_name"]
    tile_m  = float(cfg().get("default_tile_size_m", 100))
    leaderboard_top = db.get_worker_leaderboard(limit=3)

    # Mark in-progress
    db.update_image_status(image_id, "in_progress", worker)

    band_descriptions = json.loads(img.get("band_descriptions") or "[]")
    return render_template("worker_label.html", cfg=cfg(),
                           img=img, classes=classes,
                           worker=worker, tile_m=tile_m,
                           leaderboard_top=leaderboard_top,
                           band_descriptions=band_descriptions)


@app.route("/worker/export", methods=["GET"])
def worker_export():
    redir = require_worker()
    if redir: return redir
    worker  = session["worker_name"]
    groups  = db.get_groups()
    classes = db.get_classes(active_only=False)
    return render_template("worker_export.html", cfg=cfg(),
                           groups=groups, classes=classes, worker=worker,
                           crs_presets=gu.CRS_PRESETS)


@app.route("/worker/export/download", methods=["POST"])
def worker_export_download():
    redir = require_worker()
    if redir: return redir
    data = dict(request.form)
    data["worker_name"] = session["worker_name"]
    return _do_export(data)


# ── Free Labelling ────────────────────────────────────────────────────────────

@app.route("/worker/free")
def worker_free_label():
    redir = require_worker()
    if redir: return redir
    classes = db.get_classes()
    worker  = session["worker_name"]
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    grid_meta = db.get_free_label_grid_meta()
    return render_template("worker_free_label.html", cfg=cfg(),
                           classes=classes, worker=worker, now=now,
                           grid_meta=grid_meta)


# ── Help ──────────────────────────────────────────────────────────────────────

@app.route("/help")
def help_page():
    return render_template("help.html", cfg=cfg())


# ═══════════════════════════════════════════════════════════════════════════════
#  API
# ═══════════════════════════════════════════════════════════════════════════════

@app.route("/api/image/<int:image_id>/preview")
def api_preview(image_id):
    """Serve rendered preview PNG."""
    img = db.get_image(image_id)
    if not img:
        abort(404)

    bands_raw = request.args.get("bands", "1,2,3")
    try:
        bands = tuple(int(b) for b in bands_raw.split(","))
    except Exception:
        bands = (1, 2, 3)

    # Check if default preview exists and no band change requested
    if bands == (1, 2, 3) and img.get("preview_path"):
        p = Path(img["preview_path"])
        if p.exists():
            resp = send_file(str(p), mimetype="image/png")
            resp.headers["Cache-Control"] = "public, max-age=3600"
            return resp

    # Re-render
    try:
        max_px = int(db.get_config().get("max_preview_px", 3000))
        png_bytes = iu.render_preview(img["filepath"], bands=bands, max_px=max_px)
        resp = send_file(io.BytesIO(png_bytes), mimetype="image/png")
        resp.headers["Cache-Control"] = "no-store"
        return resp
    except Exception as e:
        app.logger.error(f"Preview error for {image_id}: {e}")
        abort(500)


@app.route("/api/image/<int:image_id>/meta")
def api_meta(image_id):
    img = db.get_image(image_id)
    if not img:
        abort(404)
    img["band_descriptions"] = json.loads(img.get("band_descriptions") or "[]")
    return jsonify(img)


@app.route("/api/classes/<int:class_id>/examples", methods=["GET", "POST"])
def api_class_examples(class_id):
    if request.method == "GET":
        if not session.get("is_admin") and not session.get("worker_name"):
            return jsonify({"error": "Login required"}), 401
        return jsonify([
            _serialize_class_example(row)
            for row in db.get_class_examples(class_id)
        ])

    if not session.get("is_admin"):
        return jsonify({"error": "Admin login required"}), 401

    data = request.get_json(silent=True) or {}
    image_id = int(data.get("image_id") or 0) or None
    bands = _parse_bands(data.get("bands") or [1, 2, 3])
    crop = data.get("crop") or {}
    example_id = data.get("example_id")
    source_type = (data.get("source") or "image").strip().lower()

    try:
        if source_type == "basemap":
            image_data = data.get("image_data") or data.get("file")
            if not image_data:
                raise ValueError("Basemap image data is required")
            if "," in image_data:
                image_data = image_data.split(",", 1)[1]
            png_bytes = base64.b64decode(image_data)
            example_path = _save_class_example_bytes(class_id, png_bytes)
            image_id = None
        else:
            if not image_id:
                raise ValueError("A valid uploaded image is required")
            example_path = _save_class_example_crop(class_id, image_id, crop, bands)

        if example_id:
            existing = db.get_class_example(int(example_id))
            if not existing:
                return jsonify({"error": "Example not found"}), 404
            old_path = existing.get("example_path")
            db.update_class_example(
                int(example_id),
                class_id,
                image_id,
                example_path,
                json.dumps(list(bands)),
                source_type,
            )
            if old_path and old_path != example_path:
                Path(old_path).unlink(missing_ok=True)
            return jsonify(_serialize_class_example(db.get_class_example(int(example_id)))), 200

        new_example_id = db.add_class_example(
            class_id=class_id,
            image_id=image_id,
            example_path=example_path,
            bands_json=json.dumps(list(bands)),
            source_type=source_type,
        )
        return jsonify(_serialize_class_example(db.get_class_example(new_example_id))), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/class-examples/<int:example_id>/file")
def api_class_example_file(example_id):
    if not session.get("is_admin") and not session.get("worker_name"):
        abort(401)

    row = db.get_class_example(example_id)
    if not row:
        abort(404)

    return send_file(row["example_path"], mimetype="image/png")


@app.route("/api/class-examples/<int:example_id>", methods=["DELETE"])
def api_delete_class_example(example_id):
    if not session.get("is_admin"):
        return jsonify({"error": "Admin login required"}), 401

    row = db.get_class_example(example_id)
    if not row:
        return jsonify({"error": "Example not found"}), 404

    deleted = db.delete_class_example(example_id)
    if deleted and deleted.get("example_path"):
        Path(deleted["example_path"]).unlink(missing_ok=True)

    return jsonify({"status": "deleted"})


@app.route("/api/labels", methods=["GET"])
def api_get_labels():
    image_id = request.args.get("image_id", type=int)
    labels = db.get_labels(image_id=image_id)
    return jsonify(labels)


@app.route("/api/labels", methods=["POST"])
def api_add_label():
    data = request.get_json()
    if not data:
        return jsonify({"error": "No data"}), 400
    worker = session.get("worker_name") or data.get("worker_name", "unknown")
    try:
        label_id = db.add_label(
            image_id    = data["image_id"],
            worker_name = worker,
            geojson_str = json.dumps(data["geometry"]),
            label_type  = data.get("label_type", "polygon"),
            class_id    = data.get("class_id"),
            tile_size_m = data.get("tile_size_m"),
            basemap     = data.get("basemap"),
            source      = data.get("source", "manual"),
            sam_score   = data.get("sam_score"),
        )
        return jsonify({"id": label_id, "status": "created"}), 201
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/free_session", methods=["POST"])
def api_create_free_session():
    """Create a virtual image record backing a free-labelling session.
    Status is set to 'free_session' so it does not appear in the normal queue.
    """
    worker = session.get("worker_name", "unknown")
    data   = request.get_json() or {}
    name   = data.get("name") or f"Free Session {datetime.now().strftime('%Y-%m-%d %H:%M')}"

    img_id = db.add_image({
        "filename":          f"free_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{worker}",
        "original_filename": name,
        "group_id":          None,
        "filepath":          "free_label",
        "preview_path":      None,
        "crs":               "EPSG:4326",
        "bbox_minx":  -180, "bbox_miny":   -90,
        "bbox_maxx":   180, "bbox_maxy":    90,
        "wgs84_west": -180, "wgs84_south": -90,
        "wgs84_east":  180, "wgs84_north":  90,
        "width":  0, "height":    0,
        "band_count":  0,
        "resolution_x": 0, "resolution_y": 0,
        "nodata":          None,
        "band_descriptions": "[]",
    })
    db.update_image_status(img_id, "free_session", worker)
    return jsonify({"image_id": img_id, "name": name}), 201


@app.route("/api/classes/resolve-other", methods=["POST"])
def api_resolve_other_class():
    if not session.get("worker_name"):
        return jsonify({"error": "Worker login required"}), 401

    data = request.get_json(silent=True) or {}
    name = (data.get("name") or "").strip()
    if not name:
        return jsonify({"error": "Class name is required"}), 400

    try:
        cls, created = db.resolve_other_class(name)
        return jsonify({
            "id": cls["id"],
            "name": cls["name"],
            "number": cls["number"],
            "color": cls.get("color", "#9E9E9E"),
            "created": created,
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/labels/<int:label_id>", methods=["DELETE"])
def api_delete_label(label_id):
    db.delete_label(label_id)
    return jsonify({"status": "deleted"})


@app.route("/api/image/<int:image_id>/done", methods=["POST"])
def api_mark_done(image_id):
    worker = session.get("worker_name", "unknown")
    db.update_image_status(image_id, "done", worker)
    return jsonify({"status": "done"})


@app.route("/api/image/<int:image_id>/close", methods=["POST"])
def api_close_image(image_id):
    """End current worker session and release image back to queue."""
    db.update_image_status(image_id, "available")
    return jsonify({"status": "available"})


@app.route("/api/image/<int:image_id>/reopen", methods=["POST"])
def api_reopen(image_id):
    db.update_image_status(image_id, "available")
    return jsonify({"status": "available"})


@app.route("/api/labels/geojson")
def api_labels_geojson():
    """Return all labels for map view as GeoJSON FeatureCollection."""
    image_id   = request.args.get("image_id",  type=int)
    class_id   = request.args.get("class_id",  type=int)
    group_id   = request.args.get("group_id",  type=int)
    worker     = request.args.get("worker")
    labels     = db.get_labels(image_id=image_id, class_id=class_id,
                               worker_name=worker, group_id=group_id)
    features = []
    for lbl in labels:
        try:
            geom = json.loads(lbl["geojson"])
            features.append({
                "type": "Feature",
                "geometry": geom,
                "properties": {
                    "id":         lbl["id"],
                    "class_name": lbl.get("class_name",""),
                    "class_color":lbl.get("class_color","#4A90D9"),
                    "class_no":   lbl.get("class_number"),
                    "worker":     lbl["worker_name"],
                    "image":      lbl.get("original_filename",""),
                    "created_at": lbl["created_at"],
                }
            })
        except Exception:
            pass
    return jsonify({"type": "FeatureCollection", "features": features})


@app.route("/api/footprints/geojson")
def api_footprints_geojson():
    """Return image footprints with label summaries as GeoJSON."""
    group_id  = request.args.get("group_id",  type=int)
    class_ids = request.args.getlist("class_id", type=int)
    images    = db.get_images(group_id=group_id)

    features = []
    for img in images:
        w, s, e, n = (img.get("wgs84_west"),  img.get("wgs84_south"),
                      img.get("wgs84_east"),  img.get("wgs84_north"))
        if any(v is None for v in (w, s, e, n)):
            continue
        labels = db.get_labels(image_id=img["id"])
        if class_ids:
            labels = [l for l in labels if l.get("class_id") in class_ids]
        class_names = list({l.get("class_name","") for l in labels if l.get("class_name")})
        workers     = list({l["worker_name"] for l in labels})
        features.append({
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [[
                    [w, s],[e, s],[e, n],[w, n],[w, s]
                ]]
            },
            "properties": {
                "image_id":    img["id"],
                "filename":    img.get("original_filename",""),
                "group":       img.get("group_name",""),
                "status":      img.get("status",""),
                "label_count": len(labels),
                "classes":     ", ".join(class_names),
                "workers":     ", ".join(workers),
            }
        })
    return jsonify({"type": "FeatureCollection", "features": features})


@app.route("/api/classes")
def api_classes():
    return jsonify(db.get_classes())


@app.route("/api/free-grid")
def api_free_grid():
    meta = db.get_free_label_grid_meta()
    progress = db.get_free_label_progress()
    cells = db.get_free_label_cells()

    features = []
    for cell in cells:
        try:
            geometry = json.loads(cell["geojson"])
        except Exception:
            continue
        features.append({
            "type": "Feature",
            "geometry": geometry,
            "properties": {
                "cell_key": cell["cell_key"],
                "cell_label": cell["cell_label"],
                "visited": bool(cell.get("visited")),
                "visited_by": cell.get("visited_by"),
                "visited_at": cell.get("visited_at"),
            }
        })

    return jsonify({
        "type": "FeatureCollection",
        "features": features,
        "meta": meta,
        "progress": progress,
    })


@app.route("/api/free-grid/visit", methods=["POST"])
def api_free_grid_visit():
    if not session.get("worker_name"):
        return jsonify({"error": "Worker login required"}), 401

    payload = request.get_json(silent=True) or {}
    cell_key = (payload.get("cell_key") or "").strip()
    if not cell_key:
        return jsonify({"error": "cell_key is required"}), 400

    cell = db.mark_free_label_cell_visited(cell_key, session["worker_name"])
    if not cell:
        return jsonify({"error": "Cell not found"}), 404

    return jsonify({
        "status": "visited",
        "cell_key": cell["cell_key"],
        "cell_label": cell["cell_label"],
        "visited": bool(cell.get("visited")),
        "visited_by": cell.get("visited_by"),
        "visited_at": cell.get("visited_at"),
        "progress": db.get_free_label_progress(),
    })


# ═══════════════════════════════════════════════════════════════════════════════
#  SHARED EXPORT LOGIC
# ═══════════════════════════════════════════════════════════════════════════════

def _images_with_label_summary(group_id=None, class_id=None, worker_name=None):
    """Images with per-image class/worker/label-count summary attached,
    used both as the 'footprints' layer and as the companion layer bundled
    into a 'labels' export."""
    images = db.get_images(group_id=group_id)
    for img in images:
        labels = db.get_labels(image_id=img["id"], class_id=class_id, worker_name=worker_name)
        img["label_count"] = len(labels)
        img["classes"] = ", ".join(sorted({l.get("class_name", "") for l in labels} - {""}))
        img["workers"] = ", ".join(sorted({l["worker_name"] for l in labels}))
    return images


def _roi_geom_from_form(form_data):
    roi_raw = form_data.get("roi_geojson") or None
    if not roi_raw:
        return None
    try:
        return gu.parse_roi_geojson(roi_raw)
    except Exception:
        return None


def _do_export(form_data):
    export_type = form_data.get("export_type", "labels")
    fmt         = form_data.get("format", "geojson")
    group_id    = form_data.get("group_id") or None
    class_id    = form_data.get("class_id") or None
    worker_name = form_data.get("worker_name") or None
    crs_choice  = form_data.get("crs") or "wgs84"
    custom_epsg = form_data.get("custom_epsg") or None

    if group_id:  group_id  = int(group_id)
    if class_id:  class_id  = int(class_id)

    try:
        roi_geom = _roi_geom_from_form(form_data)

        # Every export bundles labels + footprints + label areas together
        # (whichever exist) so the exported files always carry enough
        # metadata to reconstruct training data and to always resolve the
        # right image for a label. `export_type` just picks which layer's
        # filters (class/worker) drive the primary selection.
        if export_type == "torchgeo":
            crop_to_areas = _cfg_bool(form_data.get("crop_to_areas"), False)
            images = _images_with_label_summary(group_id, class_id, worker_name)
            labels = db.get_labels(class_id=class_id, worker_name=worker_name, group_id=group_id)
            data, fname, mime, warns = tge.export_torchgeo_bundle(
                images, labels, crop_to_areas=crop_to_areas,
                crs_choice=crs_choice, custom_epsg=custom_epsg, roi_geom=roi_geom,
            )
            for w in warns:
                flash(w, "warning")
        else:
            images = _images_with_label_summary(group_id, class_id, worker_name)
            image_ids = [img["id"] for img in images]
            labels = db.get_labels(class_id=class_id, worker_name=worker_name, group_id=group_id)
            label_areas = []
            for iid in image_ids:
                label_areas.extend(db.get_label_areas(image_id=iid))

            data, fname, mime = eu.export_bundle(
                labels=labels, footprint_images=images, label_areas=label_areas,
                fmt=fmt, crs_choice=crs_choice, custom_epsg=custom_epsg, roi_geom=roi_geom,
            )

        if not data:
            flash("No data to export with those filters", "warning")
            return redirect(request.referrer or url_for("root"))

        return send_file(io.BytesIO(data),
                         mimetype=mime,
                         as_attachment=True,
                         download_name=fname)
    except ValueError as e:
        flash(str(e), "warning")
        return redirect(request.referrer or url_for("root"))
    except Exception as e:
        app.logger.error(f"Export error: {e}\n{traceback.format_exc()}")
        flash(f"Export failed: {e}", "error")
        return redirect(request.referrer or url_for("root"))


# ─────────────────────────────────────────────────────────────────────────────

@app.route("/admin/images/<int:image_id>/reopen", methods=["POST"])
def admin_reopen_image(image_id):
    """HTML-form reopen — used from admin images table."""
    redir = require_admin()
    if redir: return redir
    db.update_image_status(image_id, "available")
    flash("Image reopened for labelling", "success")
    return redirect(url_for("admin_images"))


if __name__ == "__main__":
    use_reloader = True
    if not use_reloader or is_running_from_reloader():
        print_startup_banner()
    app.run(host="0.0.0.0", port=5000, debug=True, threaded=True, use_reloader=use_reloader)