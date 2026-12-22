"""POST /api/s3/gpkg/inspect-complete/<conn_id>: finishing a chunked GeoPackage upload.

The dialog sends a GeoPackage through the generic chunked-upload endpoints
(apps.upload) rather than in one request (see apps.s3.views.geopackage
S3GeoPackageInspectCompleteView) - this only covers the "complete" step that
takes over from there: a job straight away, then (in the background)
assembling the chunks, staging them in S3 and inspecting them (see
pmtiles.inspect_chunked_geopackage).
"""

import time
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from apps.s3 import background
from apps.s3.cng_lite import STAGING_MESSAGE, resume_interrupted_conversions
from apps.s3.models import BackgroundTask, CngLiteJob, CngLiteJobStatus, S3Connection
from apps.upload.models import UploadSession

GPKG_MAGIC = b"SQLite format 3\x00"
GPKG_BYTES = GPKG_MAGIC + b"fixture-bytes"


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create(username="7")


@pytest.fixture
def connection(owner):
    return S3Connection.objects.create(
        owner=owner, name="MinIO", endpoint="minio:9000", bucket="bucket"
    )


@pytest.fixture
def api(owner):
    client = APIClient()
    client.force_authenticate(user=owner)
    return client


def bucket_with(*keys):
    """A mock S3 client whose listing of any prefix finds `keys` under it."""
    client = Mock(bucket="bucket")

    def list_objects(prefix="", **kwargs):
        return {"objects": [{"key": key} for key in keys if key.startswith(prefix)]}

    client.list_objects.side_effect = list_objects
    return client


def upload_in_chunks(api, filename="castelo-branco.gpkg", data=GPKG_BYTES, chunk_size=5):
    """Drive the generic chunked-upload endpoints, as the dialog does. Returns the session id."""
    init = api.post(
        "/api/upload/init",
        {"filename": filename, "fileSize": len(data), "chunkSize": chunk_size},
        format="json",
    )
    assert init.status_code == 201
    session_id = init.json()["sessionId"]
    total_chunks = init.json()["totalChunks"]
    for i in range(total_chunks):
        chunk = data[i * chunk_size : (i + 1) * chunk_size]
        upload = api.post(
            "/api/upload/chunk",
            {
                "sessionId": session_id,
                "chunkIndex": i,
                "chunk": SimpleUploadedFile(f"chunk_{i}", chunk),
            },
            format="multipart",
        )
        assert upload.status_code == 200
    return session_id


def complete(api, connection, session_id, client):
    """POST the "complete" step with `client` as the bucket; returns (response, thread).

    The background thread is only created, not started: `thread()` runs it
    (assembling, staging, inspecting) - CloudNativeGIS's part stubbed out.
    """
    with (
        patch("apps.s3.pmtiles.get_s3_client", return_value=client),
        patch("apps.s3.pmtiles.threading.Thread") as thread,
    ):
        response = api.post(
            f"/api/s3/gpkg/inspect-complete/{connection.id}",
            {"sessionId": session_id, "key": "castelo-branco.gpkg"},
            format="json",
        )

    def run():
        target, args = thread.call_args.kwargs["target"], thread.call_args.kwargs["args"]
        with (
            patch("apps.s3.pmtiles.get_s3_client", return_value=client),
            patch("apps.s3.pmtiles.CNGProcessingClient.inspect") as inspect,
            # It runs in this test's own thread (and transaction): keep its connection.
            patch("apps.s3.pmtiles.close_old_connections"),
            patch("apps.s3.cng_lite.close_old_connections"),
        ):
            target(*args)
        return inspect

    return response, run


def staging_bucket():
    """A new target folder, whose upload_fileobj keeps what it's sent (and reports it sent)."""
    client = bucket_with()
    uploaded = {}

    def fake_upload_fileobj(fileobj, bucket, key, ExtraArgs=None, Callback=None):
        uploaded["data"] = fileobj.read()
        uploaded["key"] = key
        uploaded["content_type"] = (ExtraArgs or {}).get("ContentType")
        if Callback:
            Callback(len(uploaded["data"]))

    client.client.upload_fileobj.side_effect = fake_upload_fileobj
    return client, uploaded


