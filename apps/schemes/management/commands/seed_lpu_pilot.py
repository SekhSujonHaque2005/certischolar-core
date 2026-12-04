"""Production-safe, idempotent seed command for the LPU 2026-27 scholarship pilot."""

import os
from datetime import date, timedelta
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.documents.models import Application, ApplicationStatus
from apps.identity.models import AuthProvider, OnboardingVerification, Role, User, UserProfile
from apps.institutions.models import AcademicCycle, Department, Institution
from apps.institutions.operations import LEGACY_TENANT
from apps.institutions.schemes import ensure_default_scheme_policy
from apps.marketplace.models import DonorTrust, GrantPledge, Opportunity, OpportunityVersion, PublisherAgency
from apps.schemes.models import ScholarshipScheme

LPU_DEPARTMENTS = [
    ("cse", "School of Computer Science and Engineering"),
    ("fin-aid", "Division of Financial Aid and Scholarships"),
    ("welfare", "Division of Student Welfare"),
    ("sports", "Directorate of Sports and Cultural Affairs"),
]

PILOT_TRUSTS = [
    {
        "slug": "lpu-merit-endowment-2027",
        "name": "LPU Merit & Excellence Endowment (2026-27)",
        "contact_email": "endowment-pilot@certischolar.company",
        "focus_area": "Academic Merit & Undergraduate Research",
        "budget_inr": 25_000_000,
        "disbursed_inr": 6_250_000,
        "is_verified": True,
    },
    {
        "slug": "lpu-inclusion-csr-trust-2027",
        "name": "Northern India Student Inclusion CSR Trust",
        "contact_email": "csr-pilot@certischolar.company",
        "focus_area": "EWS, Statutory Inclusion & First-Generation Scholars",
        "budget_inr": 18_000_000,
        "disbursed_inr": 3_900_000,
        "is_verified": True,
    },
]

