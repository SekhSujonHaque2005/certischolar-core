"""Idempotently create an initial Django Admin superuser from environment variables."""
import os

from django.core.management.base import BaseCommand

from apps.identity.models import User


class Command(BaseCommand):
    help = "Ensure an initial superuser exists when DJANGO_SUPERUSER_EMAIL and DJANGO_SUPERUSER_PASSWORD are set."

    def handle(self, *args, **options):
        email = os.getenv("DJANGO_SUPERUSER_EMAIL", "").strip().lower()
        password = os.getenv("DJANGO_SUPERUSER_PASSWORD", "")
        full_name = os.getenv("DJANGO_SUPERUSER_FULL_NAME", "CertiScholar Admin").strip() or "CertiScholar Admin"
        if not email or not password:
            return
        if User.objects.filter(email=email).exists():
            self.stdout.write(f"Superuser {email} already exists.")
            return
        User.objects.create_superuser(email=email, password=password, full_name=full_name)
        self.stdout.write(self.style.SUCCESS(f"Created superuser {email}."))
