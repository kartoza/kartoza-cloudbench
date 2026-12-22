"""Conversions: the tools available, running servers, and the jobs list."""

import subprocess
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.geohosting import GeoHostingClient, GeoHostingError

from .. import cng_callback
from ..cng_lite import cancel_job, expire_stalled_inspection, expire_stalled_job
from ..models import (
    ACTIVE_CNG_LITE_JOB_STATUSES,
    AWAITING_LAYER_SELECTION,
    CngLiteJob,
    CngLiteServer,
    is_awaiting_layer_selection,
)
from ..pmtiles import cancel_geopackage_inspection


@dataclass
class ConversionJob:
    """Conversion job tracking."""

    id: str
    status: str  # pending, running, completed, failed
    source_path: str
    target_path: str
    format: str
    progress: float = 0.0
    error: str = ""
    created_at: str = field(default_factory=lambda: datetime.utcnow().isoformat())
    completed_at: str = ""


class ConversionJobManager:
    """Manager for conversion jobs."""

    _instance: "ConversionJobManager | None" = None
    _lock = threading.RLock()
    _jobs: dict[str, ConversionJob]

    def __new__(cls) -> "ConversionJobManager":
        """Ensure singleton instance."""
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._jobs = {}
        return cls._instance

    def create_job(
        self,
        source_path: str,
        target_path: str,
        format: str,
    ) -> ConversionJob:
        """Create a new conversion job."""
        with self._lock:
            job = ConversionJob(
                id=str(uuid.uuid4()),
                status="pending",
                source_path=source_path,
                target_path=target_path,
                format=format,
            )
            self._jobs[job.id] = job
            return job

    def get_job(self, job_id: str) -> ConversionJob | None:
        """Get a job by ID."""
        return self._jobs.get(job_id)

    def update_job(
        self,
        job_id: str,
        status: str | None = None,
        progress: float | None = None,
        error: str | None = None,
    ) -> None:
        """Update job status."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                if status:
                    job.status = status
                    if status in ("completed", "failed"):
                        job.completed_at = datetime.utcnow().isoformat()
                if progress is not None:
                    job.progress = progress
                if error:
                    job.error = error


class S3ConversionToolsView(APIView):
    """Check available conversion tools."""

    def get(self, request):
        """Check which conversion tools are available."""
        tools = {}

        # Check ogr2ogr
        try:
            result = subprocess.run(
                ["ogr2ogr", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            tools["ogr2ogr"] = {
                "available": result.returncode == 0,
                "version": result.stdout.strip() if result.returncode == 0 else None,
            }
        except (FileNotFoundError, subprocess.TimeoutExpired):
            tools["ogr2ogr"] = {"available": False}

        # Check raster2pgsql
        try:
            result = subprocess.run(
                ["raster2pgsql", "-G"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            tools["raster2pgsql"] = {
                "available": True,
                "version": None,
            }
        except (FileNotFoundError, subprocess.TimeoutExpired):
            tools["raster2pgsql"] = {"available": False}

        # Check tippecanoe
        try:
            result = subprocess.run(
                ["tippecanoe", "--version"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            tools["tippecanoe"] = {
                "available": result.returncode == 0,
                "version": result.stderr.strip() if result.returncode == 0 else None,
            }
        except (FileNotFoundError, subprocess.TimeoutExpired):
            tools["tippecanoe"] = {"available": False}

        # Configured (CLOUDNATIVEGIS_URL, or GeoHosting on demand) and healthy;
        # on demand, also the server types its servers can start as.
        tools["cloudnativegis"] = {
            "tool": "CloudNativeGIS",
            **CngLiteJob.availability(request.user),
        }

        # COG conversion runs inside the CloudNativeGIS Lite container, not locally.
        tools["gdal"] = {
            "available": tools["cloudnativegis"]["available"],
            "tool": "GDAL (via CloudNativeGIS)",
        }

        return Response({"tools": tools})


class S3ConversionServersView(APIView):
    """The user's running on-demand servers, to run a conversion on."""

    def get(self, request):
        """GET: {servers: [...]}, as GeoHosting has them now (see CngLiteServer.running_for).

        The auto_destroy ones are listed too, but can't be picked (see
        _requested_server). None without CLOUDNATIVEGIS_ON_DEMAND; 503 if
        GeoHosting can't be asked.
        """
        if not settings.CLOUDNATIVEGIS_ON_DEMAND or not GeoHostingClient.is_configured():
            return Response({"servers": []})
        try:
            servers = CngLiteServer.running_for(request.user)
        except GeoHostingError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return Response({"servers": [server.to_dict() for server in servers]})


# How long a finished conversion stays in the jobs list (the header's Jobs panel).
RECENT_JOBS_WINDOW = timedelta(hours=24)
RECENT_JOBS_LIMIT = 50


