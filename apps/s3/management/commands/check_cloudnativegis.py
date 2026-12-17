"""Say whether CloudNativeGIS conversions can run - for the deployment entrypoint's log.

Never fails: CloudBench runs without CloudNativeGIS, its conversion options
just hidden. Checks what conversions would use:

- on demand (CLOUDNATIVEGIS_ON_DEMAND): GeoHosting, which starts a server per
  conversion - whether it's healthy (can reach Hetzner, has a snapshot) and
  which server types it has enabled and in stock. There's no
  CLOUDNATIVEGIS_URL to check then.
- otherwise: CLOUDNATIVEGIS_URL's /health, retried for a few seconds, as the
  processing container may still be starting (depends_on doesn't wait for
  it to be healthy).

Usage:
    python manage.py check_cloudnativegis
"""

import time

import httpx
from django.conf import settings
from django.core.management.base import BaseCommand

from apps.core.geohosting import GeoHostingClient, GeoHostingError

ATTEMPTS = 5
RETRY_DELAY = 2


class Command(BaseCommand):
    help = "Say whether CloudNativeGIS conversions can run (never fails)."

    def handle(self, *_args, **_options):
        try:
            lines = on_demand_status() if settings.CLOUDNATIVEGIS_ON_DEMAND else fixed_status()
        except Exception as exc:  # noqa: BLE001 - a status line, never a failed start
            lines = [f"CloudNativeGIS: check failed ({exc.__class__.__name__}: {exc})"]
        for line in lines:
            self.stdout.write(f"  {line}")


def on_demand_status():
    if not GeoHostingClient.is_configured():
        return [
            "CloudNativeGIS: ON DEMAND, but GeoHosting isn't configured "
            "(GEOHOSTING_URL, GEOHOSTING_CLIENT_ID, GEOHOSTING_CLIENT_SECRET).",
            "PMTiles/COG conversions will be unavailable.",
        ]
    client = GeoHostingClient()
    where = f"via GeoHosting at {client.url}"
    try:
        health = client.cloudnative_gis_processing_health()
    except GeoHostingError as exc:
        return [
            f"CloudNativeGIS: ON DEMAND {where}, NOT REACHABLE ({exc})",
            "PMTiles/COG conversions will be unavailable until it is reachable.",
        ]
    if not health.get("healthy"):
        detail = health.get("detail") or "no reason given"
        return [
            f"CloudNativeGIS: ON DEMAND {where}, NOT HEALTHY ({detail})",
            "PMTiles/COG conversions will be unavailable until it is.",
        ]
    try:
        types = client.cloudnative_gis_processing_server_types()
    except GeoHostingError as exc:
        return [f"CloudNativeGIS: ON DEMAND {where}, healthy, but no server types ({exc})"]
    in_stock = sum(1 for server_type in types if server_type.get("available"))
    lines = [
        f"CloudNativeGIS: ON DEMAND {where}, healthy - {len(types)} server type(s) "
        f"enabled, {in_stock} in stock"
    ]
    if not in_stock:
        lines.append("No server can be started until one is enabled and in stock.")
    return lines


def fixed_status():
    url = settings.CLOUDNATIVEGIS_URL
    if not url:
        return ["CloudNativeGIS: NOT CONFIGURED (CLOUDNATIVEGIS_URL is empty)"]
    error = None
    for attempt in range(ATTEMPTS):
        try:
            httpx.get(f"{url}/health", timeout=5).raise_for_status()
            return [f"CloudNativeGIS: ACTIVE at {url}"]
        except httpx.HTTPError as exc:
            error = exc
            if attempt < ATTEMPTS - 1:
                time.sleep(RETRY_DELAY)
    return [
        f"CloudNativeGIS: NOT REACHABLE at {url} ({error.__class__.__name__}: {error})",
        "PMTiles/COG conversions will be unavailable until it is reachable.",
    ]
