"""CloudNativeGIS calling back about a conversion, not polled (apps.s3.cng_callback)."""

import json
import time
from datetime import timedelta
from io import StringIO
from unittest.mock import PropertyMock, patch

import httpx
import pytest
from django.core.management import call_command
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.s3 import cng_callback
from apps.s3.cng_lite import CNGProcessingClient, _sweep_job, sweep_conversions
from apps.s3.models import CngLiteJob, CngLiteJobLog, CngLiteJobStatus, S3Connection
from tests.unit.fake_s3 import FakeS3
from tests.unit.test_s3_cng_processing_client import already_uploaded, done

Status = CngLiteJobStatus
CALLBACK_BASE = "https://cloudbench.example.com"


@pytest.fixture(autouse=True)
def callbacks_on(settings):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = CALLBACK_BASE
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDNATIVEGIS_ON_DEMAND = False


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create_user(username="7")


@pytest.fixture
def job(settings, tmp_path, owner):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    connection = S3Connection.objects.create(
        owner=owner, name="MinIO", endpoint="minio:9000", bucket="bucket"
    )

    def make(**fields):
        return CngLiteJob.objects.create(
            **{
                "kind": "pmtiles",
                "owner": owner,
                "connection": connection,
                "bucket": "bucket",
                "source_name": "roads.zip",
                "source_key": "folder/sources/job/roads.zip",
                "output_key": "folder/roads.pmtiles",
                "input_size": 1,
                "cloudnativegis_url": "http://cloudnativegis",
                "cng_job_id": "cng-job-1",
                **fields,
            }
        )

    return make


def signed(job_id, event, *, secret=None, timestamp=None):
    """(body, headers) of a callback about job `job_id`, signed as CloudNativeGIS would."""
    body = json.dumps(event).encode()
    timestamp = int(time.time()) if timestamp is None else timestamp
    secret = secret or cng_callback.callback_secret(job_id)
    return body, {
        "HTTP_X_CNG_TIMESTAMP": str(timestamp),
        "HTTP_X_CNG_SIGNATURE": cng_callback.sign(secret, timestamp, body),
    }


def post(job_id, body, headers):
    return APIClient().post(
        f"/api/s3/conversion/callback/{job_id}",
        data=body,
        content_type="application/json",
        **headers,
    )


# -- signing --------------------------------------------------------------------


def test_each_job_has_its_own_secret(settings):
    first, second = cng_callback.callback_secret("a"), cng_callback.callback_secret("b")

    assert first != second
    assert settings.SECRET_KEY not in (first, second)
    assert first == cng_callback.callback_secret("a")  # derived, not stored


def test_a_signature_verifies_only_for_its_job_body_and_time():
    body, headers = signed("a", {"job_id": "x", "status": "done"})
    timestamp, signature = headers["HTTP_X_CNG_TIMESTAMP"], headers["HTTP_X_CNG_SIGNATURE"]

    assert cng_callback.verify("a", timestamp, signature, body)
    assert not cng_callback.verify("b", timestamp, signature, body)  # another job's
    assert not cng_callback.verify("a", timestamp, signature, body + b" ")  # tampered
    assert not cng_callback.verify("a", str(int(timestamp) + 1), signature, body)
    assert not cng_callback.verify("a", timestamp, "", body)
    assert not cng_callback.verify("a", "soon", signature, body)


def test_an_old_signature_is_refused():
    stale = int(time.time()) - 301
    body, headers = signed("a", {"job_id": "x", "status": "done"}, timestamp=stale)

    assert not cng_callback.verify(
        "a", headers["HTTP_X_CNG_TIMESTAMP"], headers["HTTP_X_CNG_SIGNATURE"], body
    )


def test_no_callback_without_a_callback_url(settings, job):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = ""

    assert cng_callback.callback_for(job()) is None


# -- the endpoint -----------------------------------------------------------------


@pytest.mark.django_db
def test_progress_updates_the_waiting_job(job):
    polling = job(status=Status.POLLING, progress=20)
    event = {"job_id": "cng-job-1", "status": "processing", "detail": "Tiling", "progress": 0.5}

    response = post(polling.id, *signed(polling.id, event))

    assert response.status_code == 204
    polling.refresh_from_db()
    assert (polling.message, polling.progress) == ("Tiling", 50)


