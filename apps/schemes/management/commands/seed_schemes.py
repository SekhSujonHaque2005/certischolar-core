"""Seed local demonstration records for the institutional workflow."""

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.institutions.operations import LEGACY_TENANT
from apps.marketplace.models import DonorTrust, GrantPledge
from apps.schemes.demo import CANONICAL_SCHEMES, CANONICAL_TRUSTS
from apps.schemes.models import ScholarshipScheme

class Command(BaseCommand):
    help = "Seed local demonstration donor trusts and scholarship schemes."

    def handle(self, *args, **options):
        if not (settings.DEBUG or settings.TESTING):
            raise CommandError("Demonstration data can only be seeded in a debug environment.")
        trusts = {}
        for item in CANONICAL_TRUSTS:
            trust, _ = DonorTrust.objects.update_or_create(slug=item["slug"], defaults=item)
            trusts[item["slug"]] = trust

        for raw in CANONICAL_SCHEMES:
            data = dict(raw)
            data["trust_label"] = "Demonstration data"
            trust_slug = data.pop("trust_slug", None)
            data["sponsor_trust"] = trusts.get(trust_slug)
            scheme, _ = ScholarshipScheme.objects.update_or_create(
                code=data["code"], defaults=data, create_defaults={**data, "institution_id": LEGACY_TENANT},
            )
            if scheme.sponsor_trust:
                GrantPledge.objects.get_or_create(
                    trust=scheme.sponsor_trust,
                    scheme_code=scheme.code,
                    academic_cycle=scheme.academic_cycle,
                    defaults={"committed_amount_inr": 2_500_000, "beneficiary_cap": scheme.quota_seats},
                )

        self.stdout.write(self.style.SUCCESS(f"Seeded {len(trusts)} trusts and {len(CANONICAL_SCHEMES)} schemes."))
