"""
Bulk employee upload from an Excel (.xlsx) or CSV staff list. System administrator only.

Flow: read_workbook() turns the file into plain rows per sheet (JSON-safe, kept in the session),
plan() checks every row against the database and says what will happen to it, and
apply_plan() creates new employees / updates existing ones (matched on employee ID).
Nothing is ever deleted.
"""
import csv
import io
import re
import secrets
from datetime import date, datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q

from accounts.models import RoleChoices, User
from accounts.services import EmployeeError, create_employee, update_employee
from organization.models import Branch, Department

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_ROWS = 2000

# Accepted header spellings (compared lower-case, without punctuation).
COLUMNS = {
    "employee_id": ["emp no", "employee id", "employee no", "emp id", "employee number", "emp code", "employee code"],
    "name": ["employee name", "name", "full name"],
    "designation": ["designation", "title", "job title", "position"],
    "department": ["department", "dept"],
    "email": ["email address", "email", "e mail", "email id", "mail"],
    "role": ["role", "access role", "system role", "portal role"],
    "branch": ["branch", "office", "location", "branch code"],
    "date_of_joining": ["date of joining", "doj", "joining date", "date joined"],
    "phone": ["phone", "mobile", "phone number", "mobile number", "contact number"],
}
REQUIRED = ("employee_id", "name")

ROLE_ALIASES = {
    "employee": RoleChoices.EMPLOYEE, "staff": RoleChoices.EMPLOYEE,
    "lead": RoleChoices.LEAD_MANAGER, "lead manager": RoleChoices.LEAD_MANAGER, "manager": RoleChoices.LEAD_MANAGER,
    "lead / manager": RoleChoices.LEAD_MANAGER, "lead_manager": RoleChoices.LEAD_MANAGER,
    "admin": RoleChoices.ADMIN_MANAGER, "admin manager": RoleChoices.ADMIN_MANAGER,
    "admin_manager": RoleChoices.ADMIN_MANAGER,
    "hr": RoleChoices.HR_COORDINATOR, "hr coordinator": RoleChoices.HR_COORDINATOR,
    "hr_coordinator": RoleChoices.HR_COORDINATOR,
    "director": RoleChoices.DIRECTOR,
}
NO_EMAIL_DOMAIN = "no-email.invalid"


class BulkImportError(Exception):
    """The file as a whole cannot be read."""


def can_bulk_upload(user):
    """Bulk upload is reserved for the system administrator (superuser)."""
    return bool(user and user.is_authenticated and user.is_superuser)


# ------------------------------------------------------------------ reading

def _norm_header(value):
    return re.sub(r"[^a-z0-9]+", " ", str(value or "").lower()).strip()


def _cell(value):
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return " ".join(str(value).split())


def _header_map(row):
    """{field: column index} when `row` looks like the header row, else None."""
    found = {}
    for idx, value in enumerate(row):
        h = _norm_header(value)
        for field, names in COLUMNS.items():
            if field not in found and h in names:
                found[field] = idx
    return found if all(f in found for f in REQUIRED) else None


def _sheet_rows(title, raw_rows):
    """Find the header within the first 15 rows and return the sheet's data rows."""
    raw_rows = list(raw_rows)
    for h_idx, row in enumerate(raw_rows[:15]):
        cols = _header_map(row)
        if cols:
            break
    else:
        return {"title": title, "error": "No header row with 'Emp. No.' and 'Employee Name' columns found.", "rows": [],
                "columns": []}
    rows = []
    for offset, row in enumerate(raw_rows[h_idx + 1:], start=h_idx + 2):
        values = {f: _cell(row[i]) if i < len(row) else "" for f, i in cols.items()}
        if not any(values.values()):
            continue
        values["line"] = offset
        rows.append(values)
    return {"title": title, "error": "", "rows": rows, "columns": sorted(cols)}


def read_workbook(uploaded_file):
    """Return [{title, error, rows, columns}] for every sheet of an .xlsx or .csv upload."""
    name = (getattr(uploaded_file, "name", "") or "").lower()
    if uploaded_file.size > MAX_FILE_BYTES:
        raise BulkImportError("The file is larger than 5 MB.")
    data = uploaded_file.read()

    if name.endswith(".csv"):
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("latin-1")
        sheets = [_sheet_rows(uploaded_file.name.rsplit(".", 1)[0], csv.reader(io.StringIO(text)))]
    elif name.endswith(".xlsx"):
        import openpyxl
        try:
            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
        except Exception:
            raise BulkImportError("This file could not be opened as an Excel workbook. Save it as .xlsx and try again.")
        sheets = [_sheet_rows(ws.title, ws.iter_rows(values_only=True)) for ws in wb.worksheets]
        wb.close()
    else:
        raise BulkImportError("Upload an Excel (.xlsx) or CSV file. Older .xls files must be re-saved as .xlsx.")

    total = sum(len(s["rows"]) for s in sheets)
    if total == 0:
        raise BulkImportError("No employee rows were found. The sheet needs 'Emp. No.' and 'Employee Name' columns.")
    if total > MAX_ROWS:
        raise BulkImportError(f"The file has {total} rows; the limit is {MAX_ROWS} per upload.")
    return sheets


