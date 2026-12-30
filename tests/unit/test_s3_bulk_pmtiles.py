"""apps.s3.bulk_pmtiles: a bulk upload's raster dataset drawn as PMTiles by CloudNativeGIS."""

import json
import uuid
from datetime import timedelta
from unittest.mock import Mock, patch

import httpx
import pytest
from django.utils import timezone

from apps.s3 import bulk, bulk_pmtiles, bulk_servers
from apps.s3.models import CngLiteBatch, CngLiteJob, CngLiteJobStatus, CngLiteServer, S3Connection
from tests.unit.fake_s3 import FakeS3

pytestmark = pytest.mark.django_db

PMTILES = b"PMTiles\x03drawn"
VRT = b"""<VRTDataset rasterXSize="20" rasterYSize="10">
  <VRTRasterBand dataType="Float32" band="1">
    <SimpleSource>
      <SourceFilename relativeToVRT="1">a/a.tif</SourceFilename>
    </SimpleSource>
    <SimpleSource>
      <SourceFilename relativeToVRT="1">b/b.tif</SourceFilename>
    </SimpleSource>
  </VRTRasterBand>
</VRTDataset>"""
OPTIONS = {
    "colorRamp": [{"value": 0, "color": "#C6DBEF00"}, {"value": 2, "color": "#08306b"}],
    "maxZoom": 15,
}


class MultipartS3(FakeS3):
    """FakeS3, with the multipart upload calls the PMTiles step makes."""

    def __init__(self):
        super().__init__()
        self.client.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        self.client.generate_presigned_url.side_effect = self._part_url
        self.client.complete_multipart_upload.side_effect = self._complete
        self.uploaded = PMTILES

    def _part_url(self, _method, Params, ExpiresIn):
        self.expirations.append(ExpiresIn)
        return (
            f"http://minio:9000/bucket/{Params['Key']}"
            f"?uploadId={Params['UploadId']}&partNumber={Params['PartNumber']}"
        )

    def _complete(self, Bucket, Key, UploadId, MultipartUpload):
        self.objects[Key] = self.uploaded
        self.content_types[Key] = "application/vnd.pmtiles"


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create(username="7")


@pytest.fixture
def connection(owner):
    return S3Connection.objects.create(
        owner=owner, name="MinIO", endpoint="minio:9000", bucket="bucket"
    )


@pytest.fixture
def s3(settings):
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis"
    settings.CLOUDNATIVEGIS_API_TOKEN = "cng-token"
    settings.CLOUDNATIVEGIS_PMTILES_MAX_PARTS = 3
    settings.CLOUDNATIVEGIS_PMTILES_PART_SIZE = 5 * 1024 * 1024
    bucket = MultipartS3()
    bucket.objects["out/out.vrt"] = VRT
    bucket.objects["out/collection.json"] = json.dumps(
        {"title": "Out", "assets": {"mosaic-vrt": {"href": "./out.vrt"}}}
    ).encode()
    with patch("apps.s3.bulk_pmtiles.get_s3_client", return_value=bucket):
        yield bucket


def make_batch(owner, connection, dataset="done", state="pending", **fields):
    fields.setdefault("source_prefix", "incoming/")
    return CngLiteBatch.objects.create(
        owner=owner,
        connection=connection,
        destination_prefix="out/",
        raster_dataset={"state": dataset, "folder": "out"},
        pmtiles_options=bulk_pmtiles.options(OPTIONS),
        pmtiles={"state": state},
        **fields,
    )


def answer(status_code, body):
    return httpx.Response(status_code, json=body, request=httpx.Request("GET", "http://cng"))


def submitted(batch, s3, job_id="cng-1"):
    with patch(
        "apps.s3.bulk_pmtiles.httpx.post", return_value=answer(202, {"job_id": job_id})
    ) as post:
        assert bulk_pmtiles.step(batch) is True
    return post


def polled(batch, body, status_code=200):
    with patch("apps.s3.bulk_pmtiles.httpx.get", return_value=answer(status_code, body)) as get:
        waiting = bulk_pmtiles.step(batch)
    batch.refresh_from_db()
    return waiting, get


# -- options -------------------------------------------------------------------------


def test_options_are_checked_and_filled_in():
    assert bulk_pmtiles.options(OPTIONS) == {
        "colorRamp": [{"value": 0, "color": "#c6dbef00"}, {"value": 2, "color": "#08306b"}],
        "steps": False,
        "minZoom": 0,
        "maxZoom": 15,
        "format": "webp",
    }


