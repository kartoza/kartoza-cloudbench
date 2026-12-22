"""URL configuration for S3 app."""

from django.urls import path, re_path

from .views import (
    bulk_upload,
    catalogue,
    connections,
    conversion,
    geopackage,
    objects,
    preview,
    queries,
    styles,
    upload,
    verification,
)

urlpatterns = [
    # S3 Connections (each connection is scoped to one bucket)
    path(
        "s3/connections",
        connections.S3ConnectionListView.as_view(),
        name="s3-connection-list",
    ),
    path(
        "s3/connections/test",
        connections.S3ConnectionTestView.as_view(),
        name="s3-connection-test",
    ),
    path(
        "s3/connections/<str:conn_id>",
        connections.S3ConnectionDetailView.as_view(),
        name="s3-connection-detail",
    ),
    path(
        "s3/connections/<str:conn_id>/test",
        connections.S3ConnectionTestExistingView.as_view(),
        name="s3-connection-test-existing",
    ),
    # Objects
    path(
        "s3/objects/<str:conn_id>",
        objects.S3ObjectListView.as_view(),
        name="s3-object-list",
    ),
    re_path(
        r"^s3/objects/(?P<conn_id>[^/]+)/(?P<key>.+)$",
        objects.S3ObjectDetailView.as_view(),
        name="s3-object-detail",
    ),
    # Preview and Proxy
    re_path(
        r"^s3/preview/(?P<conn_id>[^/]+)/(?P<key>.+)$",
        preview.S3PreviewView.as_view(),
        name="s3-preview",
    ),
    re_path(
        r"^s3/proxy/(?P<conn_id>[^/]+)/(?P<key>.+)$",
        preview.S3ProxyView.as_view(),
        name="s3-proxy",
    ),
    path(
        "s3/attributes/<str:conn_id>",
        preview.S3AttributesView.as_view(),
        name="s3-attributes",
    ),
    re_path(
        r"^s3/geojson/(?P<conn_id>[^/]+)/(?P<key>.+)$",
        preview.S3GeoJSONView.as_view(),
        name="s3-geojson",
    ),
    # DuckDB
    path(
        "s3/duckdb/",
        queries.S3DuckDBQueryView.as_view(),
        name="s3-duckdb-query",
    ),
    # The query panel, on one file (?key=)
    path(
        "s3/duckdb/geojson/<str:conn_id>",
        queries.S3DuckDBGeoJSONView.as_view(),
        name="s3-duckdb-geojson",
    ),
    path(
        "s3/duckdb/<str:conn_id>",
        queries.S3DuckDBFileView.as_view(),
        name="s3-duckdb-file",
    ),
    # Conversion
    path(
        "s3/conversion/tools",
        conversion.S3ConversionToolsView.as_view(),
        name="s3-conversion-tools",
    ),
    path(
        "s3/conversion/servers",
        conversion.S3ConversionServersView.as_view(),
        name="s3-conversion-servers",
    ),
    path(
        "s3/conversion/jobs",
        conversion.S3ConversionJobsView.as_view(),
        name="s3-conversion-jobs",
    ),
    path(
        "s3/conversion/jobs/<str:job_id>",
        conversion.S3ConversionJobsView.as_view(),
        name="s3-conversion-job-detail",
    ),
    # CloudNativeGIS calling back about a conversion: signed, no user (see
    # apps.s3.cng_callback). Its URL is what CLOUDNATIVEGIS_CALLBACK_URL is for.
    path(
        "s3/conversion/callback/<uuid:job_id>",
        conversion.CngCallbackView.as_view(),
        name="s3-conversion-callback",
    ),
    # Bulk upload: a folder's layers, converted N at a time
    path(
        "s3/bulk/folders/<str:conn_id>",
        bulk_upload.S3BulkFoldersView.as_view(),
        name="s3-bulk-folders",
    ),
    path(
        "s3/bulk/preview/<str:conn_id>",
        bulk_upload.S3BulkPreviewView.as_view(),
        name="s3-bulk-preview",
    ),
    path(
        "s3/bulk/start/<str:conn_id>",
        bulk_upload.S3BulkStartView.as_view(),
        name="s3-bulk-start",
    ),
    path("s3/bulk", bulk_upload.S3BulkListView.as_view(), name="s3-bulk-list"),
    path(
        "s3/bulk/<str:batch_id>",
        bulk_upload.S3BulkDetailView.as_view(),
        name="s3-bulk-detail",
    ),
    path(
        "s3/bulk/<str:batch_id>/retry",
        bulk_upload.S3BulkRetryView.as_view(),
        name="s3-bulk-retry",
    ),
    path(
        "s3/bulk/<str:batch_id>/restart",
        bulk_upload.S3BulkRestartView.as_view(),
        name="s3-bulk-restart",
    ),
    # Upload
    path(
        "s3/upload/<str:conn_id>",
        upload.S3UploadView.as_view(),
        name="s3-upload",
    ),
    path(
        "s3/mosaic/<str:conn_id>",
        upload.S3MosaicUploadView.as_view(),
        name="s3-mosaic-upload",
    ),
    # Presigned URLs
    re_path(
        r"^s3/presigned/(?P<conn_id>[^/]+)/(?P<key>.+)$",
        objects.S3PresignedURLView.as_view(),
        name="s3-presigned-url",
    ),
    # GeoPackage layer inspection + confirmation (pmtiles only)
    path(
        "s3/gpkg/inspect/<str:conn_id>",
        geopackage.S3GeoPackageInspectView.as_view(),
        name="s3-gpkg-inspect",
    ),
    path(
        "s3/gpkg/inspect-complete/<str:conn_id>",
        geopackage.S3GeoPackageInspectCompleteView.as_view(),
        name="s3-gpkg-inspect-complete",
    ),
    path(
        "s3/gpkg/convert/<str:job_id>",
        geopackage.S3GeoPackageConvertView.as_view(),
        name="s3-gpkg-convert",
    ),
    # Portolan catalog checksum verification
    path(
        "s3/portolan/layers/<str:conn_id>",
        verification.S3PortolanLayersView.as_view(),
        name="s3-portolan-layers",
    ),
    path(
        "s3/portolan/verify/<str:conn_id>",
        verification.S3PortolanVerifyView.as_view(),
        name="s3-portolan-verify",
    ),
    path(
        "s3/portolan/target/<str:conn_id>",
        verification.S3PortolanTargetView.as_view(),
        name="s3-portolan-target",
    ),
    path(
        "s3/portolan/record/<str:conn_id>",
        verification.S3PortolanRecordView.as_view(),
        name="s3-portolan-record",
    ),
    # A layer's styles (?folder=)
    path(
        "s3/styles/<str:conn_id>",
        styles.S3LayerStylesView.as_view(),
        name="s3-layer-styles",
    ),
    path(
        "s3/styles/<str:conn_id>/upload",
        styles.S3LayerStyleUploadView.as_view(),
        name="s3-layer-style-upload",
    ),
    # Layer collections (grouped layers from one GeoPackage upload)
    path("s3/catalogue", catalogue.S3CatalogueView.as_view(), name="s3-catalogue"),
    path(
        "s3/collections",
        catalogue.S3LayerCollectionListView.as_view(),
        name="s3-collection-list",
    ),
    path(
        "s3/collections/<str:collection_id>",
        catalogue.S3LayerCollectionDetailView.as_view(),
        name="s3-collection-detail",
    ),
]
