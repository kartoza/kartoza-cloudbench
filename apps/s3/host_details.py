"""Carrying a connection's organisation name and contact email into its published collections."""

import json
import logging
import threading

from django.db import close_old_connections

from . import background, portolan, portolan_verify
from .client import get_s3_client
from .cng_lite import host_contact_email, host_name
from .models import S3Connection

logger = logging.getLogger(__name__)

# One rewrite at a time: a later save then reads, and writes, the newer details.
_lock = threading.Lock()


def set_host(client, folder: str, name: str, email: str) -> bool:
    """Set the `host` provider of the collection in `folder`; whether it changed."""
    key = f"{folder}/collection.json"
    collection = json.loads(client.get_object(key))
    providers = collection.get("providers") or []
    host = next((p for p in providers if "host" in p.get("roles", [])), None)
    if host is None:
        return False
    updated = {**host, "name": name, "email": email}
    if not email:
        del updated["email"]
    if updated == host:
        return False
    providers[providers.index(host)] = updated
    client.put_object(
        key=key,
        body=json.dumps(collection, indent=2).encode("utf-8"),
        content_type="application/json",
    )
    return True


@background.task
def update_collections(connection_id: str) -> None:
    """Rewrite the host of every collection in the connection's catalog."""
    close_old_connections()
    try:
        with _lock:
            connection = S3Connection.objects.filter(pk=connection_id).first()
            if connection is None:
                return
            client = get_s3_client(connection_id, connection.owner)
            name = host_name(connection_id)
            email = host_contact_email(connection_id)
            changed = False
            for layer in portolan_verify.catalog_layers(client):
                try:
                    changed = set_host(client, layer["folder"], name, email) or changed
                except Exception:
                    logger.exception("Couldn't update the host of %s", layer["folder"])
            if changed:
                portolan.touch_root_catalog(client)
    except Exception:
        logger.exception("Couldn't update the collections of connection %s", connection_id)
    finally:
        close_old_connections()
