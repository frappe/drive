import frappe


def after_install():
    add_search_index()


def add_search_index():
    """Add the FULLTEXT index that file search uses, if it is missing."""
    if frappe.db.has_index("tabDrive File", "drive_file_title_fts_idx"):
        return
    # ALTER TABLE commits the open transaction in MariaDB, so frappe.db.sql
    # refuses it after earlier writes. sql_ddl commits first, then runs it.
    frappe.db.sql_ddl("ALTER TABLE `tabDrive File` ADD FULLTEXT INDEX drive_file_title_fts_idx (title)")
