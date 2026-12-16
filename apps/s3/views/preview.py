"""Previewing a bucket's files: metadata, a same-origin proxy, attributes, GeoJSON."""

import contextlib
import json
import re
from urllib.parse import quote

from django.http import StreamingHttpResponse
from rest_framework import status
from rest_framework.authentication import TokenAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.sso_auth import QueryTokenAuthentication, SignedSSOTokenAuthentication

from ..client import get_s3_client
from ..duckdb import get_duckdb_engine

# What S3LayerPreview (the frontend's map/table preview panel) renders each
# format as — see web/src/types S3PreviewMetadata.
_LAYER_PREVIEW_FORMATS = {
    "geoparquet": ("geoparquet", "vector"),
    "parquet": ("parquet", "table"),
    "geojson": ("geojson", "vector"),
    "tif": ("geotiff", "raster"),
    "tiff": ("geotiff", "raster"),
    "gtiff": ("geotiff", "raster"),
    "geotiff": ("geotiff", "raster"),
    "cog": ("cog", "raster"),
    "copc": ("copc", "pointcloud"),
    "laz": ("copc", "pointcloud"),
    "las": ("copc", "pointcloud"),
}
# GeoParquet's default CRS when its "crs" is omitted, and its lon/lat
# equivalents — the only ones whose bbox is usable as map bounds as-is.
_LONLAT_CRS = {"OGC:CRS84", "EPSG:4326"}


def _geoparquet_extent(geo):
    """(bounds, crs) from GeoParquet "geo" metadata; bounds only if lon/lat."""
    column = geo.get("columns", {}).get(geo.get("primary_column"), {})
    crs = column.get("crs")
    if crs is None:
        crs_id = "OGC:CRS84"
    else:
        crs_ref = crs.get("id", {}) if isinstance(crs, dict) else {}
        crs_id = (
            f"{crs_ref['authority']}:{crs_ref['code']}"
            if crs_ref.get("authority")
            else str(crs.get("name", "unknown") if isinstance(crs, dict) else crs)
        )
    bbox = column.get("bbox")
    bounds = None
    if crs_id in _LONLAT_CRS and bbox and len(bbox) >= 4:
        # A 3D bbox is [minx, miny, minz, maxx, maxy, maxz].
        half = len(bbox) // 2
        bounds = {"minX": bbox[0], "minY": bbox[1], "maxX": bbox[half], "maxY": bbox[half + 1]}
    return bounds, crs_id


class S3PreviewView(APIView):
    """Preview file content.

    Besides the generic `type`/`content`/`schema`, map/table-previewable
    formats also get the fields the frontend's layer preview panel reads
    (`format`, `previewType`, `proxyUrl`, `bounds`, ...).
    """

    def get(self, request, conn_id, key):
        """Preview file content based on type."""
        try:
            client = get_s3_client(conn_id, request.user)
            info = client.get_object_info(key)
            content_type = info.get("contentType", "application/octet-stream")
            size = info.get("contentLength", 0)

            # Determine preview type
            preview_type = "unknown"
            if content_type.startswith("text/"):
                preview_type = "text"
            elif content_type.startswith("image/"):
                preview_type = "image"
            elif content_type in ("application/json", "application/geo+json"):
                preview_type = "json"
            elif key.endswith(".parquet") or key.endswith(".geoparquet"):
                preview_type = "parquet"
            elif key.endswith(".csv"):
                preview_type = "csv"

            # For text/json, fetch content
            content = None
            if preview_type in ("text", "json") and size < 1024 * 1024:  # 1MB limit
                data = client.get_object(key)
                content = data.decode("utf-8", errors="replace")
                if preview_type == "json":
                    with contextlib.suppress(json.JSONDecodeError):
                        content = json.loads(content)

            # For parquet, get schema (and GeoParquet's footer metadata)
            schema = None
            geoparquet = None
            if preview_type == "parquet":
                engine = get_duckdb_engine()
                s3_path = f"s3://{client.bucket}/{key}"
                schema = engine.get_parquet_schema(s3_path, conn_id, request.user)
                geoparquet = engine.get_geoparquet_info(s3_path, conn_id, request.user)

            result = {
                "type": preview_type,
                "contentType": content_type,
                "size": size,
                "content": content,
                "schema": schema,
                "key": key,
                "proxyUrl": f"/api/s3/proxy/{conn_id}/{quote(key)}",
            }
            extension = key.lower().rsplit(".", 1)[-1] if "." in key else ""
            if extension == "parquet" and geoparquet:
                extension = "geoparquet"
            if extension in _LAYER_PREVIEW_FORMATS:
                result["format"], result["previewType"] = _LAYER_PREVIEW_FORMATS[extension]
            if schema:
                result["fieldNames"] = [column["name"] for column in schema["columns"]]
            if geoparquet:
                result["bounds"], result["crs"] = _geoparquet_extent(geoparquet["geo"])
                result["featureCount"] = geoparquet["rowCount"]
            if preview_type == "parquet":
                # A page of rows at a time: the table view never needs the whole file.
                result["attributesUrl"] = f"/api/s3/attributes/{conn_id}?key={quote(key)}"
            return Response(result)
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )


