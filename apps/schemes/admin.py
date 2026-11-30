import uuid

from django.contrib import admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Q
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone

from apps.identity.models import Role
from apps.institutions.models import AcademicCycle, Institution, InstitutionEvent, SchemeChange
from apps.institutions.operations import record_event, revision
from apps.institutions.schemes import APPROVAL, propose_change, transition_proposal
from apps.institutions.views import configuration_values, cycle_data
from certischolar.admin import ReadOnlyRecordAdmin
from certischolar.api import APIError, is_database_text

from .forms import AcademicCycleForm, SchemeDecisionForm, SchemeProposalForm
from .models import ScholarshipScheme


WORKSPACE = "admin:schemes_scholarshipscheme_changelist"
PROPOSAL = "admin:schemes_scholarshipscheme_proposal"


@admin.register(ScholarshipScheme)
class ScholarshipSchemeAdmin(ReadOnlyRecordAdmin):
    def get_queryset(self, request):
        return super().get_queryset(request).filter(institution_id=request.user.tenant_id, institution__active=True)

    def has_add_permission(self, request):
        return request.user.role == Role.ADMIN and request.user.has_perm("schemes.add_scholarshipscheme")

    def can_propose_revision(self, request):
        return request.user.role == Role.ADMIN and request.user.has_perm("schemes.change_scholarshipscheme")

    def can_add_cycle(self, request):
        return request.user.role == Role.ADMIN and request.user.has_perm("institutions.add_academiccycle")

    def tenant(self, request, *, lock=False):
        if not self.has_view_permission(request):
            raise PermissionDenied
        rows = Institution.objects.filter(active=True)
        if lock:
            rows = rows.select_for_update()
        return get_object_or_404(rows, pk=request.user.tenant_id)

    def render_workspace(self, request, template, tenant, **context):
        return TemplateResponse(request, f"admin/schemes/workspace/{template}.html", {
            **self.admin_site.each_context(request),
            "tenant": tenant,
            "can_add": self.has_add_permission(request),
            "can_add_cycle": self.can_add_cycle(request),
            **context,
        })

    def get_urls(self):
        wrap = self.admin_site.admin_view
        prefix = "schemes_scholarshipscheme"
        return [
            path("cycles/new/", wrap(self.add_cycle), name=f"{prefix}_add_cycle"),
            path("proposals/<uuid:proposal_id>/", wrap(self.review), name=f"{prefix}_proposal"),
            path("<uuid:scheme_id>/proposal/new/", wrap(self.revise), name=f"{prefix}_revise"),
            *super().get_urls(),
        ]

    def changelist_view(self, request, extra_context=None):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        tenant = self.tenant(request)
        today = timezone.localdate()
        tab = request.GET.get("tab", "catalog")
        query = request.GET.get("q", "").strip()[:120]
        if not is_database_text(query):
            query = ""
        status = request.GET.get("status", "")
        schemes = self.get_queryset(request)
        changes = SchemeChange.objects.filter(institution=tenant)
        counts = schemes.aggregate(
            total=Count("pk"),
            open=Count("pk", filter=Q(is_active=True, deadline__gte=today)),
            closed=Count("pk", filter=Q(is_active=False) | Q(deadline__lt=today)),
        )
        counts["review"] = changes.filter(status__in=[SchemeChange.Status.PROPOSED, SchemeChange.Status.APPROVED]).count()
        if tab == "review":
            rows = changes.select_related("created_by")
            if status in SchemeChange.Status.values:
                rows = rows.filter(status=status)
            if query:
                rows = rows.filter(Q(target_code__icontains=query) | Q(definition__title__icontains=query))
            filters = [("", "All proposals"), *SchemeChange.Status.choices]
        elif tab == "cycles":
            rows = AcademicCycle.objects.filter(institution=tenant)
            if query:
                rows = rows.filter(code__icontains=query)
            filters = []
        else:
            tab = "catalog"
            rows = schemes.order_by("-deadline", "title", "pk")
            if status == "open":
                rows = rows.filter(is_active=True, deadline__gte=today)
            elif status == "closed":
                rows = rows.filter(is_active=True, deadline__lt=today)
            elif status == "inactive":
                rows = rows.filter(is_active=False)
            if query:
                rows = rows.filter(Q(code__icontains=query) | Q(title__icontains=query) | Q(category__icontains=query))
            filters = [("", "All scholarships"), ("open", "Open"), ("closed", "Closed"), ("inactive", "Inactive")]
        page = Paginator(rows, 15).get_page(request.GET.get("page"))
        return self.render_workspace(
            request, "index", tenant, title="Scholarship workspace", tab=tab, query=query, status=status,
            filters=filters, page=page, counts=counts, today=today, **(extra_context or {}),
        )

    def add_view(self, request, form_url="", extra_context=None):
        if not self.has_add_permission(request):
            raise PermissionDenied
        return self.proposal_form(request)

    def revise(self, request, scheme_id):
        if not self.can_propose_revision(request):
            raise PermissionDenied
        scheme = get_object_or_404(self.get_queryset(request), pk=scheme_id)
        return self.proposal_form(request, scheme)

    def change_view(self, request, object_id, form_url="", extra_context=None):
        if request.method != "GET":
            return HttpResponseNotAllowed(["GET"])
        tenant = self.tenant(request)
        scheme = self.get_object(request, object_id)
        if scheme is None:
            raise Http404
        changes = SchemeChange.objects.filter(institution=tenant, target_code=scheme.code)[:8]
        return self.render_workspace(
            request, "detail", tenant, title=scheme.title, scheme=scheme, tab="catalog", proposals=changes,
            can_revise=self.can_propose_revision(request), today=timezone.localdate(),
            definition_fields=self.definition_rows(SchemeProposalForm(cycles=[], scheme=scheme).initial),
        )

    def proposal_form(self, request, scheme=None):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        tenant = self.tenant(request)
        cycles = list(AcademicCycle.objects.filter(institution=tenant))
        form = SchemeProposalForm(
            request.POST if request.method == "POST" else None, cycles=cycles, scheme=scheme,
            initial={"revision": revision(scheme)} if scheme else None,
        )
        if form.is_valid():
            data = form.cleaned_data
            try:
                with transaction.atomic():
                    locked_tenant = self.tenant(request, lock=True)
                    row = propose_change(
                        locked_tenant, request.user, uuid.uuid4().hex, data["code"].lower(), data["effective_on"],
                        form.definition(), data["revision"],
                    )
            except APIError as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(request, "Proposal submitted for review.", messages.SUCCESS)
                return redirect(PROPOSAL, proposal_id=row.pk)
        return self.render_workspace(
            request, "form", tenant, title="Propose an update" if scheme else "Add scholarship",
            tab="catalog", scheme=scheme, form=form, sections=form.field_sections(), needs_cycle=not cycles,
            submitting=request.method == "POST",
        )

    def add_cycle(self, request):
        if not self.can_add_cycle(request):
            raise PermissionDenied
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        tenant = self.tenant(request)
        form = AcademicCycleForm(request.POST if request.method == "POST" else None)
        if form.is_valid():
            data = {**form.cleaned_data}
            for field in ("starts_on", "ends_on"):
                data[field] = data[field].isoformat()
            try:
                with transaction.atomic():
                    locked_tenant = self.tenant(request, lock=True)
                    values = configuration_values(AcademicCycle, locked_tenant, data)
                    cycle = AcademicCycle.objects.create(institution=locked_tenant, **values)
                    record_event(request.user, uuid.uuid4().hex, "institution.academic-cycles_created", cycle.pk,
                                 after=cycle_data(cycle))
            except APIError as exc:
                form.add_error(None, str(exc))
            else:
                self.message_user(request, "Academic cycle created. You can now use it in a proposal.", messages.SUCCESS)
                if request.GET.get("next") == "scholarship" and self.has_add_permission(request):
                    return redirect("admin:schemes_scholarshipscheme_add")
                return redirect(f"{reverse(WORKSPACE)}?tab=cycles")
        return self.render_workspace(
            request, "form", tenant, title="Add academic cycle", tab="cycles", form=form,
            sections=[("Cycle dates", list(form.visible_fields()))], cycle_form=True, submitting=request.method == "POST",
        )

    def review(self, request, proposal_id):
        if request.method not in ("GET", "POST"):
            return HttpResponseNotAllowed(["GET", "POST"])
        tenant = self.tenant(request)
        rows = SchemeChange.objects.filter(institution=tenant)
        row = get_object_or_404(rows.select_related("created_by", "approved_by"), pk=proposal_id)
        actor = request.user
        may_decide = actor.role == Role.ADMIN and actor.has_perm(APPROVAL)
        form = SchemeDecisionForm(
            request.POST if request.method == "POST" else None, initial={"revision": revision(row)},
        )
        error_status = 400
        if request.method == "POST":
            if not may_decide:
                raise PermissionDenied
            if form.is_valid():
                data = form.cleaned_data
                try:
                    with transaction.atomic():
                        locked_tenant = self.tenant(request, lock=True)
                        locked = get_object_or_404(rows.select_for_update(), pk=proposal_id)
                        transition_proposal(
                            locked_tenant, actor, uuid.uuid4().hex, locked, data["action"], data["reason"],
                            data["revision"],
                        )
                except APIError as exc:
                    form.add_error(None, str(exc))
                    error_status = exc.status
                else:
                    feedback = {"APPROVE": "Proposal approved.", "REJECT": "Proposal rejected.", "APPLY": "Scholarship published."}
                    self.message_user(request, feedback[data["action"]], messages.SUCCESS)
                    return redirect(PROPOSAL, proposal_id=row.pk)
        history = InstitutionEvent.objects.filter(
            institution=tenant, resource_id=str(row.pk), kind__startswith="scheme.change_",
        ).select_related("actor")
        can_decide = may_decide and row.created_by_id != actor.pk and row.status == SchemeChange.Status.PROPOSED
        is_publisher = may_decide and row.approved_by_id == actor.pk and row.status == SchemeChange.Status.APPROVED
        current = self.get_queryset(request).filter(code=row.target_code).first()
        differences = []
        if current and row.base_revision and row.status in (SchemeChange.Status.PROPOSED, SchemeChange.Status.APPROVED):
            before = SchemeProposalForm(cycles=[], scheme=current).initial
            differences = self.definition_diff(before, row.definition)
        response = self.render_workspace(
            request, "review", tenant, title="Review proposal", tab="review", proposal=row,
            form=form, can_decide=can_decide, is_publisher=is_publisher, today=timezone.localdate(), history=history,
            definition_fields=self.definition_rows(row.definition), current_scheme=current, differences=differences,
        )
        if request.method == "POST":
            response.status_code = error_status
        return response

    @staticmethod
    def definition_rows(definition):
        labels = SchemeProposalForm.base_fields
        return {
            labels[field].label or field.replace("_", " ").capitalize(): (
                ", ".join(str(value) for value in definition[field]) if isinstance(definition[field], list) else definition[field]
            )
            for _, fields in SchemeProposalForm.sections for field in fields if field in definition
        }.items()

    @classmethod
    def definition_diff(cls, before, proposed):
        current = dict(cls.definition_rows(before))
        return [(label, current[label], value) for label, value in cls.definition_rows(proposed)
                if label in current and str(current[label]) != str(value)]
