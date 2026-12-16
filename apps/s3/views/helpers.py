"""Request parameters the S3 views share (replace, license, CloudNativeGIS server)."""

import uuid

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator
from rest_framework import status
from rest_framework.response import Response

from .. import portolan
from ..models import CngLiteServer


def _wants_replace(data):
    return str(data.get("replace", "false")).lower() == "true"


def _requested_auto_destroy(data):
    """Whether a conversion's on-demand server is deleted once it's done.

    `autoDestroy`, true unless it's "false" (see CngLiteJob.auto_destroy).
    """
    return str(data.get("autoDestroy", "true")).lower() != "false"


def _target_exists_response(exc):
    """409 for an upload that would overwrite an existing layer (see TargetExists)."""
    what = "layer group" if exc.is_group else "layer"
    return Response(
        {
            "error": f"A {what} already exists at {exc.folder}/. Confirm to replace it.",
            "conflict": {"folder": exc.folder, "kind": what},
        },
        status=status.HTTP_409_CONFLICT,
    )


def _requested_license(data):
    """(license id, license URL) from an upload request.

    The id is normalised for Portolan (blank or the forbidden "proprietary"
    become "other"); the URL — only kept for "other", the one license that
    needs a link — is "" if blank, or None if it isn't a valid http(s) URL.
    """
    license_id = portolan.normalize_license(data.get("license"))
    license_url = (data.get("licenseUrl") or "").strip()
    if license_id != "other" or not license_url:
        return license_id, ""
    try:
        URLValidator(schemes=["http", "https"])(license_url)
    except ValidationError:
        return license_id, None
    return license_id, license_url


def _requested_server_type_id(data):
    """The server type picked for a conversion's on-demand server.

    Required with CLOUDNATIVEGIS_ON_DEMAND - `serverTypeId`, the `id` of
    one of the tools' cloudnativegis.servers - and ignored (None) without
    it. Raises ValueError if it's missing or not an id; whether it's one
    GeoHosting has enabled, GeoHosting checks.
    """
    if not settings.CLOUDNATIVEGIS_ON_DEMAND:
        return None
    try:
        server_type_id = int(data.get("serverTypeId") or 0)
    except (TypeError, ValueError):
        server_type_id = 0
    if server_type_id <= 0:
        raise ValueError("Pick a server to run the conversion on.")
    return server_type_id


def _requested_server(data, user):
    """The CngLiteJob fields for a conversion's on-demand server.

    With `instanceServerId`, one of `user`'s running servers that isn't
    auto_destroy (see S3ConversionServersView): the job runs on it, and
    leaves it running. Otherwise a new one, started as `serverTypeId`
    (see _requested_server_type_id), and deleted once it's done unless
    `autoDestroy` is "false". Nothing without CLOUDNATIVEGIS_ON_DEMAND.
    Raises ValueError for a server that can't be had.
    """
    if not settings.CLOUDNATIVEGIS_ON_DEMAND:
        return {}
    instance_id = data.get("instanceServerId")
    if instance_id:
        try:
            instance_id = uuid.UUID(str(instance_id))
        except ValueError:
            instance_id = None
        server = (
            CngLiteServer.objects.filter(
                owner=user,
                instance_id=instance_id,
                status__in=CngLiteServer.RUNNING,
                auto_destroy=False,
            ).first()
            if instance_id
            else None
        )
        if server is None:
            raise ValueError("That server can't run this conversion: pick another, or a new one.")
        return {
            "instance_server": server,
            "hetzner_server_id": server.type_id,
            "auto_destroy": False,
        }
    return {
        "hetzner_server_id": _requested_server_type_id(data),
        "auto_destroy": _requested_auto_destroy(data),
    }