PILOT_SCHEMES = [
    {
        "code": "lpu-nest-merit-2027",
        "title": "LPUNEST Academic Merit Scholarship (2026-27)",
        "publisher": "Lovely Professional University",
        "publisher_type": "University",
        "trust_label": "LPU Institutional Scholarship Gazette",
        "category": "Technology & Engineering",
        "education_level": "Undergraduate",
        "location": "Phagwara, Punjab",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 4, 30),
        "benefit_summary": "100% Tuition Fee Waiver",
        "benefit_percentage": Decimal("100.00"),
        "min_percentage": Decimal("85.00"),
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 400,
        "tags": ["Undergraduate", "Merit-Based", "LPUNEST"],
        "image_url": "/images/card-code.jpg",
        "disbursement_schedule": "Per Semester",
        "is_renewable": True,
        "contact_email": "scholarships@lpu.in",
        "target_audience": ["Full-time B.Tech and Honours students", "Incoming LPUNEST top percentile qualifiers"],
        "selection_stages": ["Automated Merit Screening", "Document Verification", "Committee Quorum Approval"],
        "min_documents_required": 2,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "12th Board Marksheet",
                "required": True,
                "reason": "Verifies qualifying board percentage for academic merit tier.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "admission_letter",
                "docType": "ADMISSION_LETTER",
                "label": "Admission / LPUNEST Offer Letter",
                "required": True,
                "reason": "Confirms active enrollment and LPUNEST entrance merit rank.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Tuition waiver for incoming and continuing B.Tech and honours scholars meeting LPUNEST and qualifying board percentile thresholds.",
        "trust_slug": "lpu-merit-endowment-2027",
    },
    {
        "code": "lpu-ews-aid-2027",
        "title": "LPU Need-Based Financial Aid (EWS 2026-27)",
        "publisher": "LPU Division of Financial Aid",
        "publisher_type": "Institutional",
        "trust_label": "LPU Financial Aid Circular 2026-27",
        "category": "Social Justice & Inclusion",
        "education_level": "Undergraduate",
        "location": "Phagwara, Punjab",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 5, 15),
        "benefit_summary": "Up to INR 1,50,000 / Year Fee Waiver",
        "benefit_percentage": Decimal("60.00"),
        "min_percentage": Decimal("60.00"),
        "max_annual_income": 250000,
        "requires_income_cert": True,
        "requires_category_cert": False,
        "quota_seats": 300,
        "tags": ["EWS", "Need-Based", "Income Verified"],
        "image_url": "/images/card-design.jpg",
        "disbursement_schedule": "Per Semester",
        "is_renewable": True,
        "contact_email": "finaid@lpu.in",
        "target_audience": ["Undergraduate EWS households under INR 2.5L annual income"],
        "selection_stages": ["Income & Merit Pre-check", "Document Verification", "Committee Quorum Review"],
        "min_documents_required": 2,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "Latest Qualifying Marksheet",
                "required": True,
                "reason": "Confirms minimum 60% academic standing.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "income_certificate",
                "docType": "INCOME_CERTIFICATE",
                "label": "Official Family Income Certificate",
                "required": True,
                "reason": "Verifies annual household income under INR 2,50,000.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "bonafide_certificate",
                "docType": "BONAFIDE_CERTIFICATE",
                "label": "Bonafide Enrollment Certificate",
                "required": False,
                "reason": "Optional campus confirmation for continuing scholars.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Financial support for students from economically weaker households with verified annual family income under INR 2.5L.",
        "trust_slug": "lpu-inclusion-csr-trust-2027",
    },
    {
        "code": "lpu-wards-anudaan-2027",
        "title": "Shikshak Samman & Defense Wards Anudaan (2026-27)",
        "publisher": "LPU Division of Student Welfare",
        "publisher_type": "Institutional",
        "trust_label": "LPU Welfare Gazette 2026-27",
        "category": "Special Wards Scheme",
        "education_level": "All Levels",
        "location": "Pan-India / LPU Campus",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 5, 31),
        "benefit_summary": "75% Tuition Fee Waiver",
        "benefit_percentage": Decimal("75.00"),
        "min_percentage": Decimal("65.00"),
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 150,
        "tags": ["Teacher Wards", "Armed Forces", "Paramilitary"],
        "image_url": "/images/card-finance.jpg",
        "disbursement_schedule": "Per Semester",
        "is_renewable": True,
        "contact_email": "welfare@lpu.in",
        "target_audience": ["Wards of school/university educators", "Wards of armed forces and paramilitary personnel"],
        "selection_stages": ["Eligibility Screening", "Service & Academic Proof Check", "Committee Approval"],
        "min_documents_required": 2,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "12th Board Marksheet",
                "required": True,
                "reason": "Verifies qualifying 65%+ academic threshold.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "service_proof",
                "docType": "OTHER_DOCUMENT",
                "customLabel": "Parent Service / Educator Employment Certificate",
                "label": "Parent Service / Educator Employment Certificate",
                "required": True,
                "reason": "Verifies dependent eligibility under educator or defense ward quota.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Institutional fee waiver supporting dependents of educators, armed forces personnel, and paramilitary service members.",
        "trust_slug": "lpu-merit-endowment-2027",
    },
    {
        "code": "lpu-sports-grant-2027",
        "title": "LPU Sports & Cultural Excellence Grant (2026-27)",
        "publisher": "LPU Directorate of Sports",
        "publisher_type": "University Board",
        "trust_label": "LPU Athletics & Cultural Registry",
        "category": "Talent & Sports Quota",
        "education_level": "Undergraduate / Postgraduate",
        "location": "Phagwara, Punjab",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 4, 20),
        "benefit_summary": "100% Tuition Waiver + Hostel Support",
        "benefit_percentage": Decimal("100.00"),
        "min_percentage": Decimal("55.00"),
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 100,
        "tags": ["National Medalists", "State Champions", "Sports"],
        "image_url": "/images/card-business.jpg",
        "disbursement_schedule": "Annual",
        "is_renewable": True,
        "contact_email": "sports@lpu.in",
        "target_audience": ["National and State sports medalists", "Cultural championship awardees"],
        "selection_stages": ["Sports Trial & Credential Audit", "Document Verification", "Committee Finalization"],
        "min_documents_required": 2,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "Qualifying Academic Marksheet",
                "required": True,
                "reason": "Confirms minimum 55% academic eligibility.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "sports_merit",
                "docType": "OTHER_DOCUMENT",
                "customLabel": "National / State Sports Merit Certificate",
                "label": "National / State Sports Merit Certificate",
                "required": True,
                "reason": "Validates federation-issued national or state competition placement.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Fee waiver and residential support for verified national and state sports medalists and cultural awardees.",
        "trust_slug": None,
    },
    {
        "code": "punjab-post-matric-2027",
        "title": "Punjab & Central Post-Matric Inclusion Grant (2026-27)",
        "publisher": "LPU Nodal Scholarship Cell",
        "publisher_type": "Government / Institutional",
        "trust_label": "Statutory Post-Matric Desk",
        "category": "National Scholarship Portal",
        "education_level": "Undergraduate / Postgraduate",
        "location": "Punjab / National",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 6, 30),
        "benefit_summary": "100% Statutory Tuition Support",
        "benefit_percentage": Decimal("100.00"),
        "min_percentage": Decimal("50.00"),
        "max_annual_income": 250000,
        "requires_income_cert": True,
        "requires_category_cert": True,
        "quota_seats": 500,
        "tags": ["SC/ST", "Post-Matric", "DigiLocker"],
        "image_url": "/images/card-data.jpg",
        "disbursement_schedule": "Annual",
        "is_renewable": True,
        "contact_email": "nodal.scholarships@lpu.in",
        "target_audience": ["Statutory Post-Matric SC/ST scholars with household income under INR 2.5L"],
        "selection_stages": ["Statutory Eligibility Check", "Income & Category Verification", "Committee Endorsement"],
        "min_documents_required": 3,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "Latest Board / Semester Marksheet",
                "required": True,
                "reason": "Confirms qualifying 50%+ academic eligibility.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "income_certificate",
                "docType": "INCOME_CERTIFICATE",
                "label": "Tehsildar Income Certificate",
                "required": True,
                "reason": "Confirms household income within INR 2,50,000 statutory cap.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "caste_certificate",
                "docType": "CASTE_CERTIFICATE",
                "label": "Official Category / Caste Certificate",
                "required": True,
                "reason": "Verifies statutory post-matric category eligibility.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "residence_proof",
                "docType": "RESIDENCE_PROOF",
                "label": "Punjab / State Domicile Certificate",
                "required": False,
                "reason": "Supports state quota verification.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Statutory fee support coordinated through institutional verification for eligible post-matric scholarship applicants.",
        "trust_slug": "lpu-inclusion-csr-trust-2027",
    },
    {
        "code": "lpu-rd-fellowship-2027",
        "title": "LPU Deanery Research & Innovation Fellowship (2026-27)",
        "publisher": "LPU Division of Research and Development",
        "publisher_type": "Institutional R&D",
        "trust_label": "LPU R&D Fellowship Circular",
        "category": "R&D / Dean's Honor",
        "education_level": "Undergraduate Honours",
        "location": "Phagwara, Punjab",
        "academic_cycle": "2026-27",
        "deadline": date(2027, 6, 15),
        "benefit_summary": "INR 50,000 Term Grant + Lab Access",
        "benefit_percentage": Decimal("50.00"),
        "min_percentage": Decimal("80.00"),
        "max_annual_income": None,
        "requires_income_cert": False,
        "requires_category_cert": False,
        "quota_seats": 60,
        "tags": ["Research Fellowship", "IEEE/Scopus", "Honours"],
        "image_url": "/images/card-marketing.jpg",
        "disbursement_schedule": "Per Semester",
        "is_renewable": True,
        "contact_email": "research.cell@lpu.in",
        "target_audience": ["Undergraduate Honours researchers with 80%+ standing"],
        "selection_stages": ["Research Proposal Review", "Document Verification", "Dean Committee Vote"],
        "min_documents_required": 2,
        "required_documents": [
            {
                "id": "marksheet_12th",
                "docType": "MARKSHEET_12TH",
                "label": "Academic Transcript / Marksheet",
                "required": True,
                "reason": "Confirms minimum 80% honours academic standing.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "recommendation_letter",
                "docType": "RECOMMENDATION_LETTER",
                "label": "Faculty Mentor Recommendation Letter",
                "required": True,
                "reason": "Attests research supervision and lab fellowship readiness.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
            {
                "id": "research_abstract",
                "docType": "OTHER_DOCUMENT",
                "customLabel": "Research Paper / Innovation Abstract",
                "label": "Research Paper / Innovation Abstract",
                "required": False,
                "reason": "Optional IEEE/Scopus draft or prototype specification.",
                "acceptedFormats": ["PDF", "JPG", "PNG"],
            },
        ],
        "description": "Term fellowship and lab compute allocation for undergraduate researchers publishing peer-reviewed technical work.",
        "trust_slug": "lpu-merit-endowment-2027",
    },
]

