#!/bin/sh
set -e

echo "----------------------------------------------------"
echo "STARTING CLOUDBENCH $(date)"
echo "----------------------------------------------------"

cd /app

# The worker container (CLOUDBENCH_BACKGROUND=worker): the web container
# migrates the database, collects the static files and creates the admin.
# Two containers migrating one SQLite file at once would clash, so this
# only waits for the migrations to be in.
if [ "$3" = "run_worker" ]; then
    echo "Waiting for the database migrations..."
    until python manage.py migrate --check >/dev/null 2>&1; do
        sleep 5
    done
    echo "----------------------------------------------------"
    echo "READY"
    echo "----------------------------------------------------"
    exec "$@"
fi

echo "Applying database migrations..."
python manage.py migrate --noinput

echo "Collecting static files..."
python manage.py collectstatic --noinput

if [ -n "$ADMIN_USERNAME" ] && [ -n "$ADMIN_PASSWORD" ]; then
    echo "Creating admin user..."
    python manage.py shell --no-imports -c "
import os
from django.contrib.auth import get_user_model
User = get_user_model()
username = os.environ['ADMIN_USERNAME']
password = os.environ['ADMIN_PASSWORD']
user = User.objects.filter(username=username).first()
if user is None:
    User.objects.create_superuser(username=username, password=password)
    print(f'Superuser {username!r} created.')
else:
    user.set_password(password)
    user.is_superuser = True
    user.is_staff = True
    user.save(update_fields=['password', 'is_superuser', 'is_staff'])
    print(f'Superuser {username!r} already exists, password and superuser status updated.')
"
else
    echo "Skipping admin user creation (ADMIN_USERNAME/ADMIN_PASSWORD not set)."
fi

# Non-fatal: CloudBench runs without CloudNativeGIS, the PMTiles/COG
# conversion options are just hidden. On demand it checks GeoHosting (which
# starts the servers), otherwise CLOUDNATIVEGIS_URL - see the command.
echo "Checking CloudNativeGIS connection..."
python manage.py check_cloudnativegis || echo "  CloudNativeGIS: check failed to run, skipping."

# Conversions run in threads of the web server, so this restart cut short
# any that were in progress. Carry them on in the background - only when
# starting the server itself, not for one-off commands (shell, migrate, ...),
# and not when the worker container runs them (it resumes them itself).
if [ "$1" = "gunicorn" ] && [ "${CLOUDBENCH_BACKGROUND:-inline}" != "worker" ]; then
    echo "Resuming interrupted CloudNativeGIS conversions in the background..."
    python manage.py resume_conversions &
    if [ "${CLOUDNATIVEGIS_SWEEP_INTERVAL:-60}" -gt 0 ]; then
        echo "Checking on quiet CloudNativeGIS conversions every ${CLOUDNATIVEGIS_SWEEP_INTERVAL:-60}s in the background..."
        python manage.py sweep_conversions --every "${CLOUDNATIVEGIS_SWEEP_INTERVAL:-60}" &
    fi
fi

echo "----------------------------------------------------"
echo "READY"
echo "----------------------------------------------------"

exec "$@"