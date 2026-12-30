"""A VRT of the rasters a bulk upload converted, published as a collection of its own.

The layers stay what they are - one COG collection each. Beside them goes one
more collection, `<vrt name>/`, that links the layers it covers and has, as its
only asset, a GDAL VRT of every one of their COGs. It is linked from the root
catalog like any layer, so it can be browsed; having no renderable asset, it
isn't a Map Explorer layer.

    <parent>/                        the folder the layers' folders share
      <layer>/<layer>.tif ...        the bulk upload's own layers
      <vrt name>.vrt                 metadata: every COG, by paths relative to it
      <vrt name>_overview.tif        overview: the VRT's, for many rasters (see below)
      <vrt name>/
        collection.json  README.md  AGENTS.md  LICENSE.md?

The VRT is beside the layers' folders, not in its own, so that its paths run
down into them ("<layer>/<layer>.tif"). A path through ".." ("../<layer>/...")
doesn't open with GDAL's /vsis3/, which doesn't resolve it, the S3 request for
it being signed as written.

Nothing is converted and no pixels are read: the VRT is built (by GDAL's
`gdalbuildvrt`) from the start of each COG, where its header is, fetched with a
range request into a scratch folder laid out like the bucket.

A VRT of settings.RASTER_OVERVIEW_MIN_TILES or more rasters also gets a
low-resolution overview COG beside it, `<vrt name>_overview.tif`, which the
VRT links as every band's `<Overview>`: zoomed out, GDAL reads that one file
instead of opening every tile (see publish_overview). It is built from the
tiles' own internal overviews, read remotely, so only about as many pixels as
it has are fetched - never the rasters whole.
"""

import contextlib
import json
import logging
import math
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from django.conf import settings

from . import mosaic, portolan, portolan_mosaic
from .client import get_s3_client
from .cng_lite import _provider_name, host_contact_email
from .models import CngLiteJob, CngLiteJobStatus

logger = logging.getLogger(__name__)

KIND = "cog"
ASSET_KEY = "vrt"
MIN_RASTERS = 2
# How much of the start of a COG is read for its header: its IFDs come first, but
# a very large raster has long tile-offset arrays, so what failed is read again, bigger.
HEADER_READS = (1 << 20, 16 << 20, 256 << 20)
HEADER_WORKERS = 8
OVERVIEW_ASSET_KEY = "overview"
# Building an overview reads, from each tile, its smallest overview level still
# as large as the tile's share of the result. Past this many pixels in all, the
# tiles lack the overviews that make it cheap: it is left out rather than read
# the rasters (nearly) whole.
OVERVIEW_READ_MAX_PIXELS = 500_000_000
OVERVIEW_TIMEOUT = 1800
# The presigned URLs the overview reads the tiles through: as long as it may take.
OVERVIEW_URL_EXPIRY = OVERVIEW_TIMEOUT + 600

# The batch's `vrt` states: waiting for the layers, being built, and how it ended.
PENDING = "pending"
BUILDING = "building"
DONE = "done"
SKIPPED = "skipped"
FAILED = "failed"


def vrt_id(name):
    """The VRT collection's folder name for `name`; raises ValueError if nothing is left of it."""
    if not (name or "").strip():
        raise ValueError("Name the VRT.")
    return portolan.sanitize_layer_id(name)


def _layer(name, key):
    return {
        "title": portolan.prettify(posixpath.splitext(name)[0]),
        "folder": posixpath.dirname(key),
        "key": key,
    }


def raster_layers(batch, s3_client):
    """The batch's GeoTIFFs as layers: [{title, folder, key}] - each layer's folder and data COG.

    Those it converted, and those it skipped for being published already (if
    their COG is still there), by name.
    """
    layers = []
    jobs = batch.jobs.filter(kind=KIND, status=CngLiteJobStatus.COMPLETED)
    for job in jobs:
        key = _data_key(job)
        if key:
            layers.append(_layer(job.source_name, key))
    for item in batch.skipped:
        target = item.get("target")
        if item.get("kind") != KIND or not target:
            continue
        key = f"{target}/{posixpath.basename(target)}.tif"
        try:
            s3_client.get_object_info(key)
        except Exception:
            continue
        layers.append(_layer(item["name"], key))
    return sorted(layers, key=lambda layer: layer["key"])


def _data_key(job: CngLiteJob):
    """The key of a completed COG job's original-CRS COG (not its _3857 one, nor the thumbnail)."""
    for output in job.output_keys or []:
        name = output.get("name", "")
        if name.lower().endswith(".tif") and not name.lower().endswith("_3857.tif"):
            return output.get("key")
    return None


def vrt_folder(layers, name):
    """Where the VRT collection goes: `name` in the folder the layers' folders share."""
    parents = [posixpath.dirname(layer["folder"]) for layer in layers]
    shared = _common_folder(parents)
    return f"{shared}/{vrt_id(name)}" if shared else vrt_id(name)


