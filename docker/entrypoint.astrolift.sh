#!/bin/bash
# fossilrepo entrypoint for Astrolift (astrolift.toml, workload "web").
#
# gunicorn and the Celery worker (with the beat scheduler embedded) run in
# this one container because both read and write the .fossil files, and an
# Astrolift StatefulSet mounts its volume into the primary container only.
# It starts as root to prepare /data, then runs every process as "app".
# When a process exits, the container exits and Kubernetes restarts it.
#
# Maintenance mode, for restoring or inspecting /data (astro exec):
#   touch /data/.maintenance && kill 1   # restarts without the app
#   rm /data/.maintenance && kill 1      # restarts with the app
# While the file exists only a static responder listens on :8000.

set -euo pipefail

mkdir -p /data/repos /data/trash /data/media /data/git-mirrors /data/ssh-keys
chown -R app:app /data/repos /data/trash /data/media /data/git-mirrors /data/ssh-keys
# MEDIA_ROOT is /app/media; keep uploads (release assets) on the volume.
rm -rf /app/media
ln -s /data/media /app/media
# The kubelet makes projected tokens, such as the AWS web identity token the
# backup task uploads with, readable by the pod's fsGroup only. The volume
# carries that group, so "app" joins it (never root's group).
fs_gid=$(stat -c %g /data)
if [ "$fs_gid" != 0 ]; then
    getent group "$fs_gid" >/dev/null || groupadd --gid "$fs_gid" pod-fsgroup
    usermod -aG "$fs_gid" app
fi

if [ -e /data/.maintenance ]; then
    echo "maintenance: /data/.maintenance exists, not starting the app" >&2
    mkdir -p /tmp/maintenance/health
    echo '{"status": "maintenance"}' >/tmp/maintenance/health/index.html
    gosu app python -m http.server 8000 --directory /tmp/maintenance &
    pids="$!"
else
    for _ in $(seq 1 30); do
        pg_isready -q -h "$POSTGRES_HOST" -p "$POSTGRES_PORT" && break
        sleep 1
    done
    gosu app python manage.py migrate --noinput

    gosu app celery -A config.celery worker --beat \
        --scheduler django_celery_beat.schedulers:DatabaseScheduler \
        --queues celery --concurrency "${CELERY_CONCURRENCY:-2}" --loglevel info &
    pids="$!"
    gosu app gunicorn config.wsgi:application \
        --bind 0.0.0.0:8000 --workers "${GUNICORN_WORKERS:-3}" --timeout 120 \
        --access-logfile - &
    pids="$pids $!"
fi

stop() {
    # shellcheck disable=SC2086 # $pids is a space-separated list
    kill -TERM $pids 2>/dev/null || true
    # shellcheck disable=SC2086
    wait $pids 2>/dev/null || true
}
trap 'stop; exit 0' TERM INT

# shellcheck disable=SC2086
wait -n $pids || true
echo "a process exited, stopping the container" >&2
stop
exit 1
