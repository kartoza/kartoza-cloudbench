"""Admin registration for S3 connections and CloudNativeGIS Lite jobs."""

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseNotAllowed, HttpResponseRedirect, JsonResponse
from django.template.response import TemplateResponse
from django.urls import path, reverse

from apps.core.admin import mask_secret
from apps.core.geohosting import GeoHostingError

from . import bulk, portolan_verify
from .client import get_s3_client
from .cng_lite import sweep_conversions
from .models import CngLiteBatch, CngLiteJob, CngLiteJobLog, CngLiteServer, S3Connection


@admin.register(S3Connection)
class S3ConnectionAdmin(admin.ModelAdmin):
    verbose_name = "S3 Connection"
    # Adds the "Verify checksums" button (verify_checksums_view).
    change_form_template = "admin/cloudbench_s3/s3connection/change_form.html"
    list_display = [
        "name",
        "owner",
        "endpoint",
        "bucket",
        "region",
        "use_ssl",
        "path_style",
        "is_active",
        "created_at",
    ]
    list_filter = ["use_ssl", "path_style", "is_active"]
    search_fields = ["name", "endpoint", "bucket", "owner__username"]
    readonly_fields = ["id", "masked_access_key", "masked_secret_key", "created_at", "updated_at"]
    # access_key/secret_key are encrypted at rest (see apps/core/fields.py) —
    # excluded here so the admin never displays them in plaintext, even to
    # staff; masked_* below shows just enough to recognize which key it is.
    exclude = ["access_key", "secret_key"]

    @admin.display(description="Access key")
    def masked_access_key(self, obj: S3Connection) -> str:
        return mask_secret(obj.access_key)

    @admin.display(description="Secret key")
    def masked_secret_key(self, obj: S3Connection) -> str:
        return mask_secret(obj.secret_key)

    def get_urls(self):
        verify = path(
            "<path:object_id>/verify-checksums/",
            self.admin_site.admin_view(self.verify_checksums_view),
            name="cloudbench_s3_s3connection_verify",
        )
        return [verify, *super().get_urls()]

    def verify_checksums_view(self, request, object_id):
        """Check the bucket's published layers against their recorded checksums.

        GET is the page, listing the layers. It then POSTs {folder, action} for
        one layer at a time - so a large bucket is never one long request:
        "verify" it, or "record" checksums for one published before they existed.
        """
        connection = self.get_object(request, object_id)
        if connection is None:
            raise Http404("No such S3 connection.")
        if not self.has_view_permission(request, connection):
            raise PermissionDenied
        client = get_s3_client(str(connection.pk), connection.owner)
        can_record = self.has_change_permission(request, connection)
        if request.method == "POST":
            return self._check_layer(request, client, can_record)
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET", "POST"])
        return TemplateResponse(
            request,
            "admin/cloudbench_s3/s3connection/verify_checksums.html",
            {
                **self.admin_site.each_context(request),
                "title": "Verify checksums",
                "opts": self.opts,
                "original": connection,
                "layers": portolan_verify.catalog_layers(client),
                "can_record": can_record,
            },
        )

    @staticmethod
    def _check_layer(request, client, can_record):
        folder = request.POST.get("folder", "").strip().strip("/")
        action = request.POST.get("action", "verify")
        if not folder or action not in ("verify", "record"):
            return JsonResponse({"error": "A folder and an action are required."}, status=400)
        if action == "verify":
            return JsonResponse(portolan_verify.verify_layer(client, folder))
        if not can_record:
            raise PermissionDenied
        try:
            return JsonResponse(portolan_verify.record_checksums(client, folder))
        except portolan_verify.AlreadyRecorded:
            return JsonResponse(
                {"error": "This layer already has checksums; re-publish it to replace them."},
                status=409,
            )


class CngLiteJobLogInline(admin.TabularInline):
    """The job's requests to GeoHosting / CloudNativeGIS (read-only)."""

    model = CngLiteJobLog
    extra = 0
    can_delete = False
    fields = readonly_fields = (
        "created_at",
        "step",
        "target",
        "method",
        "url",
        "status_code",
        "duration_ms",
        "error",
        "request_payload",
        "response_payload",
    )

    def has_add_permission(self, _request, _obj=None):
        return False


