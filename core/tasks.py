from celery import shared_task


@shared_task(name="core.backup")
def backup():
    """Daily backup of the database and /data (Celery beat entry ``core-backup``)."""
    from core.backup import run_backup

    return run_backup()