PILOT_USERS = [
    {
        "email": "student.pilot@certischolar.company",
        "reg_id": "12204819",
        "full_name": "Pilot Student Scholar",
        "role": Role.STUDENT,
        "is_staff": False,
        "is_superuser": False,
    },
    {
        "email": "reviewer.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "Verification Officer (Pilot)",
        "role": Role.REVIEWER,
        "is_staff": True,
        "is_superuser": False,
    },
    {
        "email": "committee.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "Committee Member (Pilot)",
        "role": Role.COMMITTEE,
        "is_staff": True,
        "is_superuser": False,
    },
    {
        "email": "admin.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "Institutional Admin (Pilot)",
        "role": Role.ADMIN,
        "is_staff": True,
        "is_superuser": True,
    },
    {
        "email": "approver.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "Approving Officer (Pilot)",
        "role": Role.ADMIN,
        "is_staff": True,
        "is_superuser": True,
    },
    {
        "email": "committee2.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "Second Committee Member (Pilot)",
        "role": Role.COMMITTEE,
        "is_staff": True,
        "is_superuser": False,
    },
    {
        "email": "agency.pilot@certischolar.company",
        "reg_id": None,
        "full_name": "CSR Agency Representative (Pilot)",
        "role": Role.AGENCY,
        "is_staff": False,
        "is_superuser": False,
    },
]


