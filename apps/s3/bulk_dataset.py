"""The VRT of a bulk upload's raster dataset, built by CloudNativeGIS.

Once a batch's layers are done, its dataset's COGs - every tile in the
folder, earlier batches' too - go to CloudNativeGIS's /api/v1/raster-vrt as
presigned URLs. It reads their headers, builds the VRT and the low-resolution
overview, and uploads both beside the tiles through presigned URLs. CloudBench
checks them and writes the catalog around them (bulk_vrt.publish_raster_dataset
with what was `built`); the PMTiles, which only need the VRT, are started
before that.

On demand it runs on one of the batch's servers, kept for it once the layers
are done (see bulk_servers.release_idle) - never one started for it.

Whenever CloudNativeGIS can't - no server left, a version without the
endpoint, a failed job - CloudBench builds the VRT itself, as it does when a
dataset is rebuilt from the admin.

Like the batch's other steps, `step` never waits: it carries on from the state
saved in `batch.raster_dataset`, which while CloudNativeGIS works on it has its
`cngJobId`, and then what it `built` until the catalog is written.
"""

import logging
import posixpath
from datetime import datetime, timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from . import bulk_pmtiles, bulk_servers, bulk_vrt, direct_upload, portolan, portolan_mosaic
from .client import get_s3_client
from .models import CngLiteBatch, CngLiteServer

logger = logging.getLogger(__name__)

ENDPOINT = "api/v1/raster-vrt"


def step(batch):
    """Carry the VRT on; True while CloudNativeGIS is building it.

    False once there's nothing to wait for: it's built, or it's CloudBench's
    to build (the dataset is still pending).
    """
    batch.refresh_from_db(fields=["raster_dataset"])
    state = batch.raster_dataset or {}
    if state.get("cngJobId"):
        return _poll(batch, state)
    if state.get("state") == bulk_vrt.PENDING:
        return _submit(batch)
    return False


def cancel(batch):
    """Stop waiting for CloudNativeGIS, for a batch being cancelled."""
    if (batch.raster_dataset or {}).get("cngJobId"):
        _save(batch, {"state": bulk_vrt.PENDING})


def _save(batch, state):
    CngLiteBatch.objects.filter(pk=batch.pk).update(raster_dataset=state, updated_at=timezone.now())
    batch.raster_dataset = state


def _fall_back(batch, reason):
    """Leave the VRT to CloudBench; False, for `step` to return."""
    logger.warning(
        "Bulk upload %s: building the VRT here, not on CloudNativeGIS: %s", batch.id, reason
    )
    _save(batch, {"state": bulk_vrt.PENDING})
    return False


def _service(batch, server_pk=None):
    """(url, token, server pk) of the CloudNativeGIS to build it on; None if there's none."""
    if not batch.on_demand:
        return settings.CLOUDNATIVEGIS_URL.rstrip("/"), settings.CLOUDNATIVEGIS_API_TOKEN, None
    if server_pk:
        server = CngLiteServer.objects.filter(
            pk=server_pk, status=CngLiteServer.Status.READY
        ).first()
    else:
        server = next(iter(bulk_servers.free(batch)), None)
    if server is None or not server.url:
        return None
    return server.url.rstrip("/"), server.api_token, server.pk


def _submit(batch):
    if batch.connection_id is None:
        return False
    service = _service(batch)
    if service is None:
        return _fall_back(batch, "no server is ready")
    url, token, server = service
    _save(batch, {"state": bulk_vrt.BUILDING, "message": "Listing the dataset's tiles"})
    try:
        s3_client = get_s3_client(str(batch.connection_id), batch.owner)
        folder, _tiles, layers = bulk_vrt.dataset_layers(batch, s3_client)
        if not layers:
            return _fall_back(batch, "it has no tiles")
        response = httpx.post(
            f"{url}/{ENDPOINT}",
            json=_payload(s3_client, folder, layers),
            headers=bulk_pmtiles._headers(token),
            timeout=60,
        )
        if response.status_code != 202:
            return _fall_back(batch, bulk_pmtiles._detail(response))
        cng_job_id = response.json()["job_id"]
    except Exception as exc:
        # Not only httpx's: building it here reports what's wrong, if it is.
        return _fall_back(batch, f"{type(exc).__name__}: {exc}")
    logger.info("Bulk upload %s: building its VRT (CloudNativeGIS job %s)", batch.id, cng_job_id)
    _save(
        batch,
        {
            "state": bulk_vrt.BUILDING,
            "message": f"Reading the {len(layers)} GeoTIFFs",
            "folder": folder,
            "cngJobId": cng_job_id,
            "server": server,
            "startedAt": timezone.now().isoformat(),
        },
    )
    return True


