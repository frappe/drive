# Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.utils import add_days, now_datetime

from drive.api.files import (
    auto_delete_from_trash,
    clear_deleted_files,
    create_folder,
    delete_entities,
    move,
    remove_or_restore,
)
from drive.tests.utils import DriveTestCase, make_file, read_file
from drive.utils import get_home_folder
from drive.utils.files import FileManager


class TestTrash(DriveTestCase):
    def test_trashing_two_files_with_the_same_name_keeps_both(self):
        first = make_file(self.team, "notes.txt", "first")
        remove_or_restore([first.name])
        second = make_file(self.team, "notes.txt", "second")
        remove_or_restore([second.name])

        remove_or_restore([first.name])
        self.assertEqual(read_file(first.name), "first")

        # Its name is taken now, so the second file comes back under a new one
        remove_or_restore([second.name])
        self.assertEqual(frappe.db.get_value("Drive File", second.name, "title"), "notes (1).txt")
        self.assertEqual(read_file(second.name), "second")
        self.assertEqual(read_file(first.name), "first")

    def test_trashing_folders_with_the_same_name_keeps_both(self):
        first = create_folder(self.team, "Reports")
        inside_first = make_file(self.team, "a.txt", "a", parent=first.name)
        remove_or_restore([first.name])
        second = create_folder(self.team, "Reports")
        make_file(self.team, "b.txt", "b", parent=second.name)
        remove_or_restore([second.name])

        remove_or_restore([first.name])
        self.assertEqual(read_file(inside_first.name), "a")

    def test_restores_items_trashed_before_trash_path_was_stored(self):
        drive_file = make_file(self.team, "old.txt", "old")
        manager = FileManager()
        legacy = manager.site_folder / get_home_folder(self.team)["path"] / ".trash" / "old.txt"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        (manager.site_folder / drive_file.path).rename(legacy)
        frappe.db.set_value("Drive File", drive_file.name, {"is_active": 0, "trash_path": ""})

        remove_or_restore([drive_file.name])
        self.assertEqual(read_file(drive_file.name), "old")

    def test_a_move_is_undone_when_the_transaction_rolls_back(self):
        drive_file = make_file(self.team, "draft.txt", "draft")
        manager = FileManager()
        old_path = manager.site_folder / drive_file.path
        new_path = old_path.with_name("moved.txt")

        manager.move(drive_file, new_path.relative_to(manager.site_folder))
        self.assertTrue(new_path.exists())
        frappe.db.rollback()
        self.assertTrue(old_path.exists())
        self.assertFalse(new_path.exists())

    def test_a_move_never_replaces_an_existing_file(self):
        drive_file = make_file(self.team, "a.txt", "a")
        other = make_file(self.team, "b.txt", "b")
        with self.assertRaises(FileExistsError):
            FileManager().move(drive_file, other.path)
        self.assertEqual(read_file(other.name), "b")


class TestTrashCleanup(DriveTestCase):
    """The daily jobs, which run as Administrator."""

    def age(self, name, days, field="_modified"):
        frappe.db.set_value("Drive File", name, field, add_days(now_datetime(), -days), update_modified=False)

    def status(self, *names):
        return [frappe.db.get_value("Drive File", name, "is_active") for name in names]

    def folder_with_file(self, title):
        folder = create_folder(self.team, title)
        return folder.name, make_file(self.team, f"{title}.txt", title, parent=folder.name).name

    def test_only_items_trashed_over_30_days_ago_are_deleted(self):
        active_folder, active_file = self.folder_with_file("Active")
        old_folder, old_child = self.folder_with_file("Old")
        new_folder, new_child = self.folder_with_file("New")
        old_file = make_file(self.team, "old.txt").name
        new_file = make_file(self.team, "new.txt").name
        undated = make_file(self.team, "undated.txt").name
        # Everything was last changed long ago. What counts is when it was trashed.
        for name in (active_folder, active_file, old_child, new_folder, new_child, new_file):
            self.age(name, 400)
        remove_or_restore([old_folder, old_file, new_folder, new_file, undated])
        self.age(old_folder, 32)
        self.age(old_file, 32)
        self.age(new_file, 28)
        frappe.db.set_value("Drive File", undated, "_modified", None)

        frappe.set_user("Administrator")
        auto_delete_from_trash()
        self.assertEqual(self.status(old_folder, old_child, old_file), [-1, -1, -1])
        self.assertEqual(self.status(new_folder, new_file, undated), [0, 0, 0])
        # Files inside a trashed folder keep their own status, so restoring the folder brings them back
        self.assertEqual(self.status(active_folder, active_file, new_child), [1, 1, 1])

        # Nothing left to delete is not an error
        auto_delete_from_trash()

    def test_deleted_records_are_removed_after_30_days(self):
        old_folder, old_child = self.folder_with_file("Old")
        new_folder, new_child = self.folder_with_file("New")
        remove_or_restore([old_folder, new_folder])
        delete_entities([old_folder, new_folder])
        self.age(old_folder, 32, "modified")
        self.age(old_child, 32, "modified")

        frappe.set_user("Administrator")
        clear_deleted_files()
        self.assertEqual(self.status(old_folder, old_child), [None, None])
        self.assertEqual(self.status(new_folder, new_child), [-1, -1])

    def test_a_deleted_file_can_be_older_than_its_folder(self):
        drive_file = make_file(self.team, "older.txt").name
        self.age(drive_file, 60, "creation")
        folder = create_folder(self.team, "Newer").name
        move([drive_file], folder)
        remove_or_restore([folder])
        delete_entities([folder])
        self.age(folder, 32, "modified")
        self.age(drive_file, 32, "modified")

        frappe.set_user("Administrator")
        clear_deleted_files()
        self.assertEqual(self.status(folder, drive_file), [None, None])
