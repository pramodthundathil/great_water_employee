"""
Bulk employee upload (system administrator only): upload -> preview -> confirm -> credentials.
The parsed rows live in the session between steps; nothing is written until "Import" is pressed.
"""
from datetime import date

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse

from accounts.bulk_import import (
    BulkImportError, apply_plan, can_bulk_upload, credentials_csv, guess_branch, plan, read_workbook,
    template_workbook,
)
from accounts.services import EmployeeError
from organization.models import Branch

SESSION_UPLOAD = "bulk_upload"
SESSION_RESULT = "bulk_upload_result"


def _deny(request):
    messages.error(request, "Only the system administrator can bulk upload employees.")
    return redirect("portal_employees")


def _selections_from_post(request, upload):
    branch_ids, included = {}, []
    for i, _ in enumerate(upload["sheets"]):
        value = request.POST.get(f"sheet_{i}_branch", "")
        branch_ids[str(i)] = int(value) if value.isdigit() else None
        if request.POST.get(f"sheet_{i}_include"):
            included.append(i)
    upload["branch_ids"], upload["included"] = branch_ids, included
    request.session[SESSION_UPLOAD] = upload


def _plan(upload):
    branch_ids = {int(k): v for k, v in upload["branch_ids"].items()}
    return plan(upload["sheets"], branch_ids, set(upload["included"]))


@login_required
def employees_bulk_upload_view(request):
    if not can_bulk_upload(request.user):
        return _deny(request)
    here = reverse("portal_employees_bulk_upload")
    upload = request.session.get(SESSION_UPLOAD)

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "upload":
            f = request.FILES.get("file")
            if not f:
                messages.error(request, "Choose an Excel (.xlsx) or CSV file to upload.")
                return redirect(here)
            try:
                sheets = read_workbook(f)
            except BulkImportError as e:
                messages.error(request, str(e))
                return redirect(here)
            branches = list(Branch.objects.filter(is_active=True))
            branch_ids, included = {}, []
            for i, s in enumerate(sheets):
                guess = guess_branch(s["title"], branches)
                branch_ids[str(i)] = guess.id if guess else (branches[0].id if len(branches) == 1 else None)
                if s["rows"] and not s["error"]:
                    included.append(i)
            request.session.pop(SESSION_RESULT, None)
            request.session[SESSION_UPLOAD] = {
                "file_name": f.name, "sheets": sheets, "branch_ids": branch_ids, "included": included,
            }
            return redirect(here)

        if action == "cancel":
            request.session.pop(SESSION_UPLOAD, None)
            return redirect(here)

        if action == "finish":
            request.session.pop(SESSION_RESULT, None)
            return redirect("portal_employees")

        if upload and action in ("recheck", "confirm"):
            _selections_from_post(request, upload)
            if action == "recheck":
                return redirect(here)
            if not upload["included"]:
                messages.error(request, "Tick at least one sheet to import.")
                return redirect(here)
            planned, _ = _plan(upload)
            try:
                created, updated, failed, credentials = apply_plan(request.user, planned)
            except EmployeeError as e:
                messages.error(request, str(e))
                return redirect(here)
            skipped = sum(1 for s in planned if s["included"] for r in s["rows"] if r["action"] == "error")
            request.session.pop(SESSION_UPLOAD, None)
            request.session[SESSION_RESULT] = {
                "file_name": upload["file_name"], "created": len(created), "updated": len(updated),
                "skipped": skipped + len(failed), "failed": failed, "credentials": credentials,
            }
            return redirect(here)
        return redirect(here)

    result = request.session.get(SESSION_RESULT)
    context = {"active_nav": "employees", "result": result, "upload": None,
               "default_password": settings.EMPLOYEE_DEFAULT_PASSWORD}
    if result is None and upload:
        planned, totals = _plan(upload)
        context.update(
            upload=upload, sheets=planned, totals=totals,
            branches=Branch.objects.filter(is_active=True),
        )
    return render(request, "portal/employees_bulk_upload.html", context)


@login_required
def employees_bulk_template_view(request):
    if not can_bulk_upload(request.user):
        return _deny(request)
    response = HttpResponse(
        template_workbook(),
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )
    response["Content-Disposition"] = 'attachment; filename="employee_upload_template.xlsx"'
    return response


@login_required
def employees_bulk_credentials_view(request):
    if not can_bulk_upload(request.user):
        return _deny(request)
    result = request.session.get(SESSION_RESULT)
    if not result or not result["credentials"]:
        messages.error(request, "There are no new-employee passwords to download.")
        return redirect("portal_employees_bulk_upload")
    response = HttpResponse(credentials_csv(result["credentials"]), content_type="text/csv")
    response["Content-Disposition"] = (
        f'attachment; filename="new_employee_passwords_{date.today().isoformat()}.csv"')
    response["Cache-Control"] = "no-store"
    return response
