"""
Replace all employees and transactional data with the Dubai Office staff list.

    python manage.py import_dubai_employees "GWM and GWE Employee List.xlsx" --out creds.csv --confirm

Deletes every non-superuser account, all expense claims, leave applications / balances / approvals
and notifications. Keeps superusers (the system administrator) and configuration: organisation,
branches, expense categories, leave types, policies and holiday calendars.
Every new employee starts with settings.EMPLOYEE_DEFAULT_PASSWORD (password1234); the --out CSV lists them.
"""
import csv


from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from accounts.models import EmployeeProfile, RoleChoices, User, UserBranchScope
from expenses.models import ExpenseApproval, ExpenseAttachment, ExpenseClaim, ReimbursementPayment
from leaves.models import (LeaveAccrualRun, LeaveApplication, LeaveApproval, LeaveAuditLog,
                           LeaveLedgerEntry, LeavePolicyAssignment)
from notifications.models import DeviceRegistration, NotificationEvent
from organization.models import Branch, Department, Organization

ROLE_BY_ID = {
    "GWM001": RoleChoices.DIRECTOR,        # Pyarilal Kandy
    "GWM011": RoleChoices.DIRECTOR,        # Joe Joe CS
    "GWM049": RoleChoices.ADMIN_MANAGER,   # Thalia Reyes
    "GWM058": RoleChoices.HR_COORDINATOR,  # Kimberly Santisas
    "GWM052": RoleChoices.LEAD_MANAGER,    # Narayanan Avaroth - Lead Piping Engineer
}
NAME_FIX = {"GWM011": ("Joe Joe", "CS")}
# The sheet has these two addresses swapped (each name carries the other's mailbox).
EMAIL_FIX = {
    "GWM098": "aditya.thulaseedharan@greatwatersenergy.com",
    "GWM099": "hafidz.deryantono@greatwatersenergy.com",
}
DEPTS = {"Management": "MGMT", "Drafting": "DRAFT", "Administration": "ADMIN", "Engineering": "ENG"}


class Command(BaseCommand):
    help = "Wipe employees and transactional data, then import the Dubai Office staff list from the xlsx."

    def add_arguments(self, parser):
        parser.add_argument("xlsx")
        parser.add_argument("--out", default="dubai_employee_credentials.csv")
        parser.add_argument("--sheet", default="Dubai Office")
        parser.add_argument("--branch", default="GW-DXB")
        parser.add_argument("--confirm", action="store_true", help="Required: this deletes data.")

    def handle(self, xlsx, out, sheet, branch, confirm, **options):
        if not confirm:
            raise CommandError("This deletes all employees and records except superusers. Re-run with --confirm.")
        import openpyxl

        rows = []
        for r in openpyxl.load_workbook(xlsx, data_only=True)[sheet].iter_rows(values_only=True):
            if len(r) < 6 or not r[1] or str(r[1]).strip() == "Emp. No.":
                continue
            emp_id, name, desig, dept, email = (str(x).strip() for x in r[1:6])
            rows.append(dict(emp_id=emp_id.upper(), name=" ".join(name.split()), desig=desig, dept=dept, email=email))
        if not rows:
            raise CommandError(f"No employees found in sheet '{sheet}'.")
        unknown = {r["dept"] for r in rows} - set(DEPTS)
        if unknown:
            raise CommandError(f"Unknown departments in sheet: {', '.join(sorted(unknown))}")

        try:
            org = Organization.objects.get(code="GW")
            dubai = Branch.objects.get(code=branch)
        except (Organization.DoesNotExist, Branch.DoesNotExist) as e:
            raise CommandError(f"Organisation GW / branch {branch} missing: {e}")

        with transaction.atomic():
            NotificationEvent.objects.all().delete()
            DeviceRegistration.objects.all().delete()
            LeaveAuditLog.objects.all().delete()
            LeaveApproval.objects.all().delete()
            LeaveApplication.objects.all().delete()
            LeaveLedgerEntry.objects.all().delete()
            LeaveAccrualRun.objects.all().delete()
            LeavePolicyAssignment.objects.exclude(employee=None).delete()
            LeavePolicyAssignment.objects.exclude(department=None).delete()
            receipt_files = [a.file.name for a in ExpenseAttachment.objects.all() if a.file]
            ReimbursementPayment.objects.all().delete()
            ExpenseApproval.objects.all().delete()
            ExpenseClaim.objects.all().delete()
            UserBranchScope.objects.all().delete()
            User.objects.filter(is_superuser=False).delete()

            dept_objs = {}
            for name, code in DEPTS.items():
                dept_objs[name], _ = Department.objects.update_or_create(
                    code=code, defaults={"organization": org, "name": name, "is_active": True})
            EmployeeProfile.objects.exclude(department__code__in=DEPTS.values()).update(department=None)
            Department.objects.exclude(code__in=DEPTS.values()).delete()

            creds = []
            for row in rows:
                eid = row["emp_id"]
                email = EMAIL_FIX.get(eid, row["email"]).lower()
                if "@" not in email:
                    email = f"{eid.lower()}@no-email.invalid"
                if User.objects.filter(email__iexact=email).exists():
                    raise CommandError(f"{eid}: email {email} is already used by a superuser account.")
                first, _, last = row["name"].partition(" ")
                first, last = NAME_FIX.get(eid, (first, last))
                role = ROLE_BY_ID.get(eid, RoleChoices.EMPLOYEE)
                password = settings.EMPLOYEE_DEFAULT_PASSWORD
                user = User.objects.create_user(
                    username=eid, employee_id=eid, email=email, password=password,
                    first_name=first, last_name=last, role=role, primary_branch=dubai,
                    is_global_scope=(role == RoleChoices.DIRECTOR),
                )
                EmployeeProfile.objects.create(user=user, department=dept_objs[row["dept"]], designation=row["desig"])
                creds.append([eid, row["name"], email, role.label, row["desig"], password])

        # Only remove receipt files once the database change has committed.
        from django.core.files.storage import default_storage
        for name in receipt_files:
            default_storage.delete(name)

        with open(out, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["Employee ID", "Name", "Email (login)", "Role", "Designation", "Initial password"])
            w.writerows(creds)
        self.stdout.write(self.style.SUCCESS(f"Imported {len(creds)} employees. Passwords written to {out}"))