def vrt_key(folder, filename):
    """The VRT file's key: beside the layers' folders, in the VRT collection folder's parent."""
    return posixpath.join(posixpath.dirname(folder), filename)


def _common_folder(folders):
    parts = [folder.split("/") if folder else [] for folder in folders]
    common = []
    for level in zip(*parts, strict=False):
        if len(set(level)) != 1:
            break
        common.append(level[0])
    return "/".join(common)


def _fetch_header(s3_client, key, path):
    """Write the start of `key` to `path` (as much as GDAL needs); returns its `gdalinfo`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    error = None
    for limit in HEADER_READS:
        body = s3_client.get_object_stream(key, f"bytes=0-{limit - 1}")
        try:
            data = body.read()
        finally:
            body.close()
        path.write_bytes(data)
        try:
            return mosaic.read_header(path)
        except ValueError as exc:
            error = exc
        if len(data) < limit:
            break  # the whole file: a bigger read wouldn't help
    raise error


def _bbox(header):
    """A raster's WGS84 bounding box, from its `gdalinfo`."""
    try:
        ring = header["wgs84Extent"]["coordinates"][0]
    except (KeyError, IndexError, TypeError):
        return None
    lons, lats = [point[0] for point in ring], [point[1] for point in ring]
    return [min(lons), min(lats), max(lons), max(lats)]


def _signature(header):
    """What rasters must share to be in one VRT: CRS, band count and data types.

    Not nodata, as a mosaic's tiles must: each source keeps its own in a VRT.
    """
    signature = mosaic._signature(header)
    return {key: signature[key] for key in ("crs", "bands", "types")}


def _group_alike(layers, headers):
    """The layers whose rasters can share one VRT, and why the others can't.

    The largest set with one CRS, band count and data type (the first wins a
    tie); returns (alike, [(layer, reason)] left out).
    """
    groups = {}
    for layer in layers:
        signature = _signature(headers[layer["key"]])
        groups.setdefault(repr(sorted(signature.items(), key=str)), []).append(layer)
    best = max(groups.values(), key=len)
    reference = headers[best[0]["key"]]
    left_out = []
    for group in groups.values():
        if group is best:
            continue
        for layer in group:
            left_out.append((layer, _why_unlike(headers[layer["key"]], reference)))
    return best, left_out


def _why_unlike(header, reference):
    found, expected = _signature(header), _signature(reference)
    if not found["crs"]:
        return "no coordinate reference system"
    if found["crs"] != expected["crs"]:
        return f"in {mosaic._crs_label(header)}, not {mosaic._crs_label(reference)}"
    if found["bands"] != expected["bands"]:
        return f"{found['bands']} band(s), not {expected['bands']}"
    return (
        f"data type {', '.join(map(str, found['types']))}, "
        f"not {', '.join(map(str, expected['types']))}"
    )


def build_vrt(s3_client, layers, folder, filename):
    """Build the VRT of `layers`' COGs, to be put beside `folder` (see vrt_key).

    Returns (the VRT's bytes, the layers it covers, [(layer, why)] left out, the
    covered rasters' WGS84 bounding boxes, their `gdalinfo` headers). The layers
    whose rasters differ from most (CRS, bands, data type) are left out. Raises
    ValueError if GDAL can't build it.
    """
    os.makedirs(settings.UPLOAD_TEMP_DIR, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=settings.UPLOAD_TEMP_DIR) as scratch:
        root = Path(scratch)

        def header(layer):
            return layer["key"], _fetch_header(s3_client, layer["key"], root / layer["key"])

        with ThreadPoolExecutor(max_workers=HEADER_WORKERS) as pool:
            headers = dict(pool.map(header, layers))
        covered, left_out = _group_alike(layers, headers)
        base = posixpath.dirname(folder)
        workdir = root / base
        workdir.mkdir(parents=True, exist_ok=True)
        mosaic._gdal(
            "gdalbuildvrt",
            "-resolution",
            "highest",
            filename,
            *(posixpath.relpath(layer["key"], base or ".") for layer in covered),
            cwd=workdir,
        )
        extents = [_bbox(headers[layer["key"]]) for layer in covered]
        covered_headers = [headers[layer["key"]] for layer in covered]
        return (workdir / filename).read_bytes(), covered, left_out, extents, covered_headers


def overview_filename(vrt_filename):
    """The overview COG's file name, beside the VRT: `<vrt name>_overview.tif`."""
    return f"{posixpath.splitext(vrt_filename)[0]}_overview.tif"


def _overview_size(width, height, max_size):
    """(width, height, factor) of the overview of a `width` x `height` VRT, its longest
    side at most `max_size`; None when the VRT isn't larger than that already."""
    factor = math.ceil(max(width, height) / max_size)
    if factor < 2:
        return None
    return math.ceil(width / factor), math.ceil(height / factor), factor


