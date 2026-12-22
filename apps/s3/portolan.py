"""Generates a Portolan-shaped catalog for every uploaded layer.

See https://github.com/portolan-sdi/portolan-spec. Each converted layer
becomes a Portolan "single-file collection": its own folder holding
collection.json, README.md, AGENTS.md, a default MapLibre style, and the
data file(s) themselves. This is a deliberately trimmed subset of the
full spec — no checksums, thumbnails, or multi-language support yet.
"""

import contextlib
import hashlib
import json
import logging
import posixpath
import re
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from django.conf import settings

try:
    import fcntl
except ImportError:  # Windows: no flock - the thread lock alone, see _CatalogLock
    fcntl = None

logger = logging.getLogger(__name__)

PORTOLAN_SCHEMA = "https://schemas.portolan-sdi.org/portolan/v0.2.0/schema.json"
WEB_MAP_LINKS_SCHEMA = "https://stac-extensions.github.io/web-map-links/v1.3.0/schema.json"
TABLE_SCHEMA = "https://stac-extensions.github.io/table/v1.2.0/schema.json"
FILE_SCHEMA = "https://stac-extensions.github.io/file/v2.1.0/schema.json"
POINTCLOUD_SCHEMA = "https://stac-extensions.github.io/pointcloud/v1.0.0/schema.json"
STYLE_MEDIA_TYPE = "application/vnd.mapbox.style+json"
STYLE_KEY = "styles/default.json"
# Multihash prefix for SHA-256: function code 0x12, digest length 0x20 (32 bytes).
_SHA256_MULTIHASH_PREFIX = "1220"
CATALOG_KEY = "catalog.json"


class _CatalogLock:
    """Catalog read-modify-writes one at a time - across threads *and* processes."""

    def __init__(self):
        self._thread_lock = threading.RLock()
        self._depth = 0
        self._file = None

    def __enter__(self):
        self._thread_lock.acquire()
        try:
            if self._depth == 0:
                self._file = _lock_catalog_file()
            self._depth += 1
        except BaseException:
            self._thread_lock.release()
            raise
        return self

    def __exit__(self, *_exc):
        try:
            self._depth -= 1
            if self._depth == 0 and self._file is not None:
                self._file.close()  # closing it releases the flock
                self._file = None
        finally:
            self._thread_lock.release()
        return False


def catalog_lock_path() -> Path:
    return Path(settings.CLOUDBENCH_CACHE_DIR) / "locks" / "portolan-catalog.lock"


def _lock_catalog_file():
    """An open file holding the exclusive flock, waited for; None if there's no flock."""
    if fcntl is None:
        return None
    path = catalog_lock_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+b")
    except OSError:
        logger.warning("Can't open %s: catalog updates locked per process only", path)
        return None
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
    except BaseException:
        handle.close()
        raise
    return handle


_CATALOG_LOCK = _CatalogLock()

# SPDX ids offered in the upload dialog; "other" is the safe default when
# the uploader doesn't know (or the source data doesn't specify) a license,
# and also covers any license outside this list, given by URL.
LICENSE_CHOICES = [
    {"id": "other", "label": "Other / not specified"},
    {"id": "CC0-1.0", "label": "CC0 1.0 (Public Domain)"},
    {"id": "CC-BY-4.0", "label": "CC BY 4.0"},
    {"id": "CC-BY-SA-4.0", "label": "CC BY-SA 4.0"},
    {"id": "ODbL-1.0", "label": "ODbL 1.0"},
]
DEFAULT_LICENSE = "other"
# STAC 1.1's deprecated "proprietary", which Portolan forbids — older jobs
# (and clients) may still carry it, so it's published as "other" instead.
_FORBIDDEN_LICENSES = {"proprietary"}
# Where a layer licensed "other" without a URL points its license link.
UNSPECIFIED_LICENSE_FILE = "LICENSE.md"

PMTILES_MEDIA_TYPE = "application/vnd.pmtiles"
COG_MEDIA_TYPE = "image/tiff; application=geotiff; profile=cloud-optimized"
PARQUET_MEDIA_TYPE = "application/vnd.apache.parquet"
# Portolan's point cloud format (formats.md, Point Cloud).
COPC_MEDIA_TYPE = "application/vnd.laszip+copc"
THUMBNAIL_MEDIA_TYPE = "image/png"
GEOPACKAGE_MEDIA_TYPE = "application/geopackage+sqlite3"
SOURCE_FOLDER = "source"
THUMBNAIL_FILENAME = "thumbnail.png"
_THUMBNAIL_SUFFIX = "_thumbnail.png"

_MEDIA_TYPES = {
    "pmtiles": PMTILES_MEDIA_TYPE,
    "cog": COG_MEDIA_TYPE,
    "copc": COPC_MEDIA_TYPE,
}
# Kinds with a MapLibre default style: a style can't draw a point cloud.
_STYLED_KINDS = {"pmtiles", "cog"}


def pointcloud_fields(info: dict) -> dict:
    """A COPC's pc:* fields (STAC Point Cloud extension) from its info.

    `info` is CloudNativeGIS's report on the COPC: point `count` and
    `dimensions` ([{'name', 'size', 'type'}]).
    """
    fields: dict[str, Any] = {"pc:type": "lidar", "pc:encoding": "LASzip"}
    if info.get("count") is not None:
        fields["pc:count"] = info["count"]
    if info.get("dimensions"):
        fields["pc:schemas"] = [
            {"name": d["name"], "size": d["size"], "type": d["type"]} for d in info["dimensions"]
        ]
    return fields


def sha256_multihash(digest: bytes) -> str:
    """A SHA-256 digest as the hex multihash Portolan's file:checksum requires."""
    return _SHA256_MULTIHASH_PREFIX + digest.hex()


def file_of(body: bytes) -> dict:
    """{'size', 'checksum'} of a file CloudBench writes itself (see _file_fields)."""
    return {"size": len(body), "checksum": sha256_multihash(hashlib.sha256(body).digest())}


def _file_fields(asset: dict) -> dict:
    """An asset's file:checksum/file:size (File extension), if it has them.

    The data files and the style carry them. The style editor rewrites the
    style in place, so saving it records them again (see record_style):
    Portolan counts a stale checksum as a conformance failure. Regenerated
    docs are links rather than assets, and carry none.
    """
    file = asset.get("file") or {}
    fields = {}
    if file.get("checksum"):
        fields["file:checksum"] = file["checksum"]
    if file.get("size") is not None:
        fields["file:size"] = file["size"]
    return fields


def is_thumbnail_result(name: str) -> bool:
    """Whether a cng-lite result file is a layer's rendered thumbnail."""
    return name.lower().endswith(_THUMBNAIL_SUFFIX)


def thumbnail_stem(name: str) -> str:
    """The stem of the layer a "<stem>_thumbnail.png" result belongs to."""
    return name[: -len(_THUMBNAIL_SUFFIX)]


def thumbnail_asset(item: dict) -> dict:
    """A group_results asset entry for a layer's rendered thumbnail."""
    return {
        "item": item,
        "filename": THUMBNAIL_FILENAME,
        "role": "thumbnail",
        "media_type": THUMBNAIL_MEDIA_TYPE,
    }


