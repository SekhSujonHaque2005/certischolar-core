from django.contrib import admin

from certischolar.admin import ReadOnlyRecordAdmin

from .models import CommitteeVote, ScholarPassport


@admin.register(CommitteeVote)
class CommitteeVoteAdmin(ReadOnlyRecordAdmin):
    list_display = ("application", "voter", "decision", "voted_at")
    list_filter = ("decision",)
    search_fields = ("application__application_number", "voter__email", "remarks")


@admin.register(ScholarPassport)
class ScholarPassportAdmin(ReadOnlyRecordAdmin):
    list_display = ("passport_code", "application", "awarded_benefit", "academic_cycle", "issued_at")
    list_filter = ("academic_cycle",)
    search_fields = ("passport_code", "application__application_number", "application__applicant__email")
    readonly_fields = ("id", "passport_code", "issued_at")
