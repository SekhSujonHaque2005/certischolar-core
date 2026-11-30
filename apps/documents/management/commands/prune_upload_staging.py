from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from apps.documents.models import DocumentUploadSession
from apps.documents.uploads import expired_sessions


class Command(BaseCommand):
    help = "Remove expired upload staging sessions and their temporary chunks."

    def handle(self, *args, **options):
        with transaction.atomic():
            expired = expired_sessions(DocumentUploadSession.objects.all(), timezone.now())
            candidates = expired.select_for_update(skip_locked=True, of=("self",)).order_by("expires_at", "pk")
            session_ids = list(candidates.values_list("pk", flat=True)[:100])
            _, models = expired.filter(pk__in=session_ids).delete()
        self.stdout.write(f"Removed {models.get('documents.DocumentUploadSession', 0)} expired upload sessions.")
