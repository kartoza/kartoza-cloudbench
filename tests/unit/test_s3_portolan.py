"""Portolan collection generation for converted layers."""

import hashlib
import json
import threading
import time
from unittest.mock import Mock, patch

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework.test import APIClient

from apps.s3 import portolan
from apps.s3.cng_lite import host_contact_email, host_name
from apps.s3.models import S3Connection
from apps.s3.portolan import fcntl
from tests.unit.fake_s3 import FakeS3

TABLE_INFO = {
    "columns": [{"name": "name", "type": "string"}, {"name": "geometry", "type": "binary"}],
    "rowCount": 177,
}
VECTOR_ASSETS = [
    {"filename": "roads.parquet", "role": "data", "media_type": portolan.PARQUET_MEDIA_TYPE},
    {"filename": "roads.pmtiles", "role": "visual", "media_type": portolan.PMTILES_MEDIA_TYPE},
]


def collection_for(
    data_assets,
    kind="pmtiles",
    table_info=None,
    host=None,
    license_id="CC-BY-4.0",
    license_url="",
    bbox=(1, 2, 3, 4),
):
    return portolan.build_collection_json(
        layer_id="roads",
        title="Roads",
        description="Roads, uploaded via CloudBench.",
        license_id=license_id,
        provider_name="admin",
        kind=kind,
        data_assets=data_assets,
        bbox=list(bbox),
        root_relative_path="../catalog.json",
        pmtiles_layers=["default"] if kind == "pmtiles" else None,
        table_info=table_info,
        host=host,
        license_url=license_url,
    )


def test_vector_layer_publishes_geoparquet_as_data_and_pmtiles_as_link():
    collection = collection_for(VECTOR_ASSETS, table_info=TABLE_INFO)

    assert collection["assets"]["data"] == {
        "href": "./roads.parquet",
        "type": "application/vnd.apache.parquet",
        "title": "Roads (GeoParquet)",
        "roles": ["data"],
    }
    # Portolan registers PMTiles through the rel=pmtiles link, not as an asset.
    assert "visual" not in collection["assets"]
    pmtiles_link = next(link for link in collection["links"] if link["rel"] == "pmtiles")
    assert pmtiles_link["href"] == "./roads.pmtiles"
    assert pmtiles_link["pmtiles:layers"] == ["default"]

    assert portolan.TABLE_SCHEMA in collection["stac_extensions"]
    assert collection["table:columns"] == TABLE_INFO["columns"]
    assert collection["table:row_count"] == 177


def test_vector_layer_without_geoparquet_keeps_pmtiles_asset():
    """Conversions from a cng-lite build that predates GeoParquet output."""
    collection = collection_for([{"filename": "roads.pmtiles", "role": "visual"}])

    assert collection["assets"]["visual"]["href"] == "./roads.pmtiles"
    assert collection["assets"]["visual"]["type"] == "application/vnd.pmtiles"
    assert portolan.TABLE_SCHEMA not in collection["stac_extensions"]
    assert "table:columns" not in collection


def test_cog_layer_assets_are_unchanged():
    collection = collection_for(
        [
            {"filename": "dem.tif", "role": "data"},
            {"filename": "dem_3857.tif", "role": "visual"},
        ],
        kind="cog",
    )

    assert set(collection["assets"]) == {"data", "visual", "style-default"}
    assert collection["assets"]["data"]["type"] == portolan.COG_MEDIA_TYPE
    assert not any(link["rel"] == "pmtiles" for link in collection["links"])


def test_host_provider_defaults_to_endpoint_hostname():
    assert portolan.host_provider("https://minio.example.org/data") == {
        "name": "minio.example.org",
        "roles": ["host"],
        "url": "https://minio.example.org/data",
    }


def test_host_provider_takes_configured_name_and_contact_email():
    assert portolan.host_provider(
        "https://minio.example.org/data", name="Kartoza", email="info@kartoza.com"
    ) == {
        "name": "Kartoza",
        "roles": ["host"],
        "url": "https://minio.example.org/data",
        "email": "info@kartoza.com",
    }


def test_collection_is_produced_and_hosted_by_one_organisation():
    host = portolan.host_provider("https://minio.example.org/data", name="Kartoza")
    collection = collection_for(VECTOR_ASSETS, host=host)

    # The host is the producer too - so Portolan reads the data as official,
    # not a mirror needing a link to its source - and the uploader processed
    # it. The host comes last, as Portolan requires.
    assert collection["providers"] == [
        {"name": "admin", "roles": ["processor"]},
        {**host, "roles": ["producer", "host"]},
    ]
    assert [p["name"] for p in collection["providers"] if "host" in p["roles"]] == ["Kartoza"]


def test_agents_md_points_queries_at_geoparquet():
    agents = portolan.build_agents_md(
        title="Roads", layer_id="roads", kind="pmtiles", data_assets=VECTOR_ASSETS
    )

    assert "`./roads.parquet` (application/vnd.apache.parquet, data)" in agents
    assert "read_parquet('roads.parquet')" in agents


def test_readme_describes_both_formats():
    readme = portolan.build_readme(
        title="Roads",
        license_id="CC-BY-4.0",
        source_name="roads.zip",
        kind="pmtiles",
        layer_names=["default"],
        table_info=TABLE_INFO,
    )

    assert "GeoParquet" in readme
    assert "Features: 177" in readme
    assert "PMTiles" in readme


