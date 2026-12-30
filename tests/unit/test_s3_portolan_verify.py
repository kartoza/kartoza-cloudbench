"""Verifying published layers' files against their recorded checksums."""

import hashlib
import io
import json
from unittest.mock import patch

import pytest
from botocore.exceptions import ClientError
from django.contrib.auth.models import Permission
from django.core.management import CommandError, call_command
from django.urls import reverse

from apps.s3 import portolan, portolan_verify
from apps.s3.models import S3Connection

PARQUET = b"PAR1" + b"x" * 5000
PMTILES = b"PMTiles" + b"y" * 3000


def checksum(content):
    return portolan.sha256_multihash(hashlib.sha256(content).digest())


class FakeBucket:
    """Just enough of S3Client for verification: an in-memory bucket."""

    def __init__(self, objects):
        self.objects = dict(objects)

    def get_object(self, key):
        if key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return self.objects[key]

    def get_object_stream(self, key):
        return io.BytesIO(self.get_object(key))

    def put_object(self, key, body, content_type=None):
        self.objects[key] = body


def published_bucket():
    """A bucket with one checksummed layer ("roads") and one from before checksums ("old")."""
    roads = {
        "id": "roads",
        "title": "Roads",
        "assets": {
            "data": {
                "href": "./roads.parquet",
                "file:checksum": checksum(PARQUET),
                "file:size": len(PARQUET),
            },
            "style-default": {"href": "./styles/default.json"},
        },
        "links": [
            {"rel": "root", "href": "../catalog.json"},
            {
                "rel": "pmtiles",
                "href": "./roads.pmtiles",
                "file:checksum": checksum(PMTILES),
                "file:size": len(PMTILES),
            },
        ],
    }
    # Like a layer published before checksums (e.g. an older PMTiles-only one).
    old = {
        "id": "old",
        "title": "Old",
        "stac_extensions": [],
        "assets": {
            "visual": {"href": "./old.pmtiles", "roles": ["visual"]},
            "style-default": {"href": "./styles/default.json", "roles": ["style", "default"]},
        },
        "links": [
            {"rel": "root", "href": "../catalog.json"},
            {"rel": "pmtiles", "href": "./old.pmtiles"},
        ],
    }
    catalog = {
        "links": [
            {"rel": "root", "href": "./catalog.json"},
            {"rel": "child", "href": "./roads/collection.json", "title": "Roads"},
            {"rel": "child", "href": "./old/collection.json", "title": "Old"},
        ]
    }
    return FakeBucket(
        {
            "catalog.json": json.dumps(catalog).encode(),
            "roads/collection.json": json.dumps(roads).encode(),
            "roads/roads.parquet": PARQUET,
            "roads/roads.pmtiles": PMTILES,
            "roads/styles/default.json": b"{}",
            "old/collection.json": json.dumps(old).encode(),
            "old/old.pmtiles": b"PMTiles",
            "old/styles/default.json": b"{}",
        }
    )


def test_catalog_layers_lists_every_child_folder():
    assert portolan_verify.catalog_layers(published_bucket()) == [
        {"folder": "roads", "title": "Roads", "catalog": "", "catalog_title": ""},
        {"folder": "old", "title": "Old", "catalog": "", "catalog_title": ""},
    ]
    assert portolan_verify.catalog_layers(FakeBucket({})) == []


def test_untouched_layer_verifies():
    result = portolan_verify.verify_layer(published_bucket(), "roads")

    assert result["status"] == "ok"
    assert result["title"] == "Roads"
    assert {file["key"]: file["status"] for file in result["files"]} == {
        "roads/roads.parquet": "ok",
        "roads/roads.pmtiles": "ok",
    }


def test_overwritten_file_is_a_mismatch():
    bucket = published_bucket()
    bucket.objects["roads/roads.parquet"] = b"PAR1 replaced directly in the bucket"

    result = portolan_verify.verify_layer(bucket, "roads")

    assert result["status"] == "mismatch"
    [changed] = [file for file in result["files"] if file["status"] != "ok"]
    assert changed["key"] == "roads/roads.parquet"
    assert changed["status"] == "mismatch"
    assert changed["expectedChecksum"] == checksum(PARQUET)
    assert changed["actualSize"] == len(b"PAR1 replaced directly in the bucket")


def test_deleted_file_is_missing():
    bucket = published_bucket()
    del bucket.objects["roads/roads.pmtiles"]

    result = portolan_verify.verify_layer(bucket, "roads")

    assert result["status"] == "mismatch"
    assert {file["key"]: file["status"] for file in result["files"]}["roads/roads.pmtiles"] == (
        "missing"
    )


def test_layers_without_checksums_or_collection():
    bucket = published_bucket()
    assert portolan_verify.verify_layer(bucket, "old")["status"] == "unverifiable"
    assert portolan_verify.verify_layer(bucket, "nowhere")["status"] == "unreadable"


@pytest.fixture
def owner(django_user_model):
    return django_user_model.objects.create(username="verify-owner")