# ------------------------------------------------------------------ planning

def guess_branch(sheet_title, branches):
    """Branch whose city, name or code appears in the sheet name (e.g. 'Dubai Office' -> Dubai)."""
    title = sheet_title.lower()
    for b in branches:
        keys = [b.code, b.city, b.name, b.code.split("-")[-1]]
        if any(k and len(k) >= 3 and k.lower() in title for k in keys):
            return b
    return None


def _match_branch(value, branches):
    v = value.strip().lower()
    for b in branches:
        if v in {b.code.lower(), (b.city or "").lower(), b.name.lower()}:
            return b
    return guess_branch(value, branches)


def _parse_date(value):
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d %b %Y", "%d-%b-%Y", "%d %B %Y"):
        try:
            return datetime.strptime(value.strip(), fmt).date()
        except ValueError:
            continue
    return None


def _split_name(name):
    first, _, last = name.partition(" ")
    return first, last


def plan(sheets, sheet_branch_ids, included):
    """
    Check every row. `sheet_branch_ids` maps sheet index -> branch id (or None); `included` is the set of
    sheet indexes to import. Returns the sheets with per-row 'action' (create / update / error),
    'messages' and resolved values, plus totals.
    """
    branches = list(Branch.objects.filter(is_active=True))
    by_id = {b.id: b for b in branches}
    departments = {d.name.lower(): d for d in Department.objects.all()}

    ids = [r["employee_id"].upper() for i, s in enumerate(sheets) if i in included for r in s["rows"]]
    existing = {u.employee_id.upper(): u for u in User.objects.filter(employee_id__in=ids)}
    seen_ids, seen_emails = {}, {}
    out, totals = [], {"create": 0, "update": 0, "error": 0}

    for idx, sheet in enumerate(sheets):
        sheet_branch = by_id.get(sheet_branch_ids.get(idx))
        checked = []
        for raw in sheet["rows"]:
            row = dict(raw)
            errors, notes = [], []
            emp_id = raw["employee_id"].strip().upper()
            name = raw["name"].strip()
            row["employee_id"] = emp_id

            if not emp_id:
                errors.append("Employee ID is missing.")
            elif not re.fullmatch(r"[A-Z0-9][A-Z0-9_.\-/]{0,29}", emp_id):
                errors.append("Employee ID may only use letters, digits, - _ . / (max 30).")
            if not name:
                errors.append("Employee name is missing.")

            user = existing.get(emp_id)
            if user is not None and user.is_superuser:
                errors.append("This is the system administrator account; it cannot be changed by upload.")

            # Email
            email = raw.get("email", "").strip().lower()
            try:
                validate_email(email)
            except ValidationError:
                if user is not None:
                    notes.append("No valid email in the file; the current email is kept.")
                    email = ""
                else:
                    notes.append(f"No valid email ('{raw.get('email', '') or 'blank'}'); "
                                 "they can sign in with the employee ID.")
                    email = f"{emp_id.lower()}@{NO_EMAIL_DOMAIN}" if emp_id else ""
            if email and idx in included:
                owner = User.objects.filter(email__iexact=email).exclude(employee_id__iexact=emp_id).first()
                if owner is not None:
                    errors.append(f"Email {email} already belongs to {owner.full_name} ({owner.employee_id}).")
                elif email in seen_emails and seen_emails[email] != emp_id:
                    errors.append(f"Email {email} is also used by {seen_emails[email]} in this file.")
                seen_emails.setdefault(email, emp_id)
            row["email"] = email

            if emp_id and idx in included:
                if emp_id in seen_ids:
                    errors.append(f"Employee ID appears more than once in the file (also {seen_ids[emp_id]}).")
                else:
                    seen_ids[emp_id] = f"{sheet['title']} row {raw['line']}"

            # Branch: row column first, then the sheet's branch
            branch = sheet_branch
            if raw.get("branch"):
                branch = _match_branch(raw["branch"], branches)
                if branch is None:
                    errors.append(f"Unknown branch '{raw['branch']}'.")
            elif branch is None:
                errors.append("No branch: choose one for this sheet.")
            row["branch_id"] = branch.id if branch else None
            row["branch_name"] = branch.name if branch else ""

            # Department
            dept_name = raw.get("department", "").strip()
            row["department_new"] = bool(dept_name) and dept_name.lower() not in departments
            if row["department_new"]:
                notes.append(f"New department '{dept_name}' will be created.")

            # Role (optional column)
            role_raw = raw.get("role", "").strip()
            role = ""
            if role_raw:
                role = ROLE_ALIASES.get(role_raw.lower()) or (role_raw.upper() if role_raw.upper() in RoleChoices.values else "")
                if not role:
                    errors.append(f"Unknown role '{role_raw}'. Use Employee, Lead, Admin Manager, HR Coordinator or Director.")
            row["role"] = role
            row["role_label"] = RoleChoices(role).label if role else (
                user.get_role_display() if user is not None else RoleChoices.EMPLOYEE.label)

            # Date of joining (optional column)
            doj = raw.get("date_of_joining", "").strip()
            row["date_of_joining"] = ""
            if doj:
                parsed = _parse_date(doj)
                if parsed is None:
                    errors.append(f"Date of joining '{doj}' is not a date (use YYYY-MM-DD or DD/MM/YYYY).")
                else:
                    row["date_of_joining"] = parsed.isoformat()

            if errors:
                action = "error"
            elif user is not None:
                action = "update"
            else:
                action = "create"
            row.update(action=action, errors=errors, notes=notes,
                       current_name=user.full_name if user is not None else "")
            if idx in included:
                totals[action] += 1
            checked.append(row)
        out.append({**sheet, "index": idx, "branch_id": sheet_branch.id if sheet_branch else None,
                    "included": idx in included, "rows": checked})
    return out, totals


