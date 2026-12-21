"""Confirm a GeoPackage's vector layers and raster tables, and convert both.

A GeoPackage can hold vector layers (-> PMTiles + GeoParquet) and raster
tables (-> COG) side by side. After inspection (pmtiles.inspect_geopackage)
the user picks from both; each kind is its own conversion job, publishing
into the same Portolan sub-catalog folder.
"""

import logging

from . import background, cog, pmtiles
from .models import CngLiteJob, CngLiteJobStatus

logger = logging.getLogger(__name__)


def start_geopackage_conversion(job_id, user, layers=None, tables=None):
    """Start converting an inspected GeoPackage's chosen layers and tables.

    With only vector layers or only raster tables this is the single-kind
    conversion (pmtiles/cog.start_geopackage_conversion). With both, the
    inspected job converts the layers and a second job the tables, run one
    after the other (see _run_in_turn). Returns the started jobs, vector
    first.
    """
    layers = list(layers or [])
    tables = list(tables or [])
    if not layers and not tables:
        raise ValueError("Select at least one layer or raster table.")
    if not tables:
        return [pmtiles.start_geopackage_conversion(job_id, user, layers)]
    if not layers:
        return [cog.start_geopackage_conversion(job_id, user, tables)]

    vector = CngLiteJob.objects.filter(
        pk=job_id,
        owner=user,
        kind=pmtiles.KIND,
        status=CngLiteJobStatus.PENDING,
        layers__isnull=True,
    ).first()
    if not vector:
        raise ValueError("Job not found, or conversion was already started.")
    vector.layers = layers
    vector.save(update_fields=["layers", "updated_at"])
    raster = CngLiteJob.objects.create(
        kind=cog.KIND,
        owner_id=vector.owner_id,
        connection_id=vector.connection_id,
        bucket=vector.bucket,
        source_name=vector.source_name,
        source_key=vector.source_key,
        output_key=vector.output_key,
        input_size=vector.input_size,
        layers=tables,
        license=vector.license,
        license_url=vector.license_url,
        hetzner_server_id=vector.hetzner_server_id,
        auto_destroy=vector.auto_destroy,
        instance_server_id=vector.instance_server_id,
        # Only the first job clears a confirmed-replace folder: this one
        # publishes beside the layers the vector job just put there.
        replace_existing=False,
        depends_on=vector,
        message="Waiting for the vector layers to finish",
    )
    background.start(_run_in_turn, vector.id, raster.id)
    return [vector, raster]


@background.task
def _run_in_turn(vector_id, raster_id):
    """Convert the vector layers, then the raster tables.

    Both land in the one sub-catalog, which is the upload's Map Explorer
    layer group (see layer_groups).
    """
    with background.exclusive(vector_id, raster_id) as free:
        if free:
            _convert_in_turn(vector_id, raster_id)
        else:
            logger.info("GeoPackage jobs %s and %s are already running", vector_id, raster_id)


def _convert_in_turn(vector_id, raster_id):
    try:
        pmtiles.run_conversion(vector_id)
    except Exception:
        logger.exception("GeoPackage vector job %s failed unexpectedly", vector_id)
    finally:
        vector = CngLiteJob.objects.filter(pk=vector_id).first()
        if vector is not None:
            CngLiteJob.objects.filter(pk=raster_id).update(source_key=vector.source_key)
        cog.run_conversion(raster_id)