def _pixels_read(header, factor):
    """About how many pixels the overview reads from one raster: its smallest level
    (itself or one of its internal overviews) still 1/`factor` of its width or more -
    the one GDAL picks. An overestimate for a raster coarser than the VRT."""
    width, height = header["size"]
    bands = header.get("bands") or [{}]
    levels = [(width, height)]
    levels += [tuple(overview["size"]) for overview in bands[0].get("overviews", [])]
    return min(w * h for w, h in levels if w * factor >= width)


def _source_path(s3_client, key, expiry=OVERVIEW_URL_EXPIRY):
    """How GDAL reads `key` from the bucket: a presigned /vsicurl/ URL."""
    url = s3_client.generate_presigned_url(key, expiration=expiry)
    return f"/vsicurl/{url}"


def remote_vrt(s3_client, vrt_body, vrt_key, expiry=OVERVIEW_URL_EXPIRY):
    """The VRT `vrt_body` (at `vrt_key`), its relative paths made presigned /vsicurl/ URLs.

    So it opens anywhere - here, or on CloudNativeGIS - without the
    bucket's credentials, for `expiry` seconds.
    """
    root = ET.fromstring(vrt_body)
    base = posixpath.dirname(vrt_key)
    for source in root.iter("SourceFilename"):
        if source.get("relativeToVRT") == "1":
            key = posixpath.normpath(posixpath.join(base, source.text or ""))
            source.text = _source_path(s3_client, key, expiry)
            source.set("relativeToVRT", "0")
    return ET.tostring(root)


def _gdal_env(source_count):
    """GDAL's settings for reading `source_count` remote COGs through one VRT."""
    return {
        **os.environ,
        # Presigned URLs: there is no folder to list, and each listing is a request.
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "GDAL_MAX_DATASET_POOL_SIZE": str(source_count + 100),
        "VSI_CACHE": "TRUE",
        "GDAL_HTTP_MULTIPLEX": "YES",
        "GDAL_HTTP_MAX_RETRY": "3",
        "GDAL_HTTP_RETRY_DELAY": "1",
        "GDAL_NUM_THREADS": "ALL_CPUS",
    }


def build_overview(s3_client, vrt_body, vrt_key, headers, workdir):
    """Build the low-resolution overview COG of the VRT `vrt_body` (at `vrt_key`) in `workdir`.

    `headers` are the covered rasters' `gdalinfo`. The VRT's tiles are read
    from the bucket, through their own internal overviews. Returns its path,
    or None when it isn't worth it (the VRT isn't larger than
    settings.RASTER_OVERVIEW_MAX_SIZE) or would read too much
    (OVERVIEW_READ_MAX_PIXELS). Raises ValueError if GDAL fails.
    """
    root = ET.fromstring(vrt_body)
    size = _overview_size(
        int(root.get("rasterXSize")),
        int(root.get("rasterYSize")),
        settings.RASTER_OVERVIEW_MAX_SIZE,
    )
    if size is None:
        return None
    width, height, factor = size
    read = sum(_pixels_read(header, factor) for header in headers)
    if read > OVERVIEW_READ_MAX_PIXELS:
        logger.warning(
            "No overview for %s: it would read %d pixels (the tiles lack overviews)",
            vrt_key,
            read,
        )
        return None
    remote = workdir / "remote.vrt"
    remote.write_bytes(remote_vrt(s3_client, vrt_body, vrt_key))
    output = workdir / "overview.tif"
    command = [
        "gdal_translate",
        *("-of", "COG", "-outsize", str(width), str(height)),
        *("-co", "COMPRESS=DEFLATE", "-co", "BLOCKSIZE=512", "-co", "BIGTIFF=IF_SAFER"),
        str(remote),
        str(output),
    ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=OVERVIEW_TIMEOUT,
            check=False,
            env=_gdal_env(len(headers)),
        )
    except FileNotFoundError as exc:
        raise ValueError("gdal_translate isn't installed on the CloudBench server.") from exc
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"gdal_translate took longer than {OVERVIEW_TIMEOUT}s") from exc
    if result.returncode != 0:
        # Its errors may quote a presigned URL: never its signature.
        error = re.sub(r"\?[^\s'\"]*", "?...", result.stderr.strip())
        raise ValueError(f"gdal_translate failed: {error[-500:]}")
    return output


def link_overview(vrt_body, filename):
    """`vrt_body` with `filename` (beside the VRT) as every band's <Overview>.

    An explicit element, not a `.vrt.ovr` sidecar: GDAL only finds a sidecar
    by listing the folder, which GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR (what
    the README recommends) turns off.
    """
    root = ET.fromstring(vrt_body)
    for number, band in enumerate(root.findall("VRTRasterBand"), start=1):
        overview = ET.SubElement(band, "Overview")
        source = ET.SubElement(overview, "SourceFilename", relativeToVRT="1")
        source.text = filename
        ET.SubElement(overview, "SourceBand").text = band.get("band", str(number))
    ET.indent(root)
    return ET.tostring(root) + b"\n"