# ------------------------------------------------------------------ applying

def _department(name, org, cache):
    key = name.lower()
    if key not in cache:
        dept = Department.objects.filter(name__iexact=name).first()
        if dept is None:
            base = re.sub(r"[^A-Z0-9]", "", name.upper())[:12] or "DEPT"
            code, n = base, 2
            while Department.objects.filter(code=code).exists():
                code, n = f"{base[:10]}{n}", n + 1
            dept = Department.objects.create(organization=org, code=code, name=name, is_active=True)
        elif not dept.is_active:
            dept.is_active = True
            dept.save(update_fields=["is_active"])
        cache[key] = dept
    return cache[key]


@transaction.atomic
def apply_plan(actor, planned_sheets):
    """Create / update every valid row of the included sheets. Returns (created, updated, failed, credentials)."""
    if not can_bulk_upload(actor):
        raise EmployeeError("Only the system administrator can bulk upload employees.")
    created, updated, failed, credentials = [], [], [], []
    dept_cache = {}
    for sheet in planned_sheets:
        if not sheet["included"]:
            continue
        for row in sheet["rows"]:
            if row["action"] == "error":
                continue
            branch = Branch.objects.get(pk=row["branch_id"])
            first, last = _split_name(row["name"])
            data = {
                "employee_id": row["employee_id"], "first_name": first, "last_name": last,
                "designation": row.get("designation", ""), "primary_branch": branch.id,
            }
            if row.get("department"):
                data["department"] = _department(row["department"], branch.organization, dept_cache).id
            if row.get("email"):
                data["email"] = row["email"]
            if row.get("role"):
                data["role"] = row["role"]
            if row.get("date_of_joining"):
                data["date_of_joining"] = row["date_of_joining"]
            if row.get("phone"):
                data["phone"] = row["phone"]
            try:
                with transaction.atomic():
                    if row["action"] == "update":
                        emp = User.objects.get(employee_id__iexact=row["employee_id"])
                        update_employee(actor, emp, data)
                        updated.append(emp)
                    else:
                        data["password"] = ""
                        data.setdefault("role", RoleChoices.EMPLOYEE)
                        emp, _ = create_employee(actor, data)
                        password = settings.EMPLOYEE_DEFAULT_PASSWORD
                        emp.set_password(password)
                        emp.save(update_fields=["password"])
                        created.append(emp)
                        credentials.append({
                            "employee_id": emp.employee_id, "name": emp.full_name, "email": emp.email,
                            "role": emp.get_role_display(), "branch": branch.name, "password": password,
                        })
            except (EmployeeError, User.DoesNotExist) as e:
                failed.append({"employee_id": row["employee_id"], "name": row["name"], "error": str(e)})
    return created, updated, failed, credentials


# ------------------------------------------------------------------ template

TEMPLATE_HEADERS = ["Sl. No.", "Emp. No.", "Employee Name", "Designation", "Department", "Email Address",
                    "Role", "Date of Joining"]


def template_workbook():
    """A blank upload template (one sheet per active branch) as .xlsx bytes."""
    import openpyxl
    from openpyxl.styles import Font, PatternFill
    from openpyxl.worksheet.datavalidation import DataValidation

    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    branches = list(Branch.objects.filter(is_active=True)) or [None]
    for b in branches:
        ws = wb.create_sheet((f"{b.city or b.name} Office" if b else "Employees")[:31])
        ws.append(TEMPLATE_HEADERS)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor="0B4F6C")
        ws.freeze_panes = "A2"
        roles = DataValidation(type="list", formula1='"Employee,Lead Manager,Admin Manager,HR Coordinator,Director"',
                               allow_blank=True)
        ws.add_data_validation(roles)
        roles.add("G2:G2000")
        for col, width in zip("ABCDEFGH", (8, 12, 30, 30, 20, 40, 18, 16)):
            ws.column_dimensions[col].width = width
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def credentials_csv(credentials):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["Employee ID", "Name", "Email (login)", "Role", "Branch", "Initial password"])
    for c in credentials:
        w.writerow([c["employee_id"], c["name"], c["email"], c["role"], c["branch"], c["password"]])
    return buf.getvalue()