@admin.register(CngLiteJob)
class CngLiteJobAdmin(admin.ModelAdmin):
    verbose_name = "CloudNativeGIS Lite Job"
    inlines = [CngLiteJobLogInline]
    # Adds the "Check on quiet conversions" button (sweep_conversions_view).
    change_list_template = "admin/cloudbench_s3/cnglitejob/change_list.html"
    list_display = [
        "id",
        "kind",
        "owner",
        "bucket",
        "status",
        "progress",
        "instance_id",
        "auto_destroy",
        "created_at",
        "completed_at",
    ]
    list_select_related = ["owner", "instance_server"]
    ordering = ["-created_at"]
    list_filter = ["kind", "status", "auto_destroy"]
    search_fields = [
        "id",
        "instance_server__instance_id",
        "owner__username",
        "connection__name",
        "bucket",
        "source_name",
        "output_key",
    ]
    readonly_fields = [
        "id",
        "kind",
        "owner",
        "connection",
        "bucket",
        "source_name",
        "source_key",
        "output_key",
        "input_size",
        "output_size",
        "cloudnativegis_url",
        "masked_cloudnativegis_api_token",
        "hetzner_server_id",
        "instance_server",
        "auto_destroy",
        "cng_job_id",
        "cng_results",
        "cng_errors",
        "depends_on",
        "outcome",
        "created_at",
        "updated_at",
        "completed_at",
    ]
    # Encrypted at rest like S3Connection's keys - never shown in plaintext.
    exclude = ["cloudnativegis_api_token"]

    def get_urls(self):
        sweep = path(
            "sweep/",
            self.admin_site.admin_view(self.sweep_conversions_view),
            name="cloudbench_s3_cnglitejob_sweep",
        )
        return [sweep, *super().get_urls()]

    def sweep_conversions_view(self, request):
        """Check on every quiet conversion now - what the sweep_conversions command does.

        The checks run on in the background (they can wait on CloudNativeGIS
        and GeoHosting); the list shows how they end once refreshed.
        """
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        changelist = reverse("admin:cloudbench_s3_cnglitejob_changelist")
        if not self.has_change_permission(request):
            self.message_user(request, "You can't check on conversions.", level=messages.ERROR)
            return HttpResponseRedirect(changelist)
        count = len(sweep_conversions())
        if count:
            self.message_user(
                request,
                f"Checking on {count} quiet conversion(s) in the background: "
                "refresh the list in a moment to see how they ended.",
                level=messages.SUCCESS,
            )
        else:
            self.message_user(request, "No conversion has gone quiet: nothing to check.")
        return HttpResponseRedirect(changelist)

    @admin.display(description="CloudNativeGIS API token")
    def masked_cloudnativegis_api_token(self, obj: CngLiteJob) -> str:
        return mask_secret(obj.cloudnativegis_api_token)

    @admin.display(description="Instance ID", ordering="instance_server__instance_id")
    def instance_id(self, obj: CngLiteJob):
        """Its on-demand server's GeoHosting id, if it has one."""
        return obj.instance_server.instance_id if obj.instance_server_id else None


class CngLiteServerJobInline(admin.TabularInline):
    """The jobs that ran on the server (read-only)."""

    model = CngLiteJob
    fk_name = "instance_server"
    extra = 0
    can_delete = False
    show_change_link = True
    fields = readonly_fields = ("id", "kind", "source_name", "status", "created_at")

    def has_add_permission(self, _request, _obj=None):
        return False