@pytest.mark.django_db
def test_answers_with_the_job_before_staging_it(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    session_id = upload_in_chunks(api)
    client, uploaded = staging_bucket()

    response, _run = complete(api, connection, session_id, client)

    # A job to follow straight away - from the dialog, or the Jobs panel
    # after the browser was closed - though nothing is in the bucket yet.
    assert response.status_code == 202
    job = CngLiteJob.objects.get(pk=response.json()["jobId"])
    assert (job.status, job.source_name) == (CngLiteJobStatus.INSPECTING, "castelo-branco.gpkg")
    assert job.message == STAGING_MESSAGE
    assert job.input_size == len(GPKG_BYTES)
    assert uploaded == {}
    listed = api.get("/api/s3/conversion/jobs").json()
    assert [entry["id"] for entry in listed] == [str(job.id)]


@pytest.mark.django_db
def test_stages_the_whole_file_then_inspects_it(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    session_id = upload_in_chunks(api)
    client, uploaded = staging_bucket()
    response, run = complete(api, connection, session_id, client)
    job = CngLiteJob.objects.get(pk=response.json()["jobId"])

    inspect = run()

    # The whole file reached S3 - nothing was lost reassembling the chunks.
    assert uploaded["data"] == GPKG_BYTES
    assert uploaded["key"] == job.source_key
    assert uploaded["content_type"] == "application/geopackage+sqlite3"
    inspect.assert_called_once()
    # The chunked-upload session's own local copy is cleaned up once staged.
    session = UploadSession.objects.get(session_id=session_id)
    assert not Path(session.upload_dir).exists()


@pytest.mark.django_db
def test_a_file_that_isnt_a_geopackage_fails_its_job(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDNATIVEGIS_ON_DEMAND = False
    session_id = upload_in_chunks(api, data=b"not a sqlite database at all")
    client, uploaded = staging_bucket()
    response, run = complete(api, connection, session_id, client)

    inspect = run()

    job = CngLiteJob.objects.get(pk=response.json()["jobId"])
    assert job.status == CngLiteJobStatus.FAILED
    assert "not a valid GeoPackage" in job.error
    assert uploaded == {}
    inspect.assert_not_called()
    session = UploadSession.objects.get(session_id=session_id)
    assert not Path(session.upload_dir).exists()


@pytest.mark.django_db
def test_cancelling_while_staging_stops_the_upload(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDNATIVEGIS_ON_DEMAND = False
    session_id = upload_in_chunks(api)
    client = bucket_with()
    sent = []

    def slow_upload(fileobj, bucket, key, ExtraArgs=None, Callback=None):
        # Keeps sending until the progress callback says to stop (or gives up).
        for _ in range(500):
            Callback(1)
            sent.append(1)
            time.sleep(0.01)

    client.client.upload_fileobj.side_effect = slow_upload
    response, run = complete(api, connection, session_id, client)
    job = CngLiteJob.objects.get(pk=response.json()["jobId"])
    assert api.delete(f"/api/s3/conversion/jobs/{job.id}").status_code == 202

    with patch("apps.s3.pmtiles.STAGE_REPORT_SECONDS", 0.05):
        inspect = run()

    job.refresh_from_db()
    assert job.status == CngLiteJobStatus.CANCELLED
    assert len(sent) < 500  # stopped, not sent to the end
    inspect.assert_not_called()


@pytest.mark.django_db
def test_an_upload_completes_once(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    session_id = upload_in_chunks(api)
    client, _uploaded = staging_bucket()
    first, _run = complete(api, connection, session_id, client)

    second, _run = complete(api, connection, session_id, client)

    assert (first.status_code, second.status_code) == (202, 404)
    assert CngLiteJob.objects.count() == 1


@pytest.mark.django_db
def test_a_restart_while_staging_fails_the_job(settings, owner, connection):
    settings.CLOUDNATIVEGIS_ON_DEMAND = False
    job = CngLiteJob.objects.create(
        kind="pmtiles",
        owner=owner,
        connection=connection,
        bucket="bucket",
        source_name="castelo-branco.gpkg",
        output_key="castelo-branco/castelo-branco.pmtiles",
        input_size=1,
        status=CngLiteJobStatus.INSPECTING,
        message=f"{STAGING_MESSAGE} (40%)",
    )

    with patch("apps.s3.cng_lite.CNGProcessingClient.inspect") as inspect:
        resume_interrupted_conversions()

    job.refresh_from_db()
    assert job.status == CngLiteJobStatus.FAILED
    assert "upload it again" in job.error
    inspect.assert_not_called()


@pytest.mark.django_db
def test_refuses_an_existing_layer_group_without_replace(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    session_id = upload_in_chunks(api)
    client = bucket_with("castelo-branco/catalog.json")
    with patch("apps.s3.pmtiles.get_s3_client", return_value=client):
        response = api.post(
            f"/api/s3/gpkg/inspect-complete/{connection.id}",
            {"sessionId": session_id, "key": "castelo-branco.gpkg"},
            format="json",
        )
    assert response.status_code == 409
    assert response.json()["conflict"] == {"folder": "castelo-branco", "kind": "layer group"}
    assert not CngLiteJob.objects.exists()
    session = UploadSession.objects.get(session_id=session_id)
    assert not Path(session.upload_dir).exists()


@pytest.mark.django_db
def test_rejects_a_session_with_missing_chunks(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    init = api.post(
        "/api/upload/init",
        {"filename": "castelo-branco.gpkg", "fileSize": len(GPKG_BYTES), "chunkSize": 5},
        format="json",
    )
    session_id = init.json()["sessionId"]
    response = api.post(
        f"/api/s3/gpkg/inspect-complete/{connection.id}",
        {"sessionId": session_id, "key": "castelo-branco.gpkg"},
        format="json",
    )
    assert response.status_code == 400
    assert "Missing" in response.json()["error"]


@pytest.mark.django_db
def test_rejects_an_unknown_session(api, connection):
    response = api.post(
        f"/api/s3/gpkg/inspect-complete/{connection.id}",
        {"sessionId": "00000000-0000-0000-0000-000000000000", "key": "castelo-branco.gpkg"},
        format="json",
    )
    assert response.status_code == 404


class Inline:
    """threading.Thread, run there and then."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.mark.django_db
def test_with_a_worker_the_staging_is_a_task_it_runs(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDBENCH_BACKGROUND = "worker"
    session_id = upload_in_chunks(api)
    client, uploaded = staging_bucket()
    with patch("apps.s3.pmtiles.get_s3_client", return_value=client):
        response = api.post(
            f"/api/s3/gpkg/inspect-complete/{connection.id}",
            {"sessionId": session_id, "key": "castelo-branco.gpkg"},
            format="json",
        )
    job = CngLiteJob.objects.get(pk=response.json()["jobId"])
    session = UploadSession.objects.get(session_id=session_id)

    task = BackgroundTask.objects.get()
    assert task.name == "apps.s3.pmtiles._stage_and_inspect"
    assert task.args == [str(job.id), session_id, session.upload_dir]
    assert uploaded == {}

    with (
        patch("apps.s3.background.threading", Mock(Thread=Inline)),
        patch("apps.s3.background.close_old_connections"),
        patch("apps.s3.pmtiles.get_s3_client", return_value=client),
        patch("apps.s3.pmtiles.CNGProcessingClient.inspect") as inspect,
        patch("apps.s3.pmtiles.close_old_connections"),
        patch("apps.s3.cng_lite.close_old_connections"),
    ):
        assert background.run_waiting() == 1

    assert uploaded["data"] == GPKG_BYTES
    inspect.assert_called_once()
    assert not BackgroundTask.objects.exists()
    assert not Path(session.upload_dir).exists()
