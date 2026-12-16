"""Portolan catalog checks: verifying and recording checksums, upload targets."""

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import portolan_verify
from ..client import get_s3_client
from ..cng_lite import folder_exists, target_folder


class S3PortolanLayersView(APIView):
    """The layers a connection's bucket catalog lists (for verifying them one by one)."""

    def get(self, request, conn_id):
        try:
            client = get_s3_client(conn_id, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        return Response({"layers": portolan_verify.catalog_layers(client)})


class S3PortolanVerifyView(APIView):
    """Re-hash one published layer's files and compare with its collection.json.

    One layer per request, so the frontend can show progress and a large
    bucket never becomes one long request.
    """

    def post(self, request, conn_id):
        folder = str(request.data.get("folder") or "").strip().strip("/")
        if not folder:
            return Response({"error": "folder is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            client = get_s3_client(conn_id, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        return Response(portolan_verify.verify_layer(client, folder))


class S3PortolanRecordView(APIView):
    """Record checksums for one layer published before they existed.

    From its files as they are now; refused (409) for a layer that already
    has checksums, since re-recording would accept any change since.
    """

    def post(self, request, conn_id):
        folder = str(request.data.get("folder") or "").strip().strip("/")
        if not folder:
            return Response({"error": "folder is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            client = get_s3_client(conn_id, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        try:
            return Response(portolan_verify.record_checksums(client, folder))
        except portolan_verify.AlreadyRecorded:
            return Response(
                {"error": "This layer already has checksums; re-publish it to replace them."},
                status=status.HTTP_409_CONFLICT,
            )


class S3PortolanTargetView(APIView):
    """Where an upload would be published, and whether that folder already exists.

    Lets the upload dialog ask before sending the file, rather than the
    upload itself being refused (409) after transferring it.
    """

    def post(self, request, conn_id):
        filename = str(request.data.get("filename") or "").strip()
        if not filename:
            return Response({"error": "filename is required"}, status=status.HTTP_400_BAD_REQUEST)
        key = str(request.data.get("key") or "").strip() or filename
        try:
            client = get_s3_client(conn_id, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        try:
            folder = target_folder(key, filename)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {
                "folder": folder,
                "exists": folder_exists(client, folder),
                "kind": "layer group" if filename.lower().endswith(".gpkg") else "layer",
            }
        )
