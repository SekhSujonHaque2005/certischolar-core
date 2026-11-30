from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Exists, OuterRef, Subquery
from django.utils import timezone

from apps.documents.models import Application, ApplicationStatus
from apps.institutions.models import StudentPreferences
from apps.marketplace.models import OpportunityShortlist
from apps.marketplace.opportunities import published
from apps.notifications.models import DeadlineReminder
from apps.notifications.publisher import queue_email_notification

BATCH_SIZE = 250
INCOMPLETE = (ApplicationStatus.DRAFT, ApplicationStatus.DOCUMENTS_PENDING, ApplicationStatus.NEEDS_REUPLOAD)


def enqueue(student, resource_id, kind, deadline, title, application_number=""):
    if not StudentPreferences.objects.select_for_update().filter(student=student, reminders=True).first():
        return False
    _, created = DeadlineReminder.objects.get_or_create(
        student=student, resource_id=resource_id, kind=kind, deadline=deadline,
    )
    if created:
        queue_email_notification(
            to_email=student.email, template_name="deadline_reminder", recipient_name=student.full_name,
            scheme_title=title, app_number=application_number,
            portal_url=settings.STUDENT_PORTAL_URL, tenant_id=student.tenant_id,
        )
    return created


def application_reminders(today, end):
    sent = DeadlineReminder.objects.filter(
        student_id=OuterRef("applicant_id"), resource_id=OuterRef("pk"), deadline=OuterRef("scheme__deadline"),
        kind=DeadlineReminder.Kind.APPLICATION,
    )
    eligible = Application.objects.filter(
        status__in=INCOMPLETE, applicant__is_active=True, applicant__studentpreferences__reminders=True,
        scheme__is_active=True, scheme__deadline__range=(today, end),
    ).filter(~Exists(sent))
    identifiers = list(eligible.order_by("scheme__deadline", "pk").values_list("pk", flat=True)[:BATCH_SIZE])
    total = 0
    for identifier in identifiers:
        with transaction.atomic():
            app = eligible.select_for_update(of=("self",)).select_related("applicant", "scheme").filter(pk=identifier).first()
            if app:
                total += enqueue(
                    app.applicant, app.pk, DeadlineReminder.Kind.APPLICATION, app.scheme.deadline, app.scheme.title,
                    app.application_number,
                )
    return total


def shortlist_reminders(today, end):
    eligible_versions = published().filter(deadline__range=(today, end))
    saved = OpportunityShortlist.objects.filter(
        student__is_active=True, student__studentpreferences__reminders=True,
        opportunity_id__in=eligible_versions.values("opportunity_id"),
    ).select_related("student").annotate(active_deadline=Subquery(
        eligible_versions.filter(opportunity_id=OuterRef("opportunity_id")).values("deadline")[:1],
    ))
    reminder = DeadlineReminder.objects.filter(
        kind=DeadlineReminder.Kind.SHORTLIST, student_id=OuterRef("student_id"),
        resource_id=OuterRef("opportunity_id"), deadline=OuterRef("active_deadline"),
    )
    saved = saved.filter(~Exists(reminder)).order_by("pk")[:BATCH_SIZE]
    total = 0
    for entry in saved:
        with transaction.atomic():
            row = eligible_versions.filter(opportunity_id=entry.opportunity_id).first()
            if row:
                total += enqueue(entry.student, entry.opportunity_id, DeadlineReminder.Kind.SHORTLIST, row.deadline, row.title)
    return total


class Command(BaseCommand):
    help = "Queue one deadline reminder per active opt-in and deadline within the next three days."

    def handle(self, *args, **options):
        today = timezone.localdate()
        end = today + timedelta(days=3)
        total = application_reminders(today, end) + shortlist_reminders(today, end)
        self.stdout.write(f"Queued {total} opt-in deadline reminder(s).")
