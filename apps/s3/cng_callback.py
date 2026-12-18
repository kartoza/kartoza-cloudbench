"""CloudNativeGIS calling back when a conversion moves on, instead of being polled.

With settings.CLOUDNATIVEGIS_CALLBACK_URL set, a conversion's push sends
CloudNativeGIS a callback - `{url, secret}` - and its thread ends there, the
job left POLLING: nothing in CloudBench waits for it, so nothing is lost
when the process that pushed it goes away (a gunicorn worker recycled, say).
CloudNativeGIS then POSTs to the URL:

    POST /api/s3/conversion/callback/<job id>
    X-CNG-Timestamp: <unix seconds>
    X-CNG-Signature: sha256=<hex HMAC-SHA256(secret, "<timestamp>." + body)>
    {"job_id": "<its own job id>", "status": "processing" | "done" | "failed",
     "detail": "...", "progress": 0.4}

- Every job has its own secret, derived from the job's id and SECRET_KEY
  (callback_secret): nothing to store, and one job's secret - all a
  CloudNativeGIS server is ever given - says nothing about any other's.
- A callback whose signature doesn't match, or whose timestamp is more
  than CLOUDNATIVEGIS_CALLBACK_MAX_AGE old (a replay), is refused (401),
  the same way whether or not the job exists.
- It's a notification, not a result: "processing" only updates the job's
  progress message; "done"/"failed" has CloudBench GET the job from
  CloudNativeGIS itself, with its own token, then check what was uploaded
  to the bucket as always (CNGProcessingClient.verify). A forged or
  replayed callback can at most make it ask once more.
- Only for the CloudNativeGIS job the conversion is waiting on (its
  `cng_job_id`), while it's POLLING: a late callback - for a job resubmitted
  since, or already carried on - changes nothing.

A callback can still be lost (CloudBench restarting as it was sent, the
network). A job polling that hasn't heard anything for
CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER is asked about once (reconcile) -
from the Jobs list's requests, a bulk upload's coordinator, the periodic
sweep (cng_lite.sweep_conversions) and the restart resume.
"""

import hashlib
import hmac
import json
import logging
import threading
import time
from datetime import timedelta

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone

from .models import CngLiteJob, CngLiteJobLog, CngLiteJobStatus

logger = logging.getLogger(__name__)

TIMESTAMP_HEADER = "X-CNG-Timestamp"
SIGNATURE_HEADER = "X-CNG-Signature"
SIGNATURE_PREFIX = "sha256="
# A callback is a few hundred bytes: anything much larger isn't one.
MAX_BODY_BYTES = 16 * 1024
STATUSES = ("processing", "done", "failed")


def enabled():
    """Whether conversions are followed by callbacks rather than polling."""
    return bool(settings.CLOUDNATIVEGIS_CALLBACK_URL)


def callback_secret(job_id):
    """Job `job_id`'s callback secret: HMAC-SHA256 of its id, keyed by SECRET_KEY."""
    return hmac.new(
        settings.SECRET_KEY.encode(),
        f"cloudbench.cng-callback.{job_id}".encode(),
        hashlib.sha256,
    ).hexdigest()


def callback_for(job):
    """What a push sends CloudNativeGIS for `job`: {url, secret}, or None without callbacks."""
    if not enabled():
        return None
    return {
        "url": f"{settings.CLOUDNATIVEGIS_CALLBACK_URL}/api/s3/conversion/callback/{job.id}",
        "secret": callback_secret(job.id),
    }


def sign(secret, timestamp, body):
    """The X-CNG-Signature of `body` (bytes) sent at `timestamp`."""
    message = f"{timestamp}.".encode() + body
    return SIGNATURE_PREFIX + hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


def verify(job_id, timestamp, signature, body):
    """Whether `body` was signed with job `job_id`'s secret, recently enough.

    Wall-clock time, not monotonic: the timestamp comes from another machine.
    """
    if not timestamp or not signature:
        return False
    try:
        sent = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - sent) > settings.CLOUDNATIVEGIS_CALLBACK_MAX_AGE:
        return False
    expected = sign(callback_secret(job_id), sent, body)
    return hmac.compare_digest(expected.encode(), signature.encode())


def parse(body):
    """The callback's {job_id, status, detail, progress}; raises ValueError if it isn't one."""
    try:
        event = json.loads(body)
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("Not JSON.") from exc
    if not isinstance(event, dict):
        raise ValueError("Not a JSON object.")
    if not isinstance(event.get("job_id"), str) or event.get("status") not in STATUSES:
        raise ValueError("Needs a job_id and a status.")
    progress = event.get("progress")
    if progress is not None and not (
        isinstance(progress, (int, float)) and not isinstance(progress, bool) and 0 <= progress <= 1
    ):
        raise ValueError("progress is a fraction, 0 to 1.")
    detail = event.get("detail")
    if detail is not None and not isinstance(detail, str):
        raise ValueError("detail is text.")
    return {
        "job_id": event["job_id"],
        "status": event["status"],
        "detail": (detail or "")[:500],
        "progress": progress,
    }