def _asset_href(filename: str) -> str:
    """An asset's href relative to its collection folder.

    Assets normally sit in the layer's own folder ("./roads.parquet"); a
    GeoPackage's shared source is given as a path already ("../source/x.gpkg").
    """
    return filename if filename.startswith(("./", "../")) else f"./{filename}"


def _asset_media_type(asset: dict, kind: str) -> str:
    """An asset's own media type (e.g. GeoParquet), else its layer kind's default."""
    return asset.get("media_type") or _MEDIA_TYPES[kind]


def wgs84_bbox(bbox) -> list[float] | None:
    """A bbox clamped to WGS84's range, as Portolan requires of every bbox.

    A raster's extent is its pixels' outer edges, so a global grid
    reaches just past the poles and the antimeridian (e.g. -180.125).
    """
    if not bbox or len(bbox) != 4:
        return None
    west, south, east, north = (float(v) for v in bbox)
    return [max(west, -180.0), max(south, -90.0), min(east, 180.0), min(north, 90.0)]


def sanitize_layer_id(name: str) -> str:
    """Lowercase, hyphenated id — Portolan collection ids must start with a letter."""
    slug = re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if not slug or not slug[0].isalpha():
        slug = f"layer-{slug}" if slug else "layer"
    return slug


def unique_layer_id(layer_id: str, taken: set) -> str:
    """`layer_id`, or "<id>-2", "<id>-3", ... if already `taken` (then taken too).

    Layer names that differ only in case or punctuation ("Roads", "roads")
    sanitize to the same id; without this they'd share - and overwrite -
    one folder.
    """
    candidate, n = layer_id, 2
    while candidate in taken:
        candidate, n = f"{layer_id}-{n}", n + 1
    taken.add(candidate)
    return candidate


def prettify(name: str) -> str:
    """Turn a filename stem/table name into a human-readable title."""
    words = [word for word in re.split(r"[-_\s]+", name or "") if word]
    if not words:
        return name or "Untitled layer"
    return " ".join(
        word if not word.islower() and not word.isupper() else word.capitalize() for word in words
    )


def normalize_license(license_id: str | None) -> str:
    """A license id Portolan accepts: blank or forbidden ones become "other"."""
    license_id = (license_id or "").strip()
    if not license_id or license_id in _FORBIDDEN_LICENSES:
        return DEFAULT_LICENSE
    return license_id


def license_link(license_id: str, license_url: str = "") -> dict | None:
    """The `rel: license` link Portolan requires when the license is "other".

    Points at `license_url` when the uploader gave one, else at a generated
    LICENSE.md in the layer folder saying the terms aren't specified. An
    SPDX id needs no link — the id itself identifies the license text.
    """
    if license_id != "other":
        return None
    if license_url:
        return {"rel": "license", "href": license_url, "type": "text/html", "title": "License"}
    return {
        "rel": "license",
        "href": f"./{UNSPECIFIED_LICENSE_FILE}",
        "type": "text/markdown",
        "title": "License (not specified)",
    }


def build_unspecified_license_md(title: str) -> str:
    return (
        f"# License for {title}\n\n"
        "The license for this data was not specified when it was uploaded to "
        "CloudBench. Contact the data's producer or host (see `collection.json`) "
        "before reusing it.\n"
    )


def host_provider(bucket_url: str, name: str = "", email: str = "") -> dict:
    """The collection's `host` provider: where its data is served from.

    Portolan requires exactly one, with a `url` or `email` to reach it —
    the bucket URL always gives it a url. `name` defaults to the
    endpoint's hostname; `email` is an optional contact (see settings
    PORTOLAN_HOST_NAME / PORTOLAN_HOST_EMAIL).
    """
    provider = {
        "name": name or urlparse(bucket_url).hostname or bucket_url,
        "roles": ["host"],
        "url": bucket_url,
    }
    if email:
        provider["email"] = email
    return provider


def providers(host: dict | None, uploader: str) -> list[dict]:
    """A collection's providers: who produced its data, who hosts it.

    The organisation hosting the data (`host`, see host_provider) is its
    producer too: Portolan derives provenance from the two names, and a
    producer that isn't the host makes the collection a mirror, which must
    link to its upstream source (PTL-PRO-001). The uploader, who ran the
    conversion, is listed as its processor. The host comes last, as
    Portolan requires (PTL-PRV-002).
    """
    if not host:
        return [{"name": uploader, "roles": ["producer"]}]
    return [{"name": uploader, "roles": ["processor"]}, {**host, "roles": ["producer", "host"]}]


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now_iso_ms() -> str:
    """Now, to the millisecond - for a catalog's `updated`.

    Anything reading the catalog is cached on its root catalog.json's ETag
    (the STAC API, Map Explorer's layer groups), and a sub-catalog change
    only reaches it by rewriting the root with a new `updated`. At
    one-second resolution, two changes within a second (deleting two of a
    GeoPackage's layers in a row) left the root byte-identical - same ETag,
    stale layers served from the cache.
    """
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


# MapLibre doesn't match a layer to the geometries it suits: a fill layer
# closes each line into a polygon and fills it (a layer of lines then shows
# as spiky filled shapes), and a circle layer draws a circle on every vertex
# of a line or polygon. So each layer of the default style only takes its own.
POLYGONS_ONLY = ["match", ["geometry-type"], ["Polygon", "MultiPolygon"], True, False]
POINTS_ONLY = ["match", ["geometry-type"], ["Point", "MultiPoint"], True, False]


def default_style_for_pmtiles(source_layer: str, data_filename: str) -> dict:
    """`source_layer` must match the PMTiles file's own internal vector
    layer name (from its tippecanoe-written metadata), not the collection
    id — MapLibre requires an exact match or nothing renders."""
    return {
        "version": 8,
        "name": "Default style",
        "sources": {"data": {"type": "vector", "url": f"pmtiles://../{data_filename}"}},
        "layers": [
            {"id": "background", "type": "background", "paint": {"background-color": "#f8f9fa"}},
            {
                "id": "fill",
                "type": "fill",
                "source": "data",
                "source-layer": source_layer,
                "filter": POLYGONS_ONLY,
                "paint": {"fill-color": "#2d7d9b", "fill-opacity": 0.5},
            },
            {
                # Lines, and the polygons' outlines.
                "id": "line",
                "type": "line",
                "source": "data",
                "source-layer": source_layer,
                "paint": {"line-color": "#2d7d9b", "line-width": 1},
            },
            {
                # Fill/line layers draw nothing for points; without this a
                # point layer would render (and thumbnail) as empty.
                "id": "circle",
                "type": "circle",
                "source": "data",
                "source-layer": source_layer,
                "filter": POINTS_ONLY,
                "paint": {"circle-color": "#2d7d9b", "circle-radius": 3},
            },
        ],
    }


