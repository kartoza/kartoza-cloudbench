"""Uploading files to a bucket, converted or as they are, and GeoTIFF mosaics."""

import mimetypes
import tempfile
from pathlib import PurePosixPath

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import portolan
from ..client import get_s3_client
from ..cng_lite import TargetExists
from ..cog import start_conversion as start_cog_conversion
from ..copc import start_conversion as start_copc_conversion
from ..mosaic import start_mosaic
from ..pmtiles import prepare_shapefile
from ..pmtiles import start_conversion as start_pmtiles_conversion
from .helpers import _requested_license, _requested_server, _target_exists_response, _wants_replace


class S3UploadView(APIView):
    """Upload files to S3."""

    def post(self, request, conn_id):
        """Upload a file to S3.

        Expects multipart/form-data with:
        - file: The file to upload
        - key: Optional key path (defaults to filename)
        """
        if "file" not in request.FILES:
            return Response(
                {"error": "No file provided"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        uploaded_file = request.FILES["file"]
        companion_files = request.FILES.getlist("companions")
        key = request.data.get("key", uploaded_file.name)

        # Determine content type
        content_type = uploaded_file.content_type
        if not content_type or content_type == "application/octet-stream":
            content_type, _ = mimetypes.guess_type(key)

        try:
            client = get_s3_client(conn_id, request.user)
            target_format = request.data.get("targetFormat")
            license_id, license_url = _requested_license(request.data)
            if license_url is None:
                return Response(
                    {"error": "License URL must be a valid http(s) URL"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            if str(request.data.get("convert", "false")).lower() == "true" and target_format in (
                "pmtiles",
                "cog",
                "copc",
            ):
                try:
                    if target_format == "pmtiles":
                        job = start_pmtiles_conversion(
                            uploaded_file,
                            key,
                            conn_id,
                            request.user,
                            companion_files,
                            license_id,
                            license_url,
                            replace=_wants_replace(request.data),
                            **_requested_server(request.data, request.user),
                        )
                        message = "File accepted for CloudNativeGIS conversion"
                    else:
                        if companion_files:
                            return Response(
                                {
                                    "error": f"{target_format.upper()} conversion "
                                    "accepts a single file."
                                },
                                status=status.HTTP_400_BAD_REQUEST,
                            )
                        start = (
                            start_copc_conversion
                            if target_format == "copc"
                            else start_cog_conversion
                        )
                        job = start(
                            uploaded_file,
                            key,
                            conn_id,
                            request.user,
                            license_id,
                            license_url,
                            replace=_wants_replace(request.data),
                            **_requested_server(request.data, request.user),
                        )
                        message = "File accepted for CloudNativeGIS conversion"
                except TargetExists as exc:
                    return _target_exists_response(exc)
                except ValueError as exc:
                    return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                return Response(
                    {
                        "success": True,
                        "message": message,
                        "key": job.output_key,
                        "size": job.input_size,
                        "conversionJobId": str(job.id),
                    },
                    status=status.HTTP_202_ACCEPTED,
                )
            upload_size = uploaded_file.size
            if companion_files:
                with tempfile.TemporaryFile() as archive:
                    try:
                        prepare_shapefile(
                            uploaded_file,
                            archive,
                            PurePosixPath(uploaded_file.name).stem,
                            companion_files,
                        )
                    except ValueError as exc:
                        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                    upload_size = archive.tell()
                    archive.seek(0)
                    key = str(PurePosixPath(key).with_suffix(".zip"))
                    result = client.put_object(
                        key=key, body=archive, content_type="application/zip"
                    )
            else:
                body = uploaded_file.read()
                # A layer's style, saved by the style editor: its checksum in
                # the layer's collection.json has to follow it.
                style_of = portolan.layer_style(client, key)
                result = client.put_object(
                    key=key,
                    body=body,
                    content_type=portolan.STYLE_MEDIA_TYPE if style_of else content_type,
                )
                if style_of:
                    portolan.record_style(client, key, style_of, body)
            return Response(
                {
                    "key": key,
                    "etag": result.get("etag"),
                    "bucket": client.bucket,
                    "success": True,
                    "message": "File uploaded to S3",
                    "size": upload_size,
                },
                status=status.HTTP_201_CREATED,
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


class S3MosaicUploadView(APIView):
    """Upload several GeoTIFFs to publish as one mosaic (see apps.s3.mosaic).

    multipart/form-data with `files` (two or more .tif/.tiff), `name` (the
    mosaic's; defaults to the first file's), `prefix` (the folder to
    publish under), `license`/`licenseUrl` and `replace`, as for uploads.
    """

    def post(self, request, conn_id):
        files = request.FILES.getlist("files")
        license_id, license_url = _requested_license(request.data)
        if license_url is None:
            return Response(
                {"error": "License URL must be a valid http(s) URL"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            job = start_mosaic(
                files,
                request.data.get("name", ""),
                request.data.get("prefix", ""),
                conn_id,
                request.user,
                license_id,
                license_url,
                replace=_wants_replace(request.data),
                **_requested_server(request.data, request.user),
            )
        except TargetExists as exc:
            return _target_exists_response(exc)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "success": True,
                "message": f"{len(files)} GeoTIFFs accepted for conversion into one mosaic",
                "key": job.output_key,
                "size": job.input_size,
                "conversionJobId": str(job.id),
            },
            status=status.HTTP_202_ACCEPTED,
        )
