"""PMTiles of a bulk upload's raster dataset, drawn by CloudNativeGIS, for viewing fast.

A batch asked for them (its `pmtiles_options`: a colour ramp, the zooms, the
tile format) gets them once its raster dataset is built: the dataset's VRT -
every tile in the folder, earlier batches' too - its paths made presigned
URLs, goes to CloudNativeGIS's /api/v1/raster-pmtiles, which draws the
coloured tiles and uploads one PMTiles file beside the VRT,
`<dataset>/<dataset>.pmtiles`, through presigned URLs for the parts of a
multipart upload CloudBench started. CloudBench completes it, checks it, and
lists it in the dataset's collection.json as its `pmtiles` asset.

On demand it runs on one of the batch's servers, kept for it once the layers
are done instead of being deleted (see bulk_servers.release_idle) - or a new
one if none is left - and deleted with the batch's others after.

Like the batch's other steps, `step` never waits: the coordinator calls it
on every pass, and it carries on from the state saved in `batch.pmtiles` -
{state: pending | building | done | failed | cancelled, message, ...} - so a
restart loses nothing. It never fails the batch.
"""

import json
import logging
import math
import posixpath
import re
from datetime import datetime, timedelta

import httpx
from django.conf import settings
from django.utils import timezone

from . import bulk_servers, bulk_vrt, direct_upload, portolan, portolan_mosaic
from .client import get_s3_client
from .models import CngLiteBatch, CngLiteServer

logger = logging.getLogger(__name__)

PENDING = bulk_vrt.PENDING
BUILDING = bulk_vrt.BUILDING
DONE = bulk_vrt.DONE
FAILED = bulk_vrt.FAILED
CANCELLED = "cancelled"
ACTIVE = (PENDING, BUILDING)

ENDPOINT = "api/v1/raster-pmtiles"
ASSET_KEY = "pmtiles"
FORMATS = ("webp", "png")
MAX_ZOOM = 20
DEFAULT_MAX_ZOOM = 16
MAX_STOPS = 64
# SigV4 presigned URLs last 7 days at most.
PRESIGN_LIMIT = 7 * 24 * 60 * 60
_COLOUR = re.compile(r"^#[0-9a-fA-F]{6}([0-9a-fA-F]{2})?$")


def options(raw):
    """`raw` PMTiles options, checked: {colorRamp, steps, minZoom, maxZoom, format}.

    `colorRamp` is [{value, color: "#rrggbb" or "#rrggbbaa"}], values going up.
    Raises ValueError.
    """
    if not isinstance(raw, dict):
        raise ValueError("pmtiles must be an object.")
    ramp = raw.get("colorRamp")
    if not isinstance(ramp, list) or not 2 <= len(ramp) <= MAX_STOPS:
        raise ValueError(f"The colour ramp needs 2 to {MAX_STOPS} stops.")
    stops = []
    for stop in ramp:
        value = stop.get("value") if isinstance(stop, dict) else None
        color = stop.get("color") if isinstance(stop, dict) else None
        if (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or not math.isfinite(value)
        ):
            raise ValueError("Every colour stop needs a value.")
        if not isinstance(color, str) or not _COLOUR.match(color):
            raise ValueError("Colours are #rrggbb, or #rrggbbaa with opacity.")
        stops.append({"value": value, "color": color.lower()})
    values = [stop["value"] for stop in stops]
    if any(later <= earlier for earlier, later in zip(values, values[1:], strict=False)):
        raise ValueError("The colour stops' values must go up.")
    min_zoom = _zoom(raw.get("minZoom", 0))
    max_zoom = _zoom(raw.get("maxZoom", DEFAULT_MAX_ZOOM))
    if min_zoom > max_zoom:
        raise ValueError("The lowest zoom is above the highest.")
    tile_format = raw.get("format", FORMATS[0])
    if tile_format not in FORMATS:
        raise ValueError(f"Tiles are {' or '.join(FORMATS)}.")
    return {
        "colorRamp": stops,
        "steps": bool(raw.get("steps")),
        "minZoom": min_zoom,
        "maxZoom": max_zoom,
        "format": tile_format,
    }


