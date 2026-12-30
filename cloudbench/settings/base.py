"""Base Django settings for Kartoza CloudBench.

Settings common to all environments (development, production, testing).
"""

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

# Build paths inside the project like this: BASE_DIR / 'subdir'
BASE_DIR = Path(__file__).resolve().parent.parent.parent

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-change-me-in-production-abc123xyz789",
)

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get("DJANGO_DEBUG", "True").lower() in ("true", "1", "yes")

ALLOWED_HOSTS = os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",")

# Application definition
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Third party apps
    "rest_framework",
    "rest_framework.authtoken",
    "corsheaders",
    "apps.core",
    "apps.connections",
    "apps.geoserver",
    "apps.gwc",
    "apps.postgres",
    "apps.upload",
    "apps.s3",
    "apps.ai",
    "apps.query",
    "apps.bridge",
    "apps.sqlview",
    "apps.sync",
    "apps.dashboard",
    "apps.search",
    "apps.terria",
    "apps.qfieldcloud",
    "apps.mergin",
    "apps.geonode",
    "apps.iceberg",
    "apps.qgis",
    "apps.stac",
]

MIDDLEWARE = [
    "apps.core.middleware.HealthCheckMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "apps.core.middleware.COOPCOEPMiddleware",
    "apps.core.middleware.FrameAncestorsMiddleware",
]

ROOT_URLCONF = "cloudbench.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "cloudbench.wsgi.application"
ASGI_APPLICATION = "cloudbench.asgi.application"

# Database
# CloudBench uses JSON file-based configuration (no database)
# but Django requires a database for admin/auth if we want those features
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": Path(os.environ.get("CLOUDBENCH_DATA_FOLDER", BASE_DIR)) / "db.sqlite3",
        "OPTIONS": {
            # WAL lets readers (e.g. the frontend's polling GETs) proceed
            # without waiting on a writer - most of what a bulk upload's
            # concurrent threads (one per server/job) do to each other.
            # SQLite still allows only one writer at a time either way, so
            # a writer can still have to wait on another - 20s (Django's
            # default is 5) gives it room to, rather than raising "database
            # is locked" under a batch's normal write bursts.
            "init_command": "PRAGMA journal_mode=wal;",
            "timeout": int(os.environ.get("CLOUDBENCH_SQLITE_TIMEOUT", "20")),
        },
    }
}

# Password validation
AUTH_PASSWORD_VALIDATORS = [
    {
        "NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.CommonPasswordValidator",
    },
    {
        "NAME": "django.contrib.auth.password_validation.NumericPasswordValidator",
    },
]

# Internationalization
LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = True
USE_TZ = True

# Static files (CSS, JavaScript, Images)
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [
    BASE_DIR / "static",
]

# Media files (Uploads)
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# WhiteNoise settings for serving static files
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

