from django.urls import path

from . import disclosures

urlpatterns = [
    path("", disclosures.student_passports, name="student-passports"),
    path("<uuid:passport_id>/", disclosures.student_passport, name="student-passport"),
    path("<uuid:passport_id>/disclosure-preview/", disclosures.disclosure_preview, name="passport-disclosure-preview"),
    path("<uuid:passport_id>/consents/", disclosures.passport_consents, name="passport-consents"),
    path("<uuid:passport_id>/consents/<uuid:consent_id>/", disclosures.revoke_consent, name="passport-consent-revoke"),
    path("<uuid:passport_id>/referrals/", disclosures.passport_referrals, name="passport-referrals"),
    path("<uuid:passport_id>/receipts/", disclosures.passport_receipts, name="passport-receipts"),
]
