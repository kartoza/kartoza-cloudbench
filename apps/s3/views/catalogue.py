"""The catalogue page and layer collections (a GeoPackage's layers)."""

from django.core.exceptions import ValidationError
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import layer_groups


class S3CatalogueView(APIView):
    """Every S3 connection's layers and GeoPackage groups, for the catalogue page."""

    def get(self, request):
        return Response(layer_groups.catalogue(request.user))


class S3LayerCollectionListView(APIView):
    """List the user's layer groups: one per GeoPackage published to a bucket.

    Read from each bucket's Portolan catalog (see apps.s3.layer_groups).
    """

    def get(self, request):
        try:
            groups = layer_groups.list_groups(
                request.user,
                connection_id=request.query_params.get("connectionId"),
                bucket=request.query_params.get("bucket"),
            )
        except (ValueError, ValidationError):  # a malformed connectionId
            groups = []
        return Response([{k: v for k, v in group.items() if k != "items"} for group in groups])


class S3LayerCollectionDetailView(APIView):
    """A single layer group with its full layer list."""

    def get(self, request, collection_id):
        group = layer_groups.get_group(request.user, collection_id)
        if not group:
            return Response({"error": "Collection not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(group)