def default_style_for_cog(data_filename: str) -> dict:
    return {
        "version": 8,
        "name": "COG default",
        "sources": {
            "data": {"type": "raster", "url": f"cog://../{data_filename}", "tileSize": 256}
        },
        "layers": [{"id": "raster", "type": "raster", "source": "data"}],
    }


def build_collection_json(
    *,
    layer_id: str,
    title: str,
    description: str,
    license_id: str,
    provider_name: str,
    kind: str,
    data_assets: list,
    bbox: list | None,
    root_relative_path: str,
    parent_relative_path: str | None = None,
    collection_id: str | None = None,
    host: dict | None = None,
    license_url: str = "",
    style_filename: str = "default.json",
    style_file: dict | None = None,
    pmtiles_layers: list | None = None,
    table_info: dict | None = None,
    pointcloud_info: dict | None = None,
) -> dict:
    """`data_assets` is [{'filename', 'role', 'media_type'?}, ...] — every
    asset the layer's folder holds. A vector layer has two: its GeoParquet
    ("data") and PMTiles ("visual") files — older conversions only the
    PMTiles. A COG layer has two: the original-CRS file and its "_3857"
    rendering derivative.

    `table_info` ({'columns', 'rowCount'}) describes the GeoParquet file's
    schema, as the STAC table extension's `table:columns`. `host` is the
    `host` provider (see host_provider), the producer too, with the
    uploader as processor (see providers). `license_url` is where an "other" license's terms live
    (see license_link). `style_file` is the style's {'size', 'checksum'}
    (see file_of). A point cloud ("copc") has no style; its
    `pointcloud_info` (count, dimensions) goes on its data asset as the
    Point Cloud extension's fields."""
    bbox = wgs84_bbox(bbox) or [-180.0, -90.0, 180.0, 90.0]
    # The renderable one drives the style/pmtiles link — "visual" if there
    # is one (PMTiles, or COG's "_3857" file), else the only asset there is.
    visual = next((a for a in data_assets if a["role"] == "visual"), data_assets[0])
    has_geoparquet = any(
        _asset_media_type(asset, kind) == PARQUET_MEDIA_TYPE for asset in data_assets
    )

    assets = {}
    for asset in data_assets:
        media_type = _asset_media_type(asset, kind)
        # Portolan registers a vector layer's PMTiles through the
        # `rel: pmtiles` link rather than as an asset, the GeoParquet being
        # the data — unless there is no GeoParquet (an older conversion),
        # in which case the PMTiles is the only data there is.
        if media_type == PMTILES_MEDIA_TYPE and has_geoparquet:
            continue
        assets[asset["role"]] = {
            "href": _asset_href(asset["filename"]),
            "type": media_type,
            "title": {
                PARQUET_MEDIA_TYPE: f"{title} (GeoParquet)",
                THUMBNAIL_MEDIA_TYPE: f"{title} thumbnail",
                GEOPACKAGE_MEDIA_TYPE: f"Original GeoPackage ({posixpath.basename(asset['filename'])})",
            }.get(media_type, title),
            "roles": [asset["role"]],
            **_file_fields(asset),
            **(
                pointcloud_fields(pointcloud_info)
                if pointcloud_info is not None and media_type == COPC_MEDIA_TYPE
                else {}
            ),
        }
    if kind in _STYLED_KINDS:
        assets["style-default"] = {
            "href": f"./styles/{style_filename}",
            "type": STYLE_MEDIA_TYPE,
            "title": f"{title} default style",
            "roles": ["style", "default"],
            **_file_fields({"file": style_file}),
        }

    links: list[dict[str, Any]] = [
        {"rel": "root", "href": root_relative_path, "type": "application/json"},
        {
            "rel": "parent",
            "href": parent_relative_path or root_relative_path,
            "type": "application/json",
        },
        {
            "rel": "agents",
            "href": "./AGENTS.md",
            "type": "text/markdown",
            "title": "Guidance for AI agents",
        },
        {
            "rel": "describedby",
            "href": "./README.md",
            "type": "text/markdown",
            "title": "Human-readable documentation",
        },
    ]
    link = license_link(license_id, license_url)
    if link:
        links.append(link)
    if kind == "pmtiles":
        links.append(
            {
                "rel": "pmtiles",
                "href": f"./{visual['filename']}",
                "type": "application/vnd.pmtiles",
                "title": "Web map tiles",
                "pmtiles:layers": pmtiles_layers or [layer_id],
                **_file_fields(visual),
            }
        )

    collection: dict[str, Any] = {
        "type": "Collection",
        "stac_version": "1.1.0",
        # Web Map Links only when there's a link it covers (a raster has none).
        "stac_extensions": [
            PORTOLAN_SCHEMA,
            *([WEB_MAP_LINKS_SCHEMA] if kind == "pmtiles" else []),
        ],
        "id": collection_id or layer_id,
        "title": title,
        "description": description,
        "license": license_id,
        "providers": providers(host, provider_name),
        "extent": {
            "spatial": {"bbox": [bbox]},
            "temporal": {"interval": [[_now_iso(), None]]},
        },
        "assets": assets,
        "links": links,
        "updated": _now_iso(),
    }
    if any("file:checksum" in obj for obj in [*assets.values(), *links]):
        collection["stac_extensions"].append(FILE_SCHEMA)
    if pointcloud_info is not None:
        collection["stac_extensions"].append(POINTCLOUD_SCHEMA)
    if table_info and table_info.get("columns"):
        collection["stac_extensions"].append(TABLE_SCHEMA)
        collection["table:columns"] = table_info["columns"]
        if table_info.get("rowCount") is not None:
            collection["table:row_count"] = table_info["rowCount"]
    return collection


def build_readme(
    *,
    title: str,
    license_id: str,
    source_name: str,
    kind: str,
    layer_names: list | None = None,
    bbox: list | None = None,
    table_info: dict | None = None,
    license_url: str = "",
    thumbnail: bool = False,
    source_href: str = "",
    point_count: int | None = None,
) -> str:
    lines = [f"# {title}", ""]
    if thumbnail:
        lines += [f"![{title}](./{THUMBNAIL_FILENAME})", ""]
    lines += [f"Uploaded via CloudBench on {_now_iso()[:10]}.", ""]
    if license_id != "other":
        lines.append(f"**License:** {license_id}")
    elif license_url:
        lines.append(f"**License:** {license_url}")
    else:
        lines.append(
            f"**License:** not specified (see [{UNSPECIFIED_LICENSE_FILE}]"
            f"(./{UNSPECIFIED_LICENSE_FILE}))"
        )
    lines.append(
        f"**Source file:** [{source_name}]({source_href})"
        if source_href
        else f"**Source file:** {source_name}"
    )
    lines.append("")
    lines.append("## Contents")
    if kind == "pmtiles":
        if table_info:
            lines.append("- Data: GeoParquet (full attributes and geometry, source CRS)")
            if table_info.get("rowCount") is not None:
                lines.append(f"- Features: {table_info['rowCount']}")
        lines.append("- Web map: PMTiles (vector tiles)")
        if layer_names:
            lines.append(f"- Layer(s): {', '.join(layer_names)}")
    elif kind == "copc":
        lines.append("- Format: Cloud Optimized Point Cloud (COPC, LAZ)")
        if point_count is not None:
            lines.append(f"- Points: {point_count}")
    else:
        lines.append("- Format: Cloud Optimized GeoTIFF (raster)")
    if bbox:
        lines.append(f"- Bounding box (WGS84): [{', '.join(f'{v:.6f}' for v in bbox)}]")
    lines.append("")
    return "\n".join(lines)