def _zoom(value):
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_ZOOM:
        raise ValueError(f"Zooms are whole numbers from 0 to {MAX_ZOOM}.")
    return value


def step(batch):
    """Carry the batch's PMTiles on; True while it has to wait for them.

    For once its layers are all over: they wait for its raster dataset, and
    are cancelled with the batch.
    """
    batch.refresh_from_db(fields=["status", "raster_dataset", "pmtiles"])
    state = batch.pmtiles or {}
    if not batch.pmtiles_options or state.get("state") not in ACTIVE:
        return False
    if batch.status == CngLiteBatch.Status.CANCELLING:
        _cancel(batch, state)
        return False
    if state["state"] == PENDING:
        return _submit(batch, state)
    return _poll(batch, state)


def _save(batch, state):
    CngLiteBatch.objects.filter(pk=batch.pk).update(pmtiles=state, updated_at=timezone.now())
    batch.pmtiles = state


def _fail(batch, message, s3_client=None, state=None):
    if s3_client is not None and state and state.get("uploadId"):
        _abort(s3_client, state["key"], state["uploadId"])
    logger.warning("Bulk upload %s: no PMTiles: %s", batch.id, message)
    _save(batch, {"state": FAILED, "message": message})
    return False


def _abort(s3_client, key, upload_id):
    try:
        s3_client.client.abort_multipart_upload(
            Bucket=s3_client.bucket, Key=key, UploadId=upload_id
        )
    except Exception:
        logger.warning("Couldn't abort the multipart upload of %s", key, exc_info=True)


def _cancel(batch, state):
    if state.get("uploadId") and batch.connection_id:
        _abort(
            get_s3_client(str(batch.connection_id), batch.owner), state["key"], state["uploadId"]
        )
    _save(batch, {"state": CANCELLED, "message": "PMTiles cancelled"})


def _service(batch, state=None):
    """(url, token) of the CloudNativeGIS to draw on, and its server's pk (on demand).

    (None, None, None) while there's none yet; raises ValueError if there
    won't be one.
    """
    if not batch.on_demand:
        return settings.CLOUDNATIVEGIS_URL.rstrip("/"), settings.CLOUDNATIVEGIS_API_TOKEN, None
    if state and state.get("server"):
        server = CngLiteServer.objects.filter(pk=state["server"]).first()
        if server is None or server.status != CngLiteServer.Status.READY or not server.url:
            raise ValueError("Its server is gone.")
        return server.url.rstrip("/"), server.api_token, server.pk
    free = bulk_servers.free(batch)
    if free:
        return free[0].url.rstrip("/"), free[0].api_token, free[0].pk
    if bulk_servers.gave_up(batch):
        raise ValueError(f"No server could be started: {bulk_servers.last_error(batch)}")
    bulk_servers.start_missing(batch, 1)
    return None, None, None


def _headers(token):
    return {"Authorization": f"Bearer {token}"} if token else {}


def _expiry():
    return min(settings.CLOUDNATIVEGIS_PMTILES_TIMEOUT + direct_upload.URL_MARGIN, PRESIGN_LIMIT)


def _paths(batch):
    """(dataset folder, its VRT's key, the PMTiles' key)."""
    folder = batch.raster_dataset["folder"]
    name = posixpath.basename(folder)
    return folder, f"{folder}/{name}.vrt", f"{folder}/{name}.pmtiles"


def _since(state):
    return datetime.fromisoformat(state["since"]) if state.get("since") else timezone.now()


