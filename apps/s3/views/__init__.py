"""Views for S3 storage management, one module per area.

- connections: S3 connections (each scoped to one bucket)
- objects: a bucket's objects, presigned URLs
- preview: file previews, the same-origin proxy, attributes, GeoJSON
- queries: DuckDB queries
- conversion: conversion tools, servers and jobs
- upload: uploads (converted or as they are), mosaics
- bulk_upload: a folder's layers, converted N at a time
- geopackage: GeoPackage layer inspection and conversion
- catalogue: the catalogue page, layer collections
- verification: Portolan checksum verification, upload targets
- styles: a layer's styles
- helpers: request parameters the views share
"""
