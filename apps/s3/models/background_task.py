"""Work the web process hands to the background worker (see apps.s3.background)."""

from django.core.serializers.json import DjangoJSONEncoder
from django.db import models


class BackgroundTask(models.Model):
    """A call for the worker to make: `name(*args)`, deleted once it has run.

    `started_at` is set when the worker claims it; one claimed by a worker
    that has since stopped is dropped when the next one starts, which
    carries its job on from its status instead (resume_conversions).
    """

    name = models.CharField(max_length=255)
    args = models.JSONField(default=list, encoder=DjangoJSONEncoder)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["started_at", "created_at"])]

    def __str__(self):
        return f"{self.name}{tuple(self.args)}"
