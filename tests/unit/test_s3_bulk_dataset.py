"""apps.s3.bulk_dataset: a raster dataset's VRT built by CloudNativeGIS, its catalog here."""

import json
import uuid
from datetime import timedelta
from unittest.mock import patch

import httpx
import pytest
from django.utils import timezone

from apps.s3 import bulk, bulk_dataset, bulk_pmtiles, bulk_servers
from apps.s3.models import CngLiteBatch, CngLiteServer, S3Connection
from tests.unit.fake_s3 import FakeS3

pytestmark = pytest.mark.django_db

VRT = b"<VRTDataset/>"
OVERVIEW = b"II*\x00overview"
COG = "image/tiff; application=geotiff; profile=cloud-optimized"
SHA = "ab" * 32
OUTPUTS = {
    "vrt": {"size": len(VRT), "sha256": SHA},
    "overview": {"size": len(OVERVIEW), "sha256": SHA},
    "covered": 1,
    "leftOut": [{"name": "b/b.tif", "reason": "2 band(s), not 1"}],
}


def item(name):
    return json.dumps(
        {
            "id": name,
            "bbox": [4, 52, 5, 53],
            "properties": {"title": name.upper(), "datetime": "2026-12-30T00:00:00Z"},
            "assets": {"data": {"href": f"./{name}.tif"}},
        }
    ).encode()


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create(username="7")


@pytest.fixture
def connection(owner):
    return S3Connection.objects.create(
        owner=owner, name="MinIO", endpoint="minio:9000", bucket="bucket"
    )


@pytest.fixture
def s3(settings, tmp_path):
    settings.UPLOAD_TEMP_DIR = str(tmp_path / "never-created-yet")
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDNATIVEGIS_API_TOKEN = "cng-token"
    bucket = FakeS3()
    bucket.objects["out/a/a.json"] = item("a")
    bucket.objects["out/b/b.json"] = item("b")
    with (
        patch("apps.s3.bulk_dataset.get_s3_client", return_value=bucket),
        patch("apps.s3.bulk_vrt.get_s3_client", return_value=bucket),
        patch("apps.s3.bulk_pmtiles.get_s3_client", return_value=bucket),
    ):
        yield bucket


@pytest.fixture
def batch(owner, connection):
    return make_batch(owner, connection)


def make_batch(owner, connection, **fields):
    return CngLiteBatch.objects.create(
        owner=owner,
        connection=connection,
        source_prefix="incoming/",
        destination_prefix="out/",
        raster_dataset={"state": "pending"},
        skipped=[
            {"name": f"{name}.tif", "kind": "cog", "target": f"out/{name}"} for name in ("a", "b")
        ],
        **fields,
    )


def server_of(batch, **fields):
    return CngLiteServer.objects.create(
        instance_id=uuid.uuid4(),
        owner=batch.owner,
        batch=batch,
        status=CngLiteServer.Status.READY,
        type_id=1,
        url="http://10.0.0.5:8000",
        api_token="server-token",
        **fields,
    )


def answer(status_code, body):
    return httpx.Response(status_code, json=body, request=httpx.Request("GET", "http://cng"))


def submitted(batch):
    with patch(
        "apps.s3.bulk_dataset.httpx.post", return_value=answer(202, {"job_id": "cng-1"})
    ) as post:
        assert bulk_dataset.step(batch) is True
    batch.refresh_from_db()
    return post


def polled(batch, body, status_code=200):
    with patch("apps.s3.bulk_dataset.httpx.get", return_value=answer(status_code, body)):
        waiting = bulk_dataset.step(batch)
    batch.refresh_from_db()
    return waiting


def upload_results(s3):
    s3.objects["out/out.vrt"] = VRT
    s3.content_types["out/out.vrt"] = "application/xml"
    s3.objects["out/out_overview.tif"] = OVERVIEW
    s3.content_types["out/out_overview.tif"] = COG


def test_sends_every_tile_and_where_the_results_go(batch, s3):
    post = submitted(batch)

    assert post.call_args.args[0] == "http://cloudnativegis/api/v1/raster-vrt"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer cng-token"}
    payload = post.call_args.kwargs["json"]
    assert payload["name"] == "out.vrt"
    assert [source["name"] for source in payload["sources"]] == ["a/a.tif", "b/b.tif"]
    assert "out/a/a.tif" in payload["sources"][0]["url"]
    assert "out/out.vrt" in payload["upload"]["url"]
    assert payload["overview"]["name"] == "out_overview.tif"
    assert batch.raster_dataset["cngJobId"] == "cng-1"


def test_relays_its_progress(batch, s3):
    submitted(batch)

    assert polled(batch, {"status": "processing", "detail": "Reading the GeoTIFFs: 1/2"}) is True
    assert batch.raster_dataset["message"] == "Reading the GeoTIFFs: 1/2"


def test_the_catalog_is_written_here_around_what_it_built(batch, s3):
    submitted(batch)
    upload_results(s3)

    with (
        patch(
            "apps.s3.bulk_dataset.httpx.get",
            return_value=answer(200, {"status": "done", "outputs": OUTPUTS}),
        ),
        patch("apps.s3.bulk_vrt.build_vrt") as build_vrt,
    ):
        assert bulk.step_batch(batch.pk) is False

    build_vrt.assert_not_called()
    batch.refresh_from_db()
    assert batch.status == CngLiteBatch.Status.COMPLETED
    assert batch.raster_dataset["state"] == "done"
    assert batch.raster_dataset["overview"] == "out/out_overview.tif"
    assert batch.raster_dataset["leftOut"] == [{"name": "B", "reason": "2 band(s), not 1"}]
    collection = json.loads(s3.objects["out/collection.json"])
    assert "out_overview.tif" in json.dumps(collection["assets"])
    # What CloudNativeGIS uploaded is left as it is.
    assert s3.objects["out/out.vrt"] == VRT


