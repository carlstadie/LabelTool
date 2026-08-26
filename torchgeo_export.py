"""
torchgeo_export.py – bundle raster chips (GeoTIFF) plus the matching label
vectors and rasterized masks into a zip laid out for
torchgeo.datasets.RasterDataset / VectorDataset (paired by spatial bounds),
or for any plain image+mask segmentation pipeline that doesn't know
anything about TorchGeo or GIS vectors at all.

    export.zip
      README.md
      images/                  <- torchgeo RasterDataset(paths="images/")
        img{id}_area{aid}.tif  (crop mode)  or  img{id}.tif  (full mode)
      masks/                   <- pixel-aligned to the matching file in images/
        img{id}_area{aid}.tif  single-band, class number burned in, 0 = background
      vectors/
        labels.gpkg             <- torchgeo VectorDataset(paths="vectors/labels.gpkg")
        footprints.gpkg
        label_areas.gpkg        (if any were defined)
"""
import io
import json
import zipfile
import tempfile
from pathlib import Path
from datetime import datetime

import numpy as np
import rasterio
from rasterio import features as rio_features
from rasterio.warp import transform_geom

import database as db
import image_utils as iu
import export_utils as eu
import geo_utils as gu

README_TEMPLATE = """RESPONSELabel — TorchGeo raster export
========================================
Generated: {ts} UTC
Mode:      {mode_desc}
CRS:       {crs_desc}
Rasters:   {raster_count}

Usage with TorchGeo
--------------------
    from torchgeo.datasets import RasterDataset, VectorDataset, IntersectionDataset

    images = RasterDataset(paths="images/")
    labels = VectorDataset(paths="vectors/labels.gpkg")
    dataset = IntersectionDataset(images, labels)

RasterDataset and VectorDataset match samples purely by spatial bounds, so
no per-chip label files are required for this path — every GeoTIFF under
images/ carries its own CRS and transform, and vectors/labels.gpkg covers
the same area.

Usage without TorchGeo (plain image + mask pairs)
--------------------------------------------------
Every file under images/ has a same-named, pixel-aligned single-band mask
under masks/ — same width, height, CRS and transform. 0 = unlabelled.
A labelled pixel's value is its real class number **plus 1** (so that a
class legitimately numbered 0 can never be confused with "unlabelled") —
see masks/legend.json for the pixel value -> class number/name mapping.

    import rasterio
    img = rasterio.open("images/img1_area1.tif").read()
    mask = rasterio.open("masks/img1_area1.tif").read(1)
    # mask value 0 = unlabelled; value N>0 = class number (N - 1), see legend.json

IMPORTANT — read this before training on the masks: this labelling tool
does not require exhaustive, wall-to-wall annotation of every chip. A 0 in
a mask means "not labelled here", not "confirmed absence of every class".
If your labelling only covered part of a scene, treating the rest as a
verified negative class will bias a model trained on these masks. This
does not apply to vectors/labels.gpkg, which only contains the polygons
that were actually drawn.

Files
-----
{file_list}
"""


def _label_areas_for_images(image_ids):
    areas = []
    for iid in image_ids:
        areas.extend(db.get_label_areas(image_id=iid))
    return areas


def _burn_value(lbl):
    """Pixel value burned into the mask for one label. Offset by +1 so a
    class numbered 0 can never collide with the mask's background/
    unlabelled sentinel (which is 0) — see the legend written alongside
    the masks to map pixel values back to real class numbers."""
    raw = lbl.get("class_number")
    if raw is None:
        raw = lbl.get("class_id")
    if raw is None:
        raw = 0
    return int(raw) + 1


def _build_class_legend(labels):
    """One row per distinct class actually present in this export's labels,
    mapping the mask pixel value back to the real class number/name."""
    seen = {}
    for lbl in labels:
        val = _burn_value(lbl)
        if val not in seen:
            seen[val] = {
                "pixel_value": val,
                "class_number": lbl.get("class_number"),
                "class_name": lbl.get("class_name"),
            }
    return sorted(seen.values(), key=lambda row: row["pixel_value"])


