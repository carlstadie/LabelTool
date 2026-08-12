"""Flask blueprint for the magic wand.

Register once in your app factory:

    from sam.config import SAMConfig
    from sam.service import WandService
    from sam_routes import make_wand_blueprint

    wand = WandService(SAMConfig(model_dir=Path(app.config["SAM_MODEL_DIR"])))
    app.register_blueprint(make_wand_blueprint(wand, resolve_image))

Deleting those four lines removes the feature entirely.

`resolve_image` is the one thing this module cannot know: given an image_id
it must return a dict with at least
    {"path": str, "bands": (1, 2, 3), "stretch": (2.0, 98.0), "native_zoom": int}
ADAPT: wire it to whatever your images table already stores.
"""

from __future__ import annotations

import logging

import numpy as np
from flask import Blueprint, jsonify, request

from sam.service import WandDisabled, WandService
from sam.tiles import level_for_zoom

log = logging.getLogger(__name__)


def make_wand_blueprint(wand: WandService, resolve_image, require_admin=None):
    bp = Blueprint("wand", __name__, url_prefix="/api/sam")

    @bp.get("/status")
    def status():
        return jsonify(wand.status())

    @bp.post("/predict")
    def predict():
        body = request.get_json(force=True, silent=True) or {}
        source = body.get("source")

        image_info = None
        try:
            if source == "image":
                tile, prompts, image_info = _image_tile(wand, resolve_image, body)
            elif source == "basemap":
                tile, prompts = _basemap_tile(wand, body)
            else:
                return jsonify({"error": "source must be 'image' or 'basemap'"}), 400
        except PermissionError as exc:
            return jsonify({"error": str(exc)}), 403
        except KeyError as exc:
            return jsonify({"error": f"unknown reference: {exc}"}), 404
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        mask_input = None
        if body.get("mask_input"):
            mask_input = np.asarray(body["mask_input"], dtype=np.float32)
            mask_input = mask_input.reshape(1, 1, 256, 256)

        try:
            result = wand.predict(
                tile,
                prompts["points"],
                prompts["labels"],
                prompts["box"],
                mask_input,
                image_meta=image_info if source == "image" else None,
            )
        except WandDisabled as exc:
            return jsonify({"error": str(exc)}), 503
        except Exception:
            log.exception("wand predict failed")
            return jsonify({"error": "prediction failed; see server log"}), 500

        return jsonify(result)

    @bp.post("/cache/clear")
    def clear_cache():
        if require_admin is not None:
            denied = require_admin()
            if denied is not None:
                return denied
        return jsonify({"cleared": wand.clear_cache()})

    return bp


def _image_tile(wand: WandService, resolve_image, body: dict):
    image_id = int(body["image_id"])
    info = resolve_image(image_id)
    if info is None:
        raise KeyError(image_id)

    bands = tuple(body.get("bands") or info.get("bands", (1, 2, 3)))
    stretch = tuple(body.get("stretch") or info.get("stretch", (2.0, 98.0)))

    # The client sends its map zoom; we turn that into a decimation level so
    # the worker never has to think about SAM's input size. An explicit
    # 'level' overrides, for the expert-mode slider.
    if body.get("level") is not None:
        level = int(body["level"])
    else:
        level = level_for_zoom(
            int(body["map_zoom"]),
            int(info.get("native_zoom", body["map_zoom"])),
            wand.cfg.max_wand_level,
        )

    # Anchor: the click, in native image pixels. The client gets these from
    # the same pixel<->latlng mapping your tile layer already uses.
    try:
        col_native = int(body["col"])
        row_native = int(body["row"])
    except (KeyError, TypeError, ValueError):
        raise ValueError(
            "col/row missing or not numeric — check IMAGE_META has w and h"
        )

    tile = wand.supertile_for_image(
        info["path"], image_id, level, col_native, row_native, bands, stretch,
    )
    return tile, _prompts_from_pixels(body, tile, wand), info


def _basemap_tile(wand: WandService, body: dict):
    basemap_id = body["basemap"]
    z = int(body["map_zoom"])
    anchor = body["anchor"]  # {"lng": ..., "lat": ...}
    tile = wand.supertile_for_basemap(basemap_id, z, anchor["lng"], anchor["lat"])
    return tile, _prompts_from_lonlat(body, tile, wand)


def _prompts_from_pixels(body: dict, tile, wand: WandService):
    """Image mode: the client works in native image pixels; convert to
    supertile pixels by subtracting the snapped origin and dividing by the
    decimation factor."""
    side = tile.meta["side_native"]
    scale = wand.cfg.tile_px / side
    ox, oy = tile.meta["col"], tile.meta["row"]

    def to_tile(p):
        return [(p[0] - ox) * scale, (p[1] - oy) * scale]

    points = [to_tile(p) for p in body.get("points", [])]
    labels = list(body.get("labels", []))
    box = None
    if body.get("box"):
        x0, y0, x1, y1 = body["box"]
        a, b = to_tile((x0, y0)), to_tile((x1, y1))
        box = (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))
    return {"points": points, "labels": labels, "box": box}


def _prompts_from_lonlat(body: dict, tile, wand: WandService):
    """Basemap mode: the client sends lng/lat straight from Leaflet."""
    points, labels = [], []
    for p, lab in zip(body.get("points", []), body.get("labels", [])):
        points.append(list(wand.lonlat_to_supertile_px(tile, p["lng"], p["lat"])))
        labels.append(lab)

    box = None
    if body.get("box"):
        c0 = wand.lonlat_to_supertile_px(tile, body["box"][0]["lng"], body["box"][0]["lat"])
        c1 = wand.lonlat_to_supertile_px(tile, body["box"][1]["lng"], body["box"][1]["lat"])
        box = (min(c0[0], c1[0]), min(c0[1], c1[1]),
               max(c0[0], c1[0]), max(c0[1], c1[1]))
    return {"points": points, "labels": labels, "box": box}