def publish_overview(s3_client, vrt_body, vrt_key, headers):
    """Build and upload a large VRT's overview beside it; returns (the VRT's bytes, the overview).

    The bytes link the overview when there is one, which is then
    {filename, file}; otherwise they are `vrt_body` and it is None - fewer
    than settings.RASTER_OVERVIEW_MIN_TILES rasters, a VRT small enough, or
    building/uploading it failed (logged: a VRT without one still works).
    """
    if len(headers) < settings.RASTER_OVERVIEW_MIN_TILES:
        return vrt_body, None
    filename = overview_filename(posixpath.basename(vrt_key))
    key = posixpath.join(posixpath.dirname(vrt_key), filename)
    try:
        os.makedirs(settings.UPLOAD_TEMP_DIR, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=settings.UPLOAD_TEMP_DIR) as scratch:
            path = build_overview(s3_client, vrt_body, vrt_key, headers, Path(scratch))
            if path is None:
                return vrt_body, None
            body = path.read_bytes()
        s3_client.put_object(key=key, body=body, content_type=portolan.COG_MEDIA_TYPE)
    except Exception:
        logger.warning("Couldn't build the overview of %s", vrt_key, exc_info=True)
        return vrt_body, None
    return link_overview(vrt_body, filename), {"filename": filename, "file": portolan.file_of(body)}


def existing_dataset(s3_client, folder):
    """`folder`'s raster dataset collection.json, or None if it doesn't hold one."""
    try:
        collection = json.loads(s3_client.get_object(f"{folder}/collection.json"))
    except Exception:
        return None
    if any(link.get("rel") == "item" for link in collection.get("links", [])):
        return collection
    return None


def _dataset_tiles(batch, s3_client, folder, existing=None):
    """The dataset's tiles: [{folder, item}], each once.

    Those `existing` (the dataset's collection.json, from an earlier batch)
    links, then the batch's own: converted, or skipped for being published
    already. A tile converted again keeps its place.
    """
    folders = [
        posixpath.dirname(posixpath.normpath(posixpath.join(folder, link["href"])))
        for link in (existing or {}).get("links", [])
        if link.get("rel") == "item" and link.get("href")
    ]
    jobs = batch.jobs.filter(kind=KIND, status=CngLiteJobStatus.COMPLETED).order_by(
        "created_at", "source_name"
    )
    for job in jobs:
        key = _data_key(job)
        if key:
            folders.append(posixpath.dirname(key))
    folders += [
        item["target"] for item in batch.skipped if item.get("kind") == KIND and item.get("target")
    ]

    def read(tile_folder):
        key = f"{tile_folder}/{posixpath.basename(tile_folder)}.json"
        try:
            return {"folder": tile_folder, "item": json.loads(s3_client.get_object(key))}
        except Exception:
            logger.warning("Raster dataset tile %s: couldn't read its item", tile_folder)
            return None

    with ThreadPoolExecutor(max_workers=HEADER_WORKERS) as pool:
        return [tile for tile in pool.map(read, dict.fromkeys(folders)) if tile]


def _tile_layer(tile):
    """A tile as a VRT layer: {title, folder, key} (see raster_layers)."""
    item = tile["item"]
    href = item.get("assets", {}).get("data", {}).get("href")
    if not href:
        return None
    return {
        "title": item.get("properties", {}).get("title") or item.get("id"),
        "folder": tile["folder"],
        "key": posixpath.normpath(posixpath.join(tile["folder"], href)),
    }


def _is_ours_dataset(s3_client, folder):
    """Whether `folder` has no collection.json yet, or one a raster dataset made before.

    Unlike `_is_ours` (the VRT's own, dedicated, otherwise-empty subfolder),
    `folder` here is the dataset's shared folder - it already holds every
    tile's own subfolder by the time this runs, so that alone says nothing;
    only an unrelated collection.json already there is a problem.
    """
    try:
        collection = json.loads(s3_client.get_object(f"{folder}/collection.json"))
    except Exception:
        return True
    return any(link.get("rel") == "item" for link in collection.get("links", []))


