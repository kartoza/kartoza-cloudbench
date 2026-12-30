"""A layer's styles: its default one and any others added to it."""

import logging

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import portolan
from ..client import get_s3_client

logger = logging.getLogger(__name__)


# A style is a JSON file of a few KB; this only keeps a wrong file out of memory.
MAX_STYLE_UPLOAD_SIZE = 5 * 1024 * 1024


def _bucket_error(exc: Exception) -> Response:
    """A style change the bucket failed (refused the write, unreachable), as JSON.

    Unhandled, it would be Django's HTML error page, which the frontend can
    only report as "Unknown error".
    """
    logger.exception("Layer style request failed")
    return Response({"error": f"The bucket failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)


def _style_folder_param(value) -> str:
    return str(value or "").strip().strip("/")


class S3LayerStylesView(APIView):
    """List, add (a copy of one of its styles) and remove a layer's styles.

    `folder` is the layer's folder in the bucket. Editing a style's content
    is a plain upload to its key (see S3UploadView, portolan.record_style).
    """

    def _client(self, request, conn_id):
        try:
            return get_s3_client(conn_id, request.user), None
        except ValueError as e:
            return None, Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)

    def get(self, request, conn_id):
        folder = _style_folder_param(request.query_params.get("folder"))
        if not folder:
            return Response({"error": "folder is required"}, status=status.HTTP_400_BAD_REQUEST)
        client, error = self._client(request, conn_id)
        if error:
            return error
        try:
            return Response({"styles": portolan.layer_styles(client, folder)})
        except portolan.StyleError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return _bucket_error(e)

    def post(self, request, conn_id):
        folder = _style_folder_param(request.data.get("folder"))
        title = str(request.data.get("title") or "").strip()
        if not folder or not title:
            return Response(
                {"error": "folder and title are required"}, status=status.HTTP_400_BAD_REQUEST
            )
        copy_from = str(request.data.get("copyFrom") or portolan.DEFAULT_STYLE_ID)
        client, error = self._client(request, conn_id)
        if error:
            return error
        try:
            style = portolan.add_layer_style(client, folder, title, copy_from)
        except portolan.StyleError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return _bucket_error(e)
        return Response(style, status=status.HTTP_201_CREATED)

    def delete(self, request, conn_id):
        folder = _style_folder_param(request.query_params.get("folder"))
        style_id = str(request.query_params.get("id") or "").strip()
        if not folder or not style_id:
            return Response(
                {"error": "folder and id are required"}, status=status.HTTP_400_BAD_REQUEST
            )
        client, error = self._client(request, conn_id)
        if error:
            return error
        try:
            portolan.delete_layer_style(client, folder, style_id)
        except portolan.StyleError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            return _bucket_error(e)
        return Response(status=status.HTTP_204_NO_CONTENT)


class S3LayerStyleUploadView(APIView):
    """Upload a style file as another of a layer's styles."""

    def post(self, request, conn_id):
        folder = _style_folder_param(request.data.get("folder"))
        uploaded_file = request.FILES.get("file")
        if not folder or uploaded_file is None:
            return Response(
                {"error": "folder and file are required"}, status=status.HTTP_400_BAD_REQUEST
            )
        if uploaded_file.size > MAX_STYLE_UPLOAD_SIZE:
            return Response(
                {"error": "A style file can be at most 5 MB."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            client = get_s3_client(conn_id, request.user)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        try:
            style = portolan.upload_layer_style(
                client, folder, uploaded_file.name, uploaded_file.read()
            )
        except portolan.StyleError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:  # the bucket refused or couldn't be reached
            return _bucket_error(e)
        return Response(style, status=status.HTTP_201_CREATED)
