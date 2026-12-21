"""Run CloudBench's background work: the worker container's command.

With CLOUDBENCH_BACKGROUND=worker the web process hands conversions, bulk
uploads, GeoPackage staging and the like to this process through the
database (apps.s3.background), so they carry on whatever happens to the web
server. On start it drops the tasks a previous worker didn't finish and
carries their jobs on from their statuses (as resume_conversions does),
then runs every task saved since, and checks on quiet conversions every
--sweep-every seconds (as sweep_conversions does). Run one only.

Usage:
    python manage.py run_worker
    python manage.py run_worker --sweep-every 60 --heartbeat /tmp/cloudbench-worker
"""

import logging
import os
import signal
import sys
import threading
import time
from pathlib import Path

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.s3 import background
from apps.s3.bulk import resume_batches
from apps.s3.cng_lite import resume_interrupted_conversions
from apps.s3.models import BackgroundTask

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run CloudBench's background work (the worker container)."

    def add_arguments(self, parser):
        parser.add_argument(
            "--sweep-every",
            type=int,
            default=int(os.environ.get("CLOUDNATIVEGIS_SWEEP_INTERVAL", "60")),
            metavar="SECONDS",
            help="Check on quiet conversions every SECONDS seconds (0: never).",
        )
        parser.add_argument(
            "--heartbeat",
            default="",
            metavar="PATH",
            help="A file to touch at every look for work, for a health check.",
        )

    def handle(self, *_args, sweep_every=60, heartbeat="", **_options):
        signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
        background.become_worker()
        dropped = background.drop_interrupted()
        if dropped:
            self.stdout.write(f"Dropped {dropped} task(s) the last worker didn't finish.")
        skip = {
            str(arg)
            for args in BackgroundTask.objects.values_list("args", flat=True)
            for arg in args
        }
        threading.Thread(target=self.resume, args=(skip,), daemon=True).start()
        if sweep_every > 0:
            threading.Thread(
                target=call_command,
                args=("sweep_conversions",),
                kwargs={"every": sweep_every},
                daemon=True,
            ).start()
        self.stdout.write("Running CloudBench's background work.")
        heartbeat = Path(heartbeat) if heartbeat else None
        while True:
            try:
                background.run_waiting()
                if heartbeat:
                    heartbeat.touch()
            except Exception:
                logger.exception("Couldn't start the waiting background tasks")
            finally:
                close_old_connections()
            time.sleep(settings.CLOUDBENCH_WORKER_POLL_INTERVAL)

    def resume(self, skip):
        try:
            count = resume_interrupted_conversions(skip=skip)
            self.stdout.write(f"Resumed {count} CloudNativeGIS conversion(s).")
            batches = resume_batches()
            self.stdout.write(f"Resumed {batches} bulk upload(s).")
        except Exception:
            logger.exception("Couldn't resume the interrupted conversions")
        finally:
            close_old_connections()