def build_agents_md(*, title: str, layer_id: str, kind: str, data_assets: list) -> str:
    file_lines = "\n".join(
        (
            f"- Thumbnail: `./{asset['filename']}` (PNG preview of "
            f"{'the default style' if kind in _STYLED_KINDS else 'the elevation'})"
            if asset["role"] == "thumbnail"
            else (
                f"- Source: `{_asset_href(asset['filename'])}` (the original upload this "
                "layer was converted from; not cloud-native - query the data file instead)"
                if asset["role"] == "source"
                else f"- Data file: `./{asset['filename']}` "
                f"({_asset_media_type(asset, kind)}, {asset['role']})"
            )
        )
        for asset in data_assets
    )
    geoparquet = next(
        (a for a in data_assets if _asset_media_type(a, kind) == PARQUET_MEDIA_TYPE), None
    )
    query_hint = (
        f"- Query the data (not the tiles) from `./{geoparquet['filename']}`, e.g. with "
        f"DuckDB: `SELECT * FROM read_parquet('{geoparquet['filename']}') LIMIT 10`; "
        "the PMTiles file is a display-only derivative.\n"
        if geoparquet
        else ""
    )
    copc = next((a for a in data_assets if _asset_media_type(a, kind) == COPC_MEDIA_TYPE), None)
    if copc:
        query_hint += (
            f"- Read the points from `./{copc['filename']}` with PDAL (`readers.copc`) "
            "or any COPC reader; it's an octree, so a reader can fetch just an area "
            "or a coarse level of detail with HTTP range requests.\n"
        )
    style_line = (
        "- Default style: `./styles/default.json` (MapLibre GL style v8)\n"
        if kind in _STYLED_KINDS
        else ""
    )
    return (
        f"# Agent notes for {title}\n\n"
        f"{file_lines}\n"
        f"{query_hint}"
        f"{style_line}"
        "- This collection was generated automatically by CloudBench on upload; "
        "no manual curation has been applied.\n"
        f"- Collection id: `{layer_id}`\n"
    )


def _load_json(s3_client, key: str) -> dict | None:
    try:
        return cast(dict, json.loads(s3_client.get_object(key)))
    except Exception:
        return None


DEFAULT_STYLE_ID = "default"
_STYLE_ASSET_PREFIX = "style-"


class StyleError(ValueError):
    """A style can't be added/removed (no such layer or style, or the default)."""


def style_assets(collection: dict) -> dict[str, dict]:
    """A collection's style assets ({asset key: asset}), the default first.

    A layer has its default style ("style-default", roles style + default)
    and any others added from the style editor (see add_layer_style), each
    "style-<id>" with role style, its file "styles/<id>.json".
    """
    assets = collection.get("assets", {})
    default = f"{_STYLE_ASSET_PREFIX}{DEFAULT_STYLE_ID}"
    found = {
        name: asset
        for name, asset in assets.items()
        if isinstance(asset, dict) and (name == default or "style" in (asset.get("roles") or []))
    }
    return dict(sorted(found.items(), key=lambda item: item[0] != default))


def _style_asset_for(collection: dict, folder: str, key: str) -> str | None:
    """The asset key of the style saved at `key`, if the collection lists it."""
    for name, asset in style_assets(collection).items():
        if posixpath.normpath(posixpath.join(folder, str(asset.get("href", "")))) == key:
            return name
    return None


def _style_folder(key: str) -> str | None:
    """The layer folder of a style file "<folder>/styles/<id>.json", else None."""
    folder, sep, filename = key.rpartition("/styles/")
    if not sep or not folder or "/" in filename or not filename.endswith(".json"):
        return None
    return folder


def _put_collection(s3_client, folder: str, collection: dict) -> None:
    s3_client.put_object(
        key=f"{folder}/collection.json",
        body=json.dumps(collection, indent=2).encode("utf-8"),
        content_type="application/json",
    )


def layer_style(s3_client, key: str) -> dict | None:
    """The collection.json of the layer one of whose styles `key` is, if it is one.

    The style editor saves a layer's style through a plain upload, to
    "<layer folder>/styles/<id>.json" (see record_style); only a style the
    layer's collection.json lists counts.
    """
    folder = _style_folder(key)
    if folder is None:
        return None
    collection = _load_json(s3_client, f"{folder}/collection.json")
    if not collection or _style_asset_for(collection, folder, key) is None:
        return None
    return collection


def record_style(s3_client, key: str, collection: dict, body: bytes) -> None:
    """Record a rewritten style's file:size/file:checksum in its collection.json.

    `collection` is the layer's (see layer_style); `body` the style as just
    saved to `key`. Without this the checksum recorded when the layer was
    published would go stale on the first edit, which Portolan counts as a
    conformance failure.
    """
    folder = _style_folder(key) or ""
    name = _style_asset_for(collection, folder, key)
    if name is None:
        return
    collection["assets"][name].update(_file_fields({"file": file_of(body)}))
    extensions = collection.setdefault("stac_extensions", [])
    if FILE_SCHEMA not in extensions:
        extensions.append(FILE_SCHEMA)
    _put_collection(s3_client, folder, collection)


def _style_summary(folder: str, name: str, asset: dict) -> dict:
    style_id = name.removeprefix(_STYLE_ASSET_PREFIX)
    return {
        "id": style_id,
        "title": asset.get("title") or style_id,
        "key": posixpath.normpath(posixpath.join(folder, str(asset.get("href", "")))),
        "isDefault": style_id == DEFAULT_STYLE_ID,
    }


def _styled_collection(s3_client, folder: str) -> dict:
    collection = _load_json(s3_client, f"{folder}/collection.json")
    if not collection or not style_assets(collection):
        raise StyleError("No styled layer in this folder.")
    return collection


def layer_styles(s3_client, folder: str) -> list[dict]:
    """[{'id', 'title', 'key', 'isDefault'}] for each style of the layer in `folder`.

    The default style first. Raises StyleError if `folder` holds no layer
    with a style (none published there, or a point cloud). One the
    collection still lists whose file is gone (deleted straight from the
    bucket) is left out; the default style always counts.
    """
    collection = _styled_collection(s3_client, folder)
    present = {
        obj["key"]
        for obj in s3_client.list_objects(prefix=f"{folder}/styles/", delimiter="", max_keys=1000)[
            "objects"
        ]
    }
    summaries = [
        _style_summary(folder, name, asset) for name, asset in style_assets(collection).items()
    ]
    return [style for style in summaries if style["isDefault"] or style["key"] in present]