def _submit(batch, state):
    dataset = batch.raster_dataset or {}
    # Its VRT is all they need: built, its catalog may still be to write.
    if dataset.get("state") in ACTIVE and not dataset.get("built"):
        return True
    if dataset.get("state") != DONE and not dataset.get("built"):
        return _fail(batch, "No PMTiles: the raster dataset wasn't built.")
    if batch.connection_id is None:
        return _fail(batch, "The S3 connection was deleted.")
    try:
        url, token, server = _service(batch)
    except ValueError as exc:
        return _fail(batch, str(exc))
    if url is None:
        waiting = {"state": PENDING, "message": "Waiting for a server to draw the PMTiles on"}
        if state != waiting:
            _save(batch, waiting)
        return True

    s3_client = get_s3_client(str(batch.connection_id), batch.owner)
    folder, vrt_key, key = _paths(batch)
    expiry = _expiry()
    try:
        vrt = bulk_vrt.remote_vrt(s3_client, s3_client.get_object(vrt_key), vrt_key, expiry)
    except Exception as exc:
        return _fail(batch, f"Couldn't read the dataset's VRT: {exc}")
    upload_id = s3_client.client.create_multipart_upload(
        Bucket=s3_client.bucket, Key=key, ContentType=portolan.PMTILES_MEDIA_TYPE
    )["UploadId"]
    part_size = settings.CLOUDNATIVEGIS_PMTILES_PART_SIZE
    parts = [
        s3_client.client.generate_presigned_url(
            "upload_part",
            Params={
                "Bucket": s3_client.bucket,
                "Key": key,
                "UploadId": upload_id,
                "PartNumber": number,
            },
            ExpiresIn=expiry,
        )
        for number in range(1, settings.CLOUDNATIVEGIS_PMTILES_MAX_PARTS + 1)
    ]
    payload = {
        "vrt": vrt.decode("utf-8"),
        **batch.pmtiles_options,
        "name": portolan.prettify(posixpath.basename(folder)),
        "upload": {"partSize": part_size, "parts": parts},
    }
    try:
        response = httpx.post(
            f"{url}/{ENDPOINT}", json=payload, headers=_headers(token), timeout=60
        )
    except httpx.HTTPError as exc:
        _abort(s3_client, key, upload_id)
        since = _since(state)
        if timezone.now() - since > timedelta(seconds=settings.CLOUDNATIVEGIS_PROVISIONING_TIMEOUT):
            return _fail(batch, f"Couldn't reach CloudNativeGIS: {exc}")
        _save(
            batch,
            {
                "state": PENDING,
                "message": "Couldn't reach CloudNativeGIS yet: trying again",
                "since": since.isoformat(),
            },
        )
        return True
    if response.status_code == 404:
        _abort(s3_client, key, upload_id)
        return _fail(batch, "CloudNativeGIS needs updating to a version that draws raster PMTiles.")
    try:
        response.raise_for_status()
        cng_job_id = response.json()["job_id"]
    except (httpx.HTTPError, ValueError, KeyError):
        _abort(s3_client, key, upload_id)
        return _fail(batch, f"CloudNativeGIS refused the PMTiles: {_detail(response)}")
    logger.info("Bulk upload %s: drawing PMTiles (CloudNativeGIS job %s)", batch.id, cng_job_id)
    _save(
        batch,
        {
            "state": BUILDING,
            "message": "Drawing the PMTiles",
            "progress": 0,
            "cngJobId": cng_job_id,
            "uploadId": upload_id,
            "key": key,
            "server": server,
            "startedAt": timezone.now().isoformat(),
        },
    )
    return True


def _detail(response):
    try:
        detail = response.json().get("detail")
    except ValueError:
        detail = None
    return str(detail or f"HTTP {response.status_code}")[:500]