@pytest.mark.django_db
@pytest.mark.parametrize(
    "connection_email, default_email, expected",
    [
        ("data@example.org", "info@kartoza.com", "data@example.org"),
        ("", "info@kartoza.com", "info@kartoza.com"),
        ("", "", ""),
    ],
)
def test_host_contact_email_prefers_connection_then_setting(
    settings, django_user_model, connection_email, default_email, expected
):
    settings.PORTOLAN_HOST_EMAIL = default_email
    connection = S3Connection.objects.create(
        owner=django_user_model.objects.create(username="owner"),
        name="MinIO",
        endpoint="minio:9000",
        bucket="data",
        contact_email=connection_email,
    )

    assert host_contact_email(str(connection.id)) == expected


@pytest.mark.django_db
@pytest.mark.parametrize("connection_id", ["not-a-uuid", "11111111-1111-1111-1111-111111111111"])
def test_host_contact_email_falls_back_for_unknown_connections(settings, connection_id):
    settings.PORTOLAN_HOST_EMAIL = "info@kartoza.com"
    assert host_contact_email(connection_id) == "info@kartoza.com"


@pytest.mark.django_db
def test_organisation_name_is_the_host_and_takes_no_server_email(settings, django_user_model):
    settings.PORTOLAN_HOST_NAME = "Kartoza"
    settings.PORTOLAN_HOST_EMAIL = "info@kartoza.com"
    connection = S3Connection.objects.create(
        owner=django_user_model.objects.create(username="owner"),
        name="MinIO",
        endpoint="minio:9000",
        bucket="data",
        organisation_name="Example Org",
    )

    assert host_name(str(connection.id)) == "Example Org"
    assert host_contact_email(str(connection.id)) == ""
    assert host_name("not-a-uuid") == "Kartoza"


def license_links(collection):
    return [link for link in collection["links"] if link["rel"] == "license"]


def test_other_license_links_to_its_url():
    collection = collection_for(
        VECTOR_ASSETS, license_id="other", license_url="https://example.org/terms"
    )
    assert collection["license"] == "other"
    assert license_links(collection) == [
        {
            "rel": "license",
            "href": "https://example.org/terms",
            "type": "text/html",
            "title": "License",
        }
    ]


def test_other_license_without_url_links_to_generated_license_file():
    collection = collection_for(VECTOR_ASSETS, license_id="other")
    assert license_links(collection) == [
        {
            "rel": "license",
            "href": "./LICENSE.md",
            "type": "text/markdown",
            "title": "License (not specified)",
        }
    ]


def test_spdx_license_needs_no_license_link():
    assert license_links(collection_for(VECTOR_ASSETS, license_id="CC-BY-4.0")) == []


@pytest.mark.parametrize(
    "license_id, expected",
    [("proprietary", "other"), ("", "other"), (None, "other"), (" CC0-1.0 ", "CC0-1.0")],
)
def test_normalize_license(license_id, expected):
    assert portolan.normalize_license(license_id) == expected


def test_proprietary_is_not_offered():
    assert "proprietary" not in {choice["id"] for choice in portolan.LICENSE_CHOICES}


def finalize(s3_client, license_id, license_url=""):
    portolan.finalize_layer(
        s3_client,
        folder="roads",
        layer_id="roads",
        title="Roads",
        kind="pmtiles",
        data_assets=VECTOR_ASSETS,
        license_id=license_id,
        provider_name="admin",
        source_name="roads.zip",
        info={"bbox": [1, 2, 3, 4], "layers": ["default"]},
        license_url=license_url,
    )
    return {call.kwargs["key"]: call.kwargs["body"] for call in s3_client.put_object.call_args_list}


def publish_target():
    s3_client = Mock(bucket_url="http://minio:9000/bucket")
    s3_client.get_object.side_effect = Exception("no catalog.json yet")
    return s3_client


def test_finalize_writes_license_file_when_terms_are_unknown():
    s3_client = publish_target()
    written = finalize(s3_client, "proprietary")  # legacy value: published as "other"

    assert b"was not specified" in written["roads/LICENSE.md"]
    assert b"not specified" in written["roads/README.md"]
    collection = json.loads(written["roads/collection.json"])
    assert collection["license"] == "other"
    assert license_links(collection)[0]["href"] == "./LICENSE.md"
    s3_client.delete_object.assert_not_called()


@pytest.mark.parametrize(
    "license_id, license_url",
    [("other", "https://example.org/terms"), ("CC-BY-4.0", "https://ignored.example.org")],
)
def test_finalize_removes_stale_license_file_once_terms_are_known(license_id, license_url):
    s3_client = publish_target()
    written = finalize(s3_client, license_id, license_url)

    assert "roads/LICENSE.md" not in written
    s3_client.delete_object.assert_called_once_with("roads/LICENSE.md")
    collection = json.loads(written["roads/collection.json"])
    expected = [license_url] if license_id == "other" else []
    assert [link["href"] for link in license_links(collection)] == expected


class FakeBucket:
    """Just enough of S3Client for the root catalog functions: an in-memory bucket."""

    bucket_url = "http://minio:9000/bucket"

    def __init__(self):
        self.objects = {}

    def get_object(self, key):
        return self.objects[key]

    def put_object(self, key, body, content_type):
        self.objects[key] = body

    def delete_object(self, key):
        self.objects.pop(key, None)

    def json(self, key):
        return json.loads(self.objects[key])


