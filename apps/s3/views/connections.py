"""S3 connections: each scoped to one bucket."""

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import background, host_details
from ..client import S3Client, S3ClientManager, get_s3_client
from ..models import S3Connection


def _get_owned_connection(request, conn_id):
    """Looks up a connection owned by the requesting user, or None."""
    try:
        return S3Connection.objects.filter(owner=request.user, id=conn_id).first()
    except (ValueError, ValidationError):
        return None


def _clean_contact_email(value):
    """A connection's contact email, stripped: "" if blank, None if invalid."""
    email = (value or "").strip()
    if not email:
        return ""
    try:
        validate_email(email)
    except ValidationError:
        return None
    return email


def _clean_organisation_name(value):
    return str(value or "").strip()[:255]


# The settings that decide whether a connection can reach its bucket.
_CONNECTIVITY_FIELDS = (
    "endpoint",
    "bucket",
    "access_key",
    "secret_key",
    "region",
    "use_ssl",
    "path_style",
)


def _unreachable_response(conn: S3Connection) -> Response | None:
    """A 400 if `conn`'s settings can't reach its bucket; None if they can.

    A connection is only saved once it works: one that can't connect would
    just fail later, in every listing, upload and preview that uses it.
    """
    try:
        client = S3Client(
            endpoint=conn.endpoint,
            bucket=conn.bucket,
            access_key=conn.access_key,
            secret_key=conn.secret_key,
            region=conn.region,
            use_ssl=conn.use_ssl,
            path_style=conn.path_style,
        )
        success, message = client.test_connection()
    except Exception as e:  # e.g. an endpoint that isn't a valid URL
        success, message = False, str(e)
    if success:
        return None
    return Response(
        {"error": f"Couldn't connect to the bucket: {message}"},
        status=status.HTTP_400_BAD_REQUEST,
    )


