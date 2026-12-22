"""Shared job orchestration for CloudNativeGIS Lite conversions (PMTiles, COG).

Format-specific modules (`pmtiles.py`, `cog.py`) validate/prepare their own
source file, then a CngLiteJob runs through CNGProcessingClient. What differs
per kind - which cng-lite endpoint to submit to, what files each layer gets,
which of a GeoPackage's contents it converts - is each module's Converter
(see converter_for). CloudNativeGIS uploads every result straight to the
bucket (see apps.s3.direct_upload); CloudBench writes the Portolan metadata.
"""

import hashlib
import logging
import shutil
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from functools import cached_property
from pathlib import Path, PurePosixPath

import httpx
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import close_old_connections
from django.utils import timezone

from apps.core.retry import retry_if_locked, retry_transient_request

from . import background, cng_callback, direct_upload, portolan, portolan_mosaic
from .client import get_s3_client
from .geopackage import is_geopackage
from .models import (
    ACTIVE_CNG_LITE_JOB_STATUSES,
    AWAITING_LAYER_SELECTION,
    CANCELLABLE_CNG_LITE_JOB_STATUSES,
    CngLiteJob,
    CngLiteJobLog,
    CngLiteJobStatus,
    JobCancelled,
    S3Connection,
    is_awaiting_layer_selection,
    readable_layer_error,
)

logger = logging.getLogger(__name__)

# The message of a GeoPackage job whose chunked upload is still being put
# together and sent to S3, before it's inspected (see
# pmtiles.inspect_chunked_geopackage): a restart can't carry that on.
STAGING_MESSAGE = "Uploading the GeoPackage to the bucket"


def _provider_name(user):
    return user.get_username() or user.email or f"CloudBench user {user.pk}"


class TargetExists(Exception):
    """The upload would publish into a folder that already holds data.

    Raised unless the upload was confirmed to replace it (`replace=True`),
    so an upload never silently overwrites an existing layer.
    """

    def __init__(self, folder, is_group):
        super().__init__(folder)
        self.folder = folder
        self.is_group = is_group


def target_folder(key, source_name):
    """The folder an upload publishes into, known before converting anything.

    A shapefile/TIFF becomes one layer folder, a GeoPackage one sub-catalog
    folder of layers - either way named after the uploaded file, beside the
    upload key (see CNGProcessingClient.layers / plan_layers).
    """
    parent = str(PurePosixPath(key).parent)
    parent = "" if parent in ("", ".") else parent
    name = portolan.sanitize_layer_id(PurePosixPath(source_name).stem)
    folder = f"{parent}/{name}" if parent else name
    # Every job's raw upload is kept under "<parent>/sources/"; replacing a
    # layer folder of that name would delete them.
    if name == "sources":
        raise ValueError('"sources" is reserved for uploaded source files; rename the file.')
    return folder


def folder_exists(s3_client, folder):
    return bool(
        s3_client.list_objects(prefix=f"{folder}/", delimiter="", max_keys=1).get("objects")
    )


def check_target(s3_client, key, source_name, replace):
    """Raise TargetExists if the upload's folder holds data and `replace` isn't set."""
    folder = target_folder(key, source_name)
    if not replace and folder_exists(s3_client, folder):
        raise TargetExists(folder, is_group=is_geopackage(source_name))
    return folder


class _HashingReader:
    """A file-like that hashes and counts what is read from `source`."""

    def __init__(self, source):
        self.source = source
        self.digest = hashlib.sha256()
        self.size = 0

    def read(self, size=-1):
        chunk = self.source.read(size)
        self.digest.update(chunk)
        self.size += len(chunk)
        return chunk


def _source_asset_key(job, catalog_folder):
    """Where a GeoPackage's original is kept: "<group>/source/<name>"."""
    return f"{catalog_folder}/{portolan.SOURCE_FOLDER}/{PurePosixPath(job.source_name).name}"


def _publish_source(job, s3_client, catalog_folder, source_client=None):
    """Move a GeoPackage's original upload into its layer group's folder.

    From where it was staged for conversion ("<parent>/sources/<job>/") to
    "<group>/source/<name>", so it's kept once beside the layers it produced
    and goes with them if the group is deleted. A job converting a file
    where it is (`source_in_place`, in `source_client`'s bucket) streams a
    copy across, hashing it on the way (for file:checksum/size), and leaves
    the original alone; any other GeoPackage, never staged on CloudBench's
    own disk, is copied within S3 instead, with no checksum recorded.
    Returns each layer's `source` asset (href relative to a layer folder),
    or None if the move failed - best-effort, like the rest of the catalog
    metadata.
    """
    name = PurePosixPath(job.source_name).name
    dest_key = _source_asset_key(job, catalog_folder)
    file = None
    try:
        if job.source_in_place:
            stream = source_client.get_object_stream(job.source_key)
            body = _HashingReader(stream)
            try:
                s3_client.client.upload_fileobj(
                    body,
                    job.bucket,
                    dest_key,
                    ExtraArgs={"ContentType": portolan.GEOPACKAGE_MEDIA_TYPE},
                )
            finally:
                stream.close()
            file = {
                "checksum": portolan.sha256_multihash(body.digest.digest()),
                "size": body.size,
            }
        else:
            s3_client.client.copy(
                {"Bucket": job.bucket, "Key": job.source_key}, job.bucket, dest_key
            )
        if not job.source_in_place:
            if job.source_key and job.source_key != dest_key:
                s3_client.delete_object(job.source_key)
            job.source_key = dest_key
            update_job(job.id, source_key=dest_key)
    except Exception:
        logger.exception("Job %s: couldn't move the GeoPackage into %s", job.id, dest_key)
        return None
    return {
        "filename": f"../{portolan.SOURCE_FOLDER}/{name}",
        "role": "source",
        "media_type": portolan.GEOPACKAGE_MEDIA_TYPE,
        "file": file,
    }


def _connection_or_none(connection_id):
    try:
        return S3Connection.objects.filter(pk=connection_id).first()
    except (ValueError, ValidationError):
        return None


def host_name(connection_id):
    """The Portolan `host` name: the connection's organisation, else the server default."""
    connection = _connection_or_none(connection_id)
    return (connection.organisation_name if connection else "") or settings.PORTOLAN_HOST_NAME


def host_contact_email(connection_id):
    """The Portolan `host` contact: the connection's own, else the server default.

    A connection with its own organisation name never gets the server's email.
    """
    connection = _connection_or_none(connection_id)
    if connection and (connection.contact_email or connection.organisation_name):
        return connection.contact_email
    return settings.PORTOLAN_HOST_EMAIL


def cng_lite_headers():
    """Auth header for every request to CloudNativeGIS Lite, if a token is configured."""
    if not settings.CLOUDNATIVEGIS_API_TOKEN:
        return {}
    return {"Authorization": f"Bearer {settings.CLOUDNATIVEGIS_API_TOKEN}"}


def job_directory(kind, job_id):
    return Path(settings.UPLOAD_TEMP_DIR) / kind / str(job_id)


def sources_directory_key(target_key, job_id):
    """Folder for persisting a job's raw uploads, grouped alongside its eventual output."""
    directory = str(PurePosixPath(target_key).parent)
    prefix = "" if directory in ("", ".") else f"{directory}/"
    return f"{prefix}sources/{job_id}"


