from datetime import timedelta

from django.db.models import Count, Sum
from django.db.models.functions import TruncDate
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from apps.committees.models import ScholarPassport
from apps.documents.models import Document
from apps.documents.workflow import visible_applications
from apps.identity.authentication import require_roles
from apps.identity.models import OnboardingVerification, Role, User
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
    since = timezone.now() - timedelta(days=30)
    daily_rows = (
        applications.filter(created_at__gte=since)
        .annotate(day=TruncDate("created_at"))
        .values("day")
        .annotate(count=Count("id"))
        .order_by("day")
    )
    daily_submissions = [{"date": str(row["day"]), "count": row["count"]} for row in daily_rows if row["day"]]

    tenant_verifications = OnboardingVerification.objects.filter(user__tenant_id=user.tenant_id)
    risk_counts = {
        row["risk_level"]: row["total"]
        for row in tenant_verifications.values("risk_level").annotate(total=Count("user_id"))
    }
    anomaly_flags = []
    for row in tenant_verifications.filter(risk_score__gte=50).select_related("user")[:10]:
        anomaly_flags.append({
            "userId": str(row.user_id),
            "name": row.user.full_name,
            "role": row.user.role,
            "riskScore": row.risk_score,
            "riskLevel": row.risk_level,
            "status": row.status,
            "factors": row.risk_factors,
        })

    recent_apps = [
        {
            "id": str(app.pk),
            "applicationNumber": app.application_number,
            "applicantName": app.applicant.full_name,
            "schemeTitle": app.scheme.title,
            "status": app.status,
            "ruleEngineResult": app.rule_engine_result,
            "updatedAt": app.updated_at.isoformat(),
        }
        for app in applications.order_by("-updated_at")[:8]
    ]

    return JsonResponse(
        {
            "usersCount": User.objects.filter(tenant_id=user.tenant_id).count() if user.role == Role.ADMIN else None,
            "pendingVerificationsCount": tenant_verifications.filter(
                status=OnboardingVerification.Status.UNDER_REVIEW
            ).count() if user.role == Role.ADMIN else None,
            "activeSchemesCount": ScholarshipScheme.objects.filter(is_active=True).count(),
            "applicationsCount": applications.count(),
            "documentsCount": Document.objects.filter(application__in=applications).count(),
            "passportsIssuedCount": ScholarPassport.objects.filter(application__in=applications).count(),
            "applicationsByStatus": status_counts,
            "dailySubmissions": daily_submissions,
            "recentApplications": recent_apps,
            "riskDistribution": {
                "LOW": risk_counts.get("LOW", 0),
                "MEDIUM": risk_counts.get("MEDIUM", 0),
                "HIGH": risk_counts.get("HIGH", 0),
                "CRITICAL": risk_counts.get("CRITICAL", 0),
            },
            "anomalyFlags": anomaly_flags,
            "csrBudgetInr": trust_totals["total_budget"] or 0,
            "csrDisbursedInr": trust_totals["total_disbursed"] or 0,
        }
    )