def _poll(batch, state):
    if batch.connection_id is None:
        return _fail(batch, "The S3 connection was deleted.")
    s3_client = get_s3_client(str(batch.connection_id), batch.owner)
    started = datetime.fromisoformat(state["startedAt"])
    if timezone.now() - started > timedelta(seconds=settings.CLOUDNATIVEGIS_PMTILES_TIMEOUT):
        return _fail(
            batch,
            f"Drawing the PMTiles took longer than {settings.CLOUDNATIVEGIS_PMTILES_TIMEOUT}s.",
            s3_client,
            state,
        )
    try:
        url, token, _server = _service(batch, state)
    except ValueError as exc:
        return _fail(batch, f"Couldn't draw the PMTiles: {exc}", s3_client, state)
    try:
        response = httpx.get(
            f"{url}/api/v1/jobs/{state['cngJobId']}", headers=_headers(token), timeout=30
        )
        body = response.json()
    except (httpx.HTTPError, ValueError):
        logger.warning("Bulk upload %s: couldn't ask about its PMTiles", batch.id, exc_info=True)
        return True
    if response.status_code == 404:
        return _fail(
            batch,
            "CloudNativeGIS lost the PMTiles job (did its server restart?).",
            s3_client,
            state,
        )
    status = body.get("status")
    if status == "failed":
        return _fail(
            batch,
            f"Couldn't draw the PMTiles: {body.get('detail') or 'unknown error'}",
            s3_client,
            state,
        )
    if status == "done":
        return _finish(batch, state, s3_client, (body.get("outputs") or {}).get("pmtiles"))
    detail = body.get("detail")
    fraction = body.get("detailProgress")
    progress = (
        round(100 * fraction) if isinstance(fraction, int | float) else state.get("progress", 0)
    )
    if detail and (detail, progress) != (state.get("message"), state.get("progress")):
        _save(batch, {**state, "message": detail, "progress": progress})
    return True


def _finish(batch, state, s3_client, output):
    """Complete the upload of what CloudNativeGIS drew, check it, and list it."""
    key = state["key"]
    if not output or not output.get("parts"):
        return _fail(batch, "CloudNativeGIS reported no PMTiles.", s3_client, state)
    try:
        s3_client.client.complete_multipart_upload(
            Bucket=s3_client.bucket,
            Key=key,
            UploadId=state["uploadId"],
            MultipartUpload={
                "Parts": [
                    {"PartNumber": part["partNumber"], "ETag": part["etag"]}
                    for part in output["parts"]
                ]
            },
        )
    except Exception as exc:
        return _fail(batch, f"Couldn't complete the PMTiles' upload: {exc}", s3_client, state)
    size = s3_client.get_object_info(key)["contentLength"]
    magic = s3_client.get_object_stream(key, byte_range="bytes=0-6").read(7)
    if size != output["size"] or magic != b"PMTiles":
        s3_client.delete_object(key)
        return _fail(batch, "The PMTiles in the bucket aren't what CloudNativeGIS uploaded.")
    info = output.get("info") or {}
    try:
        _list_in_collection(s3_client, batch, key, output, info)
    except Exception:
        logger.warning("Bulk upload %s: couldn't list its PMTiles", batch.id, exc_info=True)
    zooms = f"zoom {info.get('minZoom')}-{info.get('maxZoom')}"
    _save(
        batch,
        {
            "state": DONE,
            "message": f"PMTiles of {info.get('tiles', 0):,} tiles, {zooms}: {key}",
            "key": key,
            "size": size,
            "tiles": info.get("tiles"),
        },
    )
    logger.info("Bulk upload %s: PMTiles done: %s", batch.id, key)
    return False


def _list_in_collection(s3_client, batch, key, output, info):
    """List the PMTiles in the dataset's collection.json, as its `pmtiles` asset."""
    folder = batch.raster_dataset["folder"]
    collection_key = f"{folder}/collection.json"
    collection = json.loads(s3_client.get_object(collection_key))
    title = collection.get("title") or portolan.prettify(posixpath.basename(folder))
    collection.setdefault("assets", {})[ASSET_KEY] = portolan_mosaic._asset(
        f"./{posixpath.basename(key)}",
        portolan.PMTILES_MEDIA_TYPE,
        "visual",
        f"{title}: map tiles, zoom {info.get('minZoom')}-{info.get('maxZoom')}",
        direct_upload.file_fields(output),
    )
    s3_client.put_object(
        key=collection_key,
        body=portolan_mosaic.dumps(collection),
        content_type="application/json",
    )
