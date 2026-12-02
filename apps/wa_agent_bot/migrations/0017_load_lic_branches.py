"""Load LIC's Branch Grievance Redressal Officers list 2021-22 (2,052 branch offices, from the
BO-GRO-LIST-2021-22-ENGLISH PDF) into lic_branches. Adds missing codes only: later admin uploads
and edits are never overwritten."""

import csv
import os

from django.db import migrations

CSV_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "lic_branches_2021_22.csv")
FIELDS = {"Branch Code": "code", "Branch Name": "name", "Division": "division", "Zone": "zone",
          "Branch Incharge": "incharge", "Phone": "phone", "Email": "email"}


def load(apps, schema_editor):
    LicBranch = apps.get_model("wa_agent_bot", "LicBranch")
    existing = set(LicBranch.objects.values_list("code", flat=True))
    with open(CSV_PATH, encoding="utf-8-sig", newline="") as f:
        rows = [{FIELDS[k]: (v or "").strip() for k, v in row.items() if k in FIELDS} for row in csv.DictReader(f)]
    LicBranch.objects.bulk_create(
        [LicBranch(**row) for row in rows if row["code"] and row["code"] not in existing], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("wa_agent_bot", "0016_lic_branch")]
    operations = [migrations.RunPython(load, migrations.RunPython.noop)]
