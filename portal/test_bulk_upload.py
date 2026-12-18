"""Bulk employee upload: superuser only, preview then import, create / update / error rows."""
import io

import openpyxl
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from accounts.models import RoleChoices, User
from organization.models import Branch, Department, Organization

URL = reverse("portal_employees_bulk_upload")


def staff_xlsx(sheets):
    """Workbook shaped like the company list: a title row, then the header, then rows."""
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    for title, rows, extra in sheets:
        ws = wb.create_sheet(title)
        ws.append(["GWE Employee List"])
        ws.append(["Sl. No.", "Emp. No.", "Employee Name", "Designation", "Department", "Email Address", *extra])
        for i, r in enumerate(rows, 1):
            ws.append([i, *r])
    buf = io.BytesIO()
    wb.save(buf)
    return SimpleUploadedFile("staff.xlsx", buf.getvalue())


class BulkUploadTests(TestCase):
    def setUp(self):
        self.org = Organization.objects.create(name="Great Waters", code="GW")
        self.dxb = Branch.objects.create(organization=self.org, code="GW-DXB", name="Dubai Headquarters", city="Dubai")
        self.kch = Branch.objects.create(organization=self.org, code="GW-KCH", name="Kochi Engineering", city="Kochi")
        Department.objects.create(organization=self.org, code="ENG", name="Engineering")
        self.admin = User.objects.create_superuser(
            username="root", employee_id="GW-ROOT", email="root@gw.test", password="Password@123")
        self.director = User.objects.create_user(
            username="dir", employee_id="GW-DIR", email="dir@gw.test", password="Password@123",
            role=RoleChoices.DIRECTOR, is_global_scope=True, primary_branch=self.dxb)
        self.existing = User.objects.create_user(
            username="GWM052", employee_id="GWM052", email="old@gw.test", password="Keep@12345",
            first_name="Old", last_name="Name", role=RoleChoices.LEAD_MANAGER, primary_branch=self.dxb)

    def upload(self, f):
        return self.client.post(URL, {"action": "upload", "file": f})

    def test_only_superuser_can_open_or_upload(self):
        self.client.force_login(self.director)
        self.assertRedirects(self.client.get(URL), reverse("portal_employees"), fetch_redirect_response=False)
        self.upload(staff_xlsx([("Dubai Office", [["GWM001", "Pyarilal Kandy", "Director", "Management", "p@gw.test"]], [])]))
        self.assertFalse(User.objects.filter(employee_id="GWM001").exists())
        self.assertNotContains(self.client.get(reverse("portal_employees")), "Bulk Upload")
        self.assertEqual(self.client.get(reverse("portal_employees_bulk_template")).status_code, 302)

    def test_preview_then_import_creates_and_updates(self):
        self.client.force_login(self.admin)
        f = staff_xlsx([
            ("Dubai Office", [
                ["GWM001", "Pyarilal Kandy", "Director - Operations", "\tManagement", "pyarilal@gw.test ", "Director"],
                ["GWM052", "Narayanan Avaroth", "Lead Piping Engineer", "Engineering", "narayanan@gw.test", ""],
                ["GWM072", "Mani Pahkrin", "Office Boy", "Administration", "No email", ""],
                ["GWM073", "", "Draftsman", "Drafting", "x@gw.test", ""],
            ], ["Role"]),
            ("Kochi Office", [["GWE013", "Shivanand Kamble", "Asst. Manager", "Engineering", "shiv@gw.test", ""]], ["Role"]),
        ])
        self.assertRedirects(self.upload(f), URL)
        page = self.client.get(URL)
        self.assertContains(page, "Pyarilal Kandy")
        self.assertContains(page, "Employee name is missing.")
        self.assertFalse(User.objects.filter(employee_id="GWM001").exists(), "preview must not write")

        # Import only the Dubai sheet.
        self.client.post(URL, {"action": "confirm", "sheet_0_include": "1",
                               "sheet_0_branch": self.dxb.id, "sheet_1_branch": self.kch.id})
        p = User.objects.get(employee_id="GWM001")
        self.assertEqual((p.first_name, p.last_name, p.role, p.email), ("Pyarilal", "Kandy", RoleChoices.DIRECTOR, "pyarilal@gw.test"))
        self.assertEqual(p.primary_branch, self.dxb)
        self.assertEqual(p.profile.department.name, "Management")
        self.assertEqual(User.objects.get(employee_id="GWM072").email, "gwm072@no-email.invalid")
        self.assertFalse(User.objects.filter(employee_id__in=["GWM073", "GWE013"]).exists())

        self.existing.refresh_from_db()
        self.assertEqual(self.existing.full_name, "Narayanan Avaroth")
        self.assertEqual(self.existing.role, RoleChoices.LEAD_MANAGER, "blank role keeps the current role")
        self.assertTrue(self.existing.check_password("Keep@12345"), "existing passwords are untouched")

        result = self.client.get(URL)
        self.assertContains(result, "GWM001")
        csv_resp = self.client.get(reverse("portal_employees_bulk_credentials"))
        lines = csv_resp.content.decode().strip().splitlines()
        self.assertEqual(len(lines), 3)  # header + GWM001 + GWM072
        password = lines[1].split(",")[-1]
        self.assertEqual(password, "password1234")
        self.assertTrue(User.objects.get(employee_id=lines[1].split(",")[0]).check_password("password1234"))
        self.assertTrue(self.client.login(username="pyarilal@gw.test", password="password1234"))

    def test_email_clash_and_superuser_rows_are_errors(self):
        self.client.force_login(self.admin)
        self.upload(staff_xlsx([("Dubai Office", [
            ["GWM200", "Clash Person", "Draftsman", "Drafting", "dir@gw.test"],
            ["GW-ROOT", "Root", "Admin", "Management", "root@gw.test"],
        ], [])]))
        page = self.client.get(URL)
        self.assertContains(page, "already belongs to")
        self.assertContains(page, "system administrator account")
        self.client.post(URL, {"action": "confirm", "sheet_0_include": "1", "sheet_0_branch": self.dxb.id})
        self.assertFalse(User.objects.filter(employee_id="GWM200").exists())
        self.assertTrue(User.objects.get(employee_id="GW-ROOT").is_superuser)

    def test_rejects_non_excel_files(self):
        self.client.force_login(self.admin)
        self.upload(SimpleUploadedFile("staff.xls", b"junk"))
        self.assertNotIn("bulk_upload", self.client.session)

    def test_template_download(self):
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("portal_employees_bulk_template"))
        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        self.assertEqual(wb.sheetnames, ["Dubai Office", "Kochi Office"])
        self.assertEqual(wb["Dubai Office"]["B1"].value, "Emp. No.")