def source_object_key(target_key, job_id, filename):
    """Key for persisting the file used as the conversion input."""
    return f"{sources_directory_key(target_key, job_id)}/{filename}"


# How long to wait for one conversion: CLOUDNATIVEGIS_CONVERSION_TIMEOUT,
# plus this much per GB uploaded, up to a cap - a big shapefile genuinely
# takes longer to tile than a small one.
CONVERSION_TIMEOUT_PER_GB = 10 * 60
MAX_CONVERSION_TIMEOUT = 6 * 60 * 60


def conversion_timeout(input_size):
    """Seconds to wait for a conversion of `input_size` bytes, scaled to it."""
    base = settings.CLOUDNATIVEGIS_CONVERSION_TIMEOUT
    scaled = base + round(CONVERSION_TIMEOUT_PER_GB * input_size / 1024**3)
    return max(base, min(scaled, MAX_CONVERSION_TIMEOUT))


def update_job(job_id, **values):
    """Save `values` on job `job_id` - unless it's being cancelled.

    Raises JobCancelled instead if the user has asked to stop it
    (CANCELLING): whatever runs it stops at its next update, rather than
    carrying on (or overwriting CANCELLING). finish_job is what ends it.
    Retries a few times if sqlite's writer lock refuses it (see
    apps.core.retry) - several conversions saving their progress at once.
    """
    updated = retry_if_locked(
        lambda: CngLiteJob.objects.filter(pk=job_id)
        .exclude(status=CngLiteJobStatus.CANCELLING)
        .update(updated_at=timezone.now(), **values)
    )
    if not updated:
        raise_if_cancelling(job_id)


def raise_if_cancelling(job_id):
    """Raise JobCancelled if the user has asked to stop job `job_id`."""
    if CngLiteJob.objects.filter(pk=job_id, status=CngLiteJobStatus.CANCELLING).exists():
        raise JobCancelled(f"Conversion {job_id} was cancelled.")


def finish_job(job, outcome, **values):
    """End `job` as `outcome` (completed/failed/cancelled), saving `values` with it.

    With CLOUDNATIVEGIS_ON_DEMAND, for an auto_destroy job, it's
    DEPROVISIONING first - `outcome` and `values` saved, so a restart can
    carry on with just this - while GeoHosting deletes its server. A failure to delete it is only logged:
    the job's outcome stands either way. A job failing while it was being
    cancelled ends cancelled. Saved even while CANCELLING (unlike
    update_job): this is what ends it.
    """

    def save(**fields):
        retry_if_locked(
            CngLiteJob.objects.filter(pk=job.id).update, updated_at=timezone.now(), **fields
        )
        for field, value in fields.items():
            setattr(job, field, value)

    if outcome == CngLiteJobStatus.FAILED and (
        CngLiteJob.objects.filter(pk=job.id, status=CngLiteJobStatus.CANCELLING).exists()
    ):
        outcome = CngLiteJobStatus.CANCELLED
        values = {**values, "message": "Conversion cancelled", "error": ""}

    if job.deprovisions:
        save(status=CngLiteJobStatus.DEPROVISIONING, outcome=outcome, **values)
        try:
            job.deprovision()
        except Exception:
            logger.exception("Job %s: couldn't delete its CloudNativeGIS server", job.id)
        values = {}
    save(status=outcome, completed_at=timezone.now(), **values)


def cancel_job(job):
    """Ask `job` to stop: CANCELLING, until whatever runs it stops.

    That's at its next update or poll (JobCancelled), when it's deprovisioned
    and ends CANCELLED (see finish_job). The jobs waiting on it (a
    GeoPackage's raster job, after its vector one) are cancelled with it.
    Only while it's CANCELLABLE: raises ValueError otherwise (e.g. already
    publishing, or finished). A GeoPackage still waiting for its layers to
    be picked has nothing running: see pmtiles.cancel_geopackage_inspection.
    """
    cancelling = {
        "status": CngLiteJobStatus.CANCELLING,
        "message": "Cancelling the conversion",
        "updated_at": timezone.now(),
    }
    cancelled = (
        CngLiteJob.objects.filter(pk=job.pk, status__in=CANCELLABLE_CNG_LITE_JOB_STATUSES)
        .exclude(AWAITING_LAYER_SELECTION)
        .update(**cancelling)
    )
    if not cancelled:
        job.refresh_from_db()
        raise ValueError(f"A {job.get_status_display().lower()} conversion can't be cancelled.")
    CngLiteJob.objects.filter(depends_on=job, status=CngLiteJobStatus.PENDING).update(**cancelling)
    was_polling = job.status == CngLiteJobStatus.POLLING
    job.refresh_from_db()
    if was_polling:
        # With callbacks nothing runs a job waiting for one to notice
        # CANCELLING: finish it now (see cng_callback.after_cancel).
        cng_callback.after_cancel(job.pk)


def stalled_after():
    """Seconds an active job may go without an update before it's taken as stalled."""
    return settings.CLOUDNATIVEGIS_CONVERSION_TIMEOUT + 120


def expire_stalled_job(job, in_background=True):
    """Fail `job` if it's active but hasn't been updated for too long.

    Ended through finish_job, like any failed job: on demand, its server is
    deleted first. That waits for GeoHosting, so it's done in the
    background - or here with `in_background` off (see sweep_conversions);
    without a server to delete it's ended straight away. True if it was
    this caller's to end.
    """
    cutoff = timezone.now() - timedelta(seconds=stalled_after())
    # Claimed by this request only: any other sees it updated.
    claimed = CngLiteJob.objects.filter(
        pk=job.pk,
        status__in=ACTIVE_CNG_LITE_JOB_STATUSES,
        updated_at__lt=cutoff,
    ).update(updated_at=timezone.now())
    if not claimed:
        return False
    shutil.rmtree(job_directory(job.kind, job.pk), ignore_errors=True)
    job.refresh_from_db()
    if job.deprovisions and in_background:
        background.start(_end_stalled_job_in_background, job.id)
    else:
        _end_stalled_job(job)
    return True


def _end_stalled_job(job):
    """End a job expire_stalled_job claimed: failed - or, if it had finished
    and was only deleting its server, as it was going to."""
    if job.status == CngLiteJobStatus.DEPROVISIONING:
        finish_job(job, job.outcome or CngLiteJobStatus.FAILED)
    else:
        finish_job(
            job,
            CngLiteJobStatus.FAILED,
            error="Conversion was interrupted or stopped responding. Please retry the upload.",
            message="CloudNativeGIS conversion interrupted",
        )


@background.task
def _end_stalled_job_in_background(job_id):
    close_old_connections()
    try:
        _end_stalled_job(CngLiteJob.objects.get(pk=job_id))
    except Exception:
        logger.exception("Job %s: couldn't end it after it stalled", job_id)
    finally:
        close_old_connections()