class S3ConnectionListView(APIView):
    """List and create S3 connections.

    A connection is scoped to exactly one bucket (see S3Connection).
    """

    def get(self, request):
        """List all S3 connections."""
        connections = S3Connection.objects.filter(owner=request.user)
        return Response(
            [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "endpoint": c.endpoint,
                    "bucket": c.bucket,
                    "region": c.region,
                    "useSSL": c.use_ssl,
                    "pathStyle": c.path_style,
                    "contactEmail": c.contact_email,
                    "organisationName": c.organisation_name,
                }
                for c in connections
            ]
        )

    def post(self, request):
        """Create a new S3 connection."""
        data = request.data
        bucket = data.get("bucket", "").strip()
        if not bucket:
            return Response(
                {"error": "Bucket is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        contact_email = _clean_contact_email(data.get("contactEmail"))
        if contact_email is None:
            return Response(
                {"error": "Contact email is not a valid email address"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        conn = S3Connection(
            owner=request.user,
            name=data.get("name", ""),
            endpoint=data.get("endpoint", ""),
            bucket=bucket,
            access_key=data.get("accessKey", ""),
            secret_key=data.get("secretKey", ""),
            region=data.get("region", "us-east-1"),
            use_ssl=data.get("useSSL", True),
            path_style=data.get("pathStyle", True),
            contact_email=contact_email,
            organisation_name=_clean_organisation_name(data.get("organisationName")),
        )
        unreachable = _unreachable_response(conn)
        if unreachable:
            return unreachable
        conn.save()

        return Response(
            {
                "id": str(conn.id),
                "name": conn.name,
                "endpoint": conn.endpoint,
                "bucket": conn.bucket,
            },
            status=status.HTTP_201_CREATED,
        )


class S3ConnectionTestView(APIView):
    """Test S3 connection without saving."""

    def post(self, request):
        """Test connection parameters."""
        data = request.data
        bucket = data.get("bucket", "").strip()
        if not bucket:
            return Response(
                {"status": "error", "message": "Bucket is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        access_key = data.get("accessKey") or ""
        secret_key = data.get("secretKey") or ""
        # Editing a saved connection: the dialog never receives its keys, so
        # it leaves them out unless retyped — fall back to the saved ones.
        conn_id = data.get("connectionId")
        if conn_id and not (access_key and secret_key):
            saved = _get_owned_connection(request, conn_id)
            if not saved:
                return Response(
                    {"error": "Connection not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            access_key = access_key or saved.access_key
            secret_key = secret_key or saved.secret_key

        client = S3Client(
            endpoint=data.get("endpoint", ""),
            bucket=bucket,
            access_key=access_key,
            secret_key=secret_key,
            region=data.get("region", "us-east-1"),
            use_ssl=data.get("useSSL", True),
            path_style=data.get("pathStyle", True),
        )

        success, message = client.test_connection()

        if success:
            return Response({"status": "success", "message": message})
        return Response(
            {"status": "error", "message": message},
            status=status.HTTP_400_BAD_REQUEST,
        )


class S3ConnectionDetailView(APIView):
    """Get, update, or delete an S3 connection."""

    def get(self, request, conn_id):
        """Get connection details."""
        conn = _get_owned_connection(request, conn_id)
        if not conn:
            return Response(
                {"error": "Connection not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        return Response(
            {
                "connection": {
                    "id": str(conn.id),
                    "name": conn.name,
                    "endpoint": conn.endpoint,
                    "bucket": conn.bucket,
                    "region": conn.region,
                    "useSSL": conn.use_ssl,
                    "pathStyle": conn.path_style,
                    "contactEmail": conn.contact_email,
                    "organisationName": conn.organisation_name,
                }
            }
        )

    def put(self, request, conn_id):
        """Update a connection."""
        conn = _get_owned_connection(request, conn_id)
        if not conn:
            return Response(
                {"error": "Connection not found"},
                status=status.HTTP_404_NOT_FOUND,
            )

        data = request.data
        saved = {field: getattr(conn, field) for field in _CONNECTIVITY_FIELDS}
        host_before = (conn.organisation_name, conn.contact_email)
        conn.name = data.get("name", conn.name)
        conn.endpoint = data.get("endpoint", conn.endpoint)
        if data.get("bucket", "").strip():
            conn.bucket = data["bucket"].strip()
        # The edit dialog never receives the existing accessKey/secretKey back
        # from the API, so it always submits them as "" unless the user
        # retypes them. Treat blank as "leave unchanged" instead of wiping
        # the credential.
        if data.get("accessKey"):
            conn.access_key = data["accessKey"]
        if data.get("secretKey"):
            conn.secret_key = data["secretKey"]
        conn.region = data.get("region", conn.region)
        conn.use_ssl = data.get("useSSL", conn.use_ssl)
        conn.path_style = data.get("pathStyle", conn.path_style)
        if "contactEmail" in data:
            contact_email = _clean_contact_email(data["contactEmail"])
            if contact_email is None:
                return Response(
                    {"error": "Contact email is not a valid email address"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            conn.contact_email = contact_email
        if "organisationName" in data:
            conn.organisation_name = _clean_organisation_name(data["organisationName"])
        # Renaming, or new host details, needs no re-test.
        if any(getattr(conn, field) != value for field, value in saved.items()):
            unreachable = _unreachable_response(conn)
            if unreachable:
                return unreachable
        conn.save()

        # Clear cached client
        S3ClientManager().remove_client(conn_id, request.user)

        if (conn.organisation_name, conn.contact_email) != host_before:
            background.start(host_details.update_collections, str(conn.id))

        return Response({"status": "updated"})

    def delete(self, request, conn_id):
        """Delete a connection."""
        conn = _get_owned_connection(request, conn_id)
        if not conn:
            return Response(
                {"error": "Connection not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        conn.delete()

        # Clear cached client
        S3ClientManager().remove_client(conn_id, request.user)

        return Response(status=status.HTTP_204_NO_CONTENT)


class S3ConnectionTestExistingView(APIView):
    """Test an existing S3 connection."""

    def post(self, request, conn_id):
        """Test the connection."""
        try:
            client = get_s3_client(conn_id, request.user)
            success, message = client.test_connection()

            if success:
                return Response({"status": "success", "message": message})
            return Response(
                {"status": "error", "message": message},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