@pytest.fixture
def connection(owner):
    return S3Connection.objects.create(
        owner=owner, name="MinIO", endpoint="minio:9000", bucket="data"
    )


@pytest.fixture
def verify_url(connection):
    return reverse("admin:cloudbench_s3_s3connection_verify", args=[connection.pk])


def test_admin_links_to_the_page(admin_client, connection, verify_url):
    page = admin_client.get(
        reverse("admin:cloudbench_s3_s3connection_change", args=[connection.pk])
    )
    assert verify_url in page.content.decode()


def test_admin_lists_layers_and_verifies_one_at_a_time(admin_client, verify_url):
    bucket = published_bucket()
    bucket.objects["roads/roads.parquet"] = b"changed"

    with patch("apps.s3.admin.get_s3_client", return_value=bucket):
        page = admin_client.get(verify_url)
        roads = admin_client.post(verify_url, {"folder": "roads"})
        no_folder = admin_client.post(verify_url, {})
        bad_action = admin_client.post(verify_url, {"folder": "roads", "action": "x"})

    assert [layer["folder"] for layer in page.context["layers"]] == ["roads", "old"]
    assert "Verify again" in page.content.decode()
    assert roads.json()["status"] == "mismatch"
    assert no_folder.status_code == bad_action.status_code == 400


def test_admin_uses_the_owners_connection(admin_client, connection, verify_url):
    with patch("apps.s3.admin.get_s3_client", return_value=published_bucket()) as get_client:
        admin_client.get(verify_url)
    get_client.assert_called_once_with(str(connection.pk), connection.owner)


def test_admin_records_checksums_once(admin_client, verify_url):
    bucket = published_bucket()
    with patch("apps.s3.admin.get_s3_client", return_value=bucket):
        first = admin_client.post(verify_url, {"folder": "old", "action": "record"})
        again = admin_client.post(verify_url, {"folder": "old", "action": "record"})

    assert first.status_code == 200 and first.json()["status"] == "ok"
    assert again.status_code == 409


def test_admin_page_needs_permission(client, django_user_model, verify_url):
    """Viewing is enough to verify, not to record; other users get nothing."""
    staff = django_user_model.objects.create(username="staff", is_staff=True)
    client.force_login(staff)
    with patch("apps.s3.admin.get_s3_client", return_value=published_bucket()):
        assert client.get(verify_url).status_code == 403
        staff.user_permissions.add(Permission.objects.get(codename="view_s3connection"))
        assert client.post(verify_url, {"folder": "roads"}).status_code == 200
        record = client.post(verify_url, {"folder": "old", "action": "record"})
        assert record.status_code == 403
        client.force_login(django_user_model.objects.create(username="not-staff"))
        assert client.get(verify_url).status_code == 302


@pytest.mark.django_db
def test_command_reports_and_fails_on_mismatch(connection, capsys):
    bucket = published_bucket()
    with patch("apps.s3.management.commands.portolan_verify.get_s3_client", return_value=bucket):
        call_command("portolan_verify", "--connection", "MinIO")
        assert "OK          MinIO/roads (2 files)" in capsys.readouterr().out

        bucket.objects["roads/roads.parquet"] = b"changed"
        with pytest.raises(CommandError, match="1 layer"):
            call_command("portolan_verify", "--connection", "MinIO", "--folder", "roads")
    assert "mismatch roads/roads.parquet" in capsys.readouterr().err


def test_record_checksums_for_a_layer_published_before_them():
    bucket = published_bucket()
    catalog_before = bucket.objects["catalog.json"]

    result = portolan_verify.record_checksums(bucket, "old")

    assert result["status"] == "ok"
    collection = json.loads(bucket.objects["old/collection.json"])
    assert collection["assets"]["visual"]["file:checksum"] == checksum(b"PMTiles")
    assert collection["assets"]["visual"]["file:size"] == len(b"PMTiles")
    [pmtiles_link] = [link for link in collection["links"] if link["rel"] == "pmtiles"]
    assert pmtiles_link["file:checksum"] == checksum(b"PMTiles")
    # The style too: saving an edit records its checksum again.
    style = bucket.objects["old/styles/default.json"]
    assert collection["assets"]["style-default"]["file:checksum"] == checksum(style)
    assert portolan.FILE_SCHEMA in collection["stac_extensions"]
    # catalog.json is rewritten, so anything keyed on its ETag (STAC cache) notices.
    assert bucket.objects["catalog.json"] != catalog_before

    # From here on, changes are caught.
    bucket.objects["old/old.pmtiles"] = b"PMTiles, changed later"
    assert portolan_verify.verify_layer(bucket, "old")["status"] == "mismatch"


def test_record_refuses_a_layer_that_already_has_checksums():
    bucket = published_bucket()
    bucket.objects["roads/roads.parquet"] = b"changed"  # re-recording would hide this
    collection_before = bucket.objects["roads/collection.json"]

    with pytest.raises(portolan_verify.AlreadyRecorded):
        portolan_verify.record_checksums(bucket, "roads")
    assert bucket.objects["roads/collection.json"] == collection_before