@pytest.mark.django_db
def test_done_carries_the_job_on_and_is_logged(job):
    polling = job(status=Status.POLLING)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        response = post(polling.id, *signed(polling.id, {"job_id": "cng-job-1", "status": "done"}))

    assert response.status_code == 204
    carry_on.assert_called_once_with(polling.id)
    log = CngLiteJobLog.objects.get(job=polling)
    assert (log.method, log.request_payload["status"]) == ("CALLBACK", "done")


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("fields", "cng_job_id"),
    [
        ({"status": Status.POLLING}, "an-earlier-job"),  # resubmitted since
        ({"status": Status.VERIFYING}, "cng-job-1"),  # carried on already
        ({"status": Status.COMPLETED}, "cng-job-1"),
    ],
)
def test_a_late_callback_changes_nothing(job, fields, cng_job_id):
    late = job(message="as it was", **fields)
    event = {"job_id": cng_job_id, "status": "done"}

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        response = post(late.id, *signed(late.id, event))

    assert response.status_code == 204
    carry_on.assert_not_called()
    late.refresh_from_db()
    assert late.message == "as it was"


@pytest.mark.django_db
def test_a_badly_signed_callback_is_refused(job):
    polling = job(status=Status.POLLING)
    event = {"job_id": "cng-job-1", "status": "done"}
    other = job(status=Status.POLLING)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        unsigned = post(polling.id, json.dumps(event).encode(), {})
        another_jobs = post(polling.id, *signed(other.id, event))
        wrong_secret = post(polling.id, *signed(polling.id, event, secret="x" * 64))
        stale = post(polling.id, *signed(polling.id, event, timestamp=int(time.time()) - 600))

    assert [r.status_code for r in (unsigned, another_jobs, wrong_secret, stale)] == [401] * 4
    carry_on.assert_not_called()


@pytest.mark.django_db
def test_an_unknown_job_is_refused_like_a_bad_signature():
    response = post("00000000-0000-0000-0000-000000000000", b"{}", {})

    assert response.status_code == 401


@pytest.mark.django_db
@pytest.mark.parametrize(
    "event",
    [
        {"status": "done"},
        {"job_id": "cng-job-1", "status": "exploded"},
        {"job_id": "cng-job-1", "status": "processing", "progress": 7},
        ["not", "an", "object"],
    ],
)
def test_a_signed_body_that_isnt_a_callback_is_refused(job, event):
    polling = job(status=Status.POLLING)

    response = post(polling.id, *signed(polling.id, event))

    assert response.status_code == 400


@pytest.mark.django_db
def test_an_oversized_callback_is_refused(job):
    polling = job(status=Status.POLLING)
    event = {"job_id": "cng-job-1", "status": "processing", "detail": "x" * 20000}

    response = post(polling.id, *signed(polling.id, event))

    assert response.status_code == 413


# -- the conversion: pushed with a callback, then not waited on ---------------------


def cng(*, accepts_callback=True, status="processing"):
    """A CloudNativeGIS taking job cng-job-1 (its callback too, or not); returns (client, sent)."""
    sent = []

    def respond(request):
        if request.url.path == "/api/v1/pmtiles":
            sent.append(json.loads(request.content))
            answer = {"job_id": "cng-job-1", "status": "processing"}
            if accepts_callback:
                answer["callback"] = "accepted"
            return httpx.Response(202, json=answer)
        if request.url.path == "/api/v1/jobs/cng-job-1":
            return httpx.Response(200, json={"status": status, "detail": "Tiling"})
        return httpx.Response(404)

    client = httpx.Client(base_url="http://cloudnativegis/", transport=httpx.MockTransport(respond))
    return client, sent


def run(job, client, s3=None):
    with (
        patch("apps.s3.models.cng_lite_job.httpx.get", return_value=httpx.Response(200)),
        patch("apps.s3.cng_lite.httpx.Client", return_value=client),
        patch("apps.s3.cng_lite.get_s3_client", return_value=s3 or FakeS3()),
        patch("apps.s3.cng_lite.portolan.finalize_layer"),
        patch("apps.s3.cng_lite.time.sleep") as sleep,
        patch("apps.s3.cng_lite.close_old_connections"),
    ):
        CNGProcessingClient(job).run()
    job.refresh_from_db()
    return sleep


