"""bulk.rebuild_vrt and the bulk upload admin's "Rebuild dataset / VRT" actions."""

from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.s3.models import CngLiteBatch, S3Connection

pytestmark = pytest.mark.django_db

DONE = {"state": "done", "message": "Dataset of 2 tiles: out/collection.json"}


class Inline:
    """threading.Thread, run there and then."""

    def __init__(self, target, args=(), daemon=None):
        self.target, self.args = target, args

    def start(self):
        self.target(*self.args)


@pytest.fixture(autouse=True)
def inline():
    with (
        patch("apps.s3.background.threading.Thread", Inline),
        patch("apps.s3.bulk.close_old_connections"),
    ):
        yield


@pytest.fixture
def connection(admin_user):
    return S3Connection.objects.create(
        owner=admin_user, name="MinIO", endpoint="minio:9000", bucket="data"
    )


def make_batch(admin_user, connection, **fields):
    return CngLiteBatch.objects.create(
        owner=admin_user,
        connection=connection,
        source_prefix="incoming/",
        destination_prefix="out/",
        status=CngLiteBatch.Status.COMPLETED,
        **fields,
    )


def run_action(client, action, *batches):
    return client.post(
        reverse("admin:cloudbench_s3_cnglitebatch_changelist"),
        {"action": action, "_selected_action": [batch.pk for batch in batches]},
        follow=True,
    )


def test_it_rebuilds_a_dataset(admin_client, admin_user, connection):
    batch = make_batch(admin_user, connection, raster_dataset={"state": "done"})

    with patch("apps.s3.bulk.bulk_vrt.publish_raster_dataset", return_value=DONE) as publish:
        response = run_action(admin_client, "rebuild_vrt", batch)

    publish.assert_called_once()
    batch.refresh_from_db()
    assert batch.raster_dataset == DONE
    assert "Rebuilding 1 dataset(s)/VRT(s) in the background" in response.content.decode()


def test_it_rebuilds_a_vrt(admin_client, admin_user, connection):
    batch = make_batch(
        admin_user, connection, create_vrt=True, vrt_name="v", vrt={"state": "failed"}
    )
    built = {"state": "done", "message": "VRT of 2 rasters"}

    with patch("apps.s3.bulk.bulk_vrt.publish", return_value=built):
        run_action(admin_client, "rebuild_vrt", batch)

    batch.refresh_from_db()
    assert batch.vrt == built


def test_one_being_built_needs_the_force_action(admin_client, admin_user, connection):
    batch = make_batch(admin_user, connection, raster_dataset={"state": "building"})

    with patch("apps.s3.bulk.bulk_vrt.publish_raster_dataset", return_value=DONE) as publish:
        response = run_action(admin_client, "rebuild_vrt", batch)
        publish.assert_not_called()
        assert "It is being built now." in response.content.decode()

        run_action(admin_client, "rebuild_vrt_force", batch)

    publish.assert_called_once()
    batch.refresh_from_db()
    assert batch.raster_dataset == DONE


def test_a_batch_without_a_dataset_or_vrt_is_reported(admin_client, admin_user, connection):
    batch = make_batch(admin_user, connection)

    response = run_action(admin_client, "rebuild_vrt", batch)

    assert "It has no raster dataset or VRT." in response.content.decode()


def test_the_list_shows_each_batchs_build(admin_client, admin_user, connection):
    make_batch(admin_user, connection, raster_dataset=DONE)

    response = admin_client.get(reverse("admin:cloudbench_s3_cnglitebatch_changelist"))

    assert "Dataset done: Dataset of 2 tiles" in response.content.decode()