_BYTE_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _byte_range(header: str, size: int) -> tuple[int, int] | None:
    """The (first, last) byte a single-range Range header asks for, or None.

    None for no header, several ranges, or one past the end - the whole
    object is sent then, as HTTP allows.
    """
    match = _BYTE_RANGE.match(header.strip())
    if not match or not size:
        return None
    first, last = match.groups()
    if first == "":
        if last == "":
            return None
        start, end = max(size - int(last), 0), size - 1  # the last N bytes
    else:
        start, end = int(first), min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


class S3ProxyView(APIView):
    """Proxy S3 object content, honouring a byte Range.

    Range requests matter for cloud-native formats read in pieces: a COPC
    point cloud's octree nodes (maplibre-gl-lidar), a PMTiles' tiles.
    Answering one with the whole object made such readers parse the start
    of the file as whatever part they had asked for.

    Also accepts the token as a ``?token=`` query parameter
    (QueryTokenAuthentication), on top of the usual ``Token`` header, so the
    COPC reader's Web Worker — which can't set a header — can stream through
    this proxy instead of straight from the bucket (which would need CORS on
    the bucket). The header path is unchanged for COG/PMTiles/README.
    """

    authentication_classes = [
        SignedSSOTokenAuthentication,
        QueryTokenAuthentication,
        TokenAuthentication,
    ]

    def get(self, request, conn_id, key):
        """Stream object content - all of it, or the requested byte range."""
        try:
            client = get_s3_client(conn_id, request.user)
            info = client.get_object_info(key)
            content_type = info.get("contentType", "application/octet-stream")
            size = int(info.get("contentLength", 0))
            requested = _byte_range(request.headers.get("Range", ""), size)

            # Stream the content
            stream = client.get_object_stream(
                key, f"bytes={requested[0]}-{requested[1]}" if requested else None
            )

            def generate():
                yield from stream.iter_chunks()

            response = StreamingHttpResponse(
                generate(),
                content_type=content_type,
                status=status.HTTP_206_PARTIAL_CONTENT if requested else status.HTTP_200_OK,
            )
            response["Accept-Ranges"] = "bytes"
            if requested:
                response["Content-Range"] = f"bytes {requested[0]}-{requested[1]}/{size}"
                response["Content-Length"] = requested[1] - requested[0] + 1
            else:
                response["Content-Length"] = size

            # Set filename for downloads
            filename = key.split("/")[-1]
            response["Content-Disposition"] = f'inline; filename="{filename}"'

            return response
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )


def _geo_columns(geo: dict) -> list[str]:
    """A GeoParquet's geometry columns and their bbox covering columns."""
    columns = geo.get("columns") or {}
    names = list(columns)
    for column in columns.values():
        for paths in (column.get("covering") or {}).values():
            for path in paths.values():
                if isinstance(path, list) and path and path[0] not in names:
                    names.append(path[0])
    return names


class S3AttributesView(APIView):
    """One page of a Parquet/GeoParquet file's attributes, for the table view.

    GET ?key=&limit=&offset= -> {fields, rows, total, limit, offset,
    hasMore}. Read with DuckDB, which fetches only the row groups the page
    needs - unlike loading the file in the browser, which a GeoParquet of
    millions of features doesn't survive. Geometry columns are left out.
    """

    MAX_LIMIT = 500

    def get(self, request, conn_id):
        key = request.query_params.get("key", "")
        if not key.lower().endswith((".parquet", ".geoparquet")):
            return Response(
                {"error": "Only Parquet files have a table view."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            limit = max(1, min(int(request.query_params.get("limit", 50)), self.MAX_LIMIT))
            offset = max(0, int(request.query_params.get("offset", 0)))
        except ValueError:
            return Response(
                {"error": "limit and offset must be numbers."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            client = get_s3_client(conn_id, request.user)
            s3_path = f"s3://{client.bucket}/{key}"
            engine = get_duckdb_engine()
            geoparquet = engine.get_geoparquet_info(s3_path, conn_id, request.user)
            if geoparquet:
                total = geoparquet["rowCount"]
                exclude = _geo_columns(geoparquet["geo"])
            else:
                total = engine.execute_query(
                    f"SELECT num_rows FROM parquet_file_metadata('{s3_path}')",
                    conn_id,
                    user=request.user,
                )["rows"][0]["num_rows"]
                exclude = []
            page = engine.query_parquet_page(s3_path, conn_id, request.user, limit, offset, exclude)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_502_BAD_GATEWAY)
        return Response(
            {
                **page,
                "total": total,
                "limit": limit,
                "offset": offset,
                "hasMore": offset + len(page["rows"]) < (total or 0),
            }
        )


class S3GeoJSONView(APIView):
    """Get GeoJSON from spatial files."""

    def get(self, request, conn_id, key):
        """Convert spatial file to GeoJSON."""
        bbox = request.query_params.get("bbox")
        limit = int(request.query_params.get("limit", "1000"))

        try:
            client = get_s3_client(conn_id, request.user)
            s3_path = f"s3://{client.bucket}/{key}"

            # Parse bbox if provided
            bbox_tuple = None
            if bbox:
                parts = [float(x) for x in bbox.split(",")]
                if len(parts) == 4:
                    bbox_tuple = tuple(parts)

            engine = get_duckdb_engine()

            if key.endswith(".parquet") or key.endswith(".geoparquet"):
                geojson = engine.query_geoparquet(
                    s3_path,
                    conn_id,
                    bbox=bbox_tuple,
                    limit=limit,
                    user=request.user,
                )
                return Response(geojson)

            # For other formats, use ogr2ogr if available
            return Response(
                {"error": "Format not supported for GeoJSON conversion"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )
