from django import forms
from django.utils import timezone

from certischolar.api import is_database_text


class DateInput(forms.DateInput):
    input_type = "date"


class SchemeProposalForm(forms.Form):
    code = forms.SlugField(max_length=64, label="Scholarship code")
    title = forms.CharField(max_length=200)
    publisher = forms.CharField(max_length=160)
    publisher_type = forms.CharField(max_length=80, initial="University")
    trust_label = forms.CharField(max_length=120, initial="Institutional listing")
    category = forms.CharField(max_length=100)
    education_level = forms.CharField(max_length=100, initial="Undergraduate")
    location = forms.CharField(max_length=120, initial="Punjab, India")
    description = forms.CharField(max_length=5000, widget=forms.Textarea(attrs={"rows": 5}))
    benefit_summary = forms.CharField(max_length=160)
    benefit_percentage = forms.DecimalField(min_value=0, max_value=100, max_digits=5, decimal_places=2, required=False)
    min_percentage = forms.DecimalField(
        min_value=0, max_value=100, max_digits=5, decimal_places=2, required=False, label="Minimum academic percentage",
    )
    max_annual_income = forms.IntegerField(
        min_value=0, max_value=2_147_483_647, required=False, label="Maximum annual income (₹)",
    )
    requires_income_cert = forms.BooleanField(required=False, label="Require an income certificate")
    requires_category_cert = forms.BooleanField(required=False, label="Require a category certificate")
    quota_seats = forms.IntegerField(min_value=1, max_value=100_000, initial=250, label="Available seats")
    tags = forms.CharField(required=False, max_length=656, help_text="Separate up to 16 tags with commas.")
    academic_cycle = forms.ChoiceField(choices=())
    deadline = forms.DateField(widget=DateInput())
    effective_on = forms.DateField(widget=DateInput(), label="Earliest publish date")
    is_active = forms.BooleanField(required=False, initial=True, label="Enable applications after publication")
    revision = forms.CharField(required=False, widget=forms.HiddenInput())

    sections = (
        ("Listing", ("code", "title", "publisher", "publisher_type", "trust_label", "category",
                     "education_level", "location", "description", "tags")),
        ("Funding and eligibility", ("benefit_summary", "benefit_percentage", "min_percentage", "max_annual_income",
                                     "quota_seats", "requires_income_cert", "requires_category_cert")),
        ("Publication", ("academic_cycle", "deadline", "effective_on", "is_active")),
    )

    def __init__(self, *args, cycles, scheme=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["academic_cycle"].choices = [("", "Select an academic cycle"), *(
            (cycle.code, f"{cycle.code} ({cycle.starts_on:%d %b %Y} to {cycle.ends_on:%d %b %Y})")
            for cycle in cycles
        )]
        self.initial.setdefault("effective_on", timezone.localdate())
        if scheme is not None:
            self.fields["code"].disabled = True
            for key in self.fields.keys() - {"effective_on", "revision", "tags"}:
                self.initial[key] = getattr(scheme, key)
            self.initial["tags"] = ", ".join(scheme.tags)

    def clean_tags(self):
        return [tag.strip() for tag in self.cleaned_data["tags"].split(",") if tag.strip()]

    def field_sections(self):
        return [(heading, [self[name] for name in names]) for heading, names in self.sections]

    def definition(self):
        return {key: value.isoformat() if key == "deadline" else value
                for key, value in self.cleaned_data.items() if key not in {"code", "effective_on", "revision"}}


class AcademicCycleForm(forms.Form):
    code = forms.SlugField(max_length=32, label="Cycle code")
    starts_on = forms.DateField(widget=DateInput())
    ends_on = forms.DateField(widget=DateInput())

    def clean(self):
        data = super().clean()
        if data.get("starts_on") and data.get("ends_on") and data["starts_on"] > data["ends_on"]:
            self.add_error("ends_on", "The end date must be on or after the start date.")
        return data


class SchemeDecisionForm(forms.Form):
    action = forms.ChoiceField(choices=(("APPROVE", "Approve"), ("REJECT", "Reject"), ("APPLY", "Publish")))
    reason = forms.CharField(max_length=500, widget=forms.Textarea(attrs={"rows": 3}), label="Decision note")
    revision = forms.CharField(widget=forms.HiddenInput())

    def clean_reason(self):
        reason = self.cleaned_data["reason"]
        if not is_database_text(reason):
            raise forms.ValidationError("Enter valid text for the decision note.")
        return reason