def test_publishing_writes_root_readme_and_agents_listing_every_layer():
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")
    portolan.ensure_root_catalog(bucket, folder="imports/rivers", title="Rivers")

    catalog = json.loads(bucket.objects["catalog.json"])
    doc_links = {link["rel"]: link["href"] for link in catalog["links"]}
    assert doc_links["describedby"] == "./README.md"
    assert doc_links["agents"] == "./AGENTS.md"

    readme = bucket.objects["README.md"].decode()
    assert (
        "| [Roads](./roads/README.md) | `roads/` | [collection.json](./roads/collection.json) |"
        in readme
    )
    assert "[Rivers](./imports/rivers/README.md)" in readme
    agents = bucket.objects["AGENTS.md"].decode()
    assert "- `Roads`: `./roads/collection.json` (notes: `./roads/AGENTS.md`)" in agents
    assert "`./imports/rivers/collection.json`" in agents


def test_adding_a_child_holds_the_catalog_lock_for_the_whole_read_modify_write():
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")
    done = []

    def add_rivers():
        portolan.ensure_root_catalog(bucket, folder="rivers", title="Rivers")
        done.append("rivers")

    with portolan._CATALOG_LOCK:
        thread = threading.Thread(target=add_rivers)
        thread.start()
        thread.join(timeout=0.2)
        # Still blocked: a reader/writer waits for the lock, not just skips ahead.
        assert done == []
    thread.join(timeout=2)
    assert done == ["rivers"]


def test_two_layers_finishing_together_dont_drop_each_others_catalog_link():
    # Without the lock, two threads can both read catalog.json before either
    # writes it back - whichever writes last silently loses the other's link.
    # A short sleep between the read and the write (where the real race
    # window is) makes that interleaving happen every time, not just
    # sometimes - so this fails reliably without the fix, not flakily.
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="existing", title="Existing")
    original_load_json = portolan._load_json

    def slow_load_json(client, key):
        result = original_load_json(client, key)
        time.sleep(0.05)
        return result

    with patch.object(portolan, "_load_json", side_effect=slow_load_json):
        threads = [
            threading.Thread(target=portolan.ensure_root_catalog, args=(bucket,), kwargs=kwargs)
            for kwargs in (
                {"folder": "a", "title": "A"},
                {"folder": "b", "title": "B"},
            )
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)

    root = bucket.json("catalog.json")
    hrefs = {link["href"] for link in root["links"] if link["rel"] == "child"}
    assert hrefs == {
        "./existing/collection.json",
        "./a/collection.json",
        "./b/collection.json",
    }


