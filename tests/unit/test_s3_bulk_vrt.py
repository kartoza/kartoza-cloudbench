"""A bulk upload's VRT collection of its converted GeoTIFFs (apps.s3.bulk_vrt)."""

import io
import json
import shutil
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from apps.s3 import bulk, bulk_vrt, portolan, portolan_mosaic
from apps.s3.models import CngLiteBatch, CngLiteJob, CngLiteJobStatus, S3Connection
from tests.unit.fake_s3 import FakeS3

pytestmark = pytest.mark.skipif(
    not shutil.which("gdalbuildvrt"), reason="GDAL's command-line tools aren't installed"
)

Status = CngLiteJobStatus


def make_cog(directory, name, *, west=300000, srs="EPSG:32735", nodata=-9999):
    """A small real COG's bytes: 100 x 100 pixels of 10 m, its west edge at `west`."""
    raw, cog = directory / f"{name}-raw.tif", directory / f"{name}.tif"
    east = west + 1000
    ullr = ["-a_ullr", str(west), "7000000", str(east), "6999000"]
    subprocess.run(
        [
            "gdal_create",
            *("-outsize", "100", "100", "-bands", "1", "-ot", "Float32", "-burn", "5"),
            *("-a_srs", srs, *ullr, "-a_nodata", str(nodata), "-q", str(raw)),
        ],
        check=True,
    )
    subprocess.run(["gdal_translate", "-of", "COG", "-q", str(raw), str(cog)], check=True)
    return cog.read_bytes()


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
    settings.UPLOAD_TEMP_DIR = str(tmp_path)
    bucket = FakeS3()
    with patch("apps.s3.bulk_vrt.get_s3_client", return_value=bucket):
        yield bucket


@pytest.fixture
def scratch(tmp_path):
    directory = tmp_path / "cogs"
    directory.mkdir()
    return directory


def convert(batch, s3, scratch, name, folder=None, **cog):
    """Publish `name` as a bulk upload would have (a layer folder with its COGs) and a job for it."""
    folder = folder or name
    s3.put_object(f"{folder}/{name}.tif", make_cog(scratch, name, **cog), content_type="image/tiff")
    s3.put_object(f"{folder}/{name}_3857.tif", b"web", content_type="image/tiff")
    s3.put_object(f"{folder}/thumbnail.png", b"png", content_type="image/png")
    return CngLiteJob.objects.create(
        batch=batch,
        kind="cog",
        owner=batch.owner,
        connection=batch.connection,
        bucket="bucket",
        source_name=f"{name}.tif",
        output_key=f"{folder}/{name}.tif",
        input_size=1,
        status=Status.COMPLETED,
        output_keys=[
            {"name": f"{name}.tif", "key": f"{folder}/{name}.tif"},
            {"name": f"{name}_3857.tif", "key": f"{folder}/{name}_3857.tif"},
            {"name": "thumbnail.png", "key": f"{folder}/thumbnail.png"},
        ],
    )


@pytest.fixture
def batch(owner, connection):
    return CngLiteBatch.objects.create(
        owner=owner,
        connection=connection,
        source_prefix="incoming/",
        license="CC-BY-4.0",
        create_vrt=True,
        vrt_name="Incoming VRT",
        vrt={"state": "pending"},
    )


@pytest.mark.django_db
def test_builds_even_when_upload_temp_dir_was_never_created(
    owner, connection, s3, scratch, batch, settings, tmp_path
):
    settings.UPLOAD_TEMP_DIR = str(tmp_path / "never-created-yet")
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "done", state.get("message")


@pytest.mark.django_db
def test_building_the_vrt_reports_each_step(batch, s3, scratch, settings):
    settings.RASTER_OVERVIEW_MIN_TILES = 2
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    steps = []

    bulk_vrt.publish(batch, report=steps.append)

    assert steps == [
        "Reading the 2 GeoTIFFs",
        "Building the low-resolution overview (several minutes for many tiles)",
        "Publishing to the catalog",
    ]


@pytest.mark.django_db
def test_building_the_dataset_reports_each_step(tile_batch, s3, scratch):
    for index, name in enumerate(["a", "b"]):
        convert_tile(tile_batch, s3, scratch, name, west=300000 + index * 1000)
    steps = []

    bulk_vrt.publish_raster_dataset(tile_batch, report=steps.append)

    assert steps == ["Reading the 2 GeoTIFFs", "Publishing to the catalog"]


