"""GeoPackage uploads: reading their layers, then converting the ones picked."""

import shutil
from pathlib import Path

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.upload.models import UploadSession
from apps.upload.views import _get_session

from ..cng_lite import TargetExists
from ..cog import start_geopackage_conversion as start_cog_geopackage_conversion
from ..geopackage_convert import start_geopackage_conversion as start_geopackage_conversions
from ..pmtiles import (
    cancel_geopackage_inspection,
    inspect_chunked_geopackage,
    inspect_geopackage,
    start_geopackage_conversion,
)
from .helpers import _requested_license, _requested_server, _target_exists_response, _wants_replace


class S3GeoPackageInspectView(APIView):
    """Stage a GeoPackage upload and start reading its contents, on CloudNativeGIS.

    Asynchronous: CloudNativeGIS does the reading (see
    cng_lite.CNGProcessingClient.inspect), which on demand needs its own
    server provisioned first - not instant. Poll the returned job (GET
    /s3/conversion/jobs/<jobId>) until its `inspection` is set.
    """

    def post(self, request, conn_id):
        if "file" not in request.FILES:
            return Response({"error": "No file provided"}, status=status.HTTP_400_BAD_REQUEST)
        uploaded_file = request.FILES["file"]
        key = request.data.get("key", uploaded_file.name)
        license_id, license_url = _requested_license(request.data)
        if license_url is None:
            return Response(
                {"error": "License URL must be a valid http(s) URL"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            job = inspect_geopackage(
                uploaded_file,
                key,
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
            {"jobId": str(job.id), "key": job.output_key}, status=status.HTTP_202_ACCEPTED
        )


class S3GeoPackageInspectCompleteView(APIView):
    """Finish a chunked GeoPackage upload: start putting it together and reading it.

    Answers as soon as its job exists (202, INSPECTING): putting the chunks
    back together and streaming them to S3 - minutes, for a large
    GeoPackage - happen in the background (see
    pmtiles.inspect_chunked_geopackage), so the job can be followed (GET
    /s3/conversion/jobs/<jobId>, or the Jobs panel) after the browser was
    closed too, and no worker or proxy timeout cuts it short.
    """

    def post(self, request, conn_id):
        session_id = request.data.get("sessionId")
        if not session_id:
            return Response({"error": "sessionId is required"}, status=status.HTTP_400_BAD_REQUEST)
        session = _get_session(session_id)
        if not session or session.completed:
            return Response({"error": "Upload session not found"}, status=status.HTTP_404_NOT_FOUND)
        if not session.is_complete():
            missing = session.total_chunks - len(session.received_chunks)
            return Response(
                {"error": f"Upload incomplete. Missing {missing} chunks."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        key = request.data.get("key", session.filename)
        license_id, license_url = _requested_license(request.data)
        if license_url is None:
            return Response(
                {"error": "License URL must be a valid http(s) URL"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Claimed by this request only: a second "complete" of the same
        # upload (a retry, a double click) would start a second job on it.
        if not UploadSession.objects.filter(pk=session.pk, completed=False).update(completed=True):
            return Response({"error": "Upload session not found"}, status=status.HTTP_404_NOT_FOUND)
        upload_dir = Path(session.upload_dir)
        try:
            job = inspect_chunked_geopackage(
                session.session_id,
                session.filename,
                session.file_size,
                key,
                conn_id,
                request.user,
                license_id,
                license_url,
                replace=_wants_replace(request.data),
                upload_dir=upload_dir,
                **_requested_server(request.data, request.user),
            )
        except TargetExists as exc:
            shutil.rmtree(upload_dir, ignore_errors=True)
            return _target_exists_response(exc)
        except ValueError as exc:
            shutil.rmtree(upload_dir, ignore_errors=True)
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            shutil.rmtree(upload_dir, ignore_errors=True)
            return Response(
                {"error": f"Failed to start reading the upload: {str(e)}"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response(
            {"jobId": str(job.id), "key": job.output_key}, status=status.HTTP_202_ACCEPTED
        )


class S3GeoPackageConvertView(APIView):
    """Confirm which layers/tables to convert for a previously-inspected GeoPackage job."""

    def post(self, request, job_id):
        """Start converting the chosen layers.

        `layers` (vector) and `tables` (raster) may both be given, converting
        each kind as its own job into the same layer group; the older
        `layers` + `format` form converts one kind.
        """
        layers = request.data.get("layers")
        tables = request.data.get("tables")
        target_format = request.data.get("format", "pmtiles")
        try:
            if tables is not None:
                jobs = start_geopackage_conversions(job_id, request.user, layers, tables)
            elif target_format == "cog":
                jobs = [start_cog_geopackage_conversion(job_id, request.user, layers)]
            else:
                jobs = [start_geopackage_conversion(job_id, request.user, layers)]
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "success": True,
                "message": "File accepted for CloudNativeGIS conversion",
                "key": jobs[0].output_key,
                "size": jobs[0].input_size,
                # The jobs run in this order; the first is the one to follow first.
                "conversionJobId": str(jobs[0].id),
                "conversionJobIds": [str(job.id) for job in jobs],
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def delete(self, request, job_id):
        """Cancel a previously-inspected GeoPackage job, removing its staged S3 upload."""
        try:
            cancel_geopackage_inspection(job_id, request.user)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(status=status.HTTP_204_NO_CONTENT)
