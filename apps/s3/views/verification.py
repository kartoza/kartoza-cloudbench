"""Where an upload would be published in the bucket's Portolan catalog."""

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..client import get_s3_client
from ..cng_lite import folder_exists, target_folder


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