@pytest.mark.django_db
def test_a_pushed_conversion_waits_for_its_callback_not_a_thread(job):
    pending = job(status=Status.PENDING, cng_job_id="")
    client, sent = cng()

    sleep = run(pending, client)

    assert sent[0]["callback"] == {
        "url": f"{CALLBACK_BASE}/api/s3/conversion/callback/{pending.id}",
        "secret": cng_callback.callback_secret(pending.id),
    }
    # Checked once, then left polling: the thread is gone, nothing sleeps.
    assert (pending.status, pending.cng_job_id) == (Status.POLLING, "cng-job-1")
    sleep.assert_not_called()
    # The secret never reaches the log.
    push = CngLiteJobLog.objects.get(job=pending, method="POST")
    assert push.request_payload["callback"]["secret"] == "***"


@pytest.mark.django_db
def test_a_cloudnativegis_without_callbacks_is_polled_as_before(job):
    pending = job(status=Status.PENDING, cng_job_id="")
    client, _sent = cng(accepts_callback=False)

    with patch(
        "apps.s3.cng_lite.CNGProcessingClient.poll_until_done", side_effect=TimeoutError("polled")
    ) as poll_until_done:
        run(pending, client)

    poll_until_done.assert_called_once()
    assert pending.status == Status.FAILED


@pytest.mark.django_db
def test_carrying_on_a_done_conversion_publishes_it(job):
    polling = job(status=Status.POLLING)
    s3 = FakeS3()

    run(polling, done(already_uploaded(s3)), s3)

    assert polling.status == Status.COMPLETED, polling.error


@pytest.mark.django_db
def test_carrying_on_past_its_timeout_fails_it(job, settings):
    settings.CLOUDNATIVEGIS_CONVERSION_TIMEOUT = 60
    polling = job(status=Status.POLLING)
    CngLiteJobLog.record(polling, target="cloudnativegis", method="POST", url="http://x")
    CngLiteJobLog.objects.filter(job=polling).update(created_at=timezone.now() - timedelta(hours=1))
    client, _sent = cng()

    run(polling, client)

    assert polling.status == Status.FAILED
    assert "Timed out" in polling.error


@pytest.mark.django_db
def test_only_one_of_two_runs_publishes(job):
    polling = job(status=Status.POLLING)
    s3 = FakeS3()
    outputs = already_uploaded(s3)
    # Another run (a reconcile, say) moved it on while this one asked.
    stale = CngLiteJob.objects.get(pk=polling.pk)
    CngLiteJob.objects.filter(pk=polling.pk).update(status=Status.VERIFYING)

    with patch("apps.s3.cng_lite.CNGProcessingClient.publish") as publish:
        run(stale, done(outputs), s3)

    publish.assert_not_called()
    assert stale.status == Status.VERIFYING  # left to the other run, not failed


# -- reconciling a callback that never came ------------------------------------------


@pytest.mark.django_db
def test_a_job_not_heard_from_is_asked_about_once(job, settings):
    polling = job(status=Status.POLLING)
    CngLiteJob.objects.filter(pk=polling.pk).update(
        updated_at=timezone.now() - timedelta(seconds=121)
    )
    polling.refresh_from_db()

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        cng_callback.reconcile(polling)
        cng_callback.reconcile(polling)  # claimed by the first

    carry_on.assert_called_once_with(polling.pk)


@pytest.mark.django_db
def test_a_job_heard_from_lately_is_left_alone(job):
    polling = job(status=Status.POLLING)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        cng_callback.reconcile(polling)

    carry_on.assert_not_called()


@pytest.mark.django_db
def test_nothing_is_reconciled_without_callbacks(job, settings):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = ""
    polling = job(status=Status.POLLING)
    CngLiteJob.objects.filter(pk=polling.pk).update(updated_at=timezone.now() - timedelta(days=1))
    polling.refresh_from_db()

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        cng_callback.reconcile(polling)

    carry_on.assert_not_called()