@pytest.mark.parametrize(
    "change, error",
    [
        ({"colorRamp": [{"value": 0, "color": "#000000"}]}, "2 to 64 stops"),
        (
            {"colorRamp": [{"value": 1, "color": "#000000"}, {"value": 1, "color": "#ffffff"}]},
            "must go up",
        ),
        (
            {"colorRamp": [{"value": 0, "color": "blue"}, {"value": 1, "color": "#ffffff"}]},
            "#rrggbb",
        ),
        (
            {"colorRamp": [{"value": "0", "color": "#000000"}, {"value": 1, "color": "#fff"}]},
            "needs a value",
        ),
        ({"maxZoom": 21}, "from 0 to 20"),
        ({"minZoom": 10, "maxZoom": 8}, "above the highest"),
        ({"format": "jpeg"}, "webp or png"),
    ],
)
def test_bad_options_are_refused(change, error):
    with pytest.raises(ValueError, match=error):
        bulk_pmtiles.options({**OPTIONS, **change})


# -- drawing them ----------------------------------------------------------------------


def test_nothing_to_do_without_options(owner, connection, s3):
    batch = make_batch(owner, connection)
    batch.pmtiles_options = batch.pmtiles = {}
    batch.save()

    with patch("apps.s3.bulk_pmtiles.httpx.post") as post:
        assert bulk_pmtiles.step(batch) is False

    post.assert_not_called()


def test_waits_for_the_dataset(owner, connection, s3):
    batch = make_batch(owner, connection, dataset="building")

    with patch("apps.s3.bulk_pmtiles.httpx.post") as post:
        assert bulk_pmtiles.step(batch) is True

    post.assert_not_called()


def test_no_dataset_no_pmtiles(owner, connection, s3):
    batch = make_batch(owner, connection, dataset="failed")

    assert bulk_pmtiles.step(batch) is False

    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "failed"
    assert "dataset wasn't built" in batch.pmtiles["message"]


def test_sends_the_dataset_vrt_and_the_part_urls(owner, connection, s3):
    batch = make_batch(owner, connection)

    post = submitted(batch, s3)

    url = post.call_args.args[0]
    payload = post.call_args.kwargs["json"]
    assert url == "http://cloudnativegis/api/v1/raster-pmtiles"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer cng-token"}
    # The VRT's relative paths, made URLs CloudNativeGIS reads without credentials.
    assert 'relativeToVRT="1"' not in payload["vrt"]
    assert "/vsicurl/http://minio:9000/bucket/out/a/a.tif?method=get_object" in payload["vrt"]
    assert "/vsicurl/http://minio:9000/bucket/out/b/b.tif?method=get_object" in payload["vrt"]
    assert payload["colorRamp"] == bulk_pmtiles.options(OPTIONS)["colorRamp"]
    assert (payload["maxZoom"], payload["format"], payload["name"]) == (15, "webp", "Out")
    assert payload["upload"] == {
        "partSize": 5 * 1024 * 1024,
        "parts": [
            f"http://minio:9000/bucket/out/out.pmtiles?uploadId=upload-1&partNumber={n}"
            for n in (1, 2, 3)
        ],
    }
    s3.client.create_multipart_upload.assert_called_once_with(
        Bucket="bucket", Key="out/out.pmtiles", ContentType="application/vnd.pmtiles"
    )
    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "building"
    assert (batch.pmtiles["cngJobId"], batch.pmtiles["uploadId"], batch.pmtiles["key"]) == (
        "cng-1",
        "upload-1",
        "out/out.pmtiles",
    )


def test_relays_how_far_cloudnativegis_got(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)

    waiting, get = polled(
        batch,
        {
            "status": "processing",
            "detail": "Rendering zoom 15: 10/40 blocks",
            "detailProgress": 0.25,
        },
    )

    assert waiting is True
    assert get.call_args.args[0] == "http://cloudnativegis/api/v1/jobs/cng-1"
    assert (batch.pmtiles["message"], batch.pmtiles["progress"]) == (
        "Rendering zoom 15: 10/40 blocks",
        25,
    )


def test_completes_the_upload_and_lists_it_in_the_collection(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)
    output = {
        "size": len(PMTILES),
        "sha256": "ab" * 32,
        "parts": [{"partNumber": 1, "etag": '"etag-1"'}],
        "info": {"tiles": 1234, "minZoom": 0, "maxZoom": 15},
    }

    waiting, _get = polled(batch, {"status": "done", "outputs": {"pmtiles": output}})

    assert waiting is False
    s3.client.complete_multipart_upload.assert_called_once_with(
        Bucket="bucket",
        Key="out/out.pmtiles",
        UploadId="upload-1",
        MultipartUpload={"Parts": [{"PartNumber": 1, "ETag": '"etag-1"'}]},
    )
    assert batch.pmtiles["state"] == "done"
    assert batch.pmtiles["key"] == "out/out.pmtiles"
    assert "1,234 tiles" in batch.pmtiles["message"]
    asset = s3.json("out/collection.json")["assets"]["pmtiles"]
    assert asset["href"] == "./out.pmtiles"
    assert asset["type"] == "application/vnd.pmtiles"
    assert asset["roles"] == ["visual"]
    assert asset["file:size"] == len(PMTILES)
    # What was there stays.
    assert "mosaic-vrt" in s3.json("out/collection.json")["assets"]


