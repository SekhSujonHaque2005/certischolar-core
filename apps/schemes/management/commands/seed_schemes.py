"""Seed local demonstration records for the institutional workflow."""
from datetime import date

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.institutions.operations import LEGACY_TENANT
from apps.marketplace.models import DonorTrust, GrantPledge
from apps.schemes.models import ScholarshipScheme

CANONICAL_TRUSTS = [
    {
        "slug": "lpu-merit-endowment",
        "name": "LPU Chancellor Merit Endowment",
        "contact_email": "endowment@lpu.in",
        "focus_area": "STEM & Academic Excellence",
        "budget_inr": 25_000_000,
        "disbursed_inr": 8_400_000,
    },
    {
        "slug": "northern-india-csr-alliance",
        "name": "Northern India CSR Education Trust",
        "contact_email": "grants@csralliance.org",
        "focus_area": "EWS & First-Generation Scholars",
        "budget_inr": 15_000_000,
        "disbursed_inr": 4_200_000,
    },
]

CANONICAL_SCHEMES = [
    {
        "code": "lpu-nest-2026",
        "title": "LPUNEST Merit Scholarship 2026",
        "publisher": "Lovely Professional University",
        "publisher_type": "University",
        "trust_label": "Official University Gazette",
        "category": "Technology & Engineering",
        "education_level": "Undergraduate",
        "deadline": date(2026, 6, 30),
        "benefit_summary": "100% Tuition Fee Waiver",
        "benefit_percentage": "100.00",
        "min_percentage": "85.00",
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 400,
        "tags": ["Undergraduate", "Merit-Based", "B.Tech/CSE"],
        "description": "Premier academic scholarship awarded based on LPUNEST percentile and 12th board qualifying marks for incoming scholars.",
        "trust_slug": "lpu-merit-endowment",
    },
    {
        "code": "lpu-ews-2026",
        "title": "Need-Based Financial Aid (EWS)",
        "publisher": "LPU Financial Aid Office",
        "publisher_type": "Institutional",
        "trust_label": "Official Financial Aid Circular",
        "category": "Social Justice & Inclusion",
        "education_level": "Undergraduate",
        "deadline": date(2026, 7, 15),
        "benefit_summary": "INR 1,50,000 / Year Fee Waiver",
        "benefit_percentage": "60.00",
        "min_percentage": "60.00",
        "max_annual_income": 250000,
        "requires_income_cert": True,
        "requires_category_cert": False,
        "quota_seats": 300,
        "tags": ["EWS", "Need-Based", "Committee Verified"],
        "description": "Dedicated assistance for economically weaker sections with annual family income certified under INR 2.5L by an authorized Tehsildar.",
        "trust_slug": "northern-india-csr-alliance",
    },
    {
        "code": "lpu-shikshak-2026",
        "title": "Shikshak Samman & Defense Anudaan",
        "publisher": "LPU Student Welfare Wing",
        "publisher_type": "Institutional",
        "trust_label": "Institutional Welfare Circular",
        "category": "Special Wards Scheme",
        "education_level": "All Levels",
        "deadline": date(2026, 8, 1),
        "benefit_summary": "75% Tuition Fee Waiver",
        "benefit_percentage": "75.00",
        "min_percentage": "65.00",
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 150,
        "tags": ["Teacher Wards", "Armed Forces", "Paramilitary"],
        "description": "Special institutional grant honoring the wards of school teachers, armed forces personnel, and paramilitary martyrs across India.",
        "trust_slug": "lpu-merit-endowment",
    },
    {
        "code": "lpu-sports-2026",
        "title": "Sports Excellence & Cultural Grant",
        "publisher": "LPU Directorate of Sports",
        "publisher_type": "University Board",
        "trust_label": "National Sports Registry",
        "category": "Talent & Sports Quota",
        "education_level": "Undergraduate / Postgrad",
        "deadline": date(2026, 7, 20),
        "benefit_summary": "100% Fee Waiver + Free Hostel",
        "benefit_percentage": "100.00",
        "min_percentage": "55.00",
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 100,
        "tags": ["National Medalists", "State Champions", "All-India Inter-University"],
        "description": "Full scholarship and athletic training stipend for national and state championship medalists representing Lovely Professional University.",
        "trust_slug": None,
    },
    {
        "code": "nsp-post-matric-2026",
        "title": "Post-Matric SC/ST Government Scholarship",
        "publisher": "Ministry of Social Justice & LPU Welfare",
        "publisher_type": "Government / Institutional",
        "trust_label": "NSP & PFMS Verified Gazette",
        "category": "National Scholarship Portal",
        "education_level": "Undergraduate / Postgraduate",
        "location": "National / Punjab",
        "deadline": date(2026, 8, 31),
        "benefit_summary": "Direct Bank Account DBT Transfer",
        "benefit_percentage": "100.00",
        "min_percentage": "50.00",
        "max_annual_income": 250000,
        "requires_income_cert": True,
        "requires_category_cert": True,
        "quota_seats": 500,
        "tags": ["SC/ST", "PFMS Integrated", "DigiLocker Verified"],
        "description": "Direct government bank transfer verified with official state records and DigiLocker certificates for smooth scholarship support.",
        "trust_slug": "northern-india-csr-alliance",
    },
    {
        "code": "lpu-research-2026",
        "title": "Academic Research & Innovation Fellowship",
        "publisher": "LPU Deanery of Research & Development",
        "publisher_type": "Institutional R&D",
        "trust_label": "Dean Committee Gazette",
        "category": "R&D / Dean's Honor",
        "education_level": "Undergraduate Honours",
        "deadline": date(2026, 9, 10),
        "benefit_summary": "INR 50,000 Term Grant + Lab Access",
        "benefit_percentage": "50.00",
        "min_percentage": "80.00",
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 60,
        "tags": ["Research Fellowship", "IEEE/Scopus", "Dean Committee"],
        "description": "Competitive seed grants and computing clusters for undergraduate researchers publishing original work in Scopus-indexed IEEE and Springer venues.",
        "trust_slug": "lpu-merit-endowment",
    },
]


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
