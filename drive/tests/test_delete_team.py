# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from drive.api.files import delete_entities
from drive.api.permissions import user_has_permission
from drive.tests.test_access import add_member
from drive.tests.utils import DriveTestCase, make_file, make_team, read_file, OTHER, OWNER
from drive.utils.files import FileManager


class TestDeleteTeam(DriveTestCase):
    def delete_team(self, team):
        frappe.set_user("Administrator")
        frappe.delete_doc("Drive Team", team)
        # Tests never commit, so run what a commit would
        frappe.db.after_commit.run()

    def test_deleting_a_team_deletes_its_files(self):
        drive_file = make_file(self.team, "notes.txt", "notes")
        path = FileManager().site_folder / drive_file.path
        self.delete_team(self.team)

        self.assertFalse(frappe.db.exists("Drive Team", self.team))
        self.assertFalse(frappe.db.exists("Drive File", {"team": self.team}))
        self.assertFalse(path.exists())

    def test_a_refused_delete_keeps_the_files_on_disk(self):
        drive_file = make_file(self.team, "notes.txt", "notes")
        path = FileManager().site_folder / drive_file.path
        frappe.get_doc(
            doctype="Drive User Invitation", email="invited@test.io", team=self.team, status="Pending"
        ).insert(ignore_permissions=True)
        with self.assertRaises(frappe.LinkExistsError):
            self.delete_team(self.team)
        frappe.db.rollback()
        self.assertTrue(path.exists())

    def test_deleting_a_team_keeps_files_of_a_team_that_shares_its_folder(self):
        frappe.db.set_single_value("Drive Disk Settings", {"root_folder": "shared-root", "team_prefix": "none"})
        first, second = make_team(OWNER), make_team(OWNER)
        drive_file = make_file(second, f"{second}.txt", "notes")
        self.delete_team(first)

        self.assertFalse(frappe.db.exists("Drive Team", first))
        self.assertEqual(read_file(drive_file.name), "notes")

    def test_only_people_with_write_access_can_delete_a_root_folder(self):
        add_member(self.team, OTHER)
        for user in (OTHER, "Guest"):
            frappe.set_user(user)
            with self.assertRaises(frappe.PermissionError):
                delete_entities([self.home])
        self.assertEqual(frappe.db.get_value("Drive File", self.home, "is_active"), 1)

        frappe.set_user(OWNER)
        delete_entities([self.home])
        self.assertEqual(frappe.db.get_value("Drive File", self.home, "is_active"), -1)

    def test_nobody_has_access_to_a_missing_file(self):
        self.assertFalse(user_has_permission(None, "write"))