def test_a_file_that_isnt_what_was_reported_is_removed(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)
    s3.uploaded = b"not pmtiles"
    output = {"size": 11, "sha256": "ab" * 32, "parts": [{"partNumber": 1, "etag": "e"}]}

    polled(batch, {"status": "done", "outputs": {"pmtiles": output}})

    assert batch.pmtiles["state"] == "failed"
    assert "out/out.pmtiles" not in s3.objects


def test_a_failed_drawing_aborts_the_upload(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)

    waiting, _get = polled(batch, {"status": "failed", "detail": "gdalwarp failed"}, 502)

    assert waiting is False
    s3.client.abort_multipart_upload.assert_called_once_with(
        Bucket="bucket", Key="out/out.pmtiles", UploadId="upload-1"
    )
    assert batch.pmtiles == {
        "state": "failed",
        "message": "Couldn't draw the PMTiles: gdalwarp failed",
    }


def test_a_job_cloudnativegis_lost_fails(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)

    polled(batch, {"detail": "Job not found"}, 404)

    assert batch.pmtiles["state"] == "failed"
    assert "lost the PMTiles job" in batch.pmtiles["message"]
    s3.client.abort_multipart_upload.assert_called_once()


def test_a_quiet_cloudnativegis_is_asked_again(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)

    with patch("apps.s3.bulk_pmtiles.httpx.get", side_effect=httpx.ConnectError("refused")):
        assert bulk_pmtiles.step(batch) is True

    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "building"


def test_past_its_timeout_it_fails(owner, connection, s3, settings):
    settings.CLOUDNATIVEGIS_PMTILES_TIMEOUT = 600
    batch = make_batch(owner, connection)
    submitted(batch, s3)
    started = (timezone.now() - timedelta(seconds=601)).isoformat()
    CngLiteBatch.objects.filter(pk=batch.pk).update(pmtiles={**batch.pmtiles, "startedAt": started})

    waiting, get = polled(batch, {"status": "processing"})

    assert waiting is False
    get.assert_not_called()
    assert "took longer than 600s" in batch.pmtiles["message"]
    s3.client.abort_multipart_upload.assert_called_once()


def test_cancelling_the_batch_cancels_them(owner, connection, s3):
    batch = make_batch(owner, connection)
    submitted(batch, s3)
    CngLiteBatch.objects.filter(pk=batch.pk).update(status=CngLiteBatch.Status.CANCELLING)

    assert bulk_pmtiles.step(batch) is False

    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "cancelled"
    s3.client.abort_multipart_upload.assert_called_once()


def test_a_cloudnativegis_without_the_endpoint(owner, connection, s3):
    batch = make_batch(owner, connection)

    with patch(
        "apps.s3.bulk_pmtiles.httpx.post", return_value=answer(404, {"detail": "Not Found"})
    ):
        assert bulk_pmtiles.step(batch) is False

    batch.refresh_from_db()
    assert "needs updating" in batch.pmtiles["message"]
    s3.client.abort_multipart_upload.assert_called_once()


def test_an_unreachable_cloudnativegis_is_tried_again_then_given_up_on(
    owner, connection, s3, settings
):
    batch = make_batch(owner, connection)
    refused = httpx.ConnectError("refused")

    with patch("apps.s3.bulk_pmtiles.httpx.post", side_effect=refused):
        assert bulk_pmtiles.step(batch) is True
    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "pending"

    long_ago = timezone.now() - timedelta(seconds=settings.CLOUDNATIVEGIS_PROVISIONING_TIMEOUT + 1)
    CngLiteBatch.objects.filter(pk=batch.pk).update(
        pmtiles={**batch.pmtiles, "since": long_ago.isoformat()}
    )
    with patch("apps.s3.bulk_pmtiles.httpx.post", side_effect=refused):
        assert bulk_pmtiles.step(batch) is False
    batch.refresh_from_db()
    assert batch.pmtiles["state"] == "failed"
    assert s3.client.abort_multipart_upload.call_count == 2


# -- on demand: a server of the batch's, kept for them -------------------------------------


def server_of(batch, status=CngLiteServer.Status.READY, **fields):
    return CngLiteServer.objects.create(
        instance_id=uuid.uuid4(),
        owner=batch.owner,
        batch=batch,
        status=status,
        type_id=1,
        url="http://10.0.0.5:8000",
        api_token="server-token",
        **fields,
    )