def _recent_conversion_jobs(user):
    """The user's running conversions and those finished recently, newest first.

    Lets progress be followed from anywhere in the app - not just the
    upload dialog that started it, which may have been closed or the page
    refreshed. A GeoPackage still waiting for its layers to be picked is
    included (flagged `awaitingLayerSelection`) so the Jobs panel can offer
    to reopen its picker instead of leaving an on-demand server running
    with no way back to it. The layers of a bulk upload are left out,
    though: that's listed as one entry (see S3BulkListView). A running job
    that stopped reporting is marked failed first (see expire_stalled_job).

    Piggybacks on this call (made whenever this user's browser polls their
    jobs - e.g. the header's Jobs panel, open or not in the same tab as the
    upload dialog) to also give up on any of their GeoPackage jobs left
    awaiting layer selection too long (see expire_stalled_inspection) -
    there's no periodic sweep of its own, so this is the only thing that
    notices one left behind.
    """
    for job in CngLiteJob.objects.filter(owner=user).filter(AWAITING_LAYER_SELECTION):
        expire_stalled_inspection(job)
    jobs = list(
        CngLiteJob.objects.filter(owner=user, batch__isnull=True)
        .select_related("instance_server")
        .filter(
            Q(status__in=ACTIVE_CNG_LITE_JOB_STATUSES)
            | Q(completed_at__gte=timezone.now() - RECENT_JOBS_WINDOW)
        )
        .order_by("-created_at")[:RECENT_JOBS_LIMIT]
    )
    for job in jobs:
        # A conversion waiting on a CloudNativeGIS callback that hasn't come
        # is asked about first (see cng_callback.reconcile) - which also
        # keeps it from looking stalled while that check runs.
        cng_callback.reconcile(job)
        # Awaiting layer selection has its own, longer timeout (above) -
        # expire_stalled_job's shorter one is for a conversion actually
        # running, which this isn't.
        if job.status in ACTIVE_CNG_LITE_JOB_STATUSES and not is_awaiting_layer_selection(job):
            expire_stalled_job(job)
    return jobs


class S3ConversionJobsView(APIView):
    """Create and manage conversion jobs."""

    def post(self, request):
        """Create a new conversion job.

        Expected body:
        {
            "connectionId": "s3-conn-id",
            "sourceBucket": "source-bucket",
            "sourceKey": "path/to/file.gpkg",
            "targetBucket": "target-bucket",
            "targetKey": "path/to/output.parquet",
            "format": "parquet"
        }
        """
        conn_id = request.data.get("connectionId")
        source_bucket = request.data.get("sourceBucket")
        source_key = request.data.get("sourceKey")
        target_bucket = request.data.get("targetBucket")
        target_key = request.data.get("targetKey")
        format = request.data.get("format", "parquet")

        if not all([conn_id, source_bucket, source_key, target_bucket, target_key]):
            return Response(
                {"error": "Missing required parameters"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        source_path = f"s3://{source_bucket}/{source_key}"
        target_path = f"s3://{target_bucket}/{target_key}"

        manager = ConversionJobManager()
        job = manager.create_job(source_path, target_path, format)

        # Start conversion in background
        # TODO: Implement actual conversion with ogr2ogr

        return Response(
            {
                "jobId": job.id,
                "status": job.status,
            },
            status=status.HTTP_202_ACCEPTED,
        )

    def get(self, request, job_id=None):
        """Get one job's status - or, without a job id, list the user's jobs."""
        if not job_id:
            return Response([job.to_dict() for job in _recent_conversion_jobs(request.user)])

        try:
            conversion_id = uuid.UUID(job_id)
        except ValueError:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        cng_lite_job = CngLiteJob.objects.filter(pk=conversion_id, owner=request.user).first()
        if cng_lite_job:
            expire_stalled_job(cng_lite_job)
            return Response(cng_lite_job.to_dict())

        manager = ConversionJobManager()
        job = manager.get_job(job_id)

        if not job:
            return Response(
                {"error": "Job not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "id": job.id,
                "status": job.status,
                "progress": job.progress,
                "error": job.error,
                "createdAt": job.created_at,
                "completedAt": job.completed_at,
            }
        )

    def delete(self, request, job_id=None):
        """Cancel one of the user's conversions (see cng_lite.cancel_job).

        202 with the job, now cancelling - it ends cancelled once whatever
        runs it has stopped (and its on-demand server is deleted). 409 if
        it can't be cancelled any more (publishing, or finished). A
        GeoPackage awaiting layer selection has nothing running to stop -
        see cancel_geopackage_inspection.
        """
        try:
            conversion_id = uuid.UUID(job_id or "")
        except ValueError:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        job = CngLiteJob.objects.filter(pk=conversion_id, owner=request.user).first()
        if job is None:
            return Response({"error": "Job not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            if is_awaiting_layer_selection(job):
                cancel_geopackage_inspection(job.id, request.user)
            else:
                cancel_job(job)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        job.refresh_from_db()
        return Response(job.to_dict(), status=status.HTTP_202_ACCEPTED)


class CngCallbackView(APIView):
    """CloudNativeGIS calling back about a conversion (see apps.s3.cng_callback).

    No user, session or token: a callback is authenticated by its signature
    alone - HMAC-SHA256 with the job's own secret, over its timestamp and
    body - checked before its body is even parsed. 204 once taken, whether
    or not it changed anything (a late or repeated one doesn't); 401 for a
    bad or stale signature, the same whether or not the job exists; 400
    for a signed body that isn't a callback.
    """

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request, job_id):
        try:
            length = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        if length > cng_callback.MAX_BODY_BYTES:
            return Response(status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        body = request.body
        if len(body) > cng_callback.MAX_BODY_BYTES:
            return Response(status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE)
        if not cng_callback.verify(
            str(job_id),
            request.headers.get(cng_callback.TIMESTAMP_HEADER),
            request.headers.get(cng_callback.SIGNATURE_HEADER),
            body,
        ):
            return Response({"error": "Bad signature"}, status=status.HTTP_401_UNAUTHORIZED)
        try:
            event = cng_callback.parse(body)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        cng_callback.handle(job_id, event)
        return Response(status=status.HTTP_204_NO_CONTENT)
