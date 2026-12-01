import json

from django.core.management.base import BaseCommand, CommandError

from core.backup import BackupError, run_backup


class Command(BaseCommand):
    help = "Back up the database and /data to the object store now (Celery beat runs this daily as core.backup)."

    def handle(self, *args, **options):
        try:
            summary = run_backup()
        except BackupError as exc:
            raise CommandError(str(exc)) from exc
        self.stdout.write(json.dumps(summary, indent=2))