def add_layer_style(s3_client, folder: str, title: str, copy_from: str = DEFAULT_STYLE_ID) -> dict:
    """Add a style to the layer in `folder`, a copy of its style `copy_from`.

    Written to "styles/<id>.json" (the id from `title`, made unique) and
    listed in the layer's collection.json as "style-<id>", role style, with
    its checksum. A copy keeps the source's relative data URL
    ("pmtiles://../<file>"), so it draws the layer as it is. Returns the new
    style's summary (see layer_styles).
    """
    title = (title or "").strip()
    if not title:
        raise StyleError("A style needs a name.")
    collection = _styled_collection(s3_client, folder)
    styles = style_assets(collection)
    source = styles.get(f"{_STYLE_ASSET_PREFIX}{copy_from}")
    if source is None:
        raise StyleError(f"No style '{copy_from}' to copy.")
    try:
        style = json.loads(
            s3_client.get_object(posixpath.normpath(posixpath.join(folder, source["href"])))
        )
    except Exception as exc:
        raise StyleError(f"Style '{copy_from}' can't be read.") from exc
    style["name"] = title

    style_id = _new_style_id(s3_client, folder, collection, title)
    body = json.dumps(style, indent=2).encode("utf-8")
    s3_client.put_object(
        key=f"{folder}/styles/{style_id}.json", body=body, content_type=STYLE_MEDIA_TYPE
    )
    return _list_style(s3_client, folder, collection, style_id, f"{style_id}.json", title, body)


def _object_exists(s3_client, key: str) -> bool:
    """Whether `key` is in the bucket (a bucket error raises, not False)."""
    listed = s3_client.list_objects(prefix=key, delimiter="", max_keys=10)["objects"]
    return any(obj["key"] == key for obj in listed)


def _new_style_id(s3_client, folder: str, collection: dict, title: str) -> str:
    """A style id from `title`, taken by no other asset of the collection.

    A style the collection still lists whose file is gone (deleted straight
    from the bucket) doesn't count: its id is taken over, so uploading
    "test.json" again after deleting it is "test" again, not "test-2".
    """
    assets = collection.get("assets", {})
    styles = style_assets(collection)
    taken = {name.removeprefix(_STYLE_ASSET_PREFIX) for name in assets}
    base = sanitize_layer_id(title)
    candidate, n = base, 2
    while candidate in taken:
        stale = styles.get(f"{_STYLE_ASSET_PREFIX}{candidate}")
        if (
            stale is not None
            and candidate != DEFAULT_STYLE_ID
            and not _object_exists(
                s3_client, posixpath.normpath(posixpath.join(folder, str(stale.get("href", ""))))
            )
        ):
            break
        candidate, n = f"{base}-{n}", n + 1
    return candidate


def _list_style(
    s3_client,
    folder: str,
    collection: dict,
    style_id: str,
    filename: str,
    title: str,
    body: bytes,
) -> dict:
    """List the style saved at "<folder>/styles/<filename>" in the collection.json.

    As "style-<style_id>", role style, with its checksum. Returns the
    style's summary (see layer_styles).
    """
    name = f"{_STYLE_ASSET_PREFIX}{style_id}"
    collection.setdefault("assets", {})[name] = {
        "href": f"./styles/{filename}",
        "type": STYLE_MEDIA_TYPE,
        "title": title,
        "roles": ["style"],
        **_file_fields({"file": file_of(body)}),
    }
    extensions = collection.setdefault("stac_extensions", [])
    if FILE_SCHEMA not in extensions:
        extensions.append(FILE_SCHEMA)
    _put_collection(s3_client, folder, collection)
    return _style_summary(folder, name, collection["assets"][name])


def parse_style(body: bytes) -> dict:
    """`body` as a MapLibre style; StyleError if it isn't one."""
    try:
        style = json.loads(body)
    except ValueError as exc:  # UnicodeDecodeError is one too
        raise StyleError("Not a valid JSON file.") from exc
    if (
        not isinstance(style, dict)
        or style.get("version") != 8
        or not isinstance(style.get("layers"), list)
    ):
        raise StyleError('A MapLibre style needs "version": 8 and a "layers" list.')
    return style


def upload_layer_style(s3_client, folder: str, filename: str, body: bytes) -> dict:
    """Add an uploaded style file to the layer in `folder`.

    `body` must be a MapLibre style (StyleError otherwise).
    """
    style = parse_style(body)
    collection = _styled_collection(s3_client, folder)
    stem = posixpath.basename(filename or "").removesuffix(".json").strip() or "style"
    name = style.get("name")
    title = name.strip() if isinstance(name, str) and name.strip() else stem
    style_id = _new_style_id(s3_client, folder, collection, stem)
    s3_client.put_object(
        key=f"{folder}/styles/{style_id}.json", body=body, content_type=STYLE_MEDIA_TYPE
    )
    return _list_style(s3_client, folder, collection, style_id, f"{style_id}.json", title, body)


def unlist_deleted_style(s3_client, key: str) -> None:
    """Drop a deleted style file's entry from its layer's collection.json.

    For a style deleted as a file (the S3 browser's Delete) rather than with
    delete_layer_style: without this its id would stay taken, and the layer
    would list a style with no file. The default style stays listed - the
    layer's catalog entry requires it.
    """
    folder = _style_folder(key)
    if folder is None:
        return
    collection = _load_json(s3_client, f"{folder}/collection.json")
    if not collection:
        return
    name = _style_asset_for(collection, folder, key)
    if name is None or name == f"{_STYLE_ASSET_PREFIX}{DEFAULT_STYLE_ID}":
        return
    del collection["assets"][name]
    _put_collection(s3_client, folder, collection)


def delete_layer_style(s3_client, folder: str, style_id: str) -> None:
    """Remove a style (its file and its collection.json asset); not the default."""
    collection = _styled_collection(s3_client, folder)
    name = f"{_STYLE_ASSET_PREFIX}{style_id}"
    asset = style_assets(collection).get(name)
    if asset is None:
        raise StyleError(f"No style '{style_id}'.")
    if style_id == DEFAULT_STYLE_ID:
        raise StyleError("The default style can't be removed.")
    del collection["assets"][name]
    _put_collection(s3_client, folder, collection)
    s3_client.delete_object(posixpath.normpath(posixpath.join(folder, asset["href"])))


ROOT_README_KEY = "README.md"
ROOT_AGENTS_KEY = "AGENTS.md"
# The root catalog's links to its own docs, like each collection's.
_ROOT_DOC_LINKS = [
    {
        "rel": "describedby",
        "href": f"./{ROOT_README_KEY}",
        "type": "text/markdown",
        "title": "Human-readable documentation",
    },
    {
        "rel": "agents",
        "href": f"./{ROOT_AGENTS_KEY}",
        "type": "text/markdown",
        "title": "Guidance for AI agents",
    },
]


def _catalog_key(folder: str) -> str:
    """The catalog.json key for a catalog folder ("" is the bucket root)."""
    return f"{folder}/{CATALOG_KEY}" if folder else CATALOG_KEY


