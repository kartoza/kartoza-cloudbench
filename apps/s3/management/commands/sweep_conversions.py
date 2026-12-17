"""Check on the CloudNativeGIS conversions that have gone quiet (see cng_lite.sweep_conversions).

Asks CloudNativeGIS about a conversion still waiting for a callback, fails
one that stopped reporting and gives up on a GeoPackage left awaiting layer
selection - deleting their on-demand servers - when nobody has the Jobs list
open to do it. Safe to run alongside the web server and itself.

Usage:
    python manage.py sweep_conversions             # once, waiting for it to finish
    python manage.py sweep_conversions --every 60  # every 60 seconds, until stopped
"""

import logging
import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from apps.s3.cng_lite import sweep_conversions

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Check on the CloudNativeGIS conversions that have gone quiet."

    def add_arguments(self, parser):
        parser.add_argument(
            "--every",
            type=int,
            default=0,
            metavar="SECONDS",
            help="Sweep every SECONDS seconds until stopped, instead of once.",
        )

    def handle(self, *_args, every=0, **_options):
        if every <= 0:
            threads = sweep_conversions()
            for thread in threads:
                thread.join()
            self.stdout.write(f"Checked {len(threads)} CloudNativeGIS conversion(s).")
            return
        self.stdout.write(f"Checking on quiet CloudNativeGIS conversions every {every}s.")
        while True:
            # Waiting first gives resume_conversions, started alongside at
            # startup, a head start on the jobs a restart interrupted. A
            # check still running from an earlier round is left to finish:
            # its job, claimed and updated as it goes, isn't quiet meanwhile.
            time.sleep(every)
            try:
                threads = sweep_conversions()
                if threads:
                    logger.info("Checking %d quiet CloudNativeGIS conversion(s)", len(threads))
            except Exception:
                logger.exception("Couldn't check on the CloudNativeGIS conversions")
            finally:
                close_old_connections()