def _names(folder):
    """(the VRT's file name, its overview's), of the dataset in `folder`."""
    vrt = f"{posixpath.basename(folder)}.vrt"
    return vrt, bulk_vrt.overview_filename(vrt)


def _payload(s3_client, folder, layers):
    expiry = settings.CLOUDNATIVEGIS_VRT_TIMEOUT + direct_upload.URL_MARGIN
    vrt, overview = _names(folder)

    def upload(filename, content_type):
        return {
            "url": direct_upload.presign_put(
                s3_client, f"{folder}/{filename}", expiry, content_type
            ),
            "content_type": content_type,
        }

    return {
        "name": vrt,
        "sources": [
            {
                "name": posixpath.relpath(layer["key"], folder),
                "url": s3_client.generate_presigned_url(layer["key"], expiration=expiry),
            }
            for layer in layers
        ],
        "upload": upload(vrt, portolan_mosaic.VRT_MEDIA_TYPE),
        "overview": {
            "name": overview,
            "maxSize": settings.RASTER_OVERVIEW_MAX_SIZE,
            "minSources": settings.RASTER_OVERVIEW_MIN_TILES,
            "upload": upload(overview, portolan.COG_MEDIA_TYPE),
        },
    }


def _poll(batch, state):
    started = datetime.fromisoformat(state["startedAt"])
    if timezone.now() - started > timedelta(seconds=settings.CLOUDNATIVEGIS_VRT_TIMEOUT):
        return _fall_back(batch, f"it took over {settings.CLOUDNATIVEGIS_VRT_TIMEOUT}s")
    if batch.connection_id is None:
        return _fall_back(batch, "the S3 connection was deleted")
    service = _service(batch, state.get("server"))
    if service is None:
        return _fall_back(batch, "its server is gone")
    url, token, _server = service
    try:
        response = httpx.get(
            f"{url}/api/v1/jobs/{state['cngJobId']}",
            headers=bulk_pmtiles._headers(token),
            timeout=30,
        )
        body = response.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("Bulk upload %s: couldn't ask about its VRT", batch.id, exc_info=True)
        return True
    if response.status_code == 404:
        return _fall_back(batch, "CloudNativeGIS lost the job")
    if body.get("status") == "failed":
        return _fall_back(batch, body.get("detail") or "the job failed")
    if body.get("status") == "done":
        return _built(batch, state["folder"], body.get("outputs") or {})
    detail = body.get("detail")
    if detail and detail != state.get("message"):
        _save(batch, {**state, "message": detail})
    return True


def _built(batch, folder, outputs):
    """Check what CloudNativeGIS uploaded, and note it for the catalog; False."""
    vrt, overview = _names(folder)
    files = [("vrt", vrt, portolan_mosaic.VRT_MEDIA_TYPE)]
    if outputs.get("overview"):
        files.append(("overview", overview, portolan.COG_MEDIA_TYPE))
    built = {"overview": None}
    try:
        s3_client = get_s3_client(str(batch.connection_id), batch.owner)
        direct_upload.verify_uploads(
            s3_client,
            [
                (f"{folder}/{filename}", outputs[kind]["size"], content_type)
                for kind, filename, content_type in files
            ],
        )
        for kind, filename, _content_type in files:
            built[kind] = {
                "filename": filename,
                "file": direct_upload.file_fields(outputs[kind]),
            }
        built["covered"] = outputs["covered"]
        built["leftOut"] = outputs["leftOut"]
    except (KeyError, TypeError, ValueError) as exc:
        return _fall_back(batch, f"{type(exc).__name__}: {exc}")
    _save(
        batch,
        {
            "state": bulk_vrt.BUILDING,
            "message": "Publishing to the catalog",
            "folder": folder,
            "built": built,
        },
    )
    return False