def _catalog_children(catalog: dict) -> list:
    """[(title, folder, is_catalog), ...] for each child the catalog links to.

    `folder` is relative to the catalog; `is_catalog` marks a sub-catalog
    (a GeoPackage's group of layers) rather than a layer collection.
    """
    children = []
    for link in catalog.get("links", []):
        if link.get("rel") != "child":
            continue
        href = str(link.get("href", "")).removeprefix("./")
        is_catalog = href.endswith(f"/{CATALOG_KEY}")
        folder = href.removesuffix(f"/{CATALOG_KEY}").removesuffix("/collection.json")
        children.append((link.get("title") or folder, folder, is_catalog))
    return children


def build_catalog_readme(catalog: dict, *, is_root: bool = True) -> str:
    """A catalog's README.md: a table of the layers (and layer groups) it holds."""
    children = _catalog_children(catalog)
    lines = [f"# {catalog.get('title') or 'Catalog'}", ""]
    if catalog.get("description"):
        lines += [catalog["description"], ""]
    if is_root:
        lines += [
            "This bucket is a [Portolan](https://github.com/portolan-sdi/portolan-spec) "
            "catalog: `catalog.json` is its STAC root, and each layer below lives in its "
            "own folder with the data, a `collection.json`, a default map style and its "
            "own README. A layer group (e.g. a GeoPackage's layers) is a sub-catalog "
            "folder holding its layers.",
            "",
        ]
    else:
        lines += [
            "A sub-catalog of this bucket's [catalog](../catalog.json): each layer below "
            "lives in its own folder with the data, a `collection.json`, a default map "
            "style and its own README.",
            "",
        ]
    lines += ["## Layers", ""]
    if not children:
        lines.append("No layers are published yet.")
    else:
        lines += ["| Layer | Folder | Metadata |", "| --- | --- | --- |"]
        for title, folder, is_catalog in children:
            label = f"[{title}](./{folder}/README.md)" + (" (layer group)" if is_catalog else "")
            metadata = CATALOG_KEY if is_catalog else "collection.json"
            lines.append(f"| {label} | `{folder}/` | [{metadata}](./{folder}/{metadata}) |")
    lines += ["", f"Last updated {_now_iso()} by CloudBench.", ""]
    return "\n".join(lines)


def build_catalog_agents_md(catalog: dict, *, is_root: bool = True) -> str:
    """A catalog's AGENTS.md: a map of where each layer's files are."""
    layer_lines = (
        "\n".join(
            (
                f"- `{title}`: sub-catalog `./{folder}/{CATALOG_KEY}` (its layers are listed there)"
                if is_catalog
                else f"- `{title}`: `./{folder}/collection.json` (notes: `./{folder}/AGENTS.md`)"
            )
            for title, folder, is_catalog in _catalog_children(catalog)
        )
        or "- (none published yet)"
    )
    where = (
        "- Root: `./catalog.json` (STAC Catalog, Portolan)."
        if is_root
        else "- This is a sub-catalog (`./catalog.json`) of the bucket's root catalog "
        "(its `root`/`parent` links)."
    )
    return (
        f"# Agent notes for {catalog.get('title') or 'this catalog'}\n\n"
        f"{where} Follow `child` links to each layer's `collection.json` - a child "
        "`catalog.json` is a sub-catalog (a layer group) to follow in turn; don't list "
        "the bucket to discover layers.\n"
        "- In a collection, the `data` asset is the file to query (GeoParquet for "
        "vector layers, a COG for rasters); `rel: pmtiles` links and `visual` assets "
        "are display-only renderings; `styles/default.json` is a MapLibre style.\n"
        "- Each layer folder has its own `AGENTS.md` with file-level details.\n"
        "- This file is regenerated by CloudBench whenever a layer is published or "
        "deleted; don't edit it by hand.\n\n"
        f"## Layers\n\n{layer_lines}\n"
    )


def build_root_readme(catalog: dict) -> str:
    """The bucket root's README.md (see build_catalog_readme)."""
    return build_catalog_readme(catalog, is_root=True)


def build_root_agents_md(catalog: dict) -> str:
    """The bucket root's AGENTS.md (see build_catalog_agents_md)."""
    return build_catalog_agents_md(catalog, is_root=True)


def _write_catalog(s3_client, catalog: dict, folder: str = "") -> None:
    """Write a catalog.json and regenerate its README.md/AGENTS.md from it.

    Portolan requires every catalog and sub-catalog to have both docs, so
    they're rebuilt from the child links on every change rather than
    maintained by hand. `folder` is "" for the bucket root.
    """
    links = catalog.setdefault("links", [])
    for doc_link in _ROOT_DOC_LINKS:
        if not any(link.get("href") == doc_link["href"] for link in links):
            links.append(dict(doc_link))
    catalog["updated"] = _now_iso_ms()
    prefix = f"{folder}/" if folder else ""
    is_root = not folder
    for key, body, content_type in (
        (_catalog_key(folder), json.dumps(catalog, indent=2), "application/json"),
        (
            f"{prefix}{ROOT_README_KEY}",
            build_catalog_readme(catalog, is_root=is_root),
            "text/markdown",
        ),
        (
            f"{prefix}{ROOT_AGENTS_KEY}",
            build_catalog_agents_md(catalog, is_root=is_root),
            "text/markdown",
        ),
    ):
        s3_client.put_object(key=key, body=body.encode("utf-8"), content_type=content_type)


def _write_root_catalog(s3_client, catalog: dict) -> None:
    _write_catalog(s3_client, catalog, "")


def _new_catalog(folder: str, title: str, description: str, parent_folder: str = "") -> dict:
    """A fresh catalog.json: the bucket root ("" folder), or a sub-catalog.

    A sub-catalog's `root` is always the bucket root; its `parent` is
    `parent_folder`'s catalog ("" - the default - is the root too). A
    bulk-upload batch's shared sub-catalog nests a GeoPackage's own layer
    group this way (`parent_folder` is the batch's).
    """
    if not folder:
        return {
            "type": "Catalog",
            "stac_version": "1.1.0",
            "stac_extensions": [PORTOLAN_SCHEMA],
            "id": "catalog",
            "title": "CloudBench Catalog",
            "description": "Layers uploaded via CloudBench.",
            "links": [{"rel": "root", "href": "./catalog.json", "type": "application/json"}],
        }
    root_href = "../" * (folder.count("/") + 1) + CATALOG_KEY
    parent_href = (
        "../" * (folder.count("/") - parent_folder.count("/")) + CATALOG_KEY
        if parent_folder
        else root_href
    )
    return {
        "type": "Catalog",
        "stac_version": "1.1.0",
        "stac_extensions": [PORTOLAN_SCHEMA],
        "id": folder,
        "title": title,
        "description": description,
        "links": [
            {"rel": "root", "href": root_href, "type": "application/json"},
            {"rel": "parent", "href": parent_href, "type": "application/json"},
        ],
    }


