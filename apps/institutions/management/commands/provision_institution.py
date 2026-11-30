import re

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.institutions.models import Institution


class Command(BaseCommand):
    help = "Provision an institution ID without creating accounts or importing data."

    def add_arguments(self, parser):
        parser.add_argument("--code", required=True)
        parser.add_argument("--name", required=True)
        parser.add_argument("--sandbox", action="store_true")

    def handle(self, **options):
        code, name = options["code"], options["name"].strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", code) or not 1 <= len(name) <= 160 or "\x00" in name:
            raise CommandError("Choose a lowercase institution code and a name of 1 to 160 characters.")
        sandbox = options["sandbox"]
        host = str(settings.DATABASES["default"].get("HOST", ""))
        if sandbox and (not settings.DEBUG or host not in {"", "localhost", "127.0.0.1", "::1", "postgres"}):
            raise CommandError("Provision synthetic institutions in a local development database.")
        row, created = Institution.objects.get_or_create(pk=code, defaults={"name": name, "sandbox_only": sandbox})
        if not created and (row.name != name or row.sandbox_only != sandbox):
            raise CommandError("That institution already exists with different settings.")
        self.stdout.write(f"Institution {row.pk} is provisioned.")