def build_collection_json(
    *,
    folder,
    title,
    license_id,
    license_url,
    provider_name,
    host,
    layers,
    vrt,
    bbox,
    parent_folder="",
    overview=None,
) -> dict[str, Any]:
    """The VRT collection's collection.json: the VRT asset, a `related` link per layer.

    `overview` is the VRT's low-resolution overview ({filename, file}), if it has one.

    `parent_folder` is the batch's shared sub-catalog the VRT nests in
    ("" - the bucket's top level - when there isn't one): the layer links
    up to it, not necessarily straight to the root.
    """
    parent_depth = (
        folder.count("/") - parent_folder.count("/") if parent_folder else folder.count("/") + 1
    )
    links: list[dict[str, Any]] = [
        {"rel": "root", "href": portolan_mosaic._root_href(folder.count("/") + 1)},
        {"rel": "parent", "href": portolan_mosaic._root_href(parent_depth)},
        {"rel": "agents", "href": "./AGENTS.md", "title": "Guidance for AI agents"},
        {"rel": "describedby", "href": "./README.md", "title": "Human-readable documentation"},
    ]
    for link, media_type in zip(
        links, ["application/json"] * 2 + ["text/markdown"] * 2, strict=True
    ):
        link["type"] = media_type
    license_link = portolan.license_link(license_id, license_url)
    if license_link:
        links.append(license_link)
    links += [
        {
            "rel": "related",
            "href": f"{posixpath.relpath(layer['folder'], folder)}/collection.json",
            "type": "application/json",
            "title": layer["title"],
        }
        for layer in layers
    ]
    assets = {
        ASSET_KEY: portolan_mosaic._asset(
            f"../{vrt['filename']}",
            portolan_mosaic.VRT_MEDIA_TYPE,
            "metadata",
            f"{title} (GDAL VRT of {len(layers)} rasters)",
            vrt["file"],
        )
    }
    if overview:
        assets[OVERVIEW_ASSET_KEY] = portolan_mosaic.overview_asset(
            f"../{overview['filename']}", title, overview["file"]
        )
    return {
        "type": "Collection",
        "stac_version": "1.1.0",
        "stac_extensions": [portolan.PORTOLAN_SCHEMA, portolan.FILE_SCHEMA],
        "id": folder,
        "title": title,
        "description": f"{title}: a GDAL VRT of {len(layers)} Cloud Optimized GeoTIFFs, "
        "converted by a CloudBench bulk upload.",
        "license": license_id,
        "providers": portolan.providers(host, provider_name),
        "extent": {
            "spatial": {"bbox": [portolan.wgs84_bbox(bbox) or [-180.0, -90.0, 180.0, 90.0]]},
            "temporal": {"interval": [[portolan._now_iso(), None]]},
        },
        "assets": assets,
        "links": links,
        "updated": portolan._now_iso(),
    }


def build_readme(
    *, title, filename, layers, license_id, license_url, folder, overview_filename=None
):
    lines = [
        f"# {title}",
        "",
        f"A GDAL VRT of {len(layers)} Cloud Optimized GeoTIFFs, made by a CloudBench bulk "
        f"upload on {portolan._now_iso()[:10]}. Each is also a layer of its own.",
        "",
        "> AI agents: see [AGENTS.md](./AGENTS.md).",
        "",
    ]
    if license_id != "other":
        lines.append(f"**License:** {license_id}")
    elif license_url:
        lines.append(f"**License:** {license_url}")
    else:
        lines.append(
            f"**License:** not specified (see [{portolan.UNSPECIFIED_LICENSE_FILE}]"
            f"(./{portolan.UNSPECIFIED_LICENSE_FILE}))"
        )
    lines += [
        "",
        "## Quick start",
        "",
        f"Open [`{filename}`](../{filename}) (beside this folder) to use every raster below as one. Its paths are "
        "relative to it, so it works straight from the bucket, e.g. in QGIS or with GDAL:",
        "",
        "```",
        f"gdalinfo /vsis3/<bucket>/<path to the folder above this one>/{filename}",
        "```",
        "",
        "Only the parts you view are read.",
        "",
        *_relative_to_parent(
            portolan_mosaic.gdal_access_lines(
                vrt_path=f"<path to the folder above this one>/{filename}",
                tile_count=len(layers),
                overview_filename=overview_filename,
            )
        ),
        "## Rasters",
        "",
    ]
    for layer in layers:
        lines.append(
            f"- [{layer['title']}]({posixpath.relpath(layer['folder'], folder)}/collection.json)"
        )
    lines.append("")
    return "\n".join(lines)


def _relative_to_parent(lines):
    """README lines linking files beside this folder's VRT: those are one folder up."""
    return [line.replace("](./", "](../") for line in lines]


def build_agents_md(*, title, filename, count, overview_filename=None):
    overview = (
        f"- `../{overview_filename}`: a low-resolution COG of the whole raster, linked from "
        "the VRT as its overview (GDAL reads it when zoomed out). A display rendering: use "
        "the rasters for analysis.\n"
        if overview_filename
        else ""
    )
    return (
        f"# {title}: guidance for AI agents\n\n"
        f"A STAC collection holding a GDAL VRT of {count} raster layers. The rasters are "
        "collections of their own (see its `related` links); this one adds the VRT only.\n\n"
        "## Files\n\n"
        f"- `../{filename}`: a GDAL VRT listing every raster's COG, with paths relative to it. "
        "Open it to read them as one raster; GDAL fetches only what a read needs. It is an "
        "alternate: each raster's own COG is the data.\n"
        f"{overview}"
        "- `./collection.json`: the collection, with a `related` link per raster.\n\n"
        "## How to use\n\n"
        + portolan_mosaic.gdal_agents_lines(
            vrt_path=f"<path to the folder above this one>/{filename}", tile_count=count
        )
        + "- Don't download the rasters: COGs support HTTP range reads.\n"
    )