def test_on_demand_it_draws_on_a_free_server_of_the_batch(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    server = server_of(batch)

    post = submitted(batch, s3)

    assert post.call_args.args[0] == "http://10.0.0.5:8000/api/v1/raster-pmtiles"
    assert post.call_args.kwargs["headers"] == {"Authorization": "Bearer server-token"}
    batch.refresh_from_db()
    assert batch.pmtiles["server"] == server.pk
    # Drawing on it: no layer gets it, and it isn't deleted as idle.
    assert bulk_servers.free(batch) == []
    with patch("apps.s3.bulk_servers._delete") as delete:
        bulk_servers.release_idle(batch)
    delete.assert_not_called()


def test_on_demand_with_no_server_left_one_is_started(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)

    with (
        patch("apps.s3.bulk_pmtiles.bulk_servers.start_missing") as start_missing,
        patch("apps.s3.bulk_pmtiles.httpx.post") as post,
    ):
        assert bulk_pmtiles.step(batch) is True

    start_missing.assert_called_once_with(batch, 1)
    post.assert_not_called()
    batch.refresh_from_db()
    assert batch.pmtiles["message"] == "Waiting for a server to draw the PMTiles on"


def test_the_servers_left_once_the_layers_are_done_keep_one_for_them(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    starting = server_of(batch, status=CngLiteServer.Status.PROVISIONING)
    ready = server_of(batch)
    other = server_of(batch)

    with patch("apps.s3.bulk_servers._delete") as delete:
        bulk_servers.release_idle(batch)

    deleted = {call.args[0].pk for call in delete.call_args_list}
    assert deleted == {starting.pk, other.pk}
    assert ready.pk not in deleted


def test_without_pmtiles_to_draw_every_idle_server_goes(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1, state="done")
    servers = {server_of(batch).pk, server_of(batch).pk}

    with patch("apps.s3.bulk_servers._delete") as delete:
        bulk_servers.release_idle(batch)

    assert {call.args[0].pk for call in delete.call_args_list} == servers


def test_a_kept_server_is_used_rather_than_keeping_another(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    server_of(batch, auto_destroy=False)
    destroyable = server_of(batch)

    with patch("apps.s3.bulk_servers._delete") as delete:
        bulk_servers.release_idle(batch)

    assert [call.args[0].pk for call in delete.call_args_list] == [destroyable.pk]


def test_the_server_drawing_them_going_away_fails_them(owner, connection, s3):
    batch = make_batch(owner, connection, hetzner_server_id=1)
    server = server_of(batch)
    submitted(batch, s3)
    CngLiteServer.objects.filter(pk=server.pk).update(status=CngLiteServer.Status.DELETING)

    waiting, get = polled(batch, {"status": "processing"})

    assert waiting is False
    get.assert_not_called()
    assert "Its server is gone" in batch.pmtiles["message"]


# -- drawing them again --------------------------------------------------------------------


def test_redraw_runs_a_finished_batch_once_more_for_them(owner, connection, s3):
    batch = make_batch(owner, connection, state="failed", status=CngLiteBatch.Status.COMPLETED)

    with patch("apps.s3.bulk._start_coordinator") as coordinator:
        batch = bulk.redraw_pmtiles(batch)

    coordinator.assert_called_once_with(batch.pk)
    assert batch.status == CngLiteBatch.Status.RUNNING
    assert batch.pmtiles == {"state": "pending"}


@pytest.mark.parametrize(
    "fields, error",
    [
        ({"pmtiles_options": {}}, "wasn't asked for PMTiles"),
        ({"status": CngLiteBatch.Status.RUNNING}, "still running"),
        ({"raster_dataset": {"state": "failed"}}, "dataset isn't built"),
    ],
)
def test_redraw_refuses(owner, connection, s3, fields, error):
    batch = make_batch(owner, connection, status=CngLiteBatch.Status.COMPLETED)
    CngLiteBatch.objects.filter(pk=batch.pk).update(**fields)
    batch.refresh_from_db()

    with pytest.raises(ValueError, match=error):
        bulk.redraw_pmtiles(batch)


def test_retrying_the_failed_layers_draws_them_again(owner, connection, s3):
    batch = make_batch(owner, connection, state="done", status=CngLiteBatch.Status.PARTIAL)
    CngLiteJob.objects.create(
        batch=batch,
        kind="cog",
        owner=owner,
        connection=connection,
        bucket="bucket",
        source_name="c.tif",
        output_key="out/c.tif",
        input_size=1,
        status=CngLiteJobStatus.FAILED,
    )

    with patch("apps.s3.bulk._start_coordinator", Mock()):
        batch = bulk.retry_failed(batch)

    assert batch.pmtiles == {"state": "pending"}
