"""POST /api/s3/gpkg/inspect-complete/<conn_id>: finishing a chunked GeoPackage upload.

The dialog sends a GeoPackage through the generic chunked-upload endpoints
(apps.upload) rather than in one request (see apps.s3.views.geopackage
S3GeoPackageInspectCompleteView) - this only covers the "complete" step that
takes over from there: assembling the chunks and handing them to
pmtiles.inspect_geopackage, same as a directly-posted file would be.
"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from apps.s3.models import CngLiteJob, S3Connection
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


@pytest.mark.django_db
def test_completes_a_chunked_geopackage_upload(settings, tmp_path, api, connection):
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    session_id = upload_in_chunks(api)
    client = bucket_with()  # target folder is new
    # upload_fileobj reads the file during the call, same as the real S3
    # client would - by the time the view returns, its own `with open(...)`
    # has already closed the file, so capture the bytes now, not after.
    uploaded = {}

    def fake_upload_fileobj(fileobj, *args, **kwargs):
        uploaded["data"] = fileobj.read()

    client.client.upload_fileobj.side_effect = fake_upload_fileobj
    with (
        patch("apps.s3.pmtiles.get_s3_client", return_value=client),
        patch("apps.s3.pmtiles.threading.Thread"),
    ):
        response = api.post(
            f"/api/s3/gpkg/inspect-complete/{connection.id}",
            {"sessionId": session_id, "key": "castelo-branco.gpkg"},
            format="json",
        )
    assert response.status_code == 202
    job = CngLiteJob.objects.get(pk=response.json()["jobId"])
    assert job.source_name == "castelo-branco.gpkg"
    # The whole file reached S3 - nothing was lost reassembling the chunks.
    assert uploaded["data"] == GPKG_BYTES
    # The chunked-upload session's own local copy is cleaned up once staged.
    session = UploadSession.objects.get(session_id=session_id)
    assert not Path(session.upload_dir).exists()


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
