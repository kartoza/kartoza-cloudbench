"""A bulk upload: every layer in a bucket folder, converted N at a time."""

import uuid

from django.conf import settings
from django.db import models

from .s3_connection import S3Connection


class CngLiteBatch(models.Model):
    """The layers of one folder, as CngLiteJobs (`jobs`) run N at a time."""

    class Status(models.TextChoices):
        """Where the batch is, from its jobs."""

        RUNNING = "running", "Running"
        # Asked to stop: its waiting jobs are cancelled, its running ones
        # stopped where they can be; it ends CANCELLED once none is left.
        CANCELLING = "cancelling", "Cancelling"
        # Every layer published (or skipped).
        COMPLETED = "completed", "Completed"
        # Some published, some failed (or never started).
        PARTIAL = "partial", "Partial"
        # None published, and at least one failed.
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"

    class OnExists(models.TextChoices):
        """What to do with a layer whose folder already holds data."""

        SKIP = "skip", "Skip it"
        REPLACE = "replace", "Replace it"
        # Strict: a layer that exists is a failure, and the first failure
        # of any kind cancels the jobs still waiting.
        STOP = "stop", "Stop the batch at the first failure"

    ACTIVE = (Status.RUNNING, Status.CANCELLING)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="cng_lite_batches"
    )
    # Null once the connection is deleted: the history stays, nothing more runs.
    connection = models.ForeignKey(
        S3Connection, null=True, on_delete=models.SET_NULL, related_name="cng_lite_batches"
    )
    # Where the folder is read from, when that isn't `connection`'s bucket
    # (which is where the layers go): its jobs convert each file where it
    # is, only reading it. Null with a `source_bucket` means that connection
    # was deleted since. Blank source_bucket: the same bucket.
    source_connection = models.ForeignKey(
        S3Connection, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    source_bucket = models.CharField(max_length=255, blank=True, default="")
    # The folder whose layers are converted ("incoming/", "" is never allowed).
    source_prefix = models.TextField()
    # Where the layers go: blank, beside each file (one folder per layer), or one folder.
    destination_prefix = models.TextField(blank=True, default="")
    license = models.CharField(max_length=100, default="other", blank=True)
    license_url = models.URLField(max_length=2000, blank=True, default="")
    on_exists = models.CharField(max_length=10, choices=OnExists.choices, default=OnExists.SKIP)
    # N: the most jobs running at once.
    concurrency = models.PositiveSmallIntegerField(default=1)
    # Layers left out because they already existed (on_exists = skip):
    # [{"key", "name", "kind", "reason"}] - they get no job.
    skipped = models.JSONField(default=list, blank=True)
    # Also publish a VRT collection of the batch's converted GeoTIFFs once they
    # are all done (see apps.s3.bulk_vrt): its name, and where it has got to -
    # {state: pending | building | done | skipped | failed, message, folder?, key?,
    # count?, leftOut?}. Empty without create_vrt. It never fails the batch.
    # On demand (CLOUDNATIVEGIS_ON_DEMAND): the server type (GeoHosting's id) its
    # servers are started as - N of them, each running one layer at a time - and
    # whether the batch deletes them once it's over (else they're kept running,
    # and billed). Null without on demand (see apps.s3.bulk_servers).
    hetzner_server_id = models.PositiveIntegerField(null=True, blank=True)
    auto_destroy = models.BooleanField(default=True)
    create_3857 = models.BooleanField(default=True)
    # Floating-point GeoTIFFs stored with LERC, each value within this; null = lossless.
    max_z_error = models.FloatField(null=True, blank=True)
    create_vrt = models.BooleanField(default=False)
    vrt_name = models.CharField(max_length=255, blank=True, default="")
    vrt = models.JSONField(default=dict, blank=True)
    raster_dataset = models.JSONField(default=dict, blank=True)
    # PMTiles of the raster dataset (see apps.s3.bulk_pmtiles): the options
    # asked for, empty for none, and where they have got to.
    pmtiles_options = models.JSONField(default=dict, blank=True)
    pmtiles = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.RUNNING)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    @property
    def on_demand(self):
        """Whether the batch runs its layers on servers GeoHosting starts for it."""
        return self.hetzner_server_id is not None

    @property
    def is_cross_bucket(self):
        """Whether the folder is read from another bucket than the layers go to."""
        return bool(self.source_bucket)

    @property
    def is_active(self):
        return self.status in self.ACTIVE

    def to_dict(self, with_jobs=True):
        """The batch and its layers, as the bulk upload API serves it.

        Jobs are in the order they run; layers skipped for already existing
        come last. Every job still being converted - whichever step it is
        at - is "running" here; a layer is "queued" until it has a slot.
        `counts` and `progress` sum them up (see summary). Without
        `with_jobs`, only those: what the Jobs panel polls every few
        seconds, which for a batch of 1,000 layers shouldn't be all of them.
        """
        data = self._details()
        if not with_jobs:
            return {**data, **self.summary()}
        jobs = [
            {
                "key": job.origin_key,
                "name": job.source_name,
                "kind": job.kind,
                "status": _JOB_STATUS.get(job.status, "running"),
                "progress": job.progress,
                "message": job.message,
                "error": job.error or None,
                "jobId": str(job.id),
            }
            for job in self.jobs.order_by("created_at", "source_name")
        ]
        jobs += [
            {
                "key": item["key"],
                "name": item["name"],
                "kind": item["kind"],
                "status": "skipped",
                "progress": 100,
                "message": item["reason"],
                "error": None,
                "jobId": None,
            }
            for item in self.skipped
        ]
        return {
            **data,
            **_summarize([(job["status"], job["progress"]) for job in jobs]),
            "jobs": jobs,
        }

    def summary(self):
        """{counts, progress} of its layers, read without loading each one.

        counts: {total, waiting, running, completed, failed, skipped,
        cancelled}; progress: 0-100, the finished layers plus the running
        ones' own progress.
        """
        rows = [
            (_JOB_STATUS.get(status, "running"), progress)
            for status, progress in self.jobs.values_list("status", "progress")
        ]
        rows += [("skipped", 100)] * len(self.skipped)
        return _summarize(rows)

    def _details(self):
        return {
            "id": str(self.id),
            "connectionId": str(self.connection_id) if self.connection_id else None,
            "sourceConnectionId": (
                str(self.source_connection_id) if self.source_connection_id else None
            ),
            "sourceName": self.source_label,
            "prefix": self.source_prefix,
            "status": self.status,
            "concurrency": self.concurrency,
            "onExists": self.on_exists,
            "maxZError": self.max_z_error,
            "vrt": self.vrt if self.create_vrt else None,
            "rasterDataset": self.raster_dataset or None,
            "pmtiles": self.pmtiles or None,
            "servers": self.servers_summary(),
            "createdAt": self.created_at.isoformat(),
            "completedAt": self.completed_at.isoformat() if self.completed_at else None,
        }

    def servers_summary(self):
        """How many of its servers are in each state (on demand; else None).

        {"starting", "ready", "stopping", "failed"}: those GeoHosting is
        starting, can run a layer, is deleting, or couldn't start.
        """
        if not self.on_demand:
            return None
        statuses = list(self.servers.values_list("status", flat=True))
        return {
            "starting": statuses.count("provisioning"),
            "ready": statuses.count("ready"),
            "stopping": statuses.count("deleting"),
            "failed": statuses.count("failed"),
        }

    @property
    def source_label(self):
        """What the folder is read from, when not the destination's bucket (else None)."""
        if not self.is_cross_bucket:
            return None
        return self.source_connection.name if self.source_connection_id else self.source_bucket


def _summarize(rows):
    """{counts, progress} of (status, progress) per layer - status as to_dict gives it."""
    statuses = [status for status, _progress in rows]
    counts = {
        "total": len(rows),
        "waiting": statuses.count("queued"),
        "running": statuses.count("running"),
        "completed": statuses.count("completed"),
        "failed": statuses.count("failed"),
        "skipped": statuses.count("skipped"),
        "cancelled": statuses.count("cancelled"),
    }
    if not rows:
        return {"counts": counts, "progress": 100}
    done = sum(
        0 if status == "queued" else progress if status == "running" else 100
        for status, progress in rows
    )
    return {"counts": counts, "progress": round(done / len(rows))}


_JOB_STATUS = {
    "queued": "queued",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "cancelled",
}