# Default primary key field type
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Django REST Framework settings
REST_FRAMEWORK = {
    "DEFAULT_RENDERER_CLASSES": [
        "rest_framework.renderers.JSONRenderer",
    ],
    "DEFAULT_PARSER_CLASSES": [
        "rest_framework.parsers.JSONParser",
        "rest_framework.parsers.MultiPartParser",
        "rest_framework.parsers.FormParser",
    ],
    "DEFAULT_AUTHENTICATION_CLASSES": [
        # Must come before TokenAuthentication: it returns None (falls
        # through) on a token that isn't a valid signed SSO token, whereas
        # TokenAuthentication *raises* AuthenticationFailed on a token that
        # isn't a stored DRF token — and DRF aborts the whole authenticator
        # chain on the first exception, never trying the rest. With the
        # reverse order, every SSO-token request (the GeoHosting-embedded
        # flow) would 401 with "Invalid token." before this class ever ran.
        "apps.core.sso_auth.SignedSSOTokenAuthentication",
        "rest_framework.authentication.TokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
    "DEFAULT_PAGINATION_CLASS": None,
    "EXCEPTION_HANDLER": "apps.core.exceptions.custom_exception_handler",
}

# Session settings for Web UI auth
SESSION_COOKIE_AGE = 60 * 60 * 24 * 7  # 1 week
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"

# CSRF settings
CSRF_COOKIE_HTTPONLY = False  # Allow JS to read for API calls
CSRF_COOKIE_SAMESITE = "Lax"

# In production, enable secure cookies
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

# CORS settings for React frontend
CORS_ALLOW_ALL_ORIGINS = DEBUG  # In production, specify allowed origins
CORS_ALLOWED_ORIGINS = os.environ.get(
    "CORS_ALLOWED_ORIGINS",
    "http://localhost:5173,http://localhost:3000,http://localhost:8080",
).split(",")

# COOP/COEP headers for SharedArrayBuffer (required for QGIS-js WebAssembly)
# Disabled for now - blocks external resources like MapLibre from unpkg.com
# Enable when QGIS-js is needed and all resources are same-origin or have CORP headers
COOP_COEP_ENABLED = False

# CloudBench specific settings
# The organisation publishing every layer's Portolan collection.json, as both
# its producer and its `host` provider (apps.s3.portolan.providers): the same
# name in both roles is what makes the data "official" rather than a mirror
# of someone else's. The host's url is always the layer's bucket URL, and the
# contact email is the S3 connection's own (S3Connection.contact_email),
# falling back to PORTOLAN_HOST_EMAIL — omitted when neither is set.
PORTOLAN_HOST_NAME = os.environ.get("PORTOLAN_HOST_NAME") or "Kartoza"
PORTOLAN_HOST_EMAIL = os.environ.get("PORTOLAN_HOST_EMAIL", "")
# Who runs conversions, bulk uploads and the other background work:
# "inline" - threads of the web process that started it; "worker" - the
# worker container (manage.py run_worker), which the web process hands it
# to through the database (apps.s3.background).
CLOUDBENCH_BACKGROUND = os.environ.get("CLOUDBENCH_BACKGROUND", "inline").strip().lower()
if CLOUDBENCH_BACKGROUND not in ("inline", "worker"):
    raise ImproperlyConfigured('CLOUDBENCH_BACKGROUND must be "inline" or "worker".')
# Seconds between the worker's looks for new work.
CLOUDBENCH_WORKER_POLL_INTERVAL = max(
    0.1, float(os.environ.get("CLOUDBENCH_WORKER_POLL_INTERVAL", "1"))
)
CLOUDNATIVEGIS_URL = os.environ.get("CLOUDNATIVEGIS_URL", "http://localhost:8000").rstrip("/")
CLOUDNATIVEGIS_CONVERSION_TIMEOUT = max(
    1, int(os.environ.get("CLOUDNATIVEGIS_CONVERSION_TIMEOUT", "1800"))
)
CLOUDNATIVEGIS_POLL_INTERVAL = max(1, int(os.environ.get("CLOUDNATIVEGIS_POLL_INTERVAL", "5")))
# CloudBench's own base URL as CloudNativeGIS can reach it (e.g.
# https://cloudbench.example.com). Set, CloudNativeGIS calls back when a
# conversion moves on - signed per job (see apps.s3.cng_callback) - instead
# of CloudBench polling it from a thread until it's done. Empty: polling.
CLOUDNATIVEGIS_CALLBACK_URL = os.environ.get("CLOUDNATIVEGIS_CALLBACK_URL", "").rstrip("/")
# With callbacks: how long a conversion may go without hearing from
# CloudNativeGIS (it reports progress every few seconds) before CloudBench
# asks it once itself, in case a callback was lost.
CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER = max(
    10, int(os.environ.get("CLOUDNATIVEGIS_CALLBACK_RECONCILE_AFTER", "120"))
)
# How old (seconds) a callback's signed timestamp may be: an older one -
# replayed, say - is refused.
CLOUDNATIVEGIS_CALLBACK_MAX_AGE = 300
# The most conversions a bulk upload may run at once (see apps.s3.bulk).
CLOUDNATIVEGIS_BULK_MAX_CONCURRENCY = max(
    1, int(os.environ.get("CLOUDNATIVEGIS_BULK_MAX_CONCURRENCY", "5"))
)
# On demand, the most servers a bulk upload may start at once - what it spends
# (each is billed per started hour): its N is the number of servers
# (see apps.s3.bulk_servers).
CLOUDNATIVEGIS_BULK_MAX_SERVERS = max(
    1, int(os.environ.get("CLOUDNATIVEGIS_BULK_MAX_SERVERS", "5"))
)

# The most files of a folder a bulk upload lists
CLOUDNATIVEGIS_BULK_MAX_FILES = max(1, int(os.environ.get("CLOUDNATIVEGIS_BULK_MAX_FILES", "1000")))
# How long CloudNativeGIS may take to build a bulk upload's raster dataset's VRT
# and overview (seconds), before CloudBench builds them itself (apps.s3.bulk_dataset).
CLOUDNATIVEGIS_VRT_TIMEOUT = max(60, int(os.environ.get("CLOUDNATIVEGIS_VRT_TIMEOUT", "3600")))
# PMTiles of a bulk upload's raster dataset (apps.s3.bulk_pmtiles): how long
# CloudNativeGIS may take to draw them (seconds; its presigned URLs last that
# long, at most 7 days), and the multipart upload's part size and how many
# parts it may use (512 MiB x 500 = 250 GiB at most).
CLOUDNATIVEGIS_PMTILES_TIMEOUT = max(
    600, int(os.environ.get("CLOUDNATIVEGIS_PMTILES_TIMEOUT", str(3 * 24 * 60 * 60)))
)
CLOUDNATIVEGIS_PMTILES_PART_SIZE = max(
    5 * 1024 * 1024,
    int(os.environ.get("CLOUDNATIVEGIS_PMTILES_PART_SIZE", str(512 * 1024 * 1024))),
)
CLOUDNATIVEGIS_PMTILES_MAX_PARTS = min(
    10000, max(1, int(os.environ.get("CLOUDNATIVEGIS_PMTILES_MAX_PARTS", "500")))
)

# How long a batch may sit cancelling with no job of its own updated before
# restart_batch (apps.s3.bulk) will finish it off as cancelled itself, rather
# than risk racing whatever might still be driving it. Normally a cancel
# resolves within a poll or two of CLOUDNATIVEGIS_POLL_INTERVAL; this only
# matters once that has stopped (e.g. the process that was running it died).
CLOUDNATIVEGIS_BULK_CANCEL_STUCK_AFTER = max(
    1, int(os.environ.get("CLOUDNATIVEGIS_BULK_CANCEL_STUCK_AFTER", "60"))
)
# How long a call to a bucket's S3-compatible API may take - connecting, and
# reading its response - and how many attempts in total, before S3Client
# gives up (see apps.s3.client). Tighter than botocore's own defaults (60s
# connect, 60s read): on a real connection having a bad moment (e.g. a
# batch's layers all read-modify-write the same catalog.json), those let one
# bad call silently cost minutes instead of failing - visibly, as that job's
# error - in seconds.
S3_CONNECT_TIMEOUT = max(1, int(os.environ.get("S3_CONNECT_TIMEOUT", "10")))
S3_READ_TIMEOUT = max(1, int(os.environ.get("S3_READ_TIMEOUT", "30")))
S3_MAX_ATTEMPTS = max(1, int(os.environ.get("S3_MAX_ATTEMPTS", "3")))
# How long a conversion waits for its CloudNativeGIS service to answer /health
# before failing (see CngLiteJob.provision).
CLOUDNATIVEGIS_PROVISIONING_TIMEOUT = 600
# How long a GeoPackage job may sit awaiting layer selection (inspected, but
# not yet confirmed) before it's given up on - see
# apps.s3.cng_lite.expire_stalled_inspection. On demand, this is also how
# long an abandoned upload dialog leaves a server running (and billed)
# before anything notices; longer than CLOUDNATIVEGIS_CONVERSION_TIMEOUT,
# since it's about how long a person takes to decide, not how long a
# conversion takes to run.
CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT = max(
    1, int(os.environ.get("CLOUDNATIVEGIS_LAYER_SELECTION_TIMEOUT", "1800"))
)
# Shared secret sent as `Authorization: Bearer <token>` on every request to
# CloudNativeGIS Lite (must match that service's LITE_API_TOKEN) — it has no
# auth of its own otherwise. A static token that never expires for now;
# left blank, no Authorization header is sent (matches a lite instance that
# hasn't set LITE_API_TOKEN either).
CLOUDNATIVEGIS_API_TOKEN = os.environ.get("CLOUDNATIVEGIS_API_TOKEN", "")
# Run CloudNativeGIS on demand per conversion job (its URL/token kept on the
# CngLiteJob, the server started by GeoHosting) instead of the fixed
# CLOUDNATIVEGIS_URL (see CngLiteJob.is_valid/health/provision).
CLOUDNATIVEGIS_ON_DEMAND = os.environ.get("CLOUDNATIVEGIS_ON_DEMAND", "False").lower() in (
    "true",
    "1",
    "yes",
)
# GeoHosting, which starts and deletes those on-demand servers (see
# apps.core.geohosting): its URL, and an OAuth client-credentials
# Application there, whose tokens (with the `cloudbench`
# scope) are all its API needs.
GEOHOSTING_URL = os.environ.get("GEOHOSTING_URL", "").rstrip("/")
GEOHOSTING_CLIENT_ID = os.environ.get("GEOHOSTING_CLIENT_ID", "")
GEOHOSTING_CLIENT_SECRET = os.environ.get("GEOHOSTING_CLIENT_SECRET", "")
# A TIFF mosaic up to this total upload size (default 10 GB) gets one merged
# EPSG:3857 COG as its web rendering, built by CloudNativeGIS; a larger one
# renders from each tile's own EPSG:3857 COG instead (see apps.s3.mosaic).
MOSAIC_MERGE_MAX_BYTES = int(os.environ.get("MOSAIC_MERGE_MAX_BYTES", str(10 * 1024**3)))
# How long CloudBench waits for a mosaic's CloudNativeGIS job - and so how
# long its presigned URLs last: CLOUDNATIVEGIS_CONVERSION_TIMEOUT plus this
# many seconds per GB uploaded (default 5 minutes), at most
# MOSAIC_MAX_TIMEOUT seconds (default 6 hours).
MOSAIC_TIMEOUT_PER_GB = int(os.environ.get("MOSAIC_TIMEOUT_PER_GB", "300"))
MOSAIC_MAX_TIMEOUT = int(os.environ.get("MOSAIC_MAX_TIMEOUT", str(6 * 3600)))
RASTER_OVERVIEW_MIN_TILES = int(os.environ.get("RASTER_OVERVIEW_MIN_TILES", "50"))
RASTER_OVERVIEW_MAX_SIZE = int(os.environ.get("RASTER_OVERVIEW_MAX_SIZE", "4096"))

CLOUDBENCH_CONFIG_DIR = os.environ.get(
    "CLOUDBENCH_CONFIG_DIR",
    os.path.expanduser("~/.config/kartoza-cloudbench"),
)

# Encrypts connection credentials (S3 access/secret keys, etc. — see
# apps/core/fields.py) at rest.
# Generate with: python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
CLOUDBENCH_ENCRYPTION_KEY = os.environ.get("CLOUDBENCH_ENCRYPTION_KEY")
if not CLOUDBENCH_ENCRYPTION_KEY and DEBUG:
    CLOUDBENCH_ENCRYPTION_KEY = "xA5fV3Lnlk9DldyIWpklAVsr1vWQ-1tQ7TsiDQJ6Ou8="
CLOUDBENCH_CONFIG_FILE = os.path.join(CLOUDBENCH_CONFIG_DIR, "config.json")
CLOUDBENCH_DATA_DIR = os.environ.get(
    "CLOUDBENCH_DATA_DIR",
    os.path.expanduser("~/.local/share/kartoza-cloudbench"),
)
CLOUDBENCH_CACHE_DIR = os.environ.get(
    "CLOUDBENCH_CACHE_DIR",
    os.path.expanduser("~/.cache/kartoza-cloudbench"),
)

# Chunked upload settings
UPLOAD_CHUNK_SIZE = 5 * 1024 * 1024  # 5MB chunks
UPLOAD_TEMP_DIR = os.path.join(CLOUDBENCH_CACHE_DIR, "uploads")
UPLOAD_MAX_FILE_SIZE = 10 * 1024 * 1024 * 1024  # 10GB max

# Logging
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "verbose": {
            "format": "{levelname} {asctime} {module} {process:d} {thread:d} {message}",
            "style": "{",
        },
        "simple": {
            "format": "{levelname} {message}",
            "style": "{",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "simple",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": "INFO",
    },
    "loggers": {
        "django": {
            "handlers": ["console"],
            "level": os.environ.get("DJANGO_LOG_LEVEL", "INFO"),
            "propagate": False,
        },
        "apps": {
            "handlers": ["console"],
            "level": "DEBUG" if DEBUG else "INFO",
            "propagate": False,
        },
    },
}