@pytest.mark.django_db
def test_the_jobs_list_asks_before_giving_up_on_a_quiet_job(job, owner):
    polling = job(status=Status.POLLING)
    CngLiteJob.objects.filter(pk=polling.pk).update(updated_at=timezone.now() - timedelta(hours=2))
    api = APIClient()
    api.force_authenticate(user=owner)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        listed = api.get("/api/s3/conversion/jobs").json()

    carry_on.assert_called_once_with(polling.pk)
    # Not failed as stalled: it's being asked about.
    assert [entry["status"] for entry in listed] == ["polling"]


@pytest.mark.django_db
def test_cancelling_a_job_waiting_for_its_callback_finishes_it(job, owner):
    polling = job(status=Status.POLLING)
    api = APIClient()
    api.force_authenticate(user=owner)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        response = api.delete(f"/api/s3/conversion/jobs/{polling.id}")

    assert response.status_code == 202
    carry_on.assert_called_once_with(polling.pk)
    polling.refresh_from_db()
    assert polling.status == Status.CANCELLING
    # What that thread does: run() ends a cancelling job as cancelled.
    run(polling, cng()[0])
    assert polling.status == Status.CANCELLED


@pytest.mark.django_db
def test_without_callbacks_the_polling_thread_ends_a_cancelled_job(job, owner, settings):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = ""
    polling = job(status=Status.POLLING)
    api = APIClient()
    api.force_authenticate(user=owner)

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        api.delete(f"/api/s3/conversion/jobs/{polling.id}")

    carry_on.assert_not_called()


def pushed(job, ago):
    """Log `job`'s push to CloudNativeGIS as made `ago` before now."""
    CngLiteJobLog.record(job, target="cloudnativegis", method="POST", url="http://x")
    CngLiteJobLog.objects.filter(job=job, method="POST").update(created_at=timezone.now() - ago)


@pytest.mark.django_db
def test_a_heartbeat_keeps_a_long_step_from_looking_lost(job):
    polling = job(status=Status.POLLING, message="Tiling")
    CngLiteJob.objects.filter(pk=polling.pk).update(
        updated_at=timezone.now() - timedelta(minutes=5)
    )
    pushed(polling, timedelta(minutes=5))
    # Nothing new to say: the same progress again.
    heartbeat = {"job_id": "cng-job-1", "status": "processing", "detail": ""}

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        assert post(polling.id, *signed(polling.id, heartbeat)).status_code == 204
        polling.refresh_from_db()
        cng_callback.reconcile(polling)

    carry_on.assert_not_called()  # heard from just now: nothing to ask
    assert polling.message == "Tiling"  # an empty detail keeps the message
    assert timezone.now() - polling.updated_at < timedelta(seconds=5)


@pytest.mark.django_db
def test_a_heartbeat_past_its_timeout_has_it_checked(job, settings):
    settings.CLOUDNATIVEGIS_CONVERSION_TIMEOUT = 60
    polling = job(status=Status.POLLING)
    pushed(polling, timedelta(hours=1))
    heartbeat = {"job_id": "cng-job-1", "status": "processing", "detail": "Still tiling"}

    with patch("apps.s3.cng_callback._carry_on") as carry_on:
        post(polling.id, *signed(polling.id, heartbeat))

    # That check fails it as timed out (see test_carrying_on_past_its_timeout_fails_it).
    carry_on.assert_called_once_with(polling.id)


# -- the sweep: checking on jobs nobody is watching ------------------------------------


def quiet(job, ago):
    """Make `job` look last updated `ago` before now."""
    CngLiteJob.objects.filter(pk=job.pk).update(updated_at=timezone.now() - ago)
    job.refresh_from_db()
    return job


def sweep():
    """Run the sweep, waiting for its checks (each made by _sweep_job, patched here)."""
    with patch("apps.s3.cng_lite._sweep_job") as check:
        for thread in sweep_conversions():
            thread.join()
    return {call.args[0] for call in check.call_args_list}


@pytest.mark.django_db
def test_the_sweep_checks_only_the_active_jobs_gone_quiet(job):
    waiting = quiet(job(status=Status.POLLING), timedelta(seconds=121))
    quiet(job(status=Status.POLLING), timedelta(seconds=30))  # heard from lately
    quiet(job(status=Status.COMPLETED), timedelta(days=1))  # over

    assert sweep() == {waiting.pk}