@admin.register(CngLiteServer)
class CngLiteServerAdmin(admin.ModelAdmin):
    """On-demand servers, as GeoHosting last answered about them (read-only)."""

    verbose_name = "CloudNativeGIS Lite Server"
    inlines = [CngLiteServerJobInline]
    actions = ["sync_from_geohosting"]
    list_display = [
        "instance_id",
        "owner",
        "status",
        "type_id",
        "label",
        "url",
        "auto_destroy",
        "created",
        "updated_at",
    ]
    list_filter = ["status", "auto_destroy"]
    search_fields = ["instance_id", "owner__username", "url"]
    readonly_fields = [
        "instance_id",
        "owner",
        "status",
        "url",
        "masked_api_token",
        "type_id",
        "label",
        "specification",
        "error",
        "auto_destroy",
        "created",
        "created_at",
        "updated_at",
    ]
    # Encrypted at rest like the job's token - never shown in plaintext.
    exclude = ["api_token"]

    def has_add_permission(self, _request):
        return False

    @admin.action(description="Sync from GeoHosting")
    def sync_from_geohosting(self, request, queryset):
        """Ask GeoHosting about the selected servers again (see CngLiteServer.sync_from_geohosting)."""
        synced = 0
        for server in queryset.select_related("owner"):
            try:
                server.sync_from_geohosting()
            except GeoHostingError as exc:
                self.message_user(request, f"{server}: {exc}", level=messages.ERROR)
            else:
                synced += 1
        if synced:
            self.message_user(
                request, f"{synced} server(s) synced from GeoHosting.", level=messages.SUCCESS
            )

    @admin.display(description="API token")
    def masked_api_token(self, obj: CngLiteServer) -> str:
        return mask_secret(obj.api_token)


@admin.register(CngLiteBatch)
class CngLiteBatchAdmin(admin.ModelAdmin):
    """Bulk uploads (read-only), with their raster dataset or VRT to rebuild."""

    actions = ["rebuild_vrt", "rebuild_vrt_force", "redraw_pmtiles"]
    list_display = [
        "id",
        "owner",
        "status",
        "source_prefix",
        "destination_prefix",
        "build",
        "pmtiles_state",
        "created_at",
        "completed_at",
    ]
    list_filter = ["status"]
    search_fields = ["id", "owner__username", "source_prefix", "destination_prefix"]

    def get_readonly_fields(self, _request, _obj=None):
        return [field.name for field in self.model._meta.fields]

    def has_add_permission(self, _request):
        return False

    @admin.display(description="Dataset / VRT")
    def build(self, obj: CngLiteBatch) -> str:
        build = obj.raster_dataset or (obj.vrt if obj.create_vrt else {})
        if not build:
            return "-"
        kind = "Dataset" if obj.raster_dataset else "VRT"
        return f"{kind} {build.get('state')}: {build.get('message', '')}".rstrip(": ")

    @admin.display(description="PMTiles")
    def pmtiles_state(self, obj: CngLiteBatch) -> str:
        if not obj.pmtiles:
            return "-"
        return f"{obj.pmtiles.get('state')}: {obj.pmtiles.get('message', '')}".rstrip(": ")

    def _rebuild(self, request, queryset, force):
        started = 0
        for batch in queryset:
            try:
                bulk.rebuild_vrt(batch, force=force)
            except ValueError as exc:
                self.message_user(request, f"{batch.id}: {exc}", level=messages.ERROR)
            else:
                started += 1
        if started:
            self.message_user(
                request,
                f"Rebuilding {started} dataset(s)/VRT(s) in the background: "
                "reload this page to see how it goes.",
                level=messages.SUCCESS,
            )

    @admin.action(description="Rebuild dataset / VRT")
    def rebuild_vrt(self, request, queryset):
        self._rebuild(request, queryset, force=False)

    @admin.action(description="Rebuild dataset / VRT, even if stuck building")
    def rebuild_vrt_force(self, request, queryset):
        self._rebuild(request, queryset, force=True)

    @admin.action(description="Draw PMTiles again")
    def redraw_pmtiles(self, request, queryset):
        started = 0
        for batch in queryset:
            try:
                bulk.redraw_pmtiles(batch)
            except ValueError as exc:
                self.message_user(request, f"{batch.id}: {exc}", level=messages.ERROR)
            else:
                started += 1
        if started:
            self.message_user(
                request,
                f"Drawing the PMTiles of {started} bulk upload(s) again: "
                "reload this page to see how it goes.",
                level=messages.SUCCESS,
            )
