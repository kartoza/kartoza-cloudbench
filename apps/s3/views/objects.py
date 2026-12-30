"""A bucket's objects: listing, deleting, presigned URLs."""

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import portolan
from ..client import get_s3_client


class S3ObjectListView(APIView):
    """List objects in a connection's bucket."""

    def get(self, request, conn_id):
        """List objects with optional prefix."""
        prefix = request.query_params.get("prefix", "")
        delimiter = request.query_params.get("delimiter", "/")
        max_keys = int(request.query_params.get("maxKeys", "1000"))
        continuation_token = request.query_params.get("continuationToken")

        try:
            client = get_s3_client(conn_id, request.user)
            result = client.list_objects(
                prefix=prefix,
                delimiter=delimiter,
                max_keys=max_keys,
                continuation_token=continuation_token,
            )
            return Response(result)
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class S3ObjectDetailView(APIView):
    """Get object details or delete object."""

    def get(self, request, conn_id, key):
        """Get object metadata."""
        try:
            client = get_s3_client(conn_id, request.user)
            info = client.get_object_info(key)
            return Response(info)
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )

    def delete(self, request, conn_id, key):
        """Delete an object, or every object under it if `key` is a folder prefix."""
        try:
            client = get_s3_client(conn_id, request.user)
            if key.endswith("/"):
                client.delete_prefix(key)
            else:
                client.delete_object(key)
                portolan.unlist_deleted_style(client, key)
            portolan.prune_root_catalog(client, key)
            return Response(status=status.HTTP_204_NO_CONTENT)
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )


class S3PresignedURLView(APIView):
    """Generate presigned URLs."""

    def post(self, request, conn_id, key):
        """Generate a presigned URL for an object."""
        expiration = request.data.get("expiration", 3600)
        method = request.data.get("method", "get_object")

        try:
            client = get_s3_client(conn_id, request.user)
            url = client.generate_presigned_url(
                key=key,
                expiration=expiration,
                method=method,
            )
            return Response({"url": url})
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_502_BAD_GATEWAY,
            )