class Command(BaseCommand):
    help = "Idempotently seed production-safe LPU pilot schemes, trusts, and optional role test accounts."

    def add_arguments(self, parser):
        parser.add_argument("--with-accounts", action="store_true", help="Create or sync 5 role test accounts and pilot portal records.")
        parser.add_argument("--password", default="", help="Password for pilot test accounts (or set PILOT_SEED_PASSWORD, min 12 chars).")
        parser.add_argument("--reset-passwords", action="store_true", help="Update passwords on already-existing pilot accounts.")
        parser.add_argument("--if-empty", action="store_true", help="Skip seeding when active pilot schemes already exist.")

    @transaction.atomic
    def handle(self, *args, **options):
        with_accounts = options["with_accounts"] or bool(os.getenv("PILOT_SEED_PASSWORD", "").strip())
        if options["if_empty"]:
            schemes_ready = ScholarshipScheme.objects.filter(code__in=[s["code"] for s in PILOT_SCHEMES]).exists()
            accounts_ready = (not with_accounts) or User.objects.filter(email=PILOT_USERS[0]["email"]).exists()
            if schemes_ready and accounts_ready:
                admin_actor = User.objects.filter(tenant_id=LEGACY_TENANT, role=Role.ADMIN).order_by("-is_superuser", "created_at").first()
                for raw in PILOT_SCHEMES:
                    ScholarshipScheme.objects.filter(code=raw["code"], image_url="").update(image_url=raw["image_url"])
                    scheme_obj = ScholarshipScheme.objects.filter(code=raw["code"]).first()
                    if scheme_obj:
                        updates = []
                        if not scheme_obj.required_documents:
                            scheme_obj.required_documents = raw["required_documents"]
                            scheme_obj.min_documents_required = raw["min_documents_required"]
                            updates.extend(["required_documents", "min_documents_required"])
                        if not scheme_obj.selection_stages:
                            scheme_obj.selection_stages = raw["selection_stages"]
                            updates.append("selection_stages")
                        if not scheme_obj.target_audience:
                            scheme_obj.target_audience = raw["target_audience"]
                            updates.append("target_audience")
                        if not scheme_obj.disbursement_schedule:
                            scheme_obj.disbursement_schedule = raw["disbursement_schedule"]
                            updates.append("disbursement_schedule")
                        if not scheme_obj.contact_email:
                            scheme_obj.contact_email = raw["contact_email"]
                            updates.append("contact_email")
                        if updates:
                            scheme_obj.save(update_fields=[*updates, "updated_at"])
                        if admin_actor:
                            ensure_default_scheme_policy(scheme_obj, admin_actor, LEGACY_TENANT)
                OpportunityVersion.objects.filter(authority_reference="CSR-2027-LPU-01", image_url="").update(
                    image_url="/images/lerova-magazine.jpg"
                )
                self.stdout.write("Pilot seed records already present; synced document checklists cleanly.")
                return

        lpu, _ = Institution.objects.update_or_create(
            id=LEGACY_TENANT,
            defaults={"name": "Lovely Professional University", "active": True, "sandbox_only": False},
        )
        AcademicCycle.objects.update_or_create(
            institution=lpu,
            code="2026-27",
            defaults={"starts_on": date(2026, 7, 1), "ends_on": date(2027, 6, 30)},
        )
        for code, name in LPU_DEPARTMENTS:
            Department.objects.update_or_create(institution=lpu, code=code, defaults={"name": name})

        trusts = {}
        for item in PILOT_TRUSTS:
            trust, _ = DonorTrust.objects.update_or_create(slug=item["slug"], defaults=item)
            trusts[item["slug"]] = trust

        schemes = {}
        for raw in PILOT_SCHEMES:
            data = dict(raw)
            trust_slug = data.pop("trust_slug", None)
            data["sponsor_trust"] = trusts.get(trust_slug)
            data["institution"] = lpu
            data["is_active"] = True
            existing_scheme = ScholarshipScheme.objects.filter(code=data["code"]).only("image_url").first()
            if existing_scheme and existing_scheme.image_url and not existing_scheme.image_url.startswith("/images/"):
                data["image_url"] = existing_scheme.image_url
            scheme, _ = ScholarshipScheme.objects.update_or_create(code=data["code"], defaults=data)
            schemes[scheme.code] = scheme
            if scheme.sponsor_trust:
                GrantPledge.objects.get_or_create(
                    trust=scheme.sponsor_trust,
                    scheme_code=scheme.code,
                    academic_cycle=scheme.academic_cycle,
                    defaults={"committed_amount_inr": 2_500_000, "beneficiary_cap": scheme.quota_seats},
                )

        if not with_accounts:
            self.stdout.write(
                self.style.SUCCESS(
                    f"Seeded institution {lpu.id}, {len(trusts)} verified trusts, and {len(schemes)} active LPU 2026-27 schemes."
                )
            )
            return

        password = (options["password"] or os.getenv("PILOT_SEED_PASSWORD", "")).strip()
        if len(password) < 12:
            raise CommandError("Supply --password or PILOT_SEED_PASSWORD with at least 12 characters when using --with-accounts.")

        users = {}
        users_by_email = {}
        now = timezone.now()
        for spec in PILOT_USERS:
            user = User.objects.filter(email=spec["email"]).first()
            if user is None:
                user = User.objects.create_user(
                    email=spec["email"],
                    password=password,
                    reg_id=spec["reg_id"],
                    full_name=spec["full_name"],
                    role=spec["role"],
                    auth_provider=AuthProvider.PASSWORD,
                    tenant_id=LEGACY_TENANT,
                    email_verified=True,
                    is_active=True,
                    is_staff=spec["is_staff"],
                    is_superuser=spec["is_superuser"],
                )
            else:
                user.role = spec["role"]
                user.tenant_id = LEGACY_TENANT
                user.email_verified = True
                user.is_active = True
                user.is_staff = spec["is_staff"]
                user.is_superuser = spec["is_superuser"]
                if spec["reg_id"] and not user.reg_id:
                    user.reg_id = spec["reg_id"]
                if options["reset_passwords"]:
                    user.set_password(password)
                user.save()
            users.setdefault(spec["role"], user)
            users_by_email[spec["email"]] = user

            UserProfile.objects.get_or_create(
                user=user,
                defaults={
                    "city": "Phagwara",
                    "state": "Punjab",
                    "department": "School of Computer Science and Engineering"
                    if spec["role"] == Role.STUDENT
                    else "Division of Financial Aid and Scholarships",
                    "default_percentage": Decimal("91.50") if spec["role"] == Role.STUDENT else None,
                    "default_annual_income": 185000 if spec["role"] == Role.STUDENT else None,
                    "organisation_name": "Northern India Student Inclusion CSR Trust" if spec["role"] == Role.AGENCY else "",
                },
            )
            OnboardingVerification.objects.update_or_create(
                user=user,
                defaults={
                    "status": OnboardingVerification.Status.VERIFIED,
                    "kyc_status": OnboardingVerification.KycStatus.APPROVED,
                    "document_type": "CSR_TRUST_DEED" if spec["role"] == Role.AGENCY else "STUDENT_ID" if spec["role"] == Role.STUDENT else "STAFF_ID",
                    "risk_score": 4,
                    "risk_level": "LOW",
                    "risk_factors": [{"code": "CLEAN_PROFILE_MATCH", "label": "Institutional pilot account pre-verified", "impact": "LOW"}],
                    "reviewed_at": now,
                },
            )

        admin_actor = users_by_email["approver.pilot@certischolar.company"]
        for scheme in schemes.values():
            ensure_default_scheme_policy(scheme, admin_actor, LEGACY_TENANT)

        agency, _ = PublisherAgency.objects.update_or_create(
            institution=lpu,
            registration_id="CSR-LPU-PILOT-2027",
            defaults={
                "owner": users[Role.AGENCY],
                "name": "Northern India Student Inclusion CSR Trust",
                "website": "https://certischolar.company",
                "contact_email": "agency.pilot@certischolar.company",
                "office_address": "Division of Institutional Partnerships, Phagwara, Punjab 144411",
                "organisation_evidence": "CSR Registry Certificate #CSR0002027",
                "representative_evidence": "Authorized Signatory Mandate 2026-27",
                "status": PublisherAgency.Status.VERIFIED,
                "expires_on": date(2027, 12, 31),
                "verified_at": now,
            },
        )
        opportunity, created_opp = Opportunity.objects.get_or_create(agency=agency)
        if created_opp or not opportunity.versions.exists():
            OpportunityVersion.objects.update_or_create(
                opportunity=opportunity,
                version=1,
                defaults={
                    "title": "STEM First-Generation Scholar External Fellowship (2026-27)",
                    "category": "STEM & Inclusion",
                    "education_level": "Undergraduate",
                    "location": "Punjab / National",
                    "description": "External CSR tuition stipend complementing institutional LPUNEST and EWS waivers for first-generation STEM undergraduates.",
                    "benefit": "INR 75,000 Annual External Grant",
                    "application_url": "https://certischolar.company/scholarships",
                    "image_url": "/images/lerova-magazine.jpg",
                    "deadline": date(2027, 5, 30),
                    "minimum_percentage": Decimal("70.00"),
                    "maximum_income": 300000,
                    "authority_reference": "CSR-2027-LPU-01",
                    "status": OpportunityVersion.Status.PUBLISHED,
                    "approved_by": users[Role.ADMIN],
                    "published_at": now,
                },
            )

        app1, _ = Application.objects.get_or_create(
            applicant=users[Role.STUDENT],
            scheme=schemes["lpu-nest-merit-2027"],
            defaults={
                "application_number": "CS-2027-PILOT01",
                "status": ApplicationStatus.UNDER_REVIEW,
                "declared_percentage": Decimal("91.50"),
                "recomputed_percentage": Decimal("91.50"),
                "rule_engine_result": "ELIGIBLE",
                "assigned_reviewer": users[Role.REVIEWER],
                "submitted_at": now - timedelta(days=2),
            },
        )
        app2, _ = Application.objects.get_or_create(
            applicant=users[Role.STUDENT],
            scheme=schemes["lpu-ews-aid-2027"],
            defaults={
                "application_number": "CS-2027-PILOT02",
                "status": ApplicationStatus.COMMITTEE_REVIEW,
                "declared_percentage": Decimal("78.20"),
                "declared_annual_income": 185000,
                "recomputed_percentage": Decimal("78.20"),
                "rule_engine_result": "ELIGIBLE",
                "assigned_reviewer": users[Role.REVIEWER],
                "submitted_at": now - timedelta(days=5),
            },
        )
        app2.committee_members.add(users[Role.COMMITTEE], users_by_email["committee2.pilot@certischolar.company"])

        self.stdout.write(
            self.style.SUCCESS(
                f"Seeded {lpu.id}, {len(schemes)} active schemes (+published policies), {len(users_by_email)} pre-verified role accounts, 1 verified agency listing, and 2 pilot applications ({app1.application_number}, {app2.application_number})."
            )
        )
