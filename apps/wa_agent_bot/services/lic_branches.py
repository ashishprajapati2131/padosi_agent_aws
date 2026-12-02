"""LIC branch offices: the lookup used by the LIAFI flow, and the admin upload (CSV or Excel)."""

import csv
import io
import re

from django.db import transaction

from ..models import LicBranch

# Upload column headers (any case / spacing) → LicBranch fields.
COLUMNS = {
    "branch code": "code",
    "branch name": "name",
    "division": "division",
    "zone": "zone",
    "branch incharge": "incharge",
    "phone": "phone",
    "email": "email",
}
FIELDS = ["code", "name", "division", "zone", "incharge", "phone", "email"]
MAX_ROWS = 20000


def normalize_code(value):
    """'18 a', '18-A' and '18A' are the same branch."""
    return re.sub(r"[^0-9A-Za-z]", "", str(value or "")).upper()[:20]


def find(code):
    code = normalize_code(code)
    return LicBranch.objects.filter(code=code).first() if code else None


def details(branch):
    """The branch as plain values, kept with the agent's LIAFI registration."""
    return {field: getattr(branch, field) for field in FIELDS if field != "email"}


def _read_rows(upload):
    name = (upload.name or "").lower()
    if name.endswith(".csv"):
        return list(
            csv.reader(io.StringIO(upload.read().decode("utf-8-sig", errors="replace")))
        )
    if name.endswith(".xlsx"):
        from openpyxl import load_workbook

        sheet = load_workbook(upload, read_only=True, data_only=True).active
        return [
            ["" if cell is None else str(cell) for cell in row]
            for row in sheet.iter_rows(values_only=True)
        ]
    raise ValueError("Upload a .csv or .xlsx file.")


def import_file(upload):
    """Same code → details updated, new code → added, nothing removed.
    Returns {"added": n, "updated": n, "unchanged": n, "skipped": ["row 7: no branch code", ...]}."""
    rows = _read_rows(upload)
    if not rows:
        raise ValueError("The file is empty.")
    header = [
        COLUMNS.get(re.sub(r"\s+", " ", str(h or "")).strip().lower()) for h in rows[0]
    ]
    if "code" not in header or "name" not in header:
        raise ValueError(
            "The first row must name the columns: at least 'Branch Code' and 'Branch Name'."
        )
    if len(rows) - 1 > MAX_ROWS:
        raise ValueError(f"At most {MAX_ROWS} branches per file.")

    limits = {field: LicBranch._meta.get_field(field).max_length for field in FIELDS}
    existing = {branch.code: branch for branch in LicBranch.objects.all()}
    new, changed, unchanged, skipped, seen = [], [], 0, [], set()
    for number, row in enumerate(rows[1:], start=2):
        values = {
            field: re.sub(r"\s+", " ", str(row[i] if i < len(row) else "")).strip()
            for i, field in enumerate(header)
            if field
        }
        if not any(values.values()):
            continue  # blank line
        values["code"] = normalize_code(values.get("code"))
        values = {field: values.get(field, "")[: limits[field]] for field in FIELDS}
        if not values["code"]:
            skipped.append(f"row {number}: no branch code")
        elif not values["name"]:
            skipped.append(f"row {number}: branch {values['code']} has no name")
        elif values["code"] in seen:
            skipped.append(
                f"row {number}: branch {values['code']} appears twice in the file"
            )
        else:
            seen.add(values["code"])
            branch = existing.get(values["code"])
            if branch is None:
                new.append(LicBranch(**values))
            elif any(getattr(branch, field) != values[field] for field in FIELDS):
                for field in FIELDS:
                    setattr(branch, field, values[field])
                changed.append(branch)
            else:
                unchanged += 1
    with transaction.atomic():
        LicBranch.objects.bulk_create(new, batch_size=500)
        LicBranch.objects.bulk_update(changed, FIELDS[1:], batch_size=500)
    return {
        "added": len(new),
        "updated": len(changed),
        "unchanged": unchanged,
        "skipped": skipped,
    }


def sample_csv():
    """Header row plus two real branches, for admins preparing a file."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        [
            "Branch Code",
            "Branch Name",
            "Division",
            "Zone",
            "Branch Incharge",
            "Phone",
            "Email",
        ]
    )
    for branch in LicBranch.objects.all()[:2]:
        writer.writerow([getattr(branch, field) for field in FIELDS])
    return out.getvalue()