def sweep_conversions():
    """Check on every active conversion that's gone quiet; returns the threads doing it.

    What the Jobs list does for its viewer's jobs (cng_callback.reconcile,
    expire_stalled_job, expire_stalled_inspection), for everyone's - so a
    conversion waiting for a callback that never comes, or whose thread
    died, still times out and has its on-demand server deleted when nobody
    has the Jobs list open. Run every minute or so by the sweep_conversions
    command, or from the admin's jobs list.

    Each job found quiet is checked in a thread of its own, done there
    (not handed to yet another thread), so joining the threads returned
    waits for all of it. Every check claims the job first, so this can run
    alongside the Jobs list, a bulk coordinator and itself.
    """
    quiet_for = [stalled_after(), settings.CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT]
    if cng_callback.enabled():
        quiet_for.append(settings.CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER)
    cutoff = timezone.now() - timedelta(seconds=min(quiet_for))
    job_ids = list(
        CngLiteJob.objects.filter(
            status__in=ACTIVE_CNG_LITE_JOB_STATUSES, updated_at__lt=cutoff
        ).values_list("pk", flat=True)
    )
    threads = [
        threading.Thread(target=_sweep_job, args=(job_id,), daemon=True) for job_id in job_ids
    ]
    for thread in threads:
        thread.start()
    return threads


def _sweep_job(job_id):
    """Check on job `job_id` once, as the Jobs list does (see sweep_conversions)."""
    close_old_connections()
    try:
        job = CngLiteJob.objects.filter(pk=job_id).first()
        if job is None:
            return
        if is_awaiting_layer_selection(job):
            # Nothing runs it: only a human picking its layers moves it on.
            expire_stalled_inspection(job, in_background=False)
        elif not cng_callback.reconcile(job, in_background=False):
            expire_stalled_job(job, in_background=False)
    except Exception:
        logger.exception("Job %s: couldn't check on it", job_id)
    finally:
        close_old_connections()


