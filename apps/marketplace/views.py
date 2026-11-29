from django.http import JsonResponse
from django.views.decorators.http import require_GET

from .models import DonorTrust, GrantPledge


@require_GET
def list_trusts(request):
    rows = [
        {
            "id": str(t.id),
            "name": t.name,
            "slug": t.slug,
            "focusArea": t.focus_area,
            "budgetInr": t.budget_inr,
            "disbursedInr": t.disbursed_inr,
            "isVerified": t.is_verified,
        }
        for t in DonorTrust.objects.filter(is_verified=True)
    ]
    return JsonResponse({"results": rows, "count": len(rows)})


@require_GET
def list_pledges(request):
    qs = GrantPledge.objects.select_related("trust").filter(status=GrantPledge.PledgeStatus.ACTIVE)
    rows = [
        {
            "id": str(p.id),
            "trustName": p.trust.name,
            "schemeCode": p.scheme_code,
            "academicCycle": p.academic_cycle,
            "committedAmountInr": p.committed_amount_inr,
            "beneficiaryCap": p.beneficiary_cap,
            "status": p.status,
        }
        for p in qs
    ]
    return JsonResponse({"results": rows, "count": len(rows)})
