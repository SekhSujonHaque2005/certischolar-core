import signal
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections

from apps.documents.ocr_jobs import process_one


class Command(BaseCommand):
    help = "Run the CPU document OCR worker."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one job and exit.")

    def handle(self, *args, **options):
        if not settings.DOCUMENT_OCR_ENABLED:
            raise CommandError("Enable DOCUMENT_OCR_ENABLED for this worker.")
        if options["once"]:
            process_one()
            return

        running = True

        def stop(signum, frame):
            nonlocal running
            running = False

        signal.signal(signal.SIGTERM, stop)
        signal.signal(signal.SIGINT, stop)
        while running:
            close_old_connections()
            if not process_one():
                time.sleep(1)