# The one shared secret between GeoHosting and CloudBench. Used two ways:
# - GeoHosting sends it as "Authorization: Bearer <token>" when calling
#   /api/geohosting/instances/ and /api/geohosting/sso-token/ (see
#   apps/core/geohosting_bridge.py). Empty by default; those endpoints
#   refuse all requests until this is set.
# - It's also the HMAC key used to sign/verify the short-lived SSO tokens
#   handed to GeoHosting's frontend for the iframe handoff (see
#   apps/core/sso_auth.py).
CLOUDBENCH_SERVICE_TOKEN = os.environ.get("CLOUDBENCH_SERVICE_TOKEN", "")

# How long a signed SSO token (see apps/core/sso_auth.py) stays valid
# after being minted, in seconds. Default: 12 hours.
CLOUDBENCH_SSO_TOKEN_MAX_AGE = int(os.environ.get("CLOUDBENCH_SSO_TOKEN_MAX_AGE", 60 * 60 * 12))

# Origins allowed to embed CloudBench in an iframe (CSP frame-ancestors —
# see apps/core/middleware.py). Comma-separated, e.g.
# "https://geohosting.example.com". Empty means only 'self'.
CLOUDBENCH_FRAME_ANCESTORS = [
    origin for origin in os.environ.get("CLOUDBENCH_FRAME_ANCESTORS", "").split(",") if origin
]

# DuckDB queries on S3 data (apps/s3/duckdb.py): the most memory one query may use.
DUCKDB_MEMORY_LIMIT = os.environ.get("DUCKDB_MEMORY_LIMIT", "1GB")

# Celery
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_BROKER_URL", "redis://localhost:6379/0")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = TIME_ZONE