@pytest.mark.django_db
def test_the_vrt_collection_covers_every_raster_with_relative_paths(batch, s3, scratch):
    for index, name in enumerate(["a", "b", "c"]):
        convert(batch, s3, scratch, name, west=300000 + index * 1000)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert (state["folder"], state["key"], state["count"]) == (
        "incoming-vrt",
        "incoming-vrt.vrt",
        3,
    )
    vrt = s3.objects["incoming-vrt.vrt"].decode()
    for name in ("a", "b", "c"):
        assert f'relativeToVRT="1">{name}/{name}.tif<' in vrt  # the data COG, not the _3857
    assert "_3857" not in vrt
    assert ".." not in vrt  # /vsis3/ doesn't resolve "../": every path runs down from the VRT
    assert 'rasterXSize="300"' in vrt  # three tiles side by side

    collection = s3.json("incoming-vrt/collection.json")
    asset = collection["assets"]["vrt"]
    assert (asset["href"], asset["roles"]) == ("../incoming-vrt.vrt", ["metadata"])
    assert asset["file:checksum"] == portolan.file_of(s3.objects["incoming-vrt.vrt"])["checksum"]
    assert collection["license"] == "CC-BY-4.0"
    related = [link["href"] for link in collection["links"] if link["rel"] == "related"]
    assert related == ["../a/collection.json", "../b/collection.json", "../c/collection.json"]
    assert [link["rel"] for link in collection["links"]][:2] == ["root", "parent"]
    assert collection["links"][0]["href"] == "../catalog.json"
    assert (
        collection["extent"]["spatial"]["bbox"][0][0]
        < collection["extent"]["spatial"]["bbox"][0][2]
    )
    # Documented, and linked from the root catalog like any layer.
    assert "incoming-vrt.vrt" in s3.objects["incoming-vrt/README.md"].decode()
    assert "incoming-vrt.vrt" in s3.objects["incoming-vrt/AGENTS.md"].decode()
    assert "incoming-vrt" in portolan.published_folders(s3)


@pytest.mark.django_db
def test_the_vrt_folder_is_in_the_folder_the_layers_share(batch, s3, scratch):
    convert(batch, s3, scratch, "a", folder="x/y/a", west=300000)
    convert(batch, s3, scratch, "b", folder="x/y/b", west=301000)
    convert(batch, s3, scratch, "c", folder="x/z/c", west=302000)

    state = bulk_vrt.publish(batch)

    assert state["folder"] == "x/incoming-vrt"
    vrt = s3.objects["x/incoming-vrt.vrt"].decode()
    assert "y/a/a.tif" in vrt and "z/c/c.tif" in vrt and ".." not in vrt
    collection = s3.json("x/incoming-vrt/collection.json")
    assert collection["links"][0]["href"] == "../../catalog.json"


@pytest.mark.django_db
def test_the_vrt_nests_in_the_batch_sub_catalog_the_layers_share(batch, s3, scratch):
    convert(batch, s3, scratch, "a", folder="x/a", west=300000)
    convert(batch, s3, scratch, "b", folder="x/b", west=301000)

    bulk_vrt.publish(batch)

    # The root links the batch's sub-catalog, not the VRT collection directly.
    root = s3.json("catalog.json")
    assert [link["href"] for link in root["links"] if link["rel"] == "child"] == [
        "./x/catalog.json"
    ]
    sub = s3.json("x/catalog.json")
    assert [link["href"] for link in sub["links"] if link["rel"] == "child"] == [
        "./incoming-vrt/collection.json"
    ]
    # The VRT's own parent is the batch's sub-catalog, not straight to the root.
    collection = s3.json("x/incoming-vrt/collection.json")
    assert collection["links"][1] == {
        "rel": "parent",
        "href": "../catalog.json",
        "type": "application/json",
    }


