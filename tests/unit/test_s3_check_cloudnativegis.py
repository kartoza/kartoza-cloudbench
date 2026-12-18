"""The entrypoint's CloudNativeGIS check (the check_cloudnativegis command)."""

from io import StringIO
from unittest.mock import patch

import httpx
import pytest
from django.core.management import call_command

from apps.core.geohosting import GeoHostingError

COMMAND = "apps.s3.management.commands.check_cloudnativegis"


def check():
    out = StringIO()
    call_command("check_cloudnativegis", stdout=out)
    return out.getvalue()


@pytest.fixture
def on_demand(settings):
    settings.CLOUDNATIVEGIS_ON_DEMAND = True
    settings.GEOHOSTING_URL = "https://geohosting.example.com"
    settings.GEOHOSTING_CLIENT_ID = "client"
    settings.GEOHOSTING_CLIENT_SECRET = "secret"
    # Nothing to do with it on demand: it mustn't be asked.
    settings.CLOUDNATIVEGIS_URL = "http://localhost:8000"


def geohosting(*, health=None, types=None, error=None):
    client = patch(f"{COMMAND}.GeoHostingClient").start()
    client.is_configured.return_value = True
    instance = client.return_value
    instance.url = "https://geohosting.example.com"
    if error:
        instance.cloudnative_gis_processing_health.side_effect = error
    else:
        instance.cloudnative_gis_processing_health.return_value = health or {"healthy": True}
    instance.cloudnative_gis_processing_server_types.return_value = types or []
    return instance


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    patch.stopall()


def test_on_demand_it_checks_geohosting_not_the_url(on_demand):
    geohosting(types=[{"id": 1, "available": True}, {"id": 2, "available": False}])

    with patch(f"{COMMAND}.httpx.get") as get:
        out = check()

    get.assert_not_called()
    assert "ON DEMAND via GeoHosting at https://geohosting.example.com, healthy" in out
    assert "2 server type(s) enabled, 1 in stock" in out


def test_on_demand_without_a_server_type_in_stock(on_demand):
    geohosting(types=[{"id": 1, "available": False}])

    assert "No server can be started" in check()


def test_on_demand_geohosting_not_healthy(on_demand):
    geohosting(health={"healthy": False, "detail": "No snapshot"})

    out = check()

    assert "NOT HEALTHY (No snapshot)" in out
    assert "unavailable" in out


def test_on_demand_geohosting_unreachable(on_demand):
    geohosting(error=GeoHostingError("Connection refused"))

    assert "NOT REACHABLE (Connection refused)" in check()


def test_on_demand_without_geohosting_configured(on_demand, settings):
    settings.GEOHOSTING_CLIENT_SECRET = ""

    assert "GeoHosting isn't configured" in check()


def test_a_fixed_cloudnativegis_is_checked_at_its_url(settings):
    settings.CLOUDNATIVEGIS_ON_DEMAND = False
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis-processing:8000"

    # raise_for_status needs the request the response answers.
    healthy = httpx.Response(200, request=httpx.Request("GET", "http://x/health"))

    with patch(f"{COMMAND}.httpx.get", return_value=healthy) as get:
        out = check()

    get.assert_called_once()
    assert "ACTIVE at http://cloudnativegis-processing:8000" in out


def test_a_fixed_cloudnativegis_unreachable_is_retried_then_reported(settings):
    settings.CLOUDNATIVEGIS_ON_DEMAND = False
    settings.CLOUDNATIVEGIS_URL = "http://cloudnativegis-processing:8000"

    with (
        patch(f"{COMMAND}.httpx.get", side_effect=httpx.ConnectError("refused")) as get,
        patch(f"{COMMAND}.time.sleep"),
    ):
        out = check()

    assert get.call_count == 5
    assert "NOT REACHABLE at http://cloudnativegis-processing:8000" in out


def test_the_check_never_fails_the_start(on_demand):
    geohosting(error=RuntimeError("boom"))

    assert "check failed (RuntimeError: boom)" in check()
