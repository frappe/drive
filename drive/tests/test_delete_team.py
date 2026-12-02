# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe

from drive.api.files import delete_entities, move
from drive.api.permissions import user_has_permission
from drive.tests.test_access import add_member
from drive.tests.utils import DriveTestCase, make_file, make_team, read_file, OTHER, OWNER
from drive.utils.files import FileManager


class TestDeleteTeam(DriveTestCase):
    def setUp(self):
        # Tests in a class share a transaction, so undo what make_team_in set
        frappe.db.set_single_value("Drive Disk Settings", {"root_folder": "", "team_prefix": "team_name"})
        super().setUp()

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

    def assert_survives_deleting(self, team, drive_file):
        self.delete_team(team)
        self.assertFalse(frappe.db.exists("Drive Team", team))
        self.assertEqual(read_file(drive_file.name), "notes")

    def make_team_in(self, root_folder):
        frappe.db.set_single_value("Drive Disk Settings", {"root_folder": root_folder, "team_prefix": "none"})
        return make_team(OWNER)

    def test_deleting_a_team_keeps_files_of_a_team_that_shares_its_folder(self):
        root = f"shared-{frappe.generate_hash(length=8)}"
        first, second = self.make_team_in(root), self.make_team_in(root)
        self.assert_survives_deleting(first, make_file(second, "a.txt", "notes"))

    def test_a_shared_folder_is_found_when_its_path_is_written_differently(self):
        root = f"shared-{frappe.generate_hash(length=8)}"
        (FileManager().site_folder / "elsewhere").mkdir(exist_ok=True)
        first, second = self.make_team_in(root), self.make_team_in(f"elsewhere/../{root}")
        self.assert_survives_deleting(first, make_file(second, "a.txt", "notes"))

    def test_deleting_a_team_keeps_a_file_that_was_moved_out_of_it(self):
        # With flat storage, a moved file stays where it is on disk
        frappe.db.set_single_value("Drive Disk Settings", "flat", 1)
        drive_file = make_file(self.team, "moved.txt", "notes")
        other_team = make_team(OWNER)
        move([drive_file.name], team=other_team)
        self.assertEqual(frappe.db.get_value("Drive File", drive_file.name, "team"), other_team)
        self.assert_survives_deleting(self.team, drive_file)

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