def held_elsewhere(path):
    """Hold the catalog's flock on `path` as another process would: its own open file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+b")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


@pytest.mark.skipif(fcntl is None, reason="no flock on this platform")
def test_a_catalog_update_waits_for_another_process_holding_the_lock(settings, tmp_path):
    # A layer published by another gunicorn worker (its callback landed there).
    settings.CLOUDBENCH_CACHE_DIR = str(tmp_path)
    bucket = FakeBucket()
    other_process = held_elsewhere(portolan.catalog_lock_path())
    done = []

    def add_rivers():
        portolan.ensure_root_catalog(bucket, folder="rivers", title="Rivers")
        done.append("rivers")

    thread = threading.Thread(target=add_rivers)
    thread.start()
    thread.join(timeout=0.2)
    assert done == []  # waiting for the other process, not writing over it
    other_process.close()
    thread.join(timeout=2)
    assert done == ["rivers"]


@pytest.mark.skipif(fcntl is None, reason="no flock on this platform")
def test_the_catalog_lock_is_reentrant_and_released_by_the_outermost_hold(settings, tmp_path):
    settings.CLOUDBENCH_CACHE_DIR = str(tmp_path)
    path = portolan.catalog_lock_path()

    def free():
        with path.open("a+b") as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            return True

    with portolan._CATALOG_LOCK:
        with portolan._CATALOG_LOCK:  # e.g. _prune_catalog recursing
            assert not free()
        assert not free()  # the inner hold's end doesn't let go of the file
    assert free()


def test_the_catalog_lock_carries_on_per_process_without_its_file(settings, tmp_path):
    blocker = tmp_path / "not-a-folder"
    blocker.write_text("")
    settings.CLOUDBENCH_CACHE_DIR = str(blocker)  # locks/ can't be made under a file
    bucket = FakeBucket()

    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")

    assert bucket.json("catalog.json")["links"]


def test_republishing_a_layer_does_not_duplicate_links():
    bucket = FakeBucket()
    for _ in range(2):
        portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")

    catalog = json.loads(bucket.objects["catalog.json"])
    rels = [link["rel"] for link in catalog["links"]]
    assert rels.count("child") == 1
    assert rels.count("describedby") == 1
    assert rels.count("agents") == 1
    assert bucket.objects["README.md"].decode().count("./roads/README.md") == 1


def test_deleting_layers_regenerates_root_docs():
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")
    portolan.ensure_root_catalog(bucket, folder="rivers", title="Rivers")

    portolan.prune_root_catalog(bucket, "roads/")
    assert "Roads" not in bucket.objects["README.md"].decode()
    assert "Rivers" in bucket.objects["AGENTS.md"].decode()

    portolan.prune_root_catalog(bucket, "rivers/")
    assert "No layers are published yet." in bucket.objects["README.md"].decode()
    assert "(none published yet)" in bucket.objects["AGENTS.md"].decode()


def test_catalogs_from_before_root_docs_gain_them_on_next_change():
    bucket = FakeBucket()
    bucket.objects["catalog.json"] = json.dumps(
        {
            "type": "Catalog",
            "id": "catalog",
            "title": "CloudBench Catalog",
            "links": [
                {"rel": "root", "href": "./catalog.json"},
                {"rel": "child", "href": "./old/collection.json", "title": "Old"},
            ],
        }
    ).encode()

    portolan.ensure_root_catalog(bucket, folder="new", title="New")

    readme = bucket.objects["README.md"].decode()
    assert "[Old](./old/README.md)" in readme and "[New](./new/README.md)" in readme
    assert {"describedby", "agents"} <= {
        link["rel"] for link in json.loads(bucket.objects["catalog.json"])["links"]
    }


def test_thumbnail_is_listed_apart_from_data_files():
    assets = [*VECTOR_ASSETS, portolan.thumbnail_asset({"name": "roads_thumbnail.png"})]
    agents = portolan.build_agents_md(
        title="Roads", layer_id="roads", kind="pmtiles", data_assets=assets
    )
    assert "- Thumbnail: `./thumbnail.png` (PNG preview of the default style)" in agents
    assert "Data file: `./thumbnail.png`" not in agents

    collection = collection_for(assets)
    assert collection["assets"]["thumbnail"]["roles"] == ["thumbnail"]
    assert set(collection["assets"]) == {"data", "thumbnail", "style-default"}


def _style_layer(style, kind):
    return next(layer for layer in style["layers"] if layer["type"] == kind)


def test_default_vector_style_draws_points():
    style = portolan.default_style_for_pmtiles("default", "roads.pmtiles")
    circle = _style_layer(style, "circle")
    assert circle["filter"] == portolan.POINTS_ONLY
    assert circle["paint"]["circle-color"] == "#2d7d9b"


def test_default_vector_style_fills_only_polygons():
    """A fill layer without a filter fills lines as closed shapes (#1197)."""
    style = portolan.default_style_for_pmtiles("default", "roads.pmtiles")

    assert _style_layer(style, "fill")["filter"] == [
        "match",
        ["geometry-type"],
        ["Polygon", "MultiPolygon"],
        True,
        False,
    ]
    assert _style_layer(style, "circle")["filter"] == [
        "match",
        ["geometry-type"],
        ["Point", "MultiPoint"],
        True,
        False,
    ]
    # Lines and polygon outlines both draw.
    assert "filter" not in _style_layer(style, "line")


@pytest.mark.parametrize(
    "name, expected",
    [("roads_thumbnail.png", True), ("output_cog_thumbnail.png", True), ("roads.png", False)],
)
def test_is_thumbnail_result(name, expected):
    assert portolan.is_thumbnail_result(name) is expected


def test_sha256_multihash_prefixes_the_hex_digest():
    digest = hashlib.sha256(b"roads").digest()
    checksum = portolan.sha256_multihash(digest)
    assert checksum == "1220" + digest.hex()
    assert len(checksum) == 4 + 64


CHECKSUMMED_ASSETS = [
    {**asset, "file": {"checksum": f"1220{'ab' * 32}", "size": 100 + i}}
    for i, asset in enumerate(VECTOR_ASSETS)
]


def test_assets_and_pmtiles_link_carry_file_checksum_and_size():
    collection = collection_for(CHECKSUMMED_ASSETS)

    data = collection["assets"]["data"]
    assert data["file:checksum"] == f"1220{'ab' * 32}"
    assert data["file:size"] == 100
    [pmtiles_link] = [link for link in collection["links"] if link["rel"] == "pmtiles"]
    assert pmtiles_link["file:size"] == 101
    assert not any(key.startswith("file:") for key in collection["assets"]["style-default"])
    assert portolan.FILE_SCHEMA in collection["stac_extensions"]


def test_no_file_extension_without_checksums():
    """Layers from before checksums (or assets without them) declare no File extension."""
    collection = collection_for(VECTOR_ASSETS)
    assert portolan.FILE_SCHEMA not in collection["stac_extensions"]
    assert not any(key.startswith("file:") for key in collection["assets"]["data"])


def publish_gpkg_layer(bucket, layer_id, title, catalog_folder="castelo-branco"):
    portolan.finalize_layer(
        bucket,
        folder=f"{catalog_folder}/{layer_id}",
        layer_id=layer_id,
        title=title,
        kind="pmtiles",
        data_assets=[{"filename": f"{layer_id}.pmtiles", "role": "visual"}],
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="CasteloBranco.gpkg",
        info={"bbox": [1, 2, 3, 4], "layers": [layer_id]},
        catalog_folder=catalog_folder,
        catalog_title="Castelo Branco",
        catalog_description="Layers from CasteloBranco.gpkg, uploaded via CloudBench.",
    )


def test_geopackage_layers_are_published_into_a_sub_catalog():
    bucket = FakeBucket()
    publish_gpkg_layer(bucket, "highway", "Highway")
    publish_gpkg_layer(bucket, "building", "Building")

    # Each layer collection: id is its path, root is the bucket's, parent the group's.
    highway = bucket.json("castelo-branco/highway/collection.json")
    assert highway["id"] == "castelo-branco/highway"
    links = {link["rel"]: link["href"] for link in highway["links"]}
    assert links["root"] == "../../catalog.json"
    assert links["parent"] == "../catalog.json"

    # The sub-catalog: its own catalog.json + README.md + AGENTS.md (Portolan MUST).
    sub = bucket.json("castelo-branco/catalog.json")
    assert sub["type"] == "Catalog"
    assert sub["id"] == "castelo-branco"
    assert sub["title"] == "Castelo Branco"
    sub_links = [(link["rel"], link["href"]) for link in sub["links"]]
    assert ("root", "../catalog.json") in sub_links
    assert ("parent", "../catalog.json") in sub_links
    assert [href for rel, href in sub_links if rel == "child"] == [
        "./highway/collection.json",
        "./building/collection.json",
    ]
    assert b"| [Highway](./highway/README.md) |" in bucket.objects["castelo-branco/README.md"]
    assert b"sub-catalog" in bucket.objects["castelo-branco/AGENTS.md"]

    # The root links the sub-catalog once, not each layer.
    root = bucket.json("catalog.json")
    assert [link["href"] for link in root["links"] if link["rel"] == "child"] == [
        "./castelo-branco/catalog.json"
    ]
    assert b"[Castelo Branco](./castelo-branco/README.md) (layer group)" in (
        bucket.objects["README.md"]
    )


def test_top_level_layer_keeps_the_root_as_parent_and_its_path_as_id():
    bucket = FakeBucket()
    portolan.finalize_layer(
        bucket,
        folder="imports/roads",
        layer_id="roads",
        title="Roads",
        kind="pmtiles",
        data_assets=[{"filename": "roads.pmtiles", "role": "visual"}],
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="roads.zip",
        info={"bbox": [1, 2, 3, 4], "layers": ["default"]},
    )

    collection = bucket.json("imports/roads/collection.json")
    assert collection["id"] == "imports/roads"
    links = {link["rel"]: link["href"] for link in collection["links"]}
    assert links["root"] == links["parent"] == "../../catalog.json"
    assert [
        link["href"] for link in bucket.json("catalog.json")["links"] if link["rel"] == "child"
    ] == ["./imports/roads/collection.json"]


def test_catalog_collections_follows_sub_catalogs():
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")
    publish_gpkg_layer(bucket, "highway", "Highway")

    assert portolan.catalog_collections(bucket) == [
        {"folder": "roads", "title": "Roads", "catalog": "", "catalog_title": ""},
        # A GeoPackage layer: its sub-catalog is its layer group.
        {
            "folder": "castelo-branco/highway",
            "title": "Highway",
            "catalog": "castelo-branco",
            "catalog_title": "Castelo Branco",
        },
    ]
    assert portolan.catalog_collections(FakeBucket()) is None


def test_a_batchs_plain_layer_nests_in_its_shared_sub_catalog():
    """A bulk-upload layer (no GeoPackage group) goes straight into its batch's sub-catalog."""
    bucket = FakeBucket()
    portolan.finalize_layer(
        bucket,
        folder="mydata/roads",
        layer_id="roads",
        title="Roads",
        kind="pmtiles",
        data_assets=[{"filename": "roads.pmtiles", "role": "visual"}],
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="roads.zip",
        info={"bbox": [1, 2, 3, 4], "layers": ["default"]},
        catalog_folder="mydata",
        catalog_title="Mydata",
        catalog_description="Layers from mydata/, uploaded via CloudBench.",
    )

    # Only the batch's sub-catalog is linked from the root - not the layer itself.
    root = bucket.json("catalog.json")
    assert [link["href"] for link in root["links"] if link["rel"] == "child"] == [
        "./mydata/catalog.json"
    ]
    sub = bucket.json("mydata/catalog.json")
    assert [link["href"] for link in sub["links"] if link["rel"] == "child"] == [
        "./roads/collection.json"
    ]


def test_a_deeply_nested_batch_layer_still_finds_its_shared_sub_catalog():
    """A recursive "beside each file" upload's layer can sit several folders under its batch's."""
    bucket = FakeBucket()
    portolan.finalize_layer(
        bucket,
        folder="incoming/region1/roads",
        layer_id="roads",
        title="Roads",
        kind="pmtiles",
        data_assets=[{"filename": "roads.pmtiles", "role": "visual"}],
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="roads.zip",
        info={"bbox": [1, 2, 3, 4], "layers": ["default"]},
        catalog_folder="incoming",
        catalog_title="Incoming",
        catalog_description="Layers from incoming/, uploaded via CloudBench.",
    )

    collection = bucket.json("incoming/region1/roads/collection.json")
    links = {link["rel"]: link["href"] for link in collection["links"]}
    assert links["parent"] == "../../catalog.json"  # two levels up to incoming/catalog.json

    sub = bucket.json("incoming/catalog.json")
    assert [link["href"] for link in sub["links"] if link["rel"] == "child"] == [
        "./region1/roads/collection.json"
    ]


def test_a_geopackages_group_nests_in_its_batch_sub_catalog_too():
    """A GeoPackage bulk-uploaded into a batch keeps its own group, nested under the batch's."""
    bucket = FakeBucket()
    portolan.finalize_layer(
        bucket,
        folder="incoming/castelo-branco/highway",
        layer_id="highway",
        title="Highway",
        kind="pmtiles",
        data_assets=[{"filename": "highway.pmtiles", "role": "visual"}],
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="CasteloBranco.gpkg",
        info={"bbox": [1, 2, 3, 4], "layers": ["highway"]},
        catalog_folder="incoming/castelo-branco",
        catalog_title="Castelo Branco",
        catalog_description="Layers from CasteloBranco.gpkg, uploaded via CloudBench.",
        parent_folder="incoming",
        parent_title="Incoming",
        parent_description="Layers from incoming/, uploaded via CloudBench.",
    )

    # The layer's own parent is still its gpkg group, one level up.
    highway = bucket.json("incoming/castelo-branco/highway/collection.json")
    links = {link["rel"]: link["href"] for link in highway["links"]}
    assert links["root"] == "../../../catalog.json"
    assert links["parent"] == "../catalog.json"

    # The gpkg's own sub-catalog now has the batch as its parent, not the root.
    gpkg = bucket.json("incoming/castelo-branco/catalog.json")
    gpkg_links = {link["rel"]: link["href"] for link in gpkg["links"]}
    assert gpkg_links["root"] == "../../catalog.json"
    assert gpkg_links["parent"] == "../catalog.json"

    # The batch's sub-catalog links the gpkg's, and is itself linked from the root.
    batch = bucket.json("incoming/catalog.json")
    assert batch["title"] == "Incoming"
    assert [link["href"] for link in batch["links"] if link["rel"] == "child"] == [
        "./castelo-branco/catalog.json"
    ]
    root = bucket.json("catalog.json")
    assert [link["href"] for link in root["links"] if link["rel"] == "child"] == [
        "./incoming/catalog.json"
    ]


def test_deleting_a_geopackage_layer_prunes_its_sub_catalog():
    bucket = FakeBucket()
    publish_gpkg_layer(bucket, "highway", "Highway")
    publish_gpkg_layer(bucket, "building", "Building")
    root_before = bucket.objects["catalog.json"]

    with patch("apps.s3.portolan._now_iso_ms", return_value="2099-01-01T00:00:00.000Z"):
        portolan.prune_root_catalog(bucket, "castelo-branco/highway/")

    sub = bucket.json("castelo-branco/catalog.json")
    assert [link["href"] for link in sub["links"] if link["rel"] == "child"] == [
        "./building/collection.json"
    ]
    assert b"Highway" not in bucket.objects["castelo-branco/README.md"]
    # The root still links the group, and is rewritten so its ETag changes.
    root = bucket.json("catalog.json")
    assert [link["href"] for link in root["links"] if link["rel"] == "child"] == [
        "./castelo-branco/catalog.json"
    ]
    assert bucket.objects["catalog.json"] != root_before


def test_deleting_the_geopackage_folder_removes_its_sub_catalog_from_the_root():
    bucket = FakeBucket()
    portolan.ensure_root_catalog(bucket, folder="roads", title="Roads")
    publish_gpkg_layer(bucket, "highway", "Highway")

    portolan.prune_root_catalog(bucket, "castelo-branco/")

    assert [
        link["href"] for link in bucket.json("catalog.json")["links"] if link["rel"] == "child"
    ] == ["./roads/collection.json"]
    assert portolan.catalog_collections(bucket) == [
        {"folder": "roads", "title": "Roads", "catalog": "", "catalog_title": ""}
    ]


class FakeCollectionBucket:
    def __init__(self, collection):
        self.objects = {"dem/collection.json": json.dumps(collection).encode()}
        self.writes = 0

    def get_object(self, key):
        return self.objects[key]

    def put_object(self, key, body, content_type=None):
        self.objects[key] = body
        self.writes += 1


def test_new_raster_layers_are_published_conformant():
    collection = collection_for(
        [
            {"filename": "dem.tif", "role": "data"},
            {"filename": "dem_3857.tif", "role": "visual"},
        ],
        kind="cog",
        bbox=[-180.125, -90.125, 180.125, 90.125],
    )
    assert portolan.WEB_MAP_LINKS_SCHEMA not in collection["stac_extensions"]
    assert collection["extent"]["spatial"]["bbox"] == [[-180.0, -90.0, 180.0, 90.0]]


def published_layer(s3):
    """A layer as finalize_layer leaves it in `s3`, at "maps/roads"."""
    portolan.finalize_layer(
        s3,
        folder="maps/roads",
        layer_id="roads",
        title="Roads",
        kind="pmtiles",
        data_assets=VECTOR_ASSETS,
        license_id="CC-BY-4.0",
        provider_name="admin",
        source_name="roads.zip",
        info={"bbox": [1, 2, 3, 4], "layers": ["roads"]},
    )


def style_checksum(s3, folder="maps/roads"):
    return s3.json(f"{folder}/collection.json")["assets"]["style-default"]["file:checksum"]


def test_published_style_is_checksummed():
    s3 = FakeS3()
    published_layer(s3)

    style = s3.objects["maps/roads/styles/default.json"]
    assert style_checksum(s3) == portolan.file_of(style)["checksum"]
    assert s3.content_types["maps/roads/styles/default.json"] == portolan.STYLE_MEDIA_TYPE


@pytest.mark.django_db
def test_saving_a_style_records_its_new_checksum(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    edited = json.dumps({"version": 8, "layers": [{"id": "edited"}]}).encode()
    api = APIClient()
    api.force_authenticate(user=owner)
    with patch("apps.s3.views.upload.get_s3_client", return_value=s3):
        # As the style editor saves it: a plain upload, as application/json.
        response = api.post(
            f"/api/s3/upload/{connection.id}",
            {
                "file": SimpleUploadedFile("default.json", edited, "application/json"),
                "key": "maps/roads/styles/default.json",
            },
            format="multipart",
        )

    assert response.status_code == 201
    assert s3.objects["maps/roads/styles/default.json"] == edited
    assert style_checksum(s3) == portolan.file_of(edited)["checksum"]
    assert s3.content_types["maps/roads/styles/default.json"] == portolan.STYLE_MEDIA_TYPE


def test_only_a_layers_own_style_counts():
    s3 = FakeS3()
    published_layer(s3)

    assert portolan.layer_style(s3, "maps/roads/styles/default.json")
    assert portolan.layer_style(s3, "maps/roads/styles/other.json") is None
    assert portolan.layer_style(s3, "maps/rivers/styles/default.json") is None  # no layer
    assert portolan.layer_style(s3, "styles/default.json") is None


def test_a_layer_lists_its_default_style():
    s3 = FakeS3()
    published_layer(s3)

    assert portolan.layer_styles(s3, "maps/roads") == [
        {
            "id": "default",
            "title": "Roads default style",
            "key": "maps/roads/styles/default.json",
            "isDefault": True,
        }
    ]
    with pytest.raises(portolan.StyleError):
        portolan.layer_styles(s3, "maps/rivers")  # no layer


def test_adding_a_style_copies_one_and_records_it():
    s3 = FakeS3()
    published_layer(s3)

    style = portolan.add_layer_style(s3, "maps/roads", "Night mode")

    assert style == {
        "id": "night-mode",
        "title": "Night mode",
        "key": "maps/roads/styles/night-mode.json",
        "isDefault": False,
    }
    body = s3.objects["maps/roads/styles/night-mode.json"]
    default = json.loads(s3.objects["maps/roads/styles/default.json"])
    assert json.loads(body) == {**default, "name": "Night mode"}
    assert s3.content_types["maps/roads/styles/night-mode.json"] == portolan.STYLE_MEDIA_TYPE
    asset = s3.json("maps/roads/collection.json")["assets"]["style-night-mode"]
    assert asset["href"] == "./styles/night-mode.json"
    assert asset["roles"] == ["style"]
    assert asset["file:checksum"] == portolan.file_of(body)["checksum"]
    assert [s["id"] for s in portolan.layer_styles(s3, "maps/roads")] == ["default", "night-mode"]
    # It counts as the layer's style, so saving it records its checksum.
    assert portolan.layer_style(s3, "maps/roads/styles/night-mode.json")


def test_a_style_id_never_takes_another_ones():
    s3 = FakeS3()
    published_layer(s3)

    first = portolan.add_layer_style(s3, "maps/roads", "Night")
    second = portolan.add_layer_style(s3, "maps/roads", "night!", copy_from="night")
    default = portolan.add_layer_style(s3, "maps/roads", "Default")

    assert (first["id"], second["id"], default["id"]) == ("night", "night-2", "default-2")
    assert json.loads(s3.objects["maps/roads/styles/night-2.json"])["name"] == "night!"
    # The default style is left as it was.
    assert (
        style_checksum(s3)
        == portolan.file_of(s3.objects["maps/roads/styles/default.json"])["checksum"]
    )


def test_adding_a_style_needs_a_name_and_a_style_to_copy():
    s3 = FakeS3()
    published_layer(s3)

    with pytest.raises(portolan.StyleError):
        portolan.add_layer_style(s3, "maps/roads", "  ")
    with pytest.raises(portolan.StyleError):
        portolan.add_layer_style(s3, "maps/roads", "Night", copy_from="nope")
    with pytest.raises(portolan.StyleError):
        portolan.add_layer_style(s3, "maps/rivers", "Night")


def test_removing_a_style_but_never_the_default():
    s3 = FakeS3()
    published_layer(s3)
    portolan.add_layer_style(s3, "maps/roads", "Night")

    with pytest.raises(portolan.StyleError):
        portolan.delete_layer_style(s3, "maps/roads", "default")
    with pytest.raises(portolan.StyleError):
        portolan.delete_layer_style(s3, "maps/roads", "nope")
    portolan.delete_layer_style(s3, "maps/roads", "night")

    assert "maps/roads/styles/night.json" not in s3.objects
    assert "style-night" not in s3.json("maps/roads/collection.json")["assets"]
    assert "maps/roads/styles/default.json" in s3.objects


@pytest.mark.django_db
def test_saving_an_added_style_records_its_checksum(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    portolan.add_layer_style(s3, "maps/roads", "Night")
    default_checksum = style_checksum(s3)
    edited = json.dumps({"version": 8, "layers": [{"id": "night"}]}).encode()
    api = APIClient()
    api.force_authenticate(user=owner)
    with patch("apps.s3.views.upload.get_s3_client", return_value=s3):
        response = api.post(
            f"/api/s3/upload/{connection.id}",
            {
                "file": SimpleUploadedFile("night.json", edited, "application/json"),
                "key": "maps/roads/styles/night.json",
            },
            format="multipart",
        )

    assert response.status_code == 201
    assets = s3.json("maps/roads/collection.json")["assets"]
    assert assets["style-night"]["file:checksum"] == portolan.file_of(edited)["checksum"]
    assert assets["style-default"]["file:checksum"] == default_checksum
    assert s3.content_types["maps/roads/styles/night.json"] == portolan.STYLE_MEDIA_TYPE


@pytest.mark.django_db
def test_layer_styles_api(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    api = APIClient()
    api.force_authenticate(user=owner)
    url = f"/api/s3/styles/{connection.id}"
    with patch("apps.s3.views.styles.get_s3_client", return_value=s3):
        added = api.post(
            url, {"folder": "maps/roads/", "title": "Night", "copyFrom": "default"}, format="json"
        )
        listed = api.get(url, {"folder": "maps/roads"})
        refused = api.delete(f"{url}?folder=maps/roads&id=default")
        removed = api.delete(f"{url}?folder=maps/roads&id=night")
        missing = api.get(url, {"folder": "maps/rivers"})
        unnamed = api.post(url, {"folder": "maps/roads"}, format="json")

    assert added.status_code == 201
    assert added.json()["key"] == "maps/roads/styles/night.json"
    assert [s["id"] for s in listed.json()["styles"]] == ["default", "night"]
    assert refused.status_code == 400
    assert removed.status_code == 204
    assert "maps/roads/styles/night.json" not in s3.objects
    assert missing.status_code == 404
    assert unnamed.status_code == 400


def upload_style(s3, owner, connection, folder, filename, body):
    api = APIClient()
    api.force_authenticate(user=owner)
    with patch("apps.s3.views.styles.get_s3_client", return_value=s3):
        return api.post(
            f"/api/s3/styles/{connection.id}/upload",
            {"folder": folder, "file": SimpleUploadedFile(filename, body, "application/json")},
            format="multipart",
        )


@pytest.mark.django_db
def test_an_uploaded_style_becomes_one_of_the_layers_styles(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    body = json.dumps({"version": 8, "name": "Night", "sources": {}, "layers": []}).encode()

    response = upload_style(s3, owner, connection, "maps/roads", "My Night.json", body)

    assert response.status_code == 201
    assert response.json() == {
        "id": "my-night",
        "title": "Night",
        "key": "maps/roads/styles/my-night.json",
        "isDefault": False,
    }
    assert s3.objects["maps/roads/styles/my-night.json"] == body
    assert s3.content_types["maps/roads/styles/my-night.json"] == portolan.STYLE_MEDIA_TYPE
    asset = s3.json("maps/roads/collection.json")["assets"]["style-my-night"]
    assert asset["href"] == "./styles/my-night.json"
    assert asset["file:checksum"] == portolan.file_of(body)["checksum"]
    assert [s["id"] for s in portolan.layer_styles(s3, "maps/roads")] == ["default", "my-night"]


@pytest.mark.django_db
def test_an_uploaded_style_never_overwrites_another(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    default = s3.objects["maps/roads/styles/default.json"]
    body = json.dumps({"version": 8, "layers": []}).encode()

    response = upload_style(s3, owner, connection, "maps/roads", "default.json", body)

    assert response.status_code == 201
    # Titled after its file, as it has no name.
    assert (response.json()["id"], response.json()["title"]) == ("default-2", "default")
    assert s3.objects["maps/roads/styles/default.json"] == default
    assert s3.objects["maps/roads/styles/default-2.json"] == body


@pytest.mark.django_db
def test_only_a_style_is_uploaded_and_only_to_a_layer(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    collection = s3.objects["maps/roads/collection.json"]
    style = json.dumps({"version": 8, "layers": []}).encode()

    not_json = upload_style(s3, owner, connection, "maps/roads", "bad.json", b"{nope")
    not_style = upload_style(s3, owner, connection, "maps/roads", "bad.json", b'{"version": 7}')
    no_layer = upload_style(s3, owner, connection, "maps/rivers", "night.json", style)

    assert [r.status_code for r in (not_json, not_style, no_layer)] == [400, 400, 400]
    assert not any(key.endswith(("bad.json", "night.json")) for key in s3.objects)
    assert s3.objects["maps/roads/collection.json"] == collection


@pytest.mark.django_db
def test_a_json_file_uploaded_as_a_file_stays_a_plain_file(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    collection = s3.objects["maps/roads/collection.json"]
    api = APIClient()
    api.force_authenticate(user=owner)
    body = json.dumps({"version": 8, "layers": []}).encode()
    with patch("apps.s3.views.upload.get_s3_client", return_value=s3):
        response = api.post(
            f"/api/s3/upload/{connection.id}",
            {
                "file": SimpleUploadedFile("night.json", body, "application/json"),
                "key": "maps/roads/styles/night.json",
            },
            format="multipart",
        )

    assert response.status_code == 201
    assert s3.content_types["maps/roads/styles/night.json"] == "application/json"
    assert s3.objects["maps/roads/collection.json"] == collection


@pytest.mark.django_db
def test_a_bucket_failing_a_style_upload_is_reported_as_json(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    s3.put_object = Mock(side_effect=RuntimeError("Access Denied"))
    body = json.dumps({"version": 8, "layers": []}).encode()

    response = upload_style(s3, owner, connection, "maps/roads", "night.json", body)

    assert response.status_code == 502
    assert response.json() == {"error": "The bucket failed: Access Denied"}


@pytest.mark.django_db
def test_a_style_deleted_as_a_file_can_be_uploaded_again_under_its_name(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    body = json.dumps({"version": 8, "layers": []}).encode()
    upload_style(s3, owner, connection, "maps/roads", "test.json", body)
    api = APIClient()
    api.force_authenticate(user=owner)

    with patch("apps.s3.views.objects.get_s3_client", return_value=s3):
        # The S3 browser's Delete, on the file.
        deleted = api.delete(f"/api/s3/objects/{connection.id}/maps/roads/styles/test.json")
    assert deleted.status_code == 204
    assert "style-test" not in s3.json("maps/roads/collection.json")["assets"]

    again = upload_style(s3, owner, connection, "maps/roads", "test.json", body)
    assert again.json()["key"] == "maps/roads/styles/test.json"


@pytest.mark.django_db
def test_deleting_the_default_style_file_keeps_it_listed(django_user_model):
    owner = django_user_model.objects.create(username="7")
    connection = S3Connection.objects.create(owner=owner, name="MinIO", endpoint="minio:9000")
    s3 = FakeS3()
    published_layer(s3)
    api = APIClient()
    api.force_authenticate(user=owner)

    with patch("apps.s3.views.objects.get_s3_client", return_value=s3):
        api.delete(f"/api/s3/objects/{connection.id}/maps/roads/styles/default.json")

    assert "style-default" in s3.json("maps/roads/collection.json")["assets"]


def test_a_style_whose_file_is_gone_is_neither_listed_nor_in_the_way():
    s3 = FakeS3()
    published_layer(s3)
    portolan.add_layer_style(s3, "maps/roads", "Test")
    # Deleted outside CloudBench: collection.json still lists it.
    del s3.objects["maps/roads/styles/test.json"]

    assert [s["id"] for s in portolan.layer_styles(s3, "maps/roads")] == ["default"]
    again = portolan.upload_layer_style(
        s3, "maps/roads", "test.json", json.dumps({"version": 8, "layers": []}).encode()
    )
    assert again["key"] == "maps/roads/styles/test.json"
    assert [s["id"] for s in portolan.layer_styles(s3, "maps/roads")] == ["default", "test"]