def _holds_anything(s3_client, folder):
    return bool(s3_client.list_objects(prefix=f"{folder}/", delimiter="", max_keys=1)["objects"])


def _exists(s3_client, key):
    try:
        s3_client.get_object_info(key)
    except Exception:
        return False
    return True


def _is_ours(s3_client, folder):
    """Whether `folder` holds nothing, or only a VRT collection a bulk upload made before."""
    if not _holds_anything(s3_client, folder):
        return True
    try:
        collection = json.loads(s3_client.get_object(f"{folder}/collection.json"))
    except Exception:
        return False
    return ASSET_KEY in collection.get("assets", {}) and not any(
        link.get("rel") == "item" for link in collection.get("links", [])
    )


def _steps(report, count):
    """`report` called with the build's current step, for `count` rasters."""
    report = report or (lambda _message: None)

    def step(name):
        if name == "read":
            report(f"Reading the {count} GeoTIFFs")
        elif name == "overview" and count >= settings.RASTER_OVERVIEW_MIN_TILES:
            report("Building the low-resolution overview (several minutes for many tiles)")
        elif name == "publish":
            report("Publishing to the catalog")

    return step


def publish(batch, report=None):
    """Build and publish the batch's VRT collection; returns the batch's new `vrt` state.

    {state: done, folder, key, count, leftOut} - or `skipped`, with why (fewer
    than two converted rasters, or nothing alike), or `failed`. `report` is
    called with each step's message.
    """
    if batch.connection_id is None:
        return {"state": FAILED, "message": "The S3 connection was deleted."}
    owner = batch.owner
    s3_client = get_s3_client(str(batch.connection_id), owner)
    layers = raster_layers(batch, s3_client)
    if len(layers) < MIN_RASTERS:
        return {
            "state": SKIPPED,
            "message": "No VRT: fewer than two GeoTIFFs were converted or already published.",
        }
    folder = vrt_folder(layers, batch.vrt_name)
    filename = f"{posixpath.basename(folder)}.vrt"
    key = vrt_key(folder, filename)
    # The layers' shared folder (empty at the bucket's top level): the VRT
    # nests in its batch's sub-catalog too, so it doesn't surface outside it.
    batch_folder = posixpath.dirname(folder)
    if not _is_ours(s3_client, folder) or (
        not _holds_anything(s3_client, folder) and _exists(s3_client, key)
    ):
        return {
            "state": FAILED,
            "message": f'"{folder}" or "{key}" already holds something else: pick another VRT name.',
        }
    step = _steps(report, len(layers))
    step("read")
    body, covered, left_out, extents, headers = build_vrt(s3_client, layers, folder, filename)
    if len(covered) < MIN_RASTERS:
        why = "; ".join(f"{layer['title']} is {reason}" for layer, reason in left_out[:3])
        return {"state": SKIPPED, "message": f"No VRT: the rasters aren't alike ({why})."}
    step("overview")
    # Uploaded before the VRT that links it.
    body, overview = publish_overview(s3_client, body, key, headers)
    overview_name = overview["filename"] if overview else None
    step("publish")

    title = portolan.prettify(posixpath.basename(folder))
    license_id = portolan.normalize_license(batch.license)
    license_url = batch.license_url if license_id == "other" else ""
    vrt = {"filename": filename, "file": portolan.file_of(body)}
    collection = build_collection_json(
        folder=folder,
        parent_folder=batch_folder,
        title=title,
        license_id=license_id,
        license_url=license_url,
        provider_name=_provider_name(owner),
        host=portolan.host_provider(
            s3_client.bucket_url,
            name=settings.PORTOLAN_HOST_NAME,
            email=host_contact_email(batch.connection_id),
        ),
        layers=covered,
        vrt=vrt,
        bbox=portolan_mosaic.union_bbox([extent for extent in extents if extent]),
        overview=overview,
    )
    files = [
        ("collection.json", portolan_mosaic.dumps(collection), "application/json"),
        (
            "README.md",
            build_readme(
                title=title,
                filename=filename,
                layers=covered,
                license_id=license_id,
                license_url=license_url,
                folder=folder,
                overview_filename=overview_name,
            ).encode("utf-8"),
            "text/markdown",
        ),
        (
            "AGENTS.md",
            build_agents_md(
                title=title,
                filename=filename,
                count=len(covered),
                overview_filename=overview_name,
            ).encode("utf-8"),
            "text/markdown",
        ),
    ]
    if license_id == "other" and not license_url:
        files.append(
            (
                portolan.UNSPECIFIED_LICENSE_FILE,
                portolan.build_unspecified_license_md(title).encode("utf-8"),
                "text/markdown",
            )
        )
    s3_client.put_object(key=key, body=body, content_type=portolan_mosaic.VRT_MEDIA_TYPE)
    for relative, content, content_type in files:
        s3_client.put_object(key=f"{folder}/{relative}", body=content, content_type=content_type)
    # Where the first version kept it: inside the folder, with paths that didn't open from S3.
    with contextlib.suppress(Exception):
        s3_client.delete_object(f"{folder}/{filename}")
    if batch_folder:
        portolan.ensure_sub_catalog(
            s3_client,
            catalog_folder=batch_folder,
            catalog_title=portolan.prettify(posixpath.basename(batch_folder)),
            catalog_description=f"Layers from {batch.source_prefix}, uploaded via CloudBench.",
            folder=folder,
            title=title,
        )
    else:
        portolan.ensure_root_catalog(s3_client, folder=folder, title=title)
    state = {
        "state": DONE,
        "folder": folder,
        "key": vrt_key(folder, filename),
        "count": len(covered),
        "leftOut": [{"name": layer["title"], "reason": reason} for layer, reason in left_out],
    }
    if overview:
        state["overview"] = posixpath.join(posixpath.dirname(key), overview["filename"])
    state["message"] = f"VRT of {len(covered)} rasters: {state['key']}"
    if overview:
        state["message"] += ", with a low-resolution overview"
    if left_out:
        state["message"] += f" ({len(left_out)} left out: not alike)"
    return state


