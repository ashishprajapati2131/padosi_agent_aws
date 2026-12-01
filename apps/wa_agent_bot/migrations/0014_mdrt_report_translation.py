import json

from django.db import migrations, models

OLD_KEY = "mdrt2027_report_i18n"


def to_table(apps, schema_editor):
    SiteSetting = apps.get_model("home", "SiteSetting")
    Translation = apps.get_model("wa_agent_bot", "MdrtReportTranslation")
    row = SiteSetting.objects.filter(key=OLD_KEY).first()
    if not row:
        return
    try:
        store = json.loads(row.value or "{}")
    except ValueError:
        store = {}  # a truncated TEXT value cannot be recovered; it is re-translated on demand
    for lang, data in (store if isinstance(store, dict) else {}).items():
        if isinstance(data, dict) and data:
            Translation.objects.update_or_create(lang=lang, defaults={"data": data})
    row.delete()
    from django.core.cache import cache

    cache.delete("site_settings_all")


def to_setting(apps, schema_editor):
    SiteSetting = apps.get_model("home", "SiteSetting")
    Translation = apps.get_model("wa_agent_bot", "MdrtReportTranslation")
    store = {t.lang: t.data for t in Translation.objects.all()}
    if store:
        SiteSetting.objects.update_or_create(key=OLD_KEY, defaults={"value": json.dumps(store), "group": "whatsapp"})


class Migration(migrations.Migration):
    dependencies = [
        ("wa_agent_bot", "0013_mdrt2027_branch_code"),
        ("home", "0014_privacy_policy"),
    ]

    operations = [
        migrations.CreateModel(
            name="MdrtReportTranslation",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("lang", models.CharField(max_length=10, unique=True)),
                ("data", models.JSONField(default=dict)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
            options={"db_table": "mdrt2027_report_i18n"},
        ),
        migrations.RunPython(to_table, to_setting),
    ]