def test_the_pmtiles_start_before_the_catalog(owner, connection, s3):
    batch = make_batch(
        owner,
        connection,
        pmtiles={"state": "pending"},
        pmtiles_options=bulk_pmtiles.options(
            {"colorRamp": [{"value": 0, "color": "#000000"}, {"value": 1, "color": "#ffffff"}]}
        ),
    )
    submitted(batch)
    upload_results(s3)
    s3.client.create_multipart_upload.return_value = {"UploadId": "u"}
    s3.client.generate_presigned_url.return_value = "http://minio/part"
    order = []

    def post(url, **_kwargs):
        order.append(url.rsplit("/", 1)[-1])
        return answer(202, {"job_id": "cng-2"})

    def publish(*_args, **_kwargs):
        order.append("catalog")
        return {"state": "done", "folder": "out"}

    with (
        patch(
            "apps.s3.bulk_dataset.httpx.get",
            return_value=answer(200, {"status": "done", "outputs": OUTPUTS}),
        ),
        patch("apps.s3.bulk_pmtiles._poll", return_value=True),
        patch("apps.s3.bulk_pmtiles.httpx.post", side_effect=post),
        patch("apps.s3.bulk.bulk_vrt.publish_raster_dataset", side_effect=publish),
    ):
        assert bulk.step_batch(batch.pk) is True

    assert order == ["raster-pmtiles", "catalog"]


@pytest.mark.parametrize(
    "body, status_code",
    [
        ({"status": "failed", "detail": "no"}, 200),
        ({"detail": "Unknown job"}, 404),
        # Reported, but not in the bucket.
        ({"status": "done", "outputs": OUTPUTS}, 200),
        ({"status": "done"}, 200),
    ],
)
def test_what_it_cant_build_is_left_to_cloudbench(batch, s3, body, status_code):
    submitted(batch)

    assert polled(batch, body, status_code) is False
    assert batch.raster_dataset == {"state": "pending"}


@pytest.mark.parametrize(
    "post",
    [
        {"return_value": answer(404, {"detail": "Not Found"})},
        {"side_effect": httpx.ConnectError("refused")},
    ],
)
def test_without_the_endpoint_cloudbench_builds_it(batch, s3, post):
    done = {"state": "done", "folder": "out"}
    with (
        patch("apps.s3.bulk_dataset.httpx.post", **post),
        patch("apps.s3.bulk.bulk_vrt.publish_raster_dataset", return_value=done) as publish,
    ):
        assert bulk.step_batch(batch.pk) is False

    assert publish.call_args.kwargs["built"] is None
    batch.refresh_from_db()
    assert batch.raster_dataset == done


def test_a_quiet_cloudnativegis_is_asked_again_until_its_timeout(batch, s3, settings):
    submitted(batch)
    refused = httpx.ConnectError("refused")
    with patch("apps.s3.bulk_dataset.httpx.get", side_effect=refused):
        assert bulk_dataset.step(batch) is True
        started = timezone.now() - timedelta(seconds=settings.CLOUDNATIVEGIS_VRT_TIMEOUT + 1)
        CngLiteBatch.objects.filter(pk=batch.pk).update(
            raster_dataset={**batch.raster_dataset, "startedAt": started.isoformat()}
        )
        assert bulk_dataset.step(batch) is False
    batch.refresh_from_db()
    assert batch.raster_dataset == {"state": "pending"}


def test_on_demand_a_server_is_kept_for_it_and_deleted_after(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    kept, other = server_of(batch), server_of(batch)
    with patch("apps.s3.bulk_servers._delete") as delete:
        bulk_servers.release_idle(batch)
        assert [call.args[0].pk for call in delete.call_args_list] == [other.pk]
        other.delete()

        post = submitted(batch)
        assert post.call_args.args[0] == "http://10.0.0.5:8000/api/v1/raster-vrt"
        assert batch.raster_dataset["server"] == kept.pk
        delete.reset_mock()
        bulk_servers.release_idle(batch)
        delete.assert_not_called()

        upload_results(s3)
        assert polled(batch, {"status": "done", "outputs": OUTPUTS}) is False
        bulk_servers.release_idle(batch)
        assert [call.args[0].pk for call in delete.call_args_list] == [kept.pk]


def test_on_demand_without_a_server_none_is_started(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    with (
        patch("apps.s3.bulk_servers.start_missing") as start,
        patch("apps.s3.bulk_dataset.httpx.post") as post,
    ):
        assert bulk_dataset.step(batch) is False
    start.assert_not_called()
    post.assert_not_called()


def test_cancelling_lets_its_server_go(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    server = server_of(batch)
    submitted(batch)
    CngLiteBatch.objects.filter(pk=batch.pk).update(status=CngLiteBatch.Status.CANCELLING)

    with patch("apps.s3.bulk_servers._delete") as delete:
        assert bulk.step_batch(batch.pk) is True

    assert server.pk in {call.args[0].pk for call in delete.call_args_list}


@pytest.mark.parametrize("kept", [{"cngJobId": "cng-1"}, {"built": {"vrt": {}}}, {}])
def test_a_restart_carries_on_with_it(batch, s3, kept):
    state = {"state": "building", "folder": "out", **kept}
    CngLiteBatch.objects.filter(pk=batch.pk).update(raster_dataset=state)

    with patch("apps.s3.bulk.run_batch"):
        bulk.resume_batches()

    batch.refresh_from_db()
    assert batch.raster_dataset == (state if kept else {"state": "pending"})