def dataset_layers(batch, s3_client):
    """(folder, tiles, layers) of the batch's raster dataset, by key.

    `tiles` as _dataset_tiles gives them, and those with a COG as VRT `layers`.
    Raises ValueError if the folder holds something else.
    """
    folder = batch.destination_prefix.rstrip("/")
    if not _is_ours_dataset(s3_client, folder):
        raise ValueError(f'"{folder}" already holds something else than a raster dataset.')
    tiles = _dataset_tiles(batch, s3_client, folder, existing_dataset(s3_client, folder))
    layers = sorted(
        (layer for layer in map(_tile_layer, tiles) if layer), key=lambda layer: layer["key"]
    )
    return folder, tiles, layers


def _build_dataset_vrt(s3_client, folder, layers, step):
    """Build and upload the dataset's VRT and overview here; as CloudNativeGIS's `built`."""
    vrt_name = f"{posixpath.basename(folder)}.vrt"
    step("read")
    body, covered, left_out, _extents, headers = build_vrt(
        s3_client, layers, f"{folder}/{vrt_name}", vrt_name
    )
    step("overview")
    # Uploaded before the VRT that links it.
    body, overview = publish_overview(s3_client, body, f"{folder}/{vrt_name}", headers)
    s3_client.put_object(
        key=f"{folder}/{vrt_name}", body=body, content_type=portolan_mosaic.VRT_MEDIA_TYPE
    )
    return {
        "vrt": {"filename": vrt_name, "file": portolan.file_of(body)},
        "overview": overview,
        "covered": len(covered),
        "leftOut": [
            {"name": posixpath.relpath(layer["key"], folder), "reason": reason}
            for layer, reason in left_out
        ],
    }


