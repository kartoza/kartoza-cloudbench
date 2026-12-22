"""Running conversions, bulk uploads and the like in the background.

With CLOUDBENCH_BACKGROUND = "inline", start() runs the call in a thread of
this process, as it always has. With "worker", the web process saves it as
a BackgroundTask instead, and the worker (manage.py run_worker) - the same
image, in its own container - runs it in a thread of its own; so recycling
or restarting the web server no longer cuts any of it short. Anything the
worker starts itself runs in a thread there.

There must be one worker: it resumes every job a restart interrupted, as
if nothing else were running any. A call started for a job already running
in this process (see `exclusive`) is skipped, so a task saved just before
the worker started and that resume can't both run one job.
"""

import logging
import threading
from contextlib import contextmanager
from threading import Lock, get_ident

from django.conf import settings
from django.db import close_old_connections
from django.utils import timezone
from django.utils.module_loading import import_string

from .models import BackgroundTask

logger = logging.getLogger(__name__)

WORKER = "worker"

_in_worker = False
_held = {}
_held_lock = Lock()


def task(func):
    """Mark `func` as one the worker may run."""
    func.background_task = True
    return func


def become_worker():
    """Run what this process starts itself, from now on (the worker)."""
    global _in_worker  # noqa: PLW0603 - set once, at the worker's start
    _in_worker = True


def hands_off():
    """Whether start() saves its calls for the worker rather than running them."""
    return settings.CLOUDBENCH_BACKGROUND == WORKER and not _in_worker


def start(func, *args):
    """Run `func(*args)` in the background: a thread here, or the worker's (see hands_off)."""
    if not hands_off():
        threading.Thread(target=func, args=args, daemon=True).start()
        return
    if not getattr(func, "background_task", False):
        raise ValueError(f"{func.__qualname__} isn't a background task.")
    BackgroundTask.objects.create(name=f"{func.__module__}.{func.__qualname__}", args=list(args))


@contextmanager
def exclusive(*keys):
    """Hold `keys` (job/batch ids) for this thread; yields False if another thread holds one.

    The same thread may hold them again (yielding True), e.g. a GeoPackage's
    two jobs run one after the other.
    """
    keys = [str(key) for key in keys]
    me = get_ident()
    with _held_lock:
        free = all(_held.get(key, me) == me for key in keys)
        taken = [key for key in keys if key not in _held] if free else []
        for key in taken:
            _held[key] = me
    try:
        yield free
    finally:
        with _held_lock:
            for key in taken:
                del _held[key]


def drop_interrupted():
    """Delete the tasks a worker claimed and didn't finish; returns how many.

    For the worker's start, before resume_conversions carries their jobs on
    from where their statuses say they got to.
    """
    count, _ = BackgroundTask.objects.filter(started_at__isnull=False).delete()
    return count


def run_waiting():
    """Claim every task waiting, oldest first, and run each in a thread; returns how many."""
    started = 0
    for waiting in BackgroundTask.objects.filter(started_at__isnull=True):
        claimed = BackgroundTask.objects.filter(pk=waiting.pk, started_at__isnull=True).update(
            started_at=timezone.now()
        )
        if claimed:
            threading.Thread(target=_run, args=(waiting,), daemon=True).start()
            started += 1
    return started


def _run(waiting):
    close_old_connections()
    try:
        func = import_string(waiting.name)
        if not getattr(func, "background_task", False):
            raise ValueError(f"{waiting.name} isn't a background task.")
        func(*waiting.args)
    except Exception:
        logger.exception("Background task %s (%s) failed", waiting.pk, waiting)
    finally:
        try:
            BackgroundTask.objects.filter(pk=waiting.pk).delete()
        finally:
            close_old_connections()