def test_record_writes_nothing_when_a_file_is_missing():
    bucket = published_bucket()
    del bucket.objects["old/old.pmtiles"]
    collection_before = bucket.objects["old/collection.json"]

    result = portolan_verify.record_checksums(bucket, "old")

    assert result["status"] == "mismatch"
    assert {file["key"] for file in result["files"]} == {"old/old.pmtiles"}
    assert bucket.objects["old/collection.json"] == collection_before


@pytest.mark.django_db
def test_command_records_only_layers_without_checksums(connection, capsys):
    bucket = published_bucket()
    roads_before = bucket.objects["roads/collection.json"]

    with patch("apps.s3.management.commands.portolan_verify.get_s3_client", return_value=bucket):
        call_command("portolan_verify", "--connection", "MinIO", "--record")

    out = capsys.readouterr().out
    assert "RECORDED    MinIO/old" in out
    assert "OK          MinIO/roads" in out
    assert bucket.objects["roads/collection.json"] == roads_before


def test_catalog_layers_include_geopackage_sub_catalog_layers():
    bucket = published_bucket()
    root = json.loads(bucket.objects["catalog.json"])
    root["links"].append({"rel": "child", "href": "./gpkg/catalog.json", "title": "Gpkg"})
    bucket.objects["catalog.json"] = json.dumps(root).encode()
    bucket.objects["gpkg/catalog.json"] = json.dumps(
        {"links": [{"rel": "child", "href": "./highway/collection.json", "title": "Highway"}]}
    ).encode()

    assert portolan_verify.catalog_layers(bucket)[-1] == {
        "folder": "gpkg/highway",
        "title": "Highway",
        "catalog": "gpkg",
        "catalog_title": "gpkg",  # the sub-catalog has no title of its own here
    }


def with_old_providers(bucket, folder="roads"):
    """Give `folder` the providers layers were published with before."""
    key = f"{folder}/collection.json"
    collection = json.loads(bucket.objects[key])
    collection["providers"] = [
        {"name": "admin", "roles": ["producer"]},
        {"name": "minio.example.org", "roles": ["host"], "url": "https://minio.example.org/b"},
    ]
    bucket.objects[key] = json.dumps(collection).encode()
    return bucket


def test_repair_brings_an_older_layer_up_to_date(settings):
    settings.PORTOLAN_HOST_NAME = "Kartoza"
    bucket = with_old_providers(published_bucket())

    assert portolan_verify.repair_metadata(bucket, "roads") == ["providers", "style checksum"]

    collection = json.loads(bucket.objects["roads/collection.json"])
    assert collection["providers"] == [
        {"name": "admin", "roles": ["processor"]},
        {"name": "Kartoza", "roles": ["producer", "host"], "url": "https://minio.example.org/b"},
    ]
    style = collection["assets"]["style-default"]
    assert (style["file:checksum"], style["file:size"]) == (checksum(b"{}"), 2)
    assert portolan.FILE_SCHEMA in collection["stac_extensions"]
    # The data's records are left as they were, and still verify.
    assert portolan_verify.verify_layer(bucket, "roads")["status"] == "ok"
    # Up to date now: nothing more to change.
    assert portolan_verify.repair_metadata(bucket, "roads") == []


def test_repair_dry_run_writes_nothing(settings):
    settings.PORTOLAN_HOST_NAME = "Kartoza"
    bucket = with_old_providers(published_bucket())
    before = bucket.objects["roads/collection.json"]

    assert portolan_verify.repair_metadata(bucket, "roads", dry_run=True) == [
        "providers",
        "style checksum",
    ]
    assert bucket.objects["roads/collection.json"] == before


def test_repair_follows_an_edited_style():
    bucket = published_bucket()
    portolan_verify.repair_metadata(bucket, "roads")
    bucket.objects["roads/styles/default.json"] = b'{"version": 8}'

    assert portolan_verify.repair_metadata(bucket, "roads") == ["style checksum"]
    style = json.loads(bucket.objects["roads/collection.json"])["assets"]["style-default"]
    assert style["file:checksum"] == checksum(b'{"version": 8}')


def test_repair_command(connection, settings, capsys):
    settings.PORTOLAN_HOST_NAME = "Kartoza"
    bucket = with_old_providers(published_bucket())
    catalog_before = bucket.objects["catalog.json"]
    with patch("apps.s3.management.commands.portolan_repair.get_s3_client", return_value=bucket):
        call_command("portolan_repair", "--connection", "MinIO", "--dry-run")
        assert bucket.objects["catalog.json"] == catalog_before
        call_command("portolan_repair", "--connection", "MinIO")
        call_command("portolan_repair", "--connection", "MinIO")

    out = capsys.readouterr().out
    assert "WOULD FIX  MinIO/roads: providers, style checksum" in out
    assert "FIXED      MinIO/roads: providers, style checksum" in out
    assert "OK         MinIO/roads" in out
    # The root catalog is rewritten, so the STAC API's cache notices.
    assert bucket.objects["catalog.json"] != catalog_before