def _add_child(
    s3_client, catalog_folder: str, child_href: str, title: str, *, new_catalog: dict
) -> None:
    """Link a child from a catalog (created from `new_catalog` if missing).

    Locked (see _CATALOG_LOCK): read, modify and write as one step.
    """
    with _CATALOG_LOCK:
        catalog = _load_json(s3_client, _catalog_key(catalog_folder)) or new_catalog
        links = catalog.setdefault("links", [])
        if not any(link.get("href") == child_href for link in links):
            links.append(
                {"rel": "child", "href": child_href, "type": "application/json", "title": title}
            )
        _write_catalog(s3_client, catalog, catalog_folder)


def touch_root_catalog(s3_client) -> None:
    """Rewrite catalog.json (and its docs) with a new `updated` time.

    For changes to a layer's collection.json made outside a publish - so
    anything keyed on catalog.json's ETag (the STAC API's cache) notices.
    Best-effort: a failure is only logged.
    """
    try:
        with _CATALOG_LOCK:
            catalog = _load_json(s3_client, CATALOG_KEY)
            if catalog:
                _write_root_catalog(s3_client, catalog)
    except Exception:
        logger.exception("Failed to touch root catalog.json")


def ensure_root_catalog(s3_client, *, folder: str, title: str) -> None:
    """Create (or extend) the bucket-root catalog.json with a child link.

    Also regenerates the root README.md/AGENTS.md (see _write_catalog).

    `folder` is the collection's key prefix relative to the bucket root
    (may be nested, e.g. "imports/roads"). Best-effort: a failure here
    shouldn't undo a conversion that already succeeded and already
    landed in S3.
    """
    try:
        _add_child(
            s3_client,
            "",
            f"./{folder}/collection.json",
            title,
            new_catalog=_new_catalog("", "", ""),
        )
    except Exception:
        logger.exception("Failed to update root catalog.json (layer was still uploaded)")


def ensure_sub_catalog(
    s3_client,
    *,
    catalog_folder: str,
    catalog_title: str,
    catalog_description: str,
    folder: str,
    title: str,
    parent_folder: str = "",
    parent_title: str = "",
    parent_description: str = "",
) -> None:
    """Link a layer from its sub-catalog, and the sub-catalog from its parent (the root, by default).

    For a GeoPackage's layers: `catalog_folder` ("castelo-branco") holds a
    catalog.json listing each layer folder inside it (`folder`,
    "castelo-branco/highway", however deep under `catalog_folder` - a
    recursive bulk upload's source folder can be). With `parent_folder`
    (a bulk-upload batch's shared sub-catalog, holding a GeoPackage's own
    group alongside its other layers), that is linked instead of the root -
    which then links `parent_folder` itself. Each catalog touched is
    rewritten even when it already links its child, so anything keyed on
    its ETag (the STAC API's cache) notices the new layer. Best-effort,
    like ensure_root_catalog.
    """
    try:
        relative = folder.removeprefix(f"{catalog_folder}/")
        _add_child(
            s3_client,
            catalog_folder,
            f"./{relative}/collection.json",
            title,
            new_catalog=_new_catalog(
                catalog_folder, catalog_title, catalog_description, parent_folder
            ),
        )
        catalog_relative = catalog_folder.removeprefix(f"{parent_folder}/" if parent_folder else "")
        _add_child(
            s3_client,
            parent_folder,
            f"./{catalog_relative}/{CATALOG_KEY}",
            catalog_title,
            new_catalog=_new_catalog(parent_folder, parent_title, parent_description),
        )
        if parent_folder:
            _add_child(
                s3_client,
                "",
                f"./{parent_folder}/{CATALOG_KEY}",
                parent_title,
                new_catalog=_new_catalog("", "", ""),
            )
    except Exception:
        logger.exception("Failed to update %s's catalog.json (layer was still uploaded)", folder)


def _prune_catalog(
    s3_client, catalog_folder: str, deleted_key: str, depth: int = 0
) -> tuple[bool, bool]:
    """Drop a catalog's child links to deleted data, recursing into sub-catalogs.

    Returns (changed here - and so rewritten, changed in a sub-catalog).
    Locked (see _CATALOG_LOCK), same as _add_child - a sibling publishing
    into this catalog right now mustn't be read mid-way and overwritten.
    """
    with _CATALOG_LOCK:
        catalog = _load_json(s3_client, _catalog_key(catalog_folder))
        if not catalog:
            return False, False
        prefix = f"{catalog_folder}/" if catalog_folder else ""

        def is_deleted(path: str) -> bool:
            return (
                path.startswith(deleted_key) if deleted_key.endswith("/") else path == deleted_key
            )

        kept = []
        removed = nested = False
        for link in catalog.get("links", []):
            if link.get("rel") != "child":
                kept.append(link)
                continue
            path = prefix + str(link.get("href", "")).removeprefix("./")
            if is_deleted(path):
                removed = True
                continue
            kept.append(link)
            sub_folder = path.removesuffix(f"/{CATALOG_KEY}")
            if (
                path.endswith(f"/{CATALOG_KEY}")
                and deleted_key.startswith(f"{sub_folder}/")
                and depth < 4
            ):
                nested = (
                    any(_prune_catalog(s3_client, sub_folder, deleted_key, depth + 1)) or nested
                )
        if removed:
            catalog["links"] = kept
            _write_catalog(s3_client, catalog, catalog_folder)
        return removed, nested


def prune_root_catalog(s3_client, deleted_key: str) -> None:
    """Drop catalog child links pointing at deleted data.

    `deleted_key` is either a folder prefix (ending in "/"), which removes
    every child under it (a whole GeoPackage's sub-catalog included), or a
    single object key, which removes the link only if that object was a
    child's collection.json/catalog.json. Sub-catalogs are pruned too (one
    GeoPackage layer deleted from its group); when only a sub-catalog
    changed, the root is rewritten anyway so its ETag changes. Regenerates
    each changed catalog's README.md/AGENTS.md. Best-effort: the delete
    itself already happened, so a failure here is only logged.
    """
    try:
        root_changed, nested_changed = _prune_catalog(s3_client, "", deleted_key)
        if nested_changed and not root_changed:
            touch_root_catalog(s3_client)  # only a sub-catalog changed
    except Exception:
        logger.exception("Failed to prune catalog.json after deleting %s", deleted_key)


def published_folders(s3_client) -> set[str]:
    """The folders (no trailing slash) the root catalog links to: published layers and layer groups.

    Reads only the root catalog.json - not each layer - so it is cheap enough
    to ask on every folder listing. Empty if the bucket has no catalog.
    """
    root = _load_json(s3_client, CATALOG_KEY)
    return {folder for _title, folder, _is_catalog in _catalog_children(root)} if root else set()


