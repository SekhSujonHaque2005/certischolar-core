from django.db import migrations


def backfill(apps, schema_editor):
    db = schema_editor.connection.alias
    user = apps.get_model("identity", "User")
    institution = apps.get_model("institutions", "Institution")
    scheme = apps.get_model("schemes", "ScholarshipScheme")
    application = apps.get_model("documents", "Application")

    tenants = set(user.objects.using(db).order_by().values_list("tenant_id", flat=True).distinct())
    tenants.add("lpu-main")
    for tenant_id in sorted(tenants):
        institution.objects.using(db).get_or_create(pk=tenant_id, defaults={"name": tenant_id})

    owners = {}
    pairs = application.objects.using(db).order_by().values_list("scheme_id", "applicant__tenant_id").distinct()
    for scheme_id, tenant_id in pairs:
        owners.setdefault(scheme_id, set()).add(tenant_id)
    for row in scheme.objects.using(db).filter(institution__isnull=True).iterator(chunk_size=500):
        candidates = owners.get(row.pk, {"lpu-main"})
        if len(candidates) == 1:
            scheme.objects.using(db).filter(pk=row.pk).update(institution_id=candidates.pop())


class Migration(migrations.Migration):
    dependencies = [
        ("schemes", "0003_scholarshipscheme_institution"),
        ("documents", "0007_application_committee_round"),
        ("identity", "0005_enrollment_consent"),
    ]
    operations = [migrations.RunPython(backfill, migrations.RunPython.noop)]