def _write_rasterized_mask(chip_path: str, mask_path: str, labels_for_image: list):
    """Burn the given labels (raw DB dicts, WGS84 geojson) onto a single-band
    mask raster with the exact same grid (CRS, transform, width, height) as
    the already-written chip at chip_path."""
    with rasterio.open(chip_path) as ref:
        crs = ref.crs
        transform = ref.transform
        height, width = ref.height, ref.width

    shapes = []
    for lbl in labels_for_image:
        try:
            geom = json.loads(lbl["geojson"])
            reprojected = transform_geom("EPSG:4326", crs, geom)
        except Exception:
            continue
        shapes.append((reprojected, _burn_value(lbl)))

    if shapes:
        mask = rio_features.rasterize(
            shapes, out_shape=(height, width), transform=transform,
            fill=0, dtype="uint16", all_touched=False,
        )
    else:
        mask = np.zeros((height, width), dtype="uint16")

    with rasterio.open(
        mask_path, "w", driver="GTiff",
        height=height, width=width, count=1, dtype="uint16",
        crs=crs, transform=transform,
    ) as dst:
        dst.write(mask, 1)


def export_torchgeo_bundle(images: list, labels: list, crop_to_areas: bool,
                           crs_choice: str = "wgs84", custom_epsg=None,
                           roi_geom=None) -> tuple[bytes, str, str, list]:
    """
    images: list of image dicts (already filtered by group/status/etc.)
    labels: list of label dicts for those images (already filtered)
    crop_to_areas: if True, crop one raster chip per defined label area;
                   if False, export the full raster per image.

    Returns (bytes, filename, mimetype, warnings). `warnings` is a list of
    user-facing strings to flash even on success (e.g. "export is primarily
    intended for cropped label areas").
    Raises ValueError if there is nothing exportable (e.g. no label areas
    anywhere in the selection).
    """
    warnings = []
    image_ids = [img["id"] for img in images if img.get("filepath") and img["filepath"] != "free_label"]
    areas = _label_areas_for_images(image_ids)

    if not areas:
        raise ValueError(
            "No label areas are defined for the selected images. The TorchGeo "
            "raster export needs at least one label area (Admin → Images → "
            "define areas) so it knows what to crop."
        )

    if roi_geom is not None:
        area_gdf = eu.label_areas_to_geodataframe(areas)
        if area_gdf is not None and not area_gdf.empty:
            kept = gu.clip_to_roi(area_gdf, roi_geom)
            keep_ids = set(kept["area_id"].tolist())
            areas = [a for a in areas if a["id"] in keep_ids]
        image_id_set = set(img["id"] for img in images)
        # also filter images themselves against the ROI via their footprint
        fp_gdf = eu.footprints_to_geodataframe(images)
        if fp_gdf is not None and not fp_gdf.empty:
            kept_fp = gu.clip_to_roi(fp_gdf, roi_geom)
            image_id_set = set(kept_fp["image_id"].tolist())
        images = [img for img in images if img["id"] in image_id_set]
        image_ids = [img["id"] for img in images]
        areas = [a for a in areas if a["image_id"] in image_ids]

    if not crop_to_areas:
        warnings.append(
            "Exporting full rasters. This export is primarily intended for "
            "cropping to label areas — tick 'Crop to label areas' for "
            "TorchGeo-ready chips instead of whole scenes."
        )

    target_epsg = None if crs_choice == "utm" else gu.resolve_target_crs(crs_choice, custom_epsg)
    target_crs_str = f"EPSG:{target_epsg}" if target_epsg else None
    # UTM-split doesn't make sense per-chip the way it does for vectors (a
    # chip has one CRS); fall back to native per-image UTM zone automatically
    # when the user picked "utm" mode.
    auto_utm = (crs_choice == "utm")

    images_by_id = {img["id"]: img for img in images}
    labels_by_image = {}
    for lbl in labels:
        labels_by_image.setdefault(lbl.get("image_id"), []).append(lbl)
    ts = datetime.utcnow().strftime("%Y%m%d_%H%M%S")

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_root = Path(tmpdir)
        images_dir = tmp_root / "images"
        masks_dir = tmp_root / "masks"
        images_dir.mkdir()
        masks_dir.mkdir()
        raster_count = 0
        file_list_lines = []

        def _chip_target_crs(west, south, east, north):
            if auto_utm:
                lon, lat = (west + east) / 2, (south + north) / 2
                return f"EPSG:{gu.utm_epsg_for_lonlat(lon, lat)}"
            return target_crs_str

        if crop_to_areas:
            for area in areas:
                img = images_by_id.get(area["image_id"])
                if not img:
                    continue
                import json as _json
                from shapely.geometry import shape as _shape
                geom = _shape(_json.loads(area["geojson"]))
                west, south, east, north = geom.bounds
                out_name = f"img{img['id']}_area{area['id']}.tif"
                out_path = images_dir / out_name
                try:
                    iu.export_raster_to_geotiff(
                        img["filepath"], str(out_path),
                        wgs84_bounds=(west, south, east, north),
                        target_crs=_chip_target_crs(west, south, east, north),
                    )
                    raster_count += 1
                    file_list_lines.append(f"images/{out_name}  (image_id={img['id']}, area_id={area['id']})")
                    _write_rasterized_mask(str(out_path), str(masks_dir / out_name),
                                           labels_by_image.get(img["id"], []))
                    file_list_lines.append(f"masks/{out_name}")
                except Exception as e:
                    warnings.append(f"Skipped area {area['id']} on image {img['id']}: {e}")
        else:
            for img in images:
                out_name = f"img{img['id']}.tif"
                out_path = images_dir / out_name
                try:
                    iu.export_raster_to_geotiff(
                        img["filepath"], str(out_path),
                        wgs84_bounds=None,
                        target_crs=_chip_target_crs(
                            img["wgs84_west"], img["wgs84_south"],
                            img["wgs84_east"], img["wgs84_north"],
                        ),
                    )
                    raster_count += 1
                    file_list_lines.append(f"images/{out_name}  (image_id={img['id']})")
                    _write_rasterized_mask(str(out_path), str(masks_dir / out_name),
                                           labels_by_image.get(img["id"], []))
                    file_list_lines.append(f"masks/{out_name}")
                except Exception as e:
                    warnings.append(f"Skipped image {img['id']}: {e}")

        if raster_count == 0:
            detail = " · ".join(warnings) if warnings else "no specific reason was recorded"
            raise ValueError(f"No rasters could be exported for the current selection. {detail}")

        legend = _build_class_legend(labels)
        if legend:
            (masks_dir / "legend.json").write_text(json.dumps(legend, indent=2))
            file_list_lines.append("masks/legend.json")

        # Vector companions: labels, footprints, label_areas — reprojected
        # (single CRS; UTM-split isn't meaningful for a mixed-zone chip set,
        # so 'utm' mode here falls back to WGS84 for the vectors) and
        # written as layers of one GeoPackage per type for easy VectorDataset use.
        vectors_dir = tmp_root / "vectors"
        vectors_dir.mkdir()
        vector_epsg = 4326 if auto_utm else target_epsg

        image_id_filter = set(img["id"] for img in images_by_id.values())
        rel_labels = [l for l in labels if l.get("image_id") in image_id_filter]

        label_gdf = eu.labels_to_geodataframe(rel_labels)
        if label_gdf is not None and not label_gdf.empty:
            label_gdf = gu.reproject_gdf(label_gdf, vector_epsg)
            label_gdf.to_file(str(vectors_dir / "labels.gpkg"), driver="GPKG", layer="labels")
            file_list_lines.append("vectors/labels.gpkg")

        fp_gdf = eu.footprints_to_geodataframe(list(images_by_id.values()))
        if fp_gdf is not None and not fp_gdf.empty:
            fp_gdf = gu.reproject_gdf(fp_gdf, vector_epsg)
            fp_gdf.to_file(str(vectors_dir / "footprints.gpkg"), driver="GPKG", layer="footprints")
            file_list_lines.append("vectors/footprints.gpkg")

        area_gdf = eu.label_areas_to_geodataframe(areas)
        if area_gdf is not None and not area_gdf.empty:
            area_gdf = gu.reproject_gdf(area_gdf, vector_epsg)
            area_gdf.to_file(str(vectors_dir / "label_areas.gpkg"), driver="GPKG", layer="label_areas")
            file_list_lines.append("vectors/label_areas.gpkg")

        mode_desc = "cropped to label areas" if crop_to_areas else "full raster per image"
        crs_desc = "native per-image UTM zone (auto)" if auto_utm else (target_crs_str or "source CRS (unchanged)")
        readme = README_TEMPLATE.format(
            ts=ts, mode_desc=mode_desc, crs_desc=crs_desc,
            raster_count=raster_count, file_list="\n".join(sorted(file_list_lines)),
        )
        (tmp_root / "README.md").write_text(readme)

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in tmp_root.rglob("*"):
                if f.is_file():
                    zf.write(f, f.relative_to(tmp_root))
        zip_buf.seek(0)
        return zip_buf.read(), f"torchgeo_export_{ts}.zip", "application/zip", warnings