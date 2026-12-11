import shutil
from pathlib import Path

import frappe
from frappe.model.document import Document
from frappe.utils import now, sbool

from drive.api.activity import create_new_activity_log
from drive.api.files import get_unused_title
from drive.api.permissions import get_user_access, user_has_permission
from drive.api.product import create_invitations
from drive.utils import generate_upward_path, get_home_folder, update_file_size, update_clients
from drive.utils.files import FileManager
from drive.utils.api import prettify_file


# Fields that decide which bytes a record points to, and who can reach them.
# Only Drive's own code may set them, and it sets flags.allow_storage_change to say so.
STORAGE_FIELDS = ("path", "trash_path", "document", "is_link", "is_group", "mime_type", "team", "parent_entity", "owner")


class DriveFile(Document):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

    @property
    def manager(self):
        return FileManager()

    def validate(self):
        self.validate_storage_fields()
        self.validate_title()

    def validate_storage_fields(self):
        if self.flags.allow_storage_change or frappe.flags.in_patch or frappe.flags.in_install:
            return
        if self.is_new():
            frappe.throw("Files and folders can only be created through Drive.", frappe.PermissionError)
        changed = [field for field in STORAGE_FIELDS if self.has_value_changed(field)]
        if changed:
            frappe.throw(f"These fields can't be changed: {', '.join(changed)}", frappe.PermissionError)

    def validate_title(self):
        # The title is used as the name on disk
        if (self.is_new() or self.has_value_changed("title")) and (
            "/" in self.title or "\0" in self.title or self.title in (".", "..")
        ):
            frappe.throw("Names can't contain '/' or be '.' or '..'.")

    def after_insert(self):
        full_name = frappe.db.get_value("User", {"name": frappe.session.user}, ["full_name"])
        message = f"{full_name} created {self.title}"
        create_new_activity_log(
            entity=self.name,
            activity_type="create",
            activity_message=message,
            document_field="title",
            field_new_value=self.title,
        )

    def get_canonical_path(self):
        """Reconstruct the canonical path by walking up the parent_entity chain.

        The on-disk path is rooted at the top-level folder's *path* field
        (e.g. the home folder's path), with each descendant level appended by
        title. This mirrors drive.utils.repair_paths.canonical_path_for.
        """
        chain = []
        cur_name = self.parent_entity
        guard = 0
        while cur_name and guard < 50:
            p_doc = frappe.db.get_value(
                "Drive File",
                cur_name,
                ["name", "title", "path", "parent_entity", "is_group"],
                as_dict=True,
            )
            if not p_doc:
                break
            chain.append(p_doc)
            if not p_doc.get("is_group") or not p_doc.get("parent_entity"):
                break
            cur_name = p_doc.get("parent_entity")
            guard += 1
        if not chain:
            return None
        chain.reverse()
        root_path = (chain[0].get("path") or "").rstrip("/")
        if not root_path:
            return None
        parts = [p["title"] for p in chain[1:]] + [self.title]
        return str(Path(root_path) / Path(*parts))

    def repair_path_drift(self):
        """Compatibility hook: path changes now require explicit administrator maintenance."""
        return

    def on_trash(self):
        frappe.db.delete("Drive Favourite", {"entity": self.name})
        frappe.db.delete("Drive Entity Log", {"entity_name": self.name})
        frappe.db.delete("Drive Permission", {"entity": self.name})
        frappe.db.delete("Drive Notification", {"notif_doctype_name": self.name})
        frappe.db.delete("Drive Entity Activity Log", {"entity": self.name})

        if self.is_group or self.document:
            for child in self.get_children():
                has_write_access = user_has_permission(self, "write")
                child.delete(ignore_permissions=has_write_access)

    def after_delete(self):
        """Cleanup after entity is deleted"""
        if self.document:
            frappe.delete_doc("Drive Document", self.document)

        # Don't delete files on disk
        # if self.path:
        #     self.manager.delete_file(self)

    def on_rollback(self):
        if self.flags.file_created:
            shutil.rmtree(self.path) if self.is_group else self.path.unlink()

    def get_children(self):
        """
        Yield every child Document, including files that other members own.
        Moving, renaming or deleting a folder changes everything in it, so the caller checks access on this folder.
        """
        for name in frappe.get_all(self.doctype, filters={"parent_entity": self.name}, pluck="name"):
            child = frappe.get_doc(self.doctype, name)
            child.flags.ignore_permissions = True
            yield child

    def __update_modified(func):
        def decorator(self, *args, **kwargs):
            client = kwargs.pop("client", None)
            old_parent = self.parent_entity
            res = func(self, *args, **kwargs)
            frappe.db.set_value("Drive File", self.name, "_modified", now())
            update_clients(self.name, self.team, func.__name__, client)
            if client:
                if func.__name__ == "rename":
                    frappe.publish_realtime(
                        "client-rename",
                        {"entity_name": self.name, "title": self.title},
                    )
                elif func.__name__ == "move":
                    frappe.publish_realtime(
                        "list-remove",
                        {"parent": old_parent, "entity_name": self.name},
                    )
                    frappe.publish_realtime(
                        "list-add",
                        {"file": prettify_file(self.as_dict())},
                    )
            return res

        return decorator

    @__update_modified
    def move(self, new_parent=None, new_team=None):
        """
        Move file or folder to the new parent folder
        If not owned by current user, copies it.

        :param new_parent: Document-name of the new parent folder. Defaults to the user directory
        :raises NotADirectoryError: If the new_parent is not a folder, or does not exist
        :raises FileExistsError: If a file or folder with the same name already exists in the specified parent folder
        :return: DriveEntity doc once file is moved
        """
        self.flags.allow_storage_change = True
        if new_parent:
            # A file is always in its folder's team. The team is passed in only when moving children,
            # because their new parent has not been saved yet.
            new_team = new_team or frappe.db.get_value("Drive File", new_parent, "team")
        elif new_team:
            new_parent = get_home_folder(new_team).name
        else:
            new_team = self.team
            new_parent = new_parent or get_home_folder(new_team).name

        if new_parent == self.name:
            frappe.throw(
                "Cannot move into itself",
                frappe.PermissionError,
            )
        if not (
            frappe.db.get_value("Drive File", new_parent, "is_group")
            or frappe.db.get_value("Drive File", new_parent, "document")
        ):
            frappe.throw(
                "Can only move into folders",
                NotADirectoryError,
            )

        for child in self.get_children():
            if child.name == self.name or child.name == new_parent:
                frappe.throw(
                    "Cannot move into itself",
                    ValueError,
                )
            elif new_team != child.team:
                child.move(self.name, new_team)

        if new_parent != self.parent_entity:
            update_file_size(self.parent_entity, -self.file_size)
            update_file_size(new_parent, +self.file_size)
            self.parent_entity = new_parent
            self.title = get_unused_title(self.title, new_parent, self.is_group, self.name)

        self.team = new_team

        not_in_disk = self.document or self.mime_type == "frappe/slides" or self.is_link

        # Condition is so that old file names aren't corrupted
        if not self.manager.flat and not not_in_disk:
            new_path = self.manager.get_disk_path(self)
            self.manager.move(self, str(new_path))
            self.recursive_path_move(self.path, new_path)
            self.path = new_path

        self.save()

        return frappe.get_value("Drive File", new_parent, ["title", "team", "name", "parent_entity"], as_dict=True)

    @__update_modified
    def rename(self, new_title):
        """
        Rename file or folder

        :param new_title: New file or folder name
        :raises FileExistsError: If a file or folder with the same name already exists in the parent folder
        :return: DriveEntity doc once it's renamed
        """
        if not user_has_permission(self, "write"):
            frappe.throw("You cannot rename this file.", frappe.PermissionError)
        if new_title == self.title:
            return self

        validated_name = get_unused_title(new_title, self.parent_entity, self.is_group, self.name)
        if new_title != validated_name:
            return frappe.throw(
                f"{'Folder' if self.is_group else 'File'} '{new_title}' already exists\n Try '{validated_name}' ",
                FileExistsError,
            )

        if len(new_title) > 140:
            frappe.throw("Your title can't be more than 140 characters.")
        old_title = self.title
        self.title = new_title
        manager = self.manager
        plan = None
        try:
            self.validate_title()
            if self.path and not manager.flat and not self.is_link and self.mime_type != "frappe/slides":
                from drive.utils.path_moves import plan_rename_paths

                plan = plan_rename_paths(self, manager.get_disk_path(self), manager, get_home_folder(self.team))
        except Exception:
            self.title = old_title
            raise

        full_name = frappe.db.get_value("User", {"name": frappe.session.user}, ["full_name"])
        message = f"{full_name} renamed {old_title} to {new_title}"
        create_new_activity_log(
            entity=self.name,
            activity_type="rename",
            activity_message=message,
            document_field="title",
            field_old_value=old_title,
            field_new_value=new_title,
        )
        path = manager.rename(self)

        if path and plan is not None:
            # The complete plan was checked before the storage move. Save
            # descendants first, retaining v0.4.4's all-members behavior.
            for doc, destination in reversed(plan):
                doc.flags.allow_storage_change = True
                doc.path = destination
                doc.save()

        self.save()

    def recursive_path_move(self, old, new):
        self.flags.allow_storage_change = True
        if new:
            self.path = new
        for child in self.get_children():
            not_in_disk = child.mime_type == "frappe/slides" or child.is_link
            if child.path and not not_in_disk:
                child.recursive_path_move(child.path, str(Path(new) / Path(child.path).relative_to(old)))
        self.save()

    def change_color(self, new_color):
        """
        Change color of a folder

        :param new_color: New color selected for folder
        :raises InvalidColor: If the color is not a hex value string
        :return: DriveEntity doc once it's updated
        """
        return frappe.db.set_value("Drive File", self.name, "color", new_color, update_modified=False)

    def permanent_delete(self):
        write_access = user_has_permission(self, "write")
        # A root folder has no parent
        parent_write_access = self.parent_entity and user_has_permission(self.parent_entity, "write")

        if not (write_access or parent_write_access):
            frappe.throw("Not permitted", frappe.PermissionError)

        self.is_active = -1
        if self.is_group:
            for child in self.get_children():
                child.permanent_delete()
        self.save()

    def share(
        self,
        user=None,
        read=None,
        comment=None,
        share=None,
        upload=None,
        write=None,
        team=False,
    ):
        if not user_has_permission(self, "share"):
            frappe.throw("Not permitted to share", frappe.PermissionError)

        # Clean out existing general records
        if not user or team:
            self.unshare("$GENERAL")

        permission = frappe.db.get_value(
            "Drive Permission",
            {
                "entity": self.name,
                "user": user or "",
                "team": team,
            },
        )
        if not permission:
            permission = frappe.new_doc("Drive Permission")
            permission.update(
                {
                    # Public links have an empty user. Frappe v15 stores None as NULL, which matches nobody.
                    "user": user or "",
                    "team": team,
                    "entity": self.name,
                }
            )
        else:
            permission = frappe.get_doc("Drive Permission", permission)

        # Create user
        if not frappe.db.exists("User", user):
            create_invitations(user, auto=True)

        # Nothing can be uploaded into a file, so nobody gets upload access to one. The share dialog still sends it.
        if not self.is_group and upload is not None:
            upload = 0

        levels = [
            ["read", read],
            ["comment", comment],
            ["share", share],
            ["upload", upload],
            ["write", write],
        ]
        for level, value in levels:
            if sbool(value) and not user_has_permission(self, level):
                frappe.throw("You can't give access that you don't have.", frappe.PermissionError)
        permission.update({l[0]: l[1] for l in levels if l[1] is not None})

        permission.save(ignore_permissions=True)

    def unshare(self, user=None):
        """Unshare this file or folder with the specified user
        :param user: User or group with whom this is to be shared
        :param user_type:
        """
        absolute_path = generate_upward_path(self.name)
        for i in absolute_path:
            if i["owner"] == user:
                frappe.throw("User owns parent folder", frappe.PermissionError)

        if user == "$GENERAL":
            perm_names = frappe.db.get_list(
                "Drive Permission",
                {"entity": self.name},
                or_filters={"user": "", "team": 1},
                pluck="name",
            )
            for perm_name in perm_names:
                frappe.delete_doc("Drive Permission", perm_name, ignore_permissions=True)

            # If overriding perms of a parent folder, write out an explicit denial
            public_access = get_user_access(self, "Guest")
            team_access = get_user_access(self, team=1)
            user = None
            if public_access["read"]:
                user = ""
            elif team_access["read"]:
                user = team_access["team"]

            # Doesn't work as higher access "overrides" in get_user_access
            if user is not None:
                frappe.get_doc(
                    {
                        "doctype": "Drive Permission",
                        "user": user,
                        "entity": self.name,
                        "read": 0,
                        "comment": 0,
                        "share": 0,
                        "write": 0,
                        "team": bool(user),
                    }
                ).insert(ignore_permissions=True)

        else:
            perm_name = frappe.db.get_value(
                "Drive Permission",
                {
                    "user": user,
                    "entity": self.name,
                },
            )
            if perm_name:
                frappe.delete_doc("Drive Permission", perm_name, ignore_permissions=True)


def on_doctype_update():
    frappe.db.add_index("Drive File", ["title"])