def catalog_collections(s3_client) -> list[dict[str, str]] | None:
    """[{'folder', 'title', 'catalog', 'catalog_title'}, ...] for every layer collection.

    Follows child links from the root catalog.json into sub-catalogs (a
    GeoPackage's layer group). `folder` is relative to the bucket root;
    `catalog` is the folder of the catalog linking it - "" for the root, or
    its sub-catalog's - and `catalog_title` that catalog's title. None if
    the bucket has no (readable) root catalog.json.
    """
    root = _load_json(s3_client, CATALOG_KEY)
    if root is None:
        return None
    found: list[dict[str, str]] = []
    seen = {""}

    def walk(catalog: dict, catalog_folder: str, depth: int) -> None:
        prefix = f"{catalog_folder}/" if catalog_folder else ""
        catalog_title = catalog.get("title") or catalog_folder
        for link in catalog.get("links", []):
            if link.get("rel") != "child":
                continue
            path = posixpath.normpath(prefix + str(link.get("href", "")).removeprefix("./"))
            if path.endswith("/collection.json"):
                folder = path.removesuffix("/collection.json")
                found.append(
                    {
                        "folder": folder,
                        "title": link.get("title") or folder,
                        "catalog": catalog_folder,
                        "catalog_title": catalog_title if catalog_folder else "",
                    }
                )
            elif path.endswith(f"/{CATALOG_KEY}") and depth < 4:
                sub_folder = path.removesuffix(f"/{CATALOG_KEY}")
                sub_catalog = _load_json(s3_client, path) if sub_folder not in seen else None
                seen.add(sub_folder)
                if sub_catalog:
                    walk(sub_catalog, sub_folder, depth + 1)

    walk(root, "", 0)
    return found


def finalize_layer(
    s3_client,
    *,
    folder: str,
    layer_id: str,
    title: str,
    kind: str,
    data_assets: list,
    license_id: str,
    provider_name: str,
    source_name: str,
    info: dict | None,
    table_info: dict | None = None,
    host_name: str = "",
    host_email: str = "",
    license_url: str = "",
    catalog_folder: str = "",
    catalog_title: str = "",
    catalog_description: str = "",
    parent_folder: str = "",
    parent_title: str = "",
    parent_description: str = "",
) -> None:
    """Upload collection.json, README.md, AGENTS.md and a default style for one layer.

    `catalog_folder`, if given, is the sub-catalog the layer belongs to (a
    GeoPackage's layer group, or a bulk-upload batch's shared folder,
    holding `folder` however deep under it): the layer is linked from
    that catalog.json - created with `catalog_title`/`catalog_description`
    if need be. With `parent_folder` too (a GeoPackage uploaded as part of
    a batch), that sub-catalog is linked from `parent_folder`'s instead of
    the root - which is then linked from the root. Without a
    `catalog_folder`, the layer is linked from the root catalog directly.

    `data_assets` is [{'filename', 'role', 'media_type'?}, ...] for every
    asset the layer's data file(s) already uploaded under `folder`.
    `info` is the PMTiles/COG's (WGS84 bbox, vector layer names);
    `table_info` the GeoParquet's schema, if the layer has one.
    `host_name`/`host_email` customise the `host` provider, whose url is
    the bucket's (see host_provider). `license_url` is where an "other"
    license's terms live; without one, a LICENSE.md saying the terms
    aren't specified is written instead (see license_link). Best-effort: a
    failure here shouldn't undo the conversion that already succeeded and
    already landed in S3.
    """
    info = info or {}
    license_id = normalize_license(license_id)
    license_url = license_url if license_id == "other" else ""
    bbox = wgs84_bbox(info.get("bbox"))
    layer_names = info.get("layers") or [layer_id]
    visual = next((a for a in data_assets if a["role"] == "visual"), data_assets[0])
    # "folder/sub/folder" -> "../../catalog.json": one "../" per path segment
    # plus the collection's own folder, back up to the bucket root.
    root_relative_path = "../" * (folder.count("/") + 1) + "catalog.json"
    # Up from `folder` to `catalog_folder`'s own catalog.json: one "../" per
    # path segment `folder` has beyond it (more than one for a recursive
    # bulk upload's sub-folder, or a GeoPackage nested in a batch).
    parent_relative_path = (
        "../" * (folder.count("/") - catalog_folder.count("/")) + "catalog.json"
        if catalog_folder
        else root_relative_path
    )

    try:
        style = (
            default_style_for_pmtiles(layer_names[0], visual["filename"])
            if kind == "pmtiles"
            else default_style_for_cog(visual["filename"]) if kind == "cog" else None
        )
        style_body = json.dumps(style, indent=2).encode("utf-8") if style else b""
        collection = build_collection_json(
            layer_id=layer_id,
            title=title,
            description=f"{title}, uploaded via CloudBench.",
            license_id=license_id,
            provider_name=provider_name,
            kind=kind,
            data_assets=data_assets,
            bbox=bbox,
            root_relative_path=root_relative_path,
            parent_relative_path=parent_relative_path,
            collection_id=folder,
            host=host_provider(s3_client.bucket_url, name=host_name, email=host_email),
            pmtiles_layers=layer_names if kind == "pmtiles" else None,
            table_info=table_info,
            license_url=license_url,
            style_file=file_of(style_body) if style else None,
            pointcloud_info=info if kind == "copc" else None,
        )
        readme = build_readme(
            title=title,
            license_id=license_id,
            source_name=source_name,
            kind=kind,
            layer_names=layer_names if kind == "pmtiles" else None,
            bbox=bbox,
            table_info=table_info,
            license_url=license_url,
            thumbnail=any(asset["role"] == "thumbnail" for asset in data_assets),
            source_href=next(
                (_asset_href(a["filename"]) for a in data_assets if a["role"] == "source"), ""
            ),
            point_count=info.get("count") if kind == "copc" else None,
        )
        agents = build_agents_md(title=title, layer_id=layer_id, kind=kind, data_assets=data_assets)

        files = [
            ("collection.json", json.dumps(collection, indent=2), "application/json"),
            ("README.md", readme, "text/markdown"),
            ("AGENTS.md", agents, "text/markdown"),
        ]
        if style:
            # The very bytes its file:checksum was taken of.
            files.append((STYLE_KEY, style_body.decode("utf-8"), STYLE_MEDIA_TYPE))
        needs_license_file = license_id == "other" and not license_url
        if needs_license_file:
            files.append(
                (UNSPECIFIED_LICENSE_FILE, build_unspecified_license_md(title), "text/markdown")
            )
        for suffix, body, content_type in files:
            s3_client.put_object(
                key=f"{folder}/{suffix}",
                body=body.encode("utf-8"),
                content_type=content_type,
            )

        if catalog_folder:
            ensure_sub_catalog(
                s3_client,
                catalog_folder=catalog_folder,
                catalog_title=catalog_title or catalog_folder,
                catalog_description=catalog_description or catalog_title or catalog_folder,
                folder=folder,
                title=title,
                parent_folder=parent_folder,
                parent_title=parent_title or parent_folder,
                parent_description=parent_description or parent_title or parent_folder,
            )
        else:
            ensure_root_catalog(s3_client, folder=folder, title=title)
        if not needs_license_file:
            # A re-publish into a folder that used to need one: don't leave a
            # stale "not specified" notice next to a now-known license.
            with contextlib.suppress(Exception):
                s3_client.delete_object(f"{folder}/{UNSPECIFIED_LICENSE_FILE}")
    except Exception:
        logger.exception(
            "Failed to finalize Portolan layer %r (data file was still uploaded)", layer_id
        )