def request_json(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    response.raise_for_status()
    return parse_json(response, method, path)


def parse_json(response, method, path):
    """A CloudNativeGIS response's JSON body; ValueError if it isn't JSON."""
    try:
        return response.json()
    except ValueError as exc:
        raise ValueError(
            f"CloudNativeGIS returned a non-JSON response from {method} {path} "
            f"(HTTP {response.status_code}): {response.text[:200]!r}. "
            "Check that CLOUDNATIVEGIS_URL points at CloudNativeGIS Lite."
        ) from exc


def _response_body(response):
    """What to log of a response's body: its JSON, else (some of) its text."""
    try:
        return response.json()
    except Exception:  # noqa: BLE001 - not JSON, or a stream never read
        try:
            return {"text": response.text[:2000]}
        except Exception:  # noqa: BLE001
            return None


def wait_for_job(client, job_id, cng_job_id, deadline):
    """Poll cng-lite until its job finishes, returning the finished job's body.

    For a mosaic (see apps.s3.mosaic.run_mosaic); a conversion polls through
    CNGProcessingClient.poll instead.

    Relays cng-lite's live progress (e.g. "Converting layer 2/5: dashboard",
    40% through) into the job's own message/progress as it goes, so the
    frontend shows real movement across a multi-layer GeoPackage (or a
    mosaic's tiles) instead of sitting at one fixed value.
    """
    while time.monotonic() < deadline:
        body = client.get(f"api/v1/jobs/{cng_job_id}").json()
        if body.get("status") == "failed":
            raise ValueError(
                f"CloudNativeGIS conversion failed: {body.get('detail') or 'Unknown error'}"
            )
        if body.get("status") == "done":
            return body
        raise_if_cancelling(job_id)
        detail = body.get("detail")
        if detail:
            fraction = body.get("detailProgress")
            values = {"message": detail}
            if fraction is not None:
                values["progress"] = 20 + round(60 * fraction)
            update_job(job_id, **values)
        time.sleep(min(settings.CLOUDNATIVEGIS_POLL_INTERVAL, max(0, deadline - time.monotonic())))
    raise TimeoutError("Timed out waiting for CloudNativeGIS to produce the converted file(s).")


class CngJobNotFound(Exception):
    """CloudNativeGIS no longer has the job (or its results).

    It keeps jobs in memory only, for a limited time (LITE_JOB_RESULT_TTL):
    a restart of it, or results not collected in time, loses them.
    """


class StillProcessing(Exception):  # noqa: N818 - a state, not an error
    """CloudNativeGIS is still at it, and a callback will say when it isn't (see
    apps.s3.cng_callback): the run ends here, the job left polling."""


class TakenOver(Exception):  # noqa: N818 - a state, not an error
    """Something else moved the job past polling first (a callback's run, a
    reconcile, a restart's resume): it carries the job on, this run stops."""


@dataclass(frozen=True)
class Converter:
    """What differs between conversion kinds (see pmtiles.CONVERTER, cog.CONVERTER)."""

    # cng-lite endpoint the job is submitted to.
    endpoint: str
    # assets_for(layer_id, job) -> [{role, filename, media_type}]: a layer's files.
    assets_for: Callable
    # pick_layers(inspection) -> [name]: which of a GeoPackage's contents
    # (CloudNativeGIS's /gpkg/layers report) this kind converts.
    pick_layers: Callable
    # payload(job) -> dict: extra fields for the submission, beyond `source`.
    payload: Callable


def plan_layers(job, names, assets_for):
    """Decide each layer's folder name and file names before converting anything.

    `names` are the layers to convert as CloudNativeGIS knows them - a
    GeoPackage's layers or raster tables - or [None] for a single-layer
    source, titled after the uploaded file. Returns [{'name', 'layer_id',
    'title', 'assets'}], so each file's final key is known up front, to hand
    CloudNativeGIS an upload URL for it. The same job always plans the same.
    """
    taken = set()
    layers = []
    for name in names:
        title_stem = name if name is not None else PurePosixPath(job.source_name).stem
        layer_id = portolan.unique_layer_id(portolan.sanitize_layer_id(title_stem), taken)
        layers.append(
            {
                "name": name,
                "layer_id": layer_id,
                "title": portolan.prettify(title_stem),
                "assets": assets_for(layer_id, job),
            }
        )
    return layers


def converter_for(kind):
    # pmtiles/cog/copc import this module, so they're only imported when needed.
    from . import cog, copc, pmtiles  # noqa: PLC0415

    return {
        pmtiles.KIND: pmtiles.CONVERTER,
        cog.KIND: cog.CONVERTER,
        copc.KIND: copc.CONVERTER,
    }[kind]


class CNGProcessingClient:
    """Runs one CngLiteJob through CloudNativeGIS, one step per status.

        provision  pending/provisioning -> pushing
        push       pushing              -> polling (cng_job_id)
        poll       polling              -> verifying (cng_results/cng_errors)
        verify     verifying            -> publishing
        publish    publishing           -> (deprovisioning ->) completed
        fail       any                  -> (deprovisioning ->) failed
        cancel     cancelling           -> (deprovisioning ->) cancelled

    Deprovisioning - only with CLOUDNATIVEGIS_ON_DEMAND - deletes the job's
    server, whether it completed, failed or was cancelled (see finish_job).
    A job the user cancels (see cancel_job) stops at its next update or
    poll (JobCancelled).

    Each step reads what it needs from the job and writes its outcome back to
    it, so run() carries on from whichever step the job's status says it's at
    - e.g. a job left "polling" resumes polling its cng_job_id. Each step also
    keeps the job's progress/message current for the frontend.

    CloudNativeGIS uploads every result straight to the bucket, through a
    presigned URL per file (see apps.s3.direct_upload): push plans each
    layer's folder and files up front (plan_layers, the job kind's Converter
    naming them), verify checks what arrived, and publish writes each
    layer's Portolan entry - collection.json/README.md/AGENTS.md/default
    style (see apps.s3.portolan) - in its own folder under wherever
    `job.output_key` pointed ("{parent}/{layer_id}/"). A GeoPackage's layers
    sit in its sub-catalog, its layer group (see apps.s3.layer_groups). A
    bulk-upload job not publishing to the bucket's top level also nests in
    its batch's shared sub-catalog (`_batch_folder`), a GeoPackage's own
    group included, so a batch's layers never surface outside it.
    """

    def __init__(self, job):
        self.job = job
        self.converter = converter_for(job.kind)
        self._http = None
        # Whether this run has checked the uploaded results yet: a job
        # resumed at "publishing" checks them again first.
        self._verified = False
        # Whether this run pushed the job, and whether CloudNativeGIS took
        # its callback then (an older version ignores it): see wait.
        self._pushed = False
        self._callback_accepted = False

    # -- Entry point ---------------------------------------------------------

    def run(self):
        """Run the job's remaining steps, ending it completed or failed."""
        close_old_connections()
        steps = [self.provision, self.push, self.wait, self.verify, self.publish]
        start = {
            CngLiteJobStatus.PENDING: 0,
            CngLiteJobStatus.PROVISIONING: 0,
            CngLiteJobStatus.PUSHING: 1,
            CngLiteJobStatus.POLLING: 2,
            CngLiteJobStatus.VERIFYING: 3,
            # Re-checks the uploaded files.
            CngLiteJobStatus.PUBLISHING: 3,
        }
        if self.job.status in (CngLiteJobStatus.DEPROVISIONING, CngLiteJobStatus.CANCELLING):
            # Interrupted once finished, or cancelled before it got to run
            # (e.g. waiting for the job it depends on): only its server's
            # left to delete.
            if self.job.status == CngLiteJobStatus.CANCELLING:
                outcome, values = CngLiteJobStatus.CANCELLED, {"message": "Conversion cancelled"}
            else:
                outcome, values = self.job.outcome or CngLiteJobStatus.FAILED, {}
            try:
                self.finish(outcome, **values)
            finally:
                close_old_connections()
            return
        try:
            if self.job.status not in start:
                raise ValueError(f"Can't run a conversion that is {self.job.status}.")
            index = start[self.job.status]
            if index > 0:
                # Resumed past provisioning (e.g. after a restart), when its
                # CloudNativeGIS may itself still be coming back up.
                self.job.wait_until_healthy()
            resubmitted = False
            while index < len(steps):
                try:
                    steps[index]()
                except CngJobNotFound:
                    # Its source is still in S3: submit it again, once.
                    if resubmitted:
                        raise
                    resubmitted = True
                    logger.warning(
                        "Job %s: CloudNativeGIS lost job %s, resubmitting",
                        self.job.id,
                        self.job.cng_job_id,
                    )
                    index = steps.index(self.push)
                    continue
                index += 1
        except StillProcessing:
            logger.info("Conversion %s: waiting for CloudNativeGIS to call back", self.job.id)
        except TakenOver:
            logger.info("Conversion %s: carried on elsewhere", self.job.id)
        except JobCancelled:
            logger.info("CloudNativeGIS conversion %s cancelled", self.job.id)
            self._discard_uploads()
            self.finish(CngLiteJobStatus.CANCELLED, message="Conversion cancelled")
        except Exception as exc:
            logger.exception("CloudNativeGIS conversion %s failed", self.job.id)
            self.fail(exc)
        finally:
            if self._http is not None:
                self._http.close()
            close_old_connections()

    # -- Steps -----------------------------------------------------------------

    def provision(self):
        """Get the CloudNativeGIS service to run on (see CngLiteJob.provision)."""
        self.update(
            status=CngLiteJobStatus.PROVISIONING,
            progress=5,
            message="Preparing CloudNativeGIS",
        )
        self.job.provision()

    def push(self):
        """Submit the job, with a presigned URL to read its source and one per result.

        Presigned URLs let cng-lite fetch the source and upload each result
        straight to its final key with plain HTTPS, using the credentials of
        whichever S3 connection the user picked, without cng-lite ever
        holding S3 credentials of its own. Each upload URL accepts only its
        file's content type, and lasts only as long as the job is waited for.
        """
        self.update(
            status=CngLiteJobStatus.PUSHING,
            progress=10,
            message="Sending the file to CloudNativeGIS",
        )
        timeout = conversion_timeout(self.job.input_size)
        source_url = self.source_client.generate_presigned_url(
            self.job.source_key, expiration=timeout
        )
        expiry = timeout + direct_upload.URL_MARGIN
        uploads = [
            {
                **({"layer": layer["name"]} if layer["name"] is not None else {}),
                "files": {
                    asset["role"]: {
                        "url": direct_upload.presign_put(
                            self.s3_client,
                            f"{layer['folder']}/{asset['filename']}",
                            expiry,
                            asset["media_type"],
                        ),
                        "content_type": asset["media_type"],
                    }
                    for asset in layer["assets"]
                },
            }
            for layer in self.layers(names=self._layer_names())
        ]
        payload = {"source": source_url, **self.converter.payload(self.job), "uploads": uploads}
        # Its secret is redacted from the log like any other (see CngLiteJobLog.redact).
        callback = cng_callback.callback_for(self.job)
        if callback:
            payload["callback"] = callback
        endpoint = self.converter.endpoint
        started = time.monotonic()
        try:
            response = self.http.request("POST", endpoint, json=payload)
        except httpx.HTTPError as exc:
            self._log("POST", endpoint, started, request_payload=payload, error=exc)
            raise
        # The presigned URLs' credentials are redacted (see CngLiteJobLog.redact).
        self._log("POST", endpoint, started, request_payload=payload, response=response)
        response.raise_for_status()
        submission = parse_json(response, "POST", endpoint)
        self._verified = False
        self._pushed = True
        self._callback_accepted = bool(callback) and submission.get("callback") == "accepted"
        self.update(
            status=CngLiteJobStatus.POLLING,
            cng_job_id=submission["job_id"],
            cng_results=None,
            cng_errors=None,
            # CloudNativeGIS's own progress (e.g. "Generating vector tiles
            # (PMTiles): 45% · GeoParquet ready", then "Uploading the
            # results (2 of 3)") is relayed from here, as 20-80%;
            # CloudBench's steps after it take the rest.
            progress=20,
            message="Waiting for CloudNativeGIS to start",
        )

    def wait(self):
        """Wait for CloudNativeGIS to be done: called back, or polled until it is.

        With callbacks (see apps.s3.cng_callback), it's checked once - right
        after the push, or when a callback or a reconcile carries it on -
        and, still processing, the run ends there (StillProcessing), the
        job left polling: nothing waits in a thread. Past its timeout (see
        conversion_timeout) it fails, as polling would. Polled until done
        instead without callbacks - or when CloudNativeGIS didn't take the
        callback this run sent it (a version without them).
        """
        if not cng_callback.enabled() or (self._pushed and not self._callback_accepted):
            self.poll_until_done()
            return
        if self.poll():
            return
        if cng_callback.past_deadline(self.job.id):
            raise TimeoutError(
                "Timed out waiting for CloudNativeGIS to produce the converted file(s)."
            )
        raise StillProcessing()

    def poll_until_done(self):
        """poll() every CLOUDNATIVEGIS_POLL_INTERVAL until done, or time out.

        The timeout scales with the upload's size (see conversion_timeout).
        """
        deadline = time.monotonic() + conversion_timeout(self.job.input_size)
        while time.monotonic() < deadline:
            if self.poll():
                return
            raise_if_cancelling(self.job.id)
            time.sleep(
                min(settings.CLOUDNATIVEGIS_POLL_INTERVAL, max(0, deadline - time.monotonic()))
            )
        raise TimeoutError("Timed out waiting for CloudNativeGIS to produce the converted file(s).")

    def poll(self):
        """Check on the conversion once; True once done (and its results saved).

        The results are what CloudNativeGIS uploaded, per layer - [{layer,
        files: {role: {size, sha256, info}}}] (a GeoPackage conversion has a
        layer per vector layer or raster table; anything else exactly one) -
        plus any layers/tables cng-lite skipped rather than failing the job.
        Until done, relays cng-lite's live per-layer progress (e.g.
        "Converting layer 2/5: dashboard", 40% through) into the job's
        message/progress, so a multi-layer GeoPackage shows real movement.
        """
        path = f"api/v1/jobs/{self.job.cng_job_id}"
        started = time.monotonic()
        try:
            # A GET: safe to retry on its own past the transport's own
            # retries (self.http), for a connection that failed after it
            # was already made (e.g. reset mid-read), not just refused.
            response = retry_transient_request(self.http.get, path)
        except httpx.HTTPError as exc:
            self._log("GET", path, started, error=exc)
            raise
        if response.status_code == 404:
            error = f"CloudNativeGIS has no job {self.job.cng_job_id}."
            self._log("GET", path, started, response=response, error=error)
            raise CngJobNotFound(error)
        try:
            body = parse_json(response, "GET", path)
        except ValueError as exc:
            self._log("GET", path, started, response=response, error=exc)
            raise
        # Only what changes something is logged - not every "still at it".
        if body.get("status") in ("done", "failed"):
            self._log("GET", path, started, response=response)
        if body.get("status") == "failed":
            raise ValueError(
                f"CloudNativeGIS conversion failed: {body.get('detail') or 'Unknown error'}"
            )
        if body.get("status") == "done":
            if "outputs" not in body:
                raise ValueError(
                    "CloudNativeGIS didn't upload the results itself: it needs updating "
                    "to a version that does."
                )
            uploaded = body["outputs"].get("layers") or []
            if not uploaded:
                raise ValueError("CloudNativeGIS uploaded no results.")
            self._claim_verifying(
                cng_results=uploaded,
                cng_errors=body.get("errors") or [],
                progress=82,
                message="Checking the uploaded files",
            )
            return True
        detail = body.get("detail")
        if detail:
            fraction = body.get("detailProgress")
            values = {"message": detail}
            if fraction is not None:
                values["progress"] = 20 + round(60 * fraction)
            self.update(**values)
        return False

    def _claim_verifying(self, **values):
        """Move the job from POLLING to VERIFYING, saving `values` - unless
        something else did first (TakenOver), or it's being cancelled."""
        values = {"status": CngLiteJobStatus.VERIFYING, **values}
        moved = retry_if_locked(
            lambda: CngLiteJob.objects.filter(
                pk=self.job.id, status=CngLiteJobStatus.POLLING
            ).update(updated_at=timezone.now(), **values)
        )
        if not moved:
            raise_if_cancelling(self.job.id)
            raise TakenOver(f"Conversion {self.job.id} is no longer polling.")
        for field, value in values.items():
            setattr(self.job, field, value)

    def verify(self):
        """Check what CloudNativeGIS uploaded is in the bucket as it reported.

        Its word isn't taken for it (see direct_upload.verify_uploads): a
        mismatch fails the job, and a new layer's half-written folder is
        removed. A replaced one's is left as it is, to look into.
        """
        if self.job.status != CngLiteJobStatus.VERIFYING:
            self.update(
                status=CngLiteJobStatus.VERIFYING,
                progress=82,
                message="Checking the uploaded files",
            )
        layers = self.uploaded_layers()
        expected = [
            (f"{layer['folder']}/{asset['filename']}", asset["output"]["size"], asset["media_type"])
            for layer in layers
            for asset in layer["assets"]
        ]
        try:
            direct_upload.verify_uploads(self.s3_client, expected)
        except ValueError:
            if not self.job.replace_existing:
                for layer in layers:
                    self.s3_client.delete_prefix(f"{layer['folder']}/")
            raise
        self._verified = True

    def publish(self):
        """Publish each uploaded layer as its own Portolan layer, then complete the job."""
        if not self._verified:
            self.verify()
        job = self.job
        self.update(
            status=CngLiteJobStatus.PUBLISHING,
            progress=86,
            message="Publishing to the catalog",
        )
        layers = self.uploaded_layers()
        # The GeoPackage's own layer group ("", "" otherwise) - kept apart
        # from `catalog_folder` below, which a batch can also set, so only a
        # real GeoPackage group gets its original kept (_publish_source) and
        # a `source` asset.
        gpkg_folder, gpkg_title = self.catalog()
        catalog_folder, catalog_title = gpkg_folder, gpkg_title
        parent_folder = parent_title = parent_description = ""
        if catalog_folder:
            # Nests in its batch's shared sub-catalog too, if it has one.
            catalog_description = f"Layers from {job.source_name}, uploaded via CloudBench."
            parent_folder, parent_title = self._batch_folder()
            if parent_folder:
                parent_description = (
                    f"Layers from {job.batch.source_prefix}, uploaded via CloudBench."
                )
        else:
            # No GeoPackage group: the batch's shared sub-catalog (if it has
            # one) holds the layer directly, so it doesn't surface outside it.
            catalog_folder, catalog_title = self._batch_folder()
            catalog_description = (
                f"Layers from {job.batch.source_prefix}, uploaded via CloudBench."
                if catalog_folder
                else ""
            )
        # A GeoPackage's original is kept once in its group folder and
        # listed as each of its layers' `source` asset.
        source_asset = None
        if gpkg_folder:
            self.update(message="Keeping the original GeoPackage")
            source_asset = _publish_source(
                job,
                self.s3_client,
                gpkg_folder,
                self.source_client if job.source_in_place else None,
            )
        written = {
            f"{layer['folder']}/{asset['filename']}"
            for layer in layers
            for asset in layer["assets"]
        }
        if job.replace_existing:
            # The new files are already on their final keys: once they're
            # up, whatever else the replaced layer (or group) had goes.
            self.update(progress=88, message="Removing the replaced layer's old files")
            keep = written | ({_source_asset_key(job, gpkg_folder)} if source_asset else set())
            direct_upload.delete_leftovers(
                self.s3_client, target_folder(job.output_key, job.source_name), keep
            )
        provider_name = _provider_name(self.owner)
        host_email = host_contact_email(job.connection_id)
        organisation = host_name(job.connection_id)

        output_keys = []
        output_size = 0
        for index, layer in enumerate(layers):
            data_assets = []
            info = None
            table_info = None
            for asset in layer["assets"]:
                output = asset["output"]
                output_size += output["size"]
                output_keys.append(
                    {"name": asset["filename"], "key": f"{layer['folder']}/{asset['filename']}"}
                )
                data_assets.append(
                    {
                        "filename": asset["filename"],
                        "role": asset["role"],
                        "media_type": asset["media_type"],
                        "file": direct_upload.file_fields(output),
                    }
                )
                # A GeoParquet's info is its schema (and a bbox in its own
                # CRS); the WGS84 bbox/zoom/layer names always come from the
                # PMTiles or COG.
                if asset["media_type"] == portolan.PARQUET_MEDIA_TYPE:
                    table_info = output.get("info")
                elif asset["role"] != "thumbnail" and info is None:
                    info = output.get("info")

            self.update(
                progress=90 + round(7 * index / len(layers)),
                message=f"Writing the catalog entry: {layer['title']}",
            )
            if job.kind == "cog" and job.batch_id and job.batch.raster_dataset:
                self.publish_dataset_tile(layer, data_assets, info)
                continue
            portolan.finalize_layer(
                self.s3_client,
                folder=layer["folder"],
                layer_id=layer["layer_id"],
                title=layer["title"],
                kind=job.kind,
                data_assets=[*data_assets, source_asset] if source_asset else data_assets,
                license_id=job.license,
                license_url=job.license_url,
                provider_name=provider_name,
                source_name=job.source_name,
                info=info,
                table_info=table_info,
                host_name=organisation,
                host_email=host_email,
                catalog_folder=catalog_folder,
                catalog_title=catalog_title,
                catalog_description=catalog_description,
                parent_folder=parent_folder,
                parent_title=parent_title,
                parent_description=parent_description,
            )
        self.complete(layers, output_keys, output_size)

    def publish_dataset_tile(self, layer, data_assets, info):
        """Write one raster dataset tile's own STAC item"""
        role = {asset["role"]: asset for asset in data_assets}
        completed_at = self.job.completed_at or self.job.created_at
        tile = {
            "id": layer["layer_id"],
            "title": layer["title"],
            "datetime": completed_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bbox": portolan.wgs84_bbox((info or {}).get("bbox")),
            "data": {
                "filename": role["data"]["filename"],
                "file": role["data"]["file"],
            },
        }
        if "visual" in role:
            tile["visual"] = {
                "filename": role["visual"]["filename"],
                "file": role["visual"]["file"],
            }
        dataset_folder = PurePosixPath(layer["folder"]).parent.as_posix()
        item = portolan_mosaic.build_item_json(
            folder="" if dataset_folder == "." else dataset_folder, tile=tile
        )
        self.s3_client.put_object(
            key=f"{layer['folder']}/{layer['layer_id']}.json",
            body=portolan_mosaic.dumps(item),
            content_type=portolan_mosaic.ITEM_MEDIA_TYPE,
        )

    def complete(self, layers, output_keys, output_size):
        """Mark the job completed, recording any layers/tables cng-lite skipped.

        Those are recorded on `job.error`, even though the job itself
        completes.
        """
        layer_errors = self.job.cng_errors or []
        if layer_errors:
            logger.warning(
                "Job %s: %d layer(s)/table(s) skipped: %s",
                self.job.id,
                len(layer_errors),
                layer_errors,
            )
        message = f"Published {len(layers)} layer{'s' if len(layers) != 1 else ''} to the catalog"
        if layer_errors:
            message += f" ({len(layer_errors)} skipped)"
        self.finish(
            CngLiteJobStatus.COMPLETED,
            progress=100,
            output_size=output_size,
            output_keys=output_keys,
            error="; ".join(
                f"{e['name']}: {readable_layer_error(e['error'])}" for e in layer_errors
            ),
            message=message,
        )

    def fail(self, exc):
        """Mark the job failed with a readable version of `exc`."""
        error = str(exc)
        if isinstance(exc, httpx.HTTPStatusError):
            error = f"CloudNativeGIS returned HTTP {exc.response.status_code}. Check its logs."
        elif isinstance(exc, httpx.RequestError):
            error = "Could not contact CloudNativeGIS. Check the service URL and connectivity."
        self.finish(
            CngLiteJobStatus.FAILED,
            message="CloudNativeGIS conversion failed",
            error=error,
        )

    def finish(self, outcome, **values):
        """End the job as `outcome`, deleting its server first (see finish_job)."""
        # Its files aren't needed any more, whatever happens to its server.
        self._clean_up()
        finish_job(self.job, outcome, **values)

    # -- Shared resources ------------------------------------------------------

    @cached_property
    def owner(self):
        return self.job.owner

    @cached_property
    def s3_client(self):
        if self.job.connection_id is None:
            raise ValueError("The S3 connection this conversion was uploading to has been deleted.")
        return get_s3_client(self.job.connection_id, self.owner)

    @cached_property
    def source_client(self):
        """The client for the bucket the job's source is read from.

        The job's own unless it converts a file where it already is
        (`source_in_place`), in another connection's bucket: that is only
        read - never moved or deleted.
        """
        if not self.job.source_in_place:
            return self.s3_client
        if self.job.source_connection_id is None:
            raise ValueError(
                "The S3 connection this conversion was reading its file from has been deleted."
            )
        return get_s3_client(self.job.source_connection_id, self.owner)

    @property
    def http(self):
        """Client for the job's CloudNativeGIS (set by provision()).

        Retries a connection that was refused outright (e.g. an on-demand
        server's cng-lite settling right after it came up) - only ever
        before anything was sent, so this is safe for push() too, not only
        poll()'s GETs.
        """
        if self._http is None:
            self._http = httpx.Client(
                base_url=f"{self.job.server_url}/",
                timeout=httpx.Timeout(60, connect=10),
                follow_redirects=False,
                headers=self.job.cloudnativegis_headers(),
                transport=httpx.HTTPTransport(retries=2),
            )
        return self._http

    @property
    def directory(self):
        return job_directory(self.job.kind, self.job.id)

    def _log(self, method, path, started, *, request_payload=None, response=None, error=None):
        """Log a request to the job's CloudNativeGIS (see CngLiteJobLog)."""
        CngLiteJobLog.record(
            self.job,
            target=CngLiteJobLog.Target.CLOUDNATIVEGIS,
            method=method,
            url=f"{self.job.server_url}/{path.lstrip('/')}",
            request_payload=request_payload,
            status_code=response.status_code if response is not None else None,
            response_payload=_response_body(response) if response is not None else None,
            error=str(error) if error else "",
            duration_ms=(time.monotonic() - started) * 1000,
        )

    def update(self, **values):
        """Save `values` on the job, in the database and on self.job."""
        update_job(self.job.id, **values)
        for field, value in values.items():
            setattr(self.job, field, value)

    def catalog(self):
        """(folder, title) of a GeoPackage's sub-catalog; ("", "") otherwise."""
        if not is_geopackage(self.job.source_name):
            return "", ""
        parent = str(PurePosixPath(self.job.output_key).parent)
        parent = "" if parent in ("", ".") else parent
        stem = PurePosixPath(self.job.source_name).stem
        gpkg_id = portolan.sanitize_layer_id(stem)
        return (f"{parent}/{gpkg_id}" if parent else gpkg_id), portolan.prettify(stem)

    def _batch_folder(self):
        """(folder, title) of the job's bulk-upload batch's shared sub-catalog; ("", "") otherwise.

        A batch (`job.batch`) whose layers don't go to the bucket's top
        level: `destination_prefix` ("into one folder"), or else
        `source_prefix` ("beside each file") - the one folder every job of
        the batch shares, however deep under it any one of them actually
        publishes (a recursive "beside each file" upload's files can sit in
        different sub-folders) - so none of them surfaces outside it.
        """
        batch = self.job.batch
        if batch is None or "/" not in self.job.output_key:
            return "", ""
        folder = (batch.destination_prefix or batch.source_prefix).strip("/")
        return folder, portolan.prettify(PurePosixPath(folder).name)

    def layers(self, names=None):
        """The job's planned layers (see plan_layers), each with its `folder`.

        `names` defaults to the ones it was submitted with: [None] for a
        single-layer source, else the GeoPackage's chosen `layers`.
        """
        if names is None:
            names = list(self.job.layers) if is_geopackage(self.job.source_name) else [None]
        catalog_folder, _title = self.catalog()
        base = catalog_folder or str(PurePosixPath(self.job.output_key).parent)
        base = "" if base in ("", ".") else base
        layers = plan_layers(self.job, names, self.converter.assets_for)
        for layer in layers:
            layer["folder"] = f"{base}/{layer['layer_id']}" if base else layer["layer_id"]
        return layers

    def uploaded_layers(self):
        """The planned layers CloudNativeGIS uploaded, each asset with its `output`.

        A layer it skipped has no outputs and is left out; so is a file it
        didn't make (e.g. a thumbnail that didn't render).
        """
        uploaded = {entry.get("layer"): entry["files"] for entry in self.job.cng_results or []}
        layers = []
        for layer in self.layers():
            files = uploaded.get(layer["name"])
            if files is None:
                continue
            layer["assets"] = [
                {**asset, "output": files[asset["role"]]}
                for asset in layer["assets"]
                if asset["role"] in files
            ]
            layers.append(layer)
        if not layers:
            raise ValueError("CloudNativeGIS uploaded no results.")
        return layers

    def _inspect_gpkg(self):
        """Ask CloudNativeGIS what the job's GeoPackage holds (POST api/v1/gpkg/layers).

        {"layers": [{name, geometryType, featureCount}], "rasterTables":
        [{name}]} - every layer and raster table it holds, regardless of
        this job's own kind. CloudNativeGIS downloads the whole file before
        reading it (see its resolve_source), same as push() does for the
        real conversion - so the presigned URL needs the same size-scaled
        expiry (conversion_timeout), not a fixed one a large GeoPackage
        could outlive on a freshly-booted on-demand server.
        """
        url = self.source_client.generate_presigned_url(
            self.job.source_key, expiration=conversion_timeout(self.job.input_size)
        )
        return request_json(self.http, "POST", "api/v1/gpkg/layers", json={"source": url})

    def _layer_names(self):
        """The layers to convert: [None] for one-layer sources, else the GeoPackage's.

        A GeoPackage whose layers weren't picked (uploaded straight to convert)
        is asked what it holds - and what of it this kind converts - so every
        layer's files can be planned.
        """
        if not is_geopackage(self.job.source_name):
            return [None]
        if self.job.layers is None:
            self.update(layers=self.converter.pick_layers(self._inspect_gpkg()))
        if not self.job.layers:
            raise ValueError("The GeoPackage has nothing of this kind to convert.")
        return list(self.job.layers)

    def inspect(self):
        """Ask CloudNativeGIS what the job's GeoPackage holds, for the upload dialog's picker.

        Provisions the job's CloudNativeGIS the same way a real conversion
        would (INSPECTING rather than PROVISIONING, so a restart or
        cancellation can't mistake this for a confirmed conversion under
        way - see resume_interrupted_conversions), then asks it directly,
        not through this job's own kind's Converter: the picker needs every
        layer and raster table, not just what this job's own kind converts.
        Lands back on PENDING with `inspection` set, same state as before
        this ran (see apps.s3.models.AWAITING_LAYER_SELECTION), for the user
        to pick from.
        """
        close_old_connections()
        try:
            self.update(
                status=CngLiteJobStatus.INSPECTING,
                progress=5,
                message="Preparing CloudNativeGIS",
            )
            self.job.provision()
            self.update(
                status=CngLiteJobStatus.PENDING,
                inspection=self._inspect_gpkg(),
                progress=0,
                message="Waiting for layer selection",
            )
        except JobCancelled:
            logger.info("CloudNativeGIS inspection %s cancelled", self.job.id)
            self.finish(CngLiteJobStatus.CANCELLED, message="Conversion cancelled")
        except Exception as exc:
            logger.exception("CloudNativeGIS inspection %s failed", self.job.id)
            self.fail(exc)
        finally:
            if self._http is not None:
                self._http.close()
            close_old_connections()

    def _discard_uploads(self):
        """Remove what CloudNativeGIS may have uploaded already, for a cancelled job.

        Only once it was submitted (it uploads straight to each layer's
        folder), and only a new layer's folder - empty before, as verify
        leaves it on a mismatch; a replaced one's is left as it is.
        """
        if not self.job.cng_job_id or self.job.replace_existing:
            return
        try:
            for layer in self.layers():
                self.s3_client.delete_prefix(f"{layer['folder']}/")
        except Exception:  # noqa: BLE001 - it's cancelled either way
            logger.exception("Job %s: couldn't remove its partial uploads", self.job.id)

    def _clean_up(self):
        # Only once the job's finished: until then a resumed job still needs
        # what's in there (staged source, downloaded results).
        shutil.rmtree(self.directory, ignore_errors=True)


def _awaiting_inspection(job):
    return job.status == CngLiteJobStatus.INSPECTING or (
        job.status == CngLiteJobStatus.PENDING and job.inspection is None and job.layers is None
    )


@background.task
def inspect_conversion(job_id):
    """Read GeoPackage job `job_id`'s contents (see CNGProcessingClient.inspect), unless
    that's done or running here."""
    close_old_connections()
    with background.exclusive(job_id) as free:
        if not free:
            logger.info("CloudNativeGIS inspection %s is already running", job_id)
            return
        job = CngLiteJob.objects.filter(pk=job_id).first()
        if job is None:
            logger.warning("CloudNativeGIS inspection %s no longer exists", job_id)
            return
        if not _awaiting_inspection(job):
            logger.info("CloudNativeGIS inspection %s is already done", job_id)
            return
        CNGProcessingClient(job).inspect()


def cancel_inspection(job):
    """Cancel a GeoPackage job still being inspected or awaiting layer selection.

    While INSPECTING, the background thread running inspect() is checking
    for CANCELLING at every wait (same as a real conversion provisioning):
    cancel_job works as-is. Awaiting layer selection (PENDING, inspection
    already done, nothing running to notice CANCELLING), there's nothing to
    stop - finish it directly instead, deprovisioning in the background if
    it has a server to delete.

    Raises ValueError if `job` isn't in either state.
    """
    if job.status == CngLiteJobStatus.INSPECTING:
        cancel_job(job)
        return
    claimed = (
        CngLiteJob.objects.filter(pk=job.pk)
        .filter(AWAITING_LAYER_SELECTION)
        .update(updated_at=timezone.now())
    )
    if not claimed:
        job.refresh_from_db()
        raise ValueError(f"A {job.get_status_display().lower()} conversion can't be cancelled.")
    job.refresh_from_db()
    _finish_idle_inspection(job, CngLiteJobStatus.CANCELLED, "Conversion cancelled")


def expire_stalled_inspection(job, in_background=True):
    """Give up on a GeoPackage job left awaiting layer selection too long.

    Unlike a running conversion, nothing updates this job once inspection
    lands on it - old `updated_at` just means a human hasn't decided yet,
    not that anything stalled. Only past
    CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT (long enough for that) is it
    given up on: an abandoned upload dialog (closed tab, no cancel) would
    otherwise leave an on-demand server running - and billed - forever,
    since there's no reaper for those yet (see GeoHosting's G5). A no-op
    unless `job` is actually stale. Its server deleted in the background,
    or here with `in_background` off (see sweep_conversions). True if it was
    this caller's to give up on.
    """
    cutoff = timezone.now() - timedelta(seconds=settings.CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT)
    claimed = (
        CngLiteJob.objects.filter(pk=job.pk)
        .filter(AWAITING_LAYER_SELECTION, updated_at__lt=cutoff)
        .update(updated_at=timezone.now())
    )
    if not claimed:
        return False
    job.refresh_from_db()
    message = "Gave up waiting for layers to be picked"
    if in_background:
        _finish_idle_inspection(job, CngLiteJobStatus.CANCELLED, message)
    else:
        finish_job(job, CngLiteJobStatus.CANCELLED, message=message)
    return True


def _finish_idle_inspection(job, outcome, message):
    """finish_job(job, outcome, message=message), backgrounded if it deprovisions.

    For a job with nothing actively running it (awaiting layer selection):
    cancel_inspection and expire_stalled_inspection both land here once
    they've claimed it.
    """
    if job.deprovisions:
        background.start(_finish_idle_inspection_in_background, job.id, outcome, message)
    else:
        finish_job(job, outcome, message=message)


@background.task
def _finish_idle_inspection_in_background(job_id, outcome, message):
    close_old_connections()
    try:
        job = CngLiteJob.objects.get(pk=job_id)
        finish_job(job, outcome, message=message)
    except Exception:
        logger.exception("Job %s: couldn't finish its inspection", job_id)
    finally:
        close_old_connections()


@background.task
def run_conversion(job_id):
    """Run conversion job `job_id` (see CNGProcessingClient), unless it's over or running here."""
    close_old_connections()
    with background.exclusive(job_id) as free:
        if not free:
            logger.info("CloudNativeGIS conversion %s is already running", job_id)
            return
        job = CngLiteJob.objects.filter(pk=job_id).first()
        if job is None:
            logger.warning("CloudNativeGIS conversion %s no longer exists", job_id)
            return
        if job.status not in ACTIVE_CNG_LITE_JOB_STATUSES:
            logger.info("CloudNativeGIS conversion %s is already %s", job_id, job.status)
            return
        CNGProcessingClient(job).run()


def _is_resumable(job):
    """Whether CNGProcessingClient can carry `job` on (it has a Converter)."""
    try:
        converter_for(job.kind)
    except KeyError:
        return False
    return True


def resume_interrupted_conversions(skip=()):
    """Run every conversion a restart left unfinished, oldest first; returns how many.

    Only for when nothing else is running conversions - e.g. at startup,
    before the server takes requests (see the resume_conversions command) -
    as any job still active then must have been interrupted. Each carries on
    from the step its status says it got to. A GeoPackage still being
    inspected resumes that (CNGProcessingClient.inspect); one already
    waiting for its layers to be picked is left alone. A job that depends on
    another runs after it, from wherever that one moved their source to. A
    kind that can't be resumed (a mosaic) is failed instead. A job left
    deprovisioning, any kind, has its server deleted and ends as it was
    going to. A job whose id is in `skip` is left alone.
    """
    jobs = list(
        CngLiteJob.objects.filter(status__in=ACTIVE_CNG_LITE_JOB_STATUSES)
        .exclude(AWAITING_LAYER_SELECTION)
        .order_by("created_at")
    )
    skip = {str(job_id) for job_id in skip}
    for job in jobs:
        if str(job.pk) in skip:
            continue
        with background.exclusive(job.pk) as free:
            if not free:
                logger.info("%s %s is already running", job.kind, job.id)
                continue
            job.refresh_from_db()
            if job.status in ACTIVE_CNG_LITE_JOB_STATUSES and not is_awaiting_layer_selection(job):
                _resume(job)
    return len(jobs)


def _resume(job):
    if job.status == CngLiteJobStatus.INSPECTING and job.message.startswith(STAGING_MESSAGE):
        logger.info("Failing %s %s: interrupted while staging", job.kind, job.id)
        finish_job(
            job,
            CngLiteJobStatus.FAILED,
            message="Upload interrupted",
            error="CloudBench restarted while the GeoPackage was being uploaded to the "
            "bucket. Please upload it again.",
        )
        return
    if job.status == CngLiteJobStatus.INSPECTING:
        logger.info("Resuming inspecting %s %s", job.kind, job.id)
        CNGProcessingClient(job).inspect()
        return
    if job.status == CngLiteJobStatus.DEPROVISIONING:
        logger.info("Resuming deleting the server of %s %s", job.kind, job.id)
        finish_job(job, job.outcome or CngLiteJobStatus.FAILED)
        return
    if job.status == CngLiteJobStatus.CANCELLING:
        logger.info("Finishing cancelling %s %s", job.kind, job.id)
        shutil.rmtree(job_directory(job.kind, job.id), ignore_errors=True)
        finish_job(job, CngLiteJobStatus.CANCELLED, message="Conversion cancelled")
        return
    if not _is_resumable(job):
        logger.info("Can't resume %s %s; failing it", job.kind, job.id)
        shutil.rmtree(job_directory(job.kind, job.id), ignore_errors=True)
        finish_job(
            job,
            CngLiteJobStatus.FAILED,
            message="CloudNativeGIS conversion interrupted",
            error="The conversion was interrupted by a restart. Please retry the upload.",
        )
        return
    logger.info("Resuming CloudNativeGIS conversion %s (%s)", job.id, job.status)
    if job.depends_on_id and job.status == CngLiteJobStatus.PENDING:
        dependency = CngLiteJob.objects.filter(pk=job.depends_on_id).first()
        if dependency is not None:
            job.source_key = dependency.source_key
            job.save(update_fields=["source_key", "updated_at"])
    CNGProcessingClient(job).run()
