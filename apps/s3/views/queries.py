"""DuckDB queries on a bucket's files."""

import duckdb
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from ..client import get_s3_client
from ..duckdb import data_table_info, get_duckdb_engine, query_data, query_data_geojson


class S3DuckDBQueryView(APIView):
    """Execute DuckDB queries on S3 data."""

    def post(self, request):
        """Execute a DuckDB query.

        Expected body:
        {
            "connectionId": "s3-conn-id",
            "query": "SELECT * FROM read_parquet('s3://bucket/file.parquet')",
            "limit": 1000
        }
        """
        conn_id = request.data.get("connectionId")
        query = request.data.get("query")
        limit = request.data.get("limit", 1000)

        if not query:
            return Response(
                {"error": "Query is required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            engine = get_duckdb_engine()
            result = engine.execute_query(query, conn_id, limit, user=request.user)
            return Response(result)
        except ValueError as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_404_NOT_FOUND,
            )
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_400_BAD_REQUEST,
            )


class _DuckDBFileMixin:
    """The query panel's file: the Parquet/GeoParquet ``?key=``, called ``data``."""

    MAX_LIMIT = 1000

    def _source(self, request, conn_id):
        key = request.query_params.get("key", "")
        if not key.lower().endswith((".parquet", ".geoparquet")):
            raise ValueError("Only Parquet and GeoParquet files can be queried.")
        return f"s3://{get_s3_client(conn_id, request.user).bucket}/{key}"


class S3DuckDBFileView(_DuckDBFileMixin, APIView):
    """The query panel (DuckDBQueryPanel) on one file.

    GET -> its columns, row count, geometry column, bbox and sample queries.
    POST {sql, limit, offset} -> one page of the query's rows.
    """

    def get(self, request, conn_id):
        try:
            source = self._source(request, conn_id)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(data_table_info(source, conn_id, request.user))
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            return Response({"error": str(e)}, status=status.HTTP_502_BAD_GATEWAY)

    def post(self, request, conn_id):
        try:
            source = self._source(request, conn_id)
            limit = max(1, min(int(request.data.get("limit") or 100), self.MAX_LIMIT))
            offset = max(0, int(request.data.get("offset") or 0))
        except (ValueError, TypeError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        sql = request.data.get("sql") or ""
        try:
            result = query_data(source, sql, conn_id, request.user, limit, offset)
        except duckdb.Error as e:
            # The user's SQL: its error is the answer, shown in the panel.
            return Response({"error": str(e), "sql": sql}, status=status.HTTP_400_BAD_REQUEST)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({**result, "sql": sql})


class S3DuckDBGeoJSONView(_DuckDBFileMixin, APIView):
    """POST {sql, limit} -> the query's rows as a GeoJSON FeatureCollection (the panel's map)."""

    def post(self, request, conn_id):
        try:
            source = self._source(request, conn_id)
            limit = max(1, min(int(request.data.get("limit") or 1000), self.MAX_LIMIT))
        except (ValueError, TypeError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        try:
            return Response(
                query_data_geojson(
                    source, request.data.get("sql") or "", conn_id, request.user, limit
                )
            )
        except (duckdb.Error, ValueError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
