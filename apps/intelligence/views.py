from django.db.models import Count, Sum
from django.http import JsonResponse
from django.views.decorators.http import require_GET

from apps.committees.models import ScholarPassport
from apps.documents.models import Document
from apps.documents.workflow import visible_applications
from apps.identity.authentication import require_roles
from apps.identity.models import Role, User
from apps.marketplace.models import DonorTrust
from apps.schemes.models import ScholarshipScheme


@require_GET
@require_roles(Role.ADMIN, Role.COMMITTEE, Role.REVIEWER)
def platform_overview(request):
    user = request.portal_user
    applications = visible_applications(user)
    status_counts = {
        row["status"]: row["total"]
        for row in applications.values("status").annotate(total=Count("id"))
    }
    trust_totals = DonorTrust.objects.filter(is_verified=True).aggregate(
        total_budget=Sum("budget_inr"),
        total_disbursed=Sum("disbursed_inr"),
    )
    return JsonResponse(
        {
            "usersCount": User.objects.filter(tenant_id=user.tenant_id).count() if user.role == Role.ADMIN else None,
            "activeSchemesCount": ScholarshipScheme.objects.filter(is_active=True).count(),
            "applicationsCount": applications.count(),
            "documentsCount": Document.objects.filter(application__in=applications).count(),
            "passportsIssuedCount": ScholarPassport.objects.filter(application__in=applications).count(),
            "applicationsByStatus": status_counts,
            "csrBudgetInr": trust_totals["total_budget"] or 0,
            "csrDisbursedInr": trust_totals["total_disbursed"] or 0,
        }
    )