def handle(job_id, event):
    """Act on a verified callback for job `job_id`; returns whether it changed anything."""
    waiting = CngLiteJob.objects.filter(
        pk=job_id, status=CngLiteJobStatus.POLLING, cng_job_id=event["job_id"]
    )
    if event["status"] == "processing":
        values = {"updated_at": timezone.now()}
        if event["detail"]:
            values["message"] = event["detail"]
        if event["progress"] is not None:
            # CloudNativeGIS's share of the job, as poll() relays it: 20-80%.
            values["progress"] = 20 + round(60 * event["progress"])
        if not waiting.update(**values):
            return False
        # Its heartbeat keeps coming however long it runs: past its timeout,
        # the one check that fails it as timed out (CNGProcessingClient.wait).
        if past_deadline(job_id):
            _carry_on(job_id)
        return True
    if not waiting.update(updated_at=timezone.now()):
        return False
    job = CngLiteJob.objects.get(pk=job_id)
    CngLiteJobLog.record(
        job,
        target=CngLiteJobLog.Target.CLOUDNATIVEGIS,
        method="CALLBACK",
        url=callback_for(job)["url"] if enabled() else "",
        request_payload=event,
    )
    _carry_on(job_id)
    return True


def pushed_at(job_id):
    """When job `job_id` was last submitted to CloudNativeGIS (its logged POST), or None."""
    push = (
        CngLiteJobLog.objects.filter(
            job_id=job_id, target=CngLiteJobLog.Target.CLOUDNATIVEGIS, method="POST"
        )
        .order_by("-created_at")
        .first()
    )
    return push.created_at if push else None


def past_deadline(job_id):
    """Whether job `job_id` has been with CloudNativeGIS longer than it may (conversion_timeout)."""
    from .cng_lite import conversion_timeout  # noqa: PLC0415 - cng_lite imports this

    job = CngLiteJob.objects.filter(pk=job_id).only("input_size").first()
    pushed = pushed_at(job_id)
    if job is None or pushed is None:
        return False
    return timezone.now() - pushed > timedelta(seconds=conversion_timeout(job.input_size))


def reconcile(job, background=True):
    """Ask CloudNativeGIS about `job` once, if it's polling and hasn't heard from it lately.

    Claimed (its `updated_at` bumped) by this caller only, so it's asked
    once per CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER however many callers
    notice. A no-op without callbacks: a thread polls it then. Carried on
    in a thread of its own, or here with `background` off (see
    cng_lite.sweep_conversions). True if it was this caller's to ask.
    """
    if not enabled() or job.status != CngLiteJobStatus.POLLING:
        return False
    cutoff = timezone.now() - timedelta(seconds=settings.CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER)
    claimed = CngLiteJob.objects.filter(
        pk=job.pk, status=CngLiteJobStatus.POLLING, updated_at__lt=cutoff
    ).update(updated_at=timezone.now())
    if not claimed:
        return False
    logger.info("Conversion %s: no callback lately, asking CloudNativeGIS", job.pk)
    if background:
        _carry_on(job.pk)
    else:
        carry_on(job.pk)
    return True


def after_cancel(job_id):
    """Finish job `job_id`, cancelled while polling - with callbacks, nothing else will.

    It ends CANCELLED (its on-demand server deleted) in a thread of its own;
    CloudNativeGIS's own job runs on, its late callback ignored. Without
    callbacks, the thread polling it notices the cancellation itself.
    """
    if enabled():
        _carry_on(job_id)


def _carry_on(job_id):
    threading.Thread(target=carry_on, args=(job_id,), daemon=True).start()


def carry_on(job_id):
    """Check job `job_id` on CloudNativeGIS once and, if it's over, finish it.

    Done: verified and published; failed: failed. Still processing: left
    polling, for the next callback (see CNGProcessingClient.wait).
    Whoever moves it past POLLING first carries it on (CNGProcessingClient.poll):
    a callback, a reconcile and a restart's resume never all publish it.
    """
    from .cng_lite import CNGProcessingClient  # noqa: PLC0415 - cng_lite imports this

    close_old_connections()
    try:
        job = CngLiteJob.objects.filter(pk=job_id).first()
        # CANCELLING: cancelled while it waited (see after_cancel) - run()
        # only finishes it then.
        if job is None or job.status not in (CngLiteJobStatus.POLLING, CngLiteJobStatus.CANCELLING):
            return
        CNGProcessingClient(job).run()
    finally:
        close_old_connections()
