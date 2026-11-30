from django.views.decorators.http import require_GET

from certischolar.api import page

from .models import DonorTrust, GrantPledge


@require_GET
def list_trusts(request):
    rows = DonorTrust.objects.filter(is_verified=True).order_by("name", "id")
    return page(request, rows, lambda t: {
            "id": str(t.id),
            "name": t.name,
            "slug": t.slug,
            "focusArea": t.focus_area,
            "budgetInr": t.budget_inr,
            "disbursedInr": t.disbursed_inr,
            "isVerified": t.is_verified,
    })


@require_GET
def list_pledges(request):
    rows = GrantPledge.objects.select_related("trust").filter(
        status=GrantPledge.PledgeStatus.ACTIVE, trust__is_verified=True
    ).order_by("-created_at", "id")
    return page(request, rows, lambda p: {
            "id": str(p.id),
            "trustName": p.trust.name,
            "schemeCode": p.scheme_code,
            "academicCycle": p.academic_cycle,
            "committedAmountInr": p.committed_amount_inr,
            "beneficiaryCap": p.beneficiary_cap,
            "status": p.status,
    })