def publish_raster_dataset(batch, report=None, built=None):
    """Build and publish the batch's raster dataset: one collection, one STAC item per tile.

    A dataset already in the folder (an earlier batch's, e.g. the folder's
    previous page of files) grows: its tiles stay, the batch's are added, and
    the VRT, overview and item mirror are rebuilt from them all.

    `built` is the VRT and overview CloudNativeGIS already built and uploaded
    (see bulk_dataset): {vrt, overview, covered, leftOut}. Without it they are
    built here. `report` is called with each step's message.
    """
    if batch.connection_id is None:
        return {"state": FAILED, "message": "The S3 connection was deleted."}
    owner = batch.owner
    s3_client = get_s3_client(str(batch.connection_id), owner)
    try:
        folder, tiles, layers = dataset_layers(batch, s3_client)
    except ValueError as exc:
        return {"state": FAILED, "message": str(exc)}
    batch_folder = posixpath.dirname(folder)
    if not tiles:
        return {"state": FAILED, "message": "No dataset: nothing converted."}

    step = _steps(report, len(layers))
    if built is None:
        built = _build_dataset_vrt(s3_client, folder, layers, step)
    step("publish")
    vrt, overview = built["vrt"], built["overview"]
    vrt_name = vrt["filename"]
    overview_name = overview["filename"] if overview else None
    titles = {posixpath.relpath(layer["key"], folder): layer["title"] for layer in layers}

    title = portolan.prettify(posixpath.basename(folder))
    license_id = portolan.normalize_license(batch.license)
    license_url = batch.license_url if license_id == "other" else ""
    items = [tile["item"] for tile in tiles]
    collection_tiles = [
        {
            "id": item["id"],
            "title": item["properties"]["title"],
            "bbox": item["bbox"],
            "datetime": item["properties"]["datetime"],
        }
        for item in items
    ]
    style_target = f"{collection_tiles[0]['id']}/{collection_tiles[0]['id']}.tif"
    style = portolan_mosaic.dumps(portolan.default_style_for_cog(style_target))

    # No pixels are merged for a preview, so the first tile's own thumbnail
    # (every tile renders one, see cog.assets_for) stands in for the dataset's.
    thumbnail = None
    try:
        thumbnail_body = s3_client.get_object(f"{tiles[0]['folder']}/{portolan.THUMBNAIL_FILENAME}")
    except Exception:
        thumbnail_body = None
    if thumbnail_body:
        s3_client.put_object(
            key=f"{folder}/{portolan.THUMBNAIL_FILENAME}",
            body=thumbnail_body,
            content_type=portolan.THUMBNAIL_MEDIA_TYPE,
        )
        thumbnail = {
            "filename": portolan.THUMBNAIL_FILENAME,
            "file": portolan.file_of(thumbnail_body),
        }

    os.makedirs(settings.UPLOAD_TEMP_DIR, exist_ok=True)
    publish_dir = Path(tempfile.mkdtemp(dir=settings.UPLOAD_TEMP_DIR))
    try:
        mirror_path = publish_dir / portolan_mosaic.MIRROR_FILENAME
        mirror = None
        try:
            portolan_mosaic.write_item_mirror(items, mirror_path)
            mirror_body = mirror_path.read_bytes()
            mirror = {"filename": mirror_path.name, "file": portolan.file_of(mirror_body)}
            s3_client.put_object(
                key=f"{folder}/{mirror_path.name}",
                body=mirror_body,
                content_type=portolan.PARQUET_MEDIA_TYPE,
            )
        except Exception:
            logger.warning(
                "Raster dataset %s: couldn't write its item mirror", folder, exc_info=True
            )
    finally:
        shutil.rmtree(publish_dir, ignore_errors=True)

    host = portolan.host_provider(
        s3_client.bucket_url,
        name=settings.PORTOLAN_HOST_NAME,
        email=host_contact_email(batch.connection_id),
    )
    collection = portolan_mosaic.build_collection_json(
        folder=folder,
        title=title,
        license_id=license_id,
        license_url=license_url,
        provider_name=_provider_name(owner),
        host=host,
        tiles=collection_tiles,
        vrt=vrt,
        visual=None,
        thumbnail=thumbnail,
        mirror=mirror,
        style_file=portolan.file_of(style),
        overview=overview,
    )
    readme = portolan_mosaic.build_readme(
        title=title,
        vrt_filename=vrt_name,
        visual_filename=None,
        tiles=collection_tiles,
        license_id=license_id,
        license_url=license_url,
        bbox=collection["extent"]["spatial"]["bbox"][0],
        thumbnail=thumbnail is not None,
        mirror_filename=mirror["filename"] if mirror else None,
        overview_filename=overview_name,
    )
    agents = portolan_mosaic.build_agents_md(
        title=title,
        vrt_filename=vrt_name,
        visual_filename=None,
        tile_count=len(collection_tiles),
        mirror_filename=mirror["filename"] if mirror else None,
        overview_filename=overview_name,
    )
    files = [
        ("collection.json", portolan_mosaic.dumps(collection), "application/json"),
        ("README.md", readme.encode("utf-8"), "text/markdown"),
        ("AGENTS.md", agents.encode("utf-8"), "text/markdown"),
        (portolan.STYLE_KEY, style, portolan.STYLE_MEDIA_TYPE),
    ]
    if license_id == "other" and not license_url:
        files.append(
            (
                portolan.UNSPECIFIED_LICENSE_FILE,
                portolan.build_unspecified_license_md(title).encode("utf-8"),
                "text/markdown",
            )
        )
    for relative, content, content_type in files:
        s3_client.put_object(key=f"{folder}/{relative}", body=content, content_type=content_type)
    if batch_folder:
        portolan.ensure_sub_catalog(
            s3_client,
            catalog_folder=batch_folder,
            catalog_title=portolan.prettify(posixpath.basename(batch_folder)),
            catalog_description=f"Layers from {batch.source_prefix}, uploaded via CloudBench.",
            folder=folder,
            title=title,
        )
    else:
        portolan.ensure_root_catalog(s3_client, folder=folder, title=title)
    state = {
        "state": DONE,
        "folder": folder,
        "key": f"{folder}/collection.json",
        "count": len(collection_tiles),
        "leftOut": [
            {"name": titles.get(item["name"], item["name"]), "reason": item["reason"]}
            for item in built["leftOut"]
        ],
    }
    if overview:
        state["overview"] = f"{folder}/{overview['filename']}"
    state["message"] = f"Dataset of {len(collection_tiles)} tiles: {state['key']}"
    if overview:
        state["message"] += ", with a low-resolution overview"
    if built["leftOut"]:
        state["message"] += f" ({len(built['leftOut'])} left out of the VRT: not alike)"
    return state
