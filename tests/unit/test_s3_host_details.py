"""Carrying a connection's host details into its published collections."""

import json
from unittest.mock import patch

import pytest

from apps.s3 import host_details
from apps.s3.models import S3Connection
from tests.unit.fake_s3 import FakeS3


def bucket_with_layer():
    bucket = FakeS3()
    bucket.put_object(
        "catalog.json",
        json.dumps(
            {"type": "Catalog", "links": [{"rel": "child", "href": "./roads/collection.json"}]}
        ),
    )
    bucket.put_object(
        "roads/collection.json",
        json.dumps(
            {
                "id": "roads",
                "providers": [
                    {"name": "admin", "roles": ["processor"]},
                    {
                        "name": "Kartoza",
                        "roles": ["producer", "host"],
                        "url": "http://minio:9000/bucket",
                        "email": "info@kartoza.com",
                    },
                ],
            }
        ),
    )
    return bucket


def host_of(bucket):
    return json.loads(bucket.get_object("roads/collection.json"))["providers"][-1]


@pytest.mark.django_db
def test_update_collections_rewrites_the_host(django_user_model):
    connection = S3Connection.objects.create(
        owner=django_user_model.objects.create(username="owner"),
        name="MinIO",
        endpoint="minio:9000",
        bucket="bucket",
        organisation_name="Example Org",
    )
    bucket = bucket_with_layer()

    with patch("apps.s3.host_details.get_s3_client", return_value=bucket):
        host_details.update_collections(str(connection.id))

    assert host_of(bucket) == {
        "name": "Example Org",
        "roles": ["producer", "host"],
        "url": "http://minio:9000/bucket",
    }