@pytest.mark.django_db
def test_rasters_that_arent_alike_are_left_out_with_why(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    convert(batch, s3, scratch, "odd", west=0, srs="EPSG:4326")

    state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert state["count"] == 2
    assert [item["name"] for item in state["leftOut"]] == ["Odd"]
    assert "EPSG:4326" in state["leftOut"][0]["reason"]
    assert "1 left out" in state["message"]
    vrt = s3.objects["incoming-vrt.vrt"].decode()
    assert "odd.tif" not in vrt
    links = s3.json("incoming-vrt/collection.json")["links"]
    related = [link["href"] for link in links if link["rel"] == "related"]
    assert related == ["../a/collection.json", "../b/collection.json"]


@pytest.mark.django_db
def test_rasters_with_different_nodata_still_share_a_vrt(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000, nodata=-9999)
    convert(batch, s3, scratch, "b", west=301000, nodata=1e20)

    state = bulk_vrt.publish(batch)

    assert (state["state"], state["count"], state["leftOut"]) == ("done", 2, [])
    vrt = s3.objects["incoming-vrt.vrt"].decode()
    assert "a/a.tif" in vrt and "b/b.tif" in vrt


@pytest.mark.django_db
def test_rasters_skipped_for_being_published_already_are_in_the_vrt(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000).delete()  # published by an earlier batch
    CngLiteBatch.objects.filter(pk=batch.pk).update(
        skipped=[
            {"key": "incoming/b.tif", "name": "b.tif", "kind": "cog", "target": "b", "reason": "x"},
            {"key": "incoming/c.tif", "name": "c.tif", "kind": "cog", "target": "c", "reason": "x"},
            {
                "key": "incoming/d.zip",
                "name": "d.zip",
                "kind": "pmtiles",
                "target": "d",
                "reason": "x",
            },
        ]
    )
    batch.refresh_from_db()

    state = bulk_vrt.publish(batch)

    assert (state["state"], state["count"]) == ("done", 2)  # c's COG isn't there; d isn't a raster
    assert "b/b.tif" in s3.objects["incoming-vrt.vrt"].decode()


@pytest.mark.django_db
def test_rasters_with_nothing_alike_say_why(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=0, srs="EPSG:4326")
    before = dict(s3.objects)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "skipped"
    assert "EPSG:" in state["message"] and "aren't alike" in state["message"]
    assert s3.objects == before


@pytest.mark.django_db
def test_fewer_than_two_rasters_make_no_vrt(batch, s3, scratch):
    convert(batch, s3, scratch, "a")
    before = dict(s3.objects)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "skipped"
    assert s3.objects == before


@pytest.mark.django_db
def test_other_rasters_than_this_batchs_cog_jobs_are_left_out(batch, s3, scratch, owner):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    failed = convert(batch, s3, scratch, "c", west=302000)
    failed.status = Status.FAILED
    failed.save()
    vector = convert(batch, s3, scratch, "d", west=303000)
    vector.kind = "pmtiles"
    vector.save()

    state = bulk_vrt.publish(batch)

    assert state["count"] == 2


@pytest.mark.django_db
def test_a_folder_holding_something_else_isnt_overwritten(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    s3.objects["incoming-vrt/notes.txt"] = b"someone's"

    state = bulk_vrt.publish(batch)

    assert state["state"] == "failed"
    assert "incoming-vrt" in state["message"]
    assert "incoming-vrt.vrt" not in s3.objects


@pytest.mark.django_db
def test_a_file_where_the_vrt_goes_isnt_overwritten(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    s3.objects["incoming-vrt.vrt"] = b"someone's"
    s3.content_types["incoming-vrt.vrt"] = "application/xml"

    state = bulk_vrt.publish(batch)

    assert state["state"] == "failed"
    assert s3.objects["incoming-vrt.vrt"] == b"someone's"
    assert "incoming-vrt/collection.json" not in s3.objects


@pytest.mark.django_db
def test_the_first_versions_vrt_inside_the_folder_goes_when_it_is_built_again(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    assert bulk_vrt.publish(batch)["state"] == "done"
    s3.put_object("incoming-vrt/incoming-vrt.vrt", b"<VRTDataset>../a/a.tif</VRTDataset>")

    assert bulk_vrt.publish(batch)["state"] == "done"

    assert "incoming-vrt/incoming-vrt.vrt" not in s3.objects


@pytest.mark.django_db
def test_building_it_again_replaces_its_own_vrt(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    assert bulk_vrt.publish(batch)["state"] == "done"
    convert(batch, s3, scratch, "c", west=302000)

    state = bulk_vrt.publish(batch)

    assert (state["state"], state["count"]) == ("done", 3)
    assert "c/c.tif" in s3.objects["incoming-vrt.vrt"].decode()
    links = [
        link["href"]
        for link in s3.json("catalog.json")["links"]
        if link["rel"] == "child" and "incoming-vrt" in link["href"]
    ]
    assert links == ["./incoming-vrt/collection.json"]  # linked once


@pytest.mark.django_db
def test_a_header_that_didnt_fit_is_read_again_with_more(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    reads = []
    objects = s3.objects

    def stream(key, byte_range=None):
        # What S3 does with a Range: only the first `limit` bytes.
        limit = int(byte_range.removeprefix("bytes=0-")) + 1
        reads.append((key, limit))
        return io.BytesIO(objects[key][:limit])

    s3.get_object_stream = stream
    with patch("apps.s3.bulk_vrt.HEADER_READS", (100, 16 << 20)):
        state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert ("a/a.tif", 100) in reads and ("a/a.tif", 16 << 20) in reads  # too small, then enough


@pytest.mark.django_db
def test_only_the_start_of_each_cog_is_asked_for(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    ranges = []
    real = s3.get_object_stream

    def stream(key, byte_range=None):
        ranges.append(byte_range)
        return real(key, byte_range)

    s3.get_object_stream = stream
    bulk_vrt.publish(batch)

    assert ranges == ["bytes=0-1048575"] * 2  # a small COG's whole header is in the first read


@pytest.mark.parametrize("name", ["", "   "])
def test_the_vrt_needs_a_name(name):
    with pytest.raises(ValueError, match="Name the VRT"):
        bulk_vrt.vrt_id(name)


def test_the_vrt_name_becomes_a_folder_id():
    assert bulk_vrt.vrt_id("My Rasters / 2026") == "my-rasters-2026"


# -- in the scheduler ------------------------------------------------------------------


@pytest.mark.django_db
def test_the_vrt_is_built_when_the_last_layer_is_done(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)

    assert bulk.step_batch(batch.pk) is False

    batch.refresh_from_db()
    assert batch.status == "completed"
    assert batch.vrt["state"] == "done"
    assert batch.to_dict()["vrt"]["key"] == "incoming-vrt.vrt"


@pytest.mark.django_db
def test_it_waits_for_the_layers_still_running(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    running = convert(batch, s3, scratch, "b", west=301000)
    running.status = Status.POLLING
    running.save()

    assert bulk.step_batch(batch.pk) is True

    batch.refresh_from_db()
    assert batch.vrt == {"state": "pending"}
    assert "incoming-vrt.vrt" not in s3.objects


@pytest.mark.django_db
def test_a_cancelled_batch_makes_no_vrt(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    CngLiteBatch.objects.filter(pk=batch.pk).update(status=CngLiteBatch.Status.CANCELLING)

    bulk.step_batch(batch.pk)

    batch.refresh_from_db()
    assert batch.status == "cancelled"
    assert batch.vrt == {"state": "pending"}
    assert "incoming-vrt.vrt" not in s3.objects


@pytest.mark.django_db
def test_a_vrt_that_cant_be_built_doesnt_fail_the_batch(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)

    with patch("apps.s3.bulk_vrt.build_vrt", side_effect=ValueError("gdalbuildvrt failed: boom")):
        bulk.step_batch(batch.pk)

    batch.refresh_from_db()
    assert batch.status == "completed"
    assert batch.vrt["state"] == "failed"
    assert "boom" in batch.vrt["message"]


@pytest.mark.django_db
def test_the_vrt_is_built_once(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    CngLiteBatch.objects.filter(pk=batch.pk).update(vrt={"state": "building"})

    with patch("apps.s3.bulk_vrt.publish") as publish:
        bulk.step_batch(batch.pk)

    publish.assert_not_called()  # someone else is building it


@pytest.mark.django_db
def test_a_restart_builds_an_interrupted_vrt_again(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    CngLiteBatch.objects.filter(pk=batch.pk).update(vrt={"state": "building"})

    assert bulk.resume_batches() == 1

    batch.refresh_from_db()
    assert (batch.status, batch.vrt["state"]) == ("completed", "done")


@pytest.mark.django_db
def test_retrying_builds_the_vrt_again(batch, s3, scratch):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    failed = convert(batch, s3, scratch, "c", west=302000)
    failed.status = Status.FAILED
    failed.save()
    bulk.step_batch(batch.pk)
    batch.refresh_from_db()
    assert (batch.status, batch.vrt["count"]) == ("partial", 2)

    with patch("apps.s3.background.threading", SimpleNamespace(Thread=Mock())):
        bulk.retry_failed(batch)

    batch.refresh_from_db()
    assert batch.vrt == {"state": "pending"}


@pytest.mark.django_db
def test_a_batch_without_a_vrt_has_none(owner, connection):
    batch = CngLiteBatch.objects.create(owner=owner, connection=connection, source_prefix="x/")

    assert batch.to_dict()["vrt"] is None


# -- one raster dataset instead of one collection per tile (apps.s3.bulk_vrt.publish_raster_dataset) --

DATASET_FOLDER = "incoming/scenario"


@pytest.fixture
def tile_batch(owner, connection):
    return CngLiteBatch.objects.create(
        owner=owner,
        connection=connection,
        source_prefix="incoming/",
        destination_prefix=f"{DATASET_FOLDER}/",
        license="CC-BY-4.0",
        raster_dataset={"state": "pending"},
    )


def convert_tile(batch, s3, scratch, name, dataset_folder=DATASET_FOLDER, **cog):
    """Publish `name` as a raster dataset tile would: its own files, and its own STAC item -
    nested one level under `dataset_folder`, no collection of its own (contrast `convert`).
    """
    folder = f"{dataset_folder}/{name}"
    job = convert(batch, s3, scratch, name, folder=folder, **cog)
    tile = {
        "id": name,
        "title": portolan.prettify(name),
        "datetime": job.created_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bbox": [1.0, 2.0, 3.0, 4.0],
        "data": {
            "filename": f"{name}.tif",
            "file": portolan.file_of(s3.objects[f"{folder}/{name}.tif"]),
        },
    }
    item = portolan_mosaic.build_item_json(folder=dataset_folder, tile=tile)
    s3.put_object(
        f"{folder}/{name}.json",
        portolan_mosaic.dumps(item),
        content_type=portolan_mosaic.ITEM_MEDIA_TYPE,
    )
    return job


@pytest.mark.django_db
def test_the_dataset_covers_every_tile_with_one_item_each(tile_batch, s3, scratch):
    for index, name in enumerate(["a", "b", "c"]):
        convert_tile(tile_batch, s3, scratch, name, west=300000 + index * 1000)

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert state["state"] == "done", state.get("message")
    assert (state["folder"], state["key"], state["count"]) == (
        DATASET_FOLDER,
        f"{DATASET_FOLDER}/collection.json",
        3,
    )
    collection = s3.json(f"{DATASET_FOLDER}/collection.json")
    items = [link["href"] for link in collection["links"] if link["rel"] == "item"]
    assert items == ["./a/a.json", "./b/b.json", "./c/c.json"]
    # No per-tile collection of its own: each tile only has its item and its files.
    for name in ("a", "b", "c"):
        assert f"{DATASET_FOLDER}/{name}/collection.json" not in s3.objects
    assert (
        collection["assets"]["mosaic-vrt"]["href"] == f"./{DATASET_FOLDER.rsplit('/', 1)[-1]}.vrt"
    )
    assert collection["assets"]["style-default"]["href"] == "./styles/default.json"
    assert "visual" not in collection["assets"]  # no pixels are merged
    assert collection["assets"]["items"]["href"] == "./items.parquet"
    # No pixels are merged, so the first tile's own thumbnail stands in for the dataset's.
    assert collection["assets"]["thumbnail"]["href"] == "./thumbnail.png"
    assert (
        s3.objects[f"{DATASET_FOLDER}/thumbnail.png"]
        == s3.objects[f"{DATASET_FOLDER}/a/thumbnail.png"]
    )
    style = s3.json(f"{DATASET_FOLDER}/styles/default.json")
    assert "a/a.tif" in json.dumps(style)  # the first tile is the style's representative
    assert f"{DATASET_FOLDER}/items.parquet" in s3.objects
    vrt = s3.objects[f"{DATASET_FOLDER}/{DATASET_FOLDER.rsplit('/', 1)[-1]}.vrt"].decode()
    assert all(f"{name}/{name}.tif" in vrt for name in ("a", "b", "c"))


@pytest.mark.django_db
def test_a_failed_tile_is_excluded_not_fatal(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)
    failed = convert_tile(tile_batch, s3, scratch, "c", west=302000)
    failed.status = Status.FAILED
    failed.save()

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert (state["state"], state["count"]) == ("done", 2)
    links = [
        link["href"]
        for link in s3.json(f"{DATASET_FOLDER}/collection.json")["links"]
        if link["rel"] == "item"
    ]
    assert links == ["./a/a.json", "./b/b.json"]


@pytest.mark.django_db
def test_nothing_converted_fails_the_dataset(tile_batch, s3):
    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert state["state"] == "failed"


@pytest.mark.django_db
def test_one_tile_still_makes_a_one_item_dataset(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert (state["state"], state["count"]) == ("done", 1)


@pytest.mark.django_db
def test_a_dataset_folder_holding_something_else_isnt_overwritten(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)
    s3.put_object(
        f"{DATASET_FOLDER}/collection.json", json.dumps({"links": []}), "application/json"
    )

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert state["state"] == "failed"
    assert f"{DATASET_FOLDER}/items.parquet" not in s3.objects


@pytest.mark.django_db
def test_building_the_dataset_again_replaces_it(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)
    assert bulk_vrt.publish_raster_dataset(tile_batch)["state"] == "done"
    convert_tile(tile_batch, s3, scratch, "c", west=302000)

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert (state["state"], state["count"]) == ("done", 3)


def next_page_batch(batch):
    return CngLiteBatch.objects.create(
        owner=batch.owner,
        connection=batch.connection,
        source_prefix=batch.source_prefix,
        destination_prefix=batch.destination_prefix,
        license=batch.license,
        raster_dataset={"state": "pending"},
    )


def item_links(s3):
    collection = s3.json(f"{DATASET_FOLDER}/collection.json")
    return [link["href"] for link in collection["links"] if link["rel"] == "item"]


@pytest.mark.django_db
def test_a_later_batch_grows_the_dataset_instead_of_replacing_it(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)
    assert bulk_vrt.publish_raster_dataset(tile_batch)["state"] == "done"
    second = next_page_batch(tile_batch)
    convert_tile(second, s3, scratch, "c", west=302000)

    state = bulk_vrt.publish_raster_dataset(second)

    assert (state["state"], state["count"]) == ("done", 3)
    assert item_links(s3) == ["./a/a.json", "./b/b.json", "./c/c.json"]
    vrt = s3.objects[f"{DATASET_FOLDER}/{DATASET_FOLDER.rsplit('/', 1)[-1]}.vrt"].decode()
    assert all(f"{name}/{name}.tif" in vrt for name in ("a", "b", "c"))


@pytest.mark.django_db
def test_a_tile_converted_again_by_a_later_batch_stays_one_tile(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)
    assert bulk_vrt.publish_raster_dataset(tile_batch)["state"] == "done"
    second = next_page_batch(tile_batch)
    convert_tile(second, s3, scratch, "b", west=301000)

    state = bulk_vrt.publish_raster_dataset(second)

    assert (state["state"], state["count"]) == ("done", 2)
    assert item_links(s3) == ["./a/a.json", "./b/b.json"]


# -- a large VRT's low-resolution overview (apps.s3.bulk_vrt.publish_overview) --


@pytest.fixture
def overviews(settings, s3, tmp_path):
    """Overviews from two rasters on, at most 64 pixels; the tiles read from local copies.

    Building one reads the tiles through presigned /vsicurl/ URLs: here, each
    is the FakeS3 object written to a local file instead.
    """
    settings.RASTER_OVERVIEW_MIN_TILES = 2
    settings.RASTER_OVERVIEW_MAX_SIZE = 64
    remote = tmp_path / "remote"

    def source_path(_s3_client, key, _expiry=None):
        path = remote / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(s3.objects[key])
        return str(path)

    with patch("apps.s3.bulk_vrt._source_path", side_effect=source_path) as patched:
        yield patched


def open_from_bucket(s3, vrt_key, tmp_path):
    """`gdalinfo -json` of `vrt_key`, opened as the bucket lays it out (relative paths and all)."""
    bucket = tmp_path / "bucket"
    for key, body in s3.objects.items():
        path = bucket / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    result = subprocess.run(
        ["gdalinfo", "-json", str(bucket / vrt_key)], capture_output=True, text=True, check=True
    )
    return json.loads(result.stdout)


@pytest.mark.django_db
def test_a_large_vrt_links_a_low_resolution_overview(batch, s3, scratch, overviews, tmp_path):
    for index, name in enumerate(["a", "b", "c"]):
        convert(batch, s3, scratch, name, west=300000 + index * 1000)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "done", state.get("message")
    assert state["overview"] == "incoming-vrt_overview.tif"
    assert "overview" in state["message"]
    # Every tile read remotely, by its key in the bucket.
    assert sorted(call.args[1] for call in overviews.call_args_list) == [
        "a/a.tif",
        "b/b.tif",
        "c/c.tif",
    ]
    vrt = s3.objects["incoming-vrt.vrt"].decode()
    assert '<SourceFilename relativeToVRT="1">incoming-vrt_overview.tif</SourceFilename>' in vrt
    assert "/vsicurl/" not in vrt and str(tmp_path) not in vrt  # the remote copy isn't published
    # GDAL sees it as the VRT's overview: 300 x 100 scaled down by 5, to at most 64.
    info = open_from_bucket(s3, "incoming-vrt.vrt", tmp_path)
    assert info["size"] == [300, 100]
    assert info["bands"][0]["overviews"] == [{"size": [60, 20]}]

    collection = s3.json("incoming-vrt/collection.json")
    asset = collection["assets"]["overview"]
    assert (asset["href"], asset["roles"]) == ("../incoming-vrt_overview.tif", ["overview"])
    assert asset["type"] == portolan.COG_MEDIA_TYPE
    overview = s3.objects["incoming-vrt_overview.tif"]
    assert asset["file:checksum"] == portolan.file_of(overview)["checksum"]
    # The VRT's checksum is the one linking the overview.
    assert (
        collection["assets"]["vrt"]["file:checksum"]
        == portolan.file_of(s3.objects["incoming-vrt.vrt"])["checksum"]
    )
    readme = s3.objects["incoming-vrt/README.md"].decode()
    assert "[`incoming-vrt_overview.tif`](../incoming-vrt_overview.tif)" in readme
    assert "../incoming-vrt_overview.tif" in s3.objects["incoming-vrt/AGENTS.md"].decode()


@pytest.mark.django_db
def test_a_large_dataset_links_a_low_resolution_overview(
    tile_batch, s3, scratch, overviews, tmp_path
):
    for index, name in enumerate(["a", "b", "c"]):
        convert_tile(tile_batch, s3, scratch, name, west=300000 + index * 1000)

    state = bulk_vrt.publish_raster_dataset(tile_batch)

    assert state["state"] == "done", state.get("message")
    assert state["overview"] == f"{DATASET_FOLDER}/scenario_overview.tif"
    info = open_from_bucket(s3, f"{DATASET_FOLDER}/scenario.vrt", tmp_path)
    assert info["bands"][0]["overviews"] == [{"size": [60, 20]}]
    collection = s3.json(f"{DATASET_FOLDER}/collection.json")
    assert collection["assets"]["overview"]["href"] == "./scenario_overview.tif"
    assert "visual" not in collection["assets"]  # still not a web rendering
    readme = s3.objects[f"{DATASET_FOLDER}/README.md"].decode()
    assert "[`scenario_overview.tif`](./scenario_overview.tif)" in readme
    assert "./scenario_overview.tif" in s3.objects[f"{DATASET_FOLDER}/AGENTS.md"].decode()


@pytest.mark.django_db
def test_fewer_rasters_than_the_minimum_get_no_overview(batch, s3, scratch, overviews, settings):
    settings.RASTER_OVERVIEW_MIN_TILES = 4
    for index, name in enumerate(["a", "b", "c"]):
        convert(batch, s3, scratch, name, west=300000 + index * 1000)

    state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert "overview" not in state
    assert "incoming-vrt_overview.tif" not in s3.objects
    assert "<Overview>" not in s3.objects["incoming-vrt.vrt"].decode()
    assert "overview" not in s3.json("incoming-vrt/collection.json")["assets"]
    overviews.assert_not_called()


@pytest.mark.django_db
def test_a_vrt_no_larger_than_the_overview_gets_none(batch, s3, scratch, overviews, settings):
    settings.RASTER_OVERVIEW_MAX_SIZE = 300  # the VRT, 200 x 100, is smaller already

    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)
    state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert "incoming-vrt_overview.tif" not in s3.objects
    overviews.assert_not_called()


@pytest.mark.django_db
def test_tiles_without_their_own_overviews_dont_get_read_whole(batch, s3, scratch, overviews):
    for index, name in enumerate(["a", "b", "c"]):
        convert(batch, s3, scratch, name, west=300000 + index * 1000)

    # These 100 x 100 COGs have no internal overviews: 30,000 pixels to read in all.
    with patch("apps.s3.bulk_vrt.OVERVIEW_READ_MAX_PIXELS", 29_999):
        state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert "incoming-vrt_overview.tif" not in s3.objects
    assert "<Overview>" not in s3.objects["incoming-vrt.vrt"].decode()


@pytest.mark.django_db
def test_an_overview_that_fails_leaves_the_vrt_without_one(batch, s3, scratch, overviews):
    convert(batch, s3, scratch, "a", west=300000)
    convert(batch, s3, scratch, "b", west=301000)

    with patch("apps.s3.bulk_vrt.build_overview", side_effect=ValueError("boom")):
        state = bulk_vrt.publish(batch)

    assert state["state"] == "done"
    assert "overview" not in state
    assert "<Overview>" not in s3.objects["incoming-vrt.vrt"].decode()
    assert "overview" not in s3.json("incoming-vrt/collection.json")["assets"]


def test_a_failed_overview_never_reports_a_presigned_signature(settings, tmp_path):
    settings.RASTER_OVERVIEW_MAX_SIZE = 64
    vrt = (
        b'<VRTDataset rasterXSize="300" rasterYSize="100"><VRTRasterBand band="1">'
        b'<SimpleSource><SourceFilename relativeToVRT="1">a/a.tif</SourceFilename>'
        b"</SimpleSource></VRTRasterBand></VRTDataset>"
    )
    client = Mock()
    client.generate_presigned_url.return_value = "https://h/a/a.tif?X-Amz-Signature=secret"
    failed = Mock(returncode=1, stderr="ERROR 1: /vsicurl/https://h/a/a.tif?X-Amz-Signature=secret")

    with (
        patch("apps.s3.bulk_vrt.subprocess.run", return_value=failed) as run,
        pytest.raises(ValueError) as error,
    ):
        bulk_vrt.build_overview(
            client, vrt, "x/v.vrt", [{"size": [300, 100], "bands": [{}]}], tmp_path
        )

    assert "secret" not in str(error.value)
    assert "https://h/a/a.tif" in str(error.value)
    command = run.call_args.args[0]
    assert command[command.index("-outsize") + 1 :][:2] == ["60", "20"]
    remote = (tmp_path / "remote.vrt").read_text()
    assert "/vsicurl/https://h/a/a.tif?X-Amz-Signature=secret" in remote
    client.generate_presigned_url.assert_called_once()
    assert client.generate_presigned_url.call_args.args[0] == "x/a/a.tif"


def test_the_overview_is_linked_from_every_band():
    vrt = (
        b'<VRTDataset rasterXSize="2" rasterYSize="2">'
        b'<VRTRasterBand band="1"/><VRTRasterBand band="2"/></VRTDataset>'
    )

    linked = bulk_vrt.link_overview(vrt, "v_overview.tif").decode()

    assert linked.count('<SourceFilename relativeToVRT="1">v_overview.tif</SourceFilename>') == 2
    assert "<SourceBand>1</SourceBand>" in linked and "<SourceBand>2</SourceBand>" in linked


@pytest.mark.parametrize(
    ("levels", "factor", "pixels"),
    [
        ([], 8, 1000 * 1000),  # no overviews: read whole
        ([[500, 500], [250, 250], [125, 125]], 8, 125 * 125),
        ([[500, 500], [250, 250], [125, 125]], 5, 250 * 250),  # 125 is less than 1/5th
    ],
)
def test_the_overview_reads_each_tiles_smallest_level_large_enough(levels, factor, pixels):
    header = {"size": [1000, 1000], "bands": [{"overviews": [{"size": s} for s in levels]}]}

    assert bulk_vrt._pixels_read(header, factor) == pixels


# -- opening the VRT from the bucket, documented in README/AGENTS.md --


@pytest.mark.django_db
def test_the_vrt_docs_say_how_to_open_it_from_a_private_bucket(batch, s3, scratch):
    for index, name in enumerate(["a", "b", "c"]):
        convert(batch, s3, scratch, name, west=300000 + index * 1000)

    bulk_vrt.publish(batch)

    readme = s3.objects["incoming-vrt/README.md"].decode()
    assert "/vsis3/<bucket>/<path to the folder above this one>/incoming-vrt.vrt" in readme
    assert "presigned" in readme
    assert "GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR" in readme
    assert "GDAL_MAX_DATASET_POOL_SIZE=103" in readme  # three rasters, and room to spare
    assert "AWS_S3_ENDPOINT" in readme
    assert "gdalinfo /vsicurl/" not in readme
    agents = s3.objects["incoming-vrt/AGENTS.md"].decode()
    assert "/vsis3/<bucket>/<path to the folder above this one>/incoming-vrt.vrt" in agents
    assert "GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR" in agents


@pytest.mark.django_db
def test_the_dataset_docs_say_how_to_open_it_from_a_private_bucket(tile_batch, s3, scratch):
    convert_tile(tile_batch, s3, scratch, "a", west=300000)
    convert_tile(tile_batch, s3, scratch, "b", west=301000)

    bulk_vrt.publish_raster_dataset(tile_batch)

    readme = s3.objects[f"{DATASET_FOLDER}/README.md"].decode()
    assert "/vsis3/<bucket>/<path to this folder>/scenario.vrt" in readme
    assert "GDAL_DISABLE_READDIR_ON_OPEN=EMPTY_DIR" in readme
    assert "gdalinfo /vsicurl/" not in readme
    agents = s3.objects[f"{DATASET_FOLDER}/AGENTS.md"].decode()
    assert "/vsis3/<bucket>/<path to this folder>/scenario.vrt" in agents