@pytest.mark.django_db
def test_without_callbacks_the_sweep_waits_for_a_job_to_look_stalled(job, settings):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = ""
    settings.CLOUDNATIVEGIS_CONVERSION_TIMEOUT = 600
    quiet(job(status=Status.POLLING), timedelta(seconds=121))  # a thread polls it
    stalled = quiet(job(status=Status.POLLING), timedelta(seconds=721))

    assert sweep() == {stalled.pk}


@pytest.mark.django_db
def test_sweeping_a_job_waiting_for_its_callback_asks_cloudnativegis(job):
    waiting = quiet(job(status=Status.POLLING), timedelta(seconds=121))

    with (
        patch("apps.s3.cng_lite.close_old_connections"),
        patch("apps.s3.cng_callback.carry_on") as carry_on,
        patch("apps.s3.cng_callback._carry_on") as in_background,
    ):
        _sweep_job(waiting.pk)

    # Here, not in yet another thread: the sweep's own waits for it.
    carry_on.assert_called_once_with(waiting.pk)
    in_background.assert_not_called()
    waiting.refresh_from_db()
    assert waiting.status == Status.POLLING  # not failed as stalled meanwhile


@pytest.mark.django_db
def test_sweeping_a_stalled_job_fails_it_and_deletes_its_server(job, settings):
    settings.CLOUDNATIVEGIS_CALLBACK_URL = ""
    stalled = quiet(job(status=Status.PUSHING), timedelta(days=1))

    with (
        patch("apps.s3.cng_lite.close_old_connections"),
        patch.object(CngLiteJob, "deprovisions", new_callable=PropertyMock, return_value=True),
        patch.object(CngLiteJob, "deprovision") as deprovision,
    ):
        _sweep_job(stalled.pk)

    deprovision.assert_called_once()  # here, not in a thread of its own
    stalled.refresh_from_db()
    assert stalled.status == Status.FAILED
    assert "stopped responding" in stalled.error


@pytest.mark.django_db
def test_sweeping_a_geopackage_left_awaiting_its_layers_gives_up_on_it(job, settings):
    settings.CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT = 3600
    forgotten = quiet(
        job(status=Status.PENDING, source_name="parcels.gpkg", layers=None), timedelta(hours=2)
    )

    with patch("apps.s3.cng_lite.close_old_connections"):
        _sweep_job(forgotten.pk)

    forgotten.refresh_from_db()
    assert forgotten.status == Status.CANCELLED
    assert forgotten.message == "Gave up waiting for layers to be picked"


@pytest.mark.django_db
def test_the_sweep_command_waits_for_its_checks(job):
    quiet(job(status=Status.POLLING), timedelta(seconds=121))
    out = StringIO()

    with patch("apps.s3.cng_lite._sweep_job") as check:
        call_command("sweep_conversions", stdout=out)

    check.assert_called_once()
    assert "Checked 1 CloudNativeGIS conversion(s)." in out.getvalue()


@pytest.mark.django_db
def test_an_admin_can_run_the_sweep_from_the_jobs_list(admin_client):
    changelist = reverse("admin:cloudbench_s3_cnglitejob_changelist")
    url = reverse("admin:cloudbench_s3_cnglitejob_sweep")

    assert "Check on quiet conversions" in admin_client.get(changelist).content.decode()
    assert admin_client.get(url).status_code == 405  # only a POST runs it
    # Not waited for: its checks run on in the background.
    with patch("apps.s3.admin.sweep_conversions", return_value=["a check"]) as sweep_all:
        response = admin_client.post(url, follow=True)

    sweep_all.assert_called_once_with()
    assert response.redirect_chain[-1][0] == changelist
    assert "Checking on 1 quiet conversion(s)" in response.content.decode()


@pytest.mark.django_db
def test_only_staff_can_run_the_sweep(client, owner):
    client.force_login(owner)

    with patch("apps.s3.admin.sweep_conversions") as sweep_all:
        response = client.post(reverse("admin:cloudbench_s3_cnglitejob_sweep"))

    assert response.status_code == 302  # to the admin login
    sweep_all.assert_not_called()
