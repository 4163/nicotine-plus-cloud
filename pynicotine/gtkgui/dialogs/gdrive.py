# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Google Drive Share configuration dialog."""

import os
import re
import threading
import time
from pathlib import Path

import gi
try:
    gi.require_version("Gtk", "4.0")
except ValueError:
    pass

from gi.repository import Gio
from gi.repository import GLib
from gi.repository import Gtk
from gi.repository import Pango

from pynicotine.config import config
from pynicotine.core import core
from pynicotine.gdrive import (
    GoogleDriveAuth,
    GoogleDriveIndexer,
    canonical_gdrive_uri,
    get_default_auth,
    get_gdrive_db_path,
)
from pynicotine.gdrive_manifest import (
    DEFAULT_MANIFEST_FILENAME,
    ImportCancelledError,
    ImportPlan,
    ManifestError,
    build_manifest_from_share_groups,
    commit_import_plan,
    prepare_import_plan,
    resolve_active_service_account,
    reverify_import_plan,
    write_manifest_file,
)
from pynicotine.gtkgui.widgets import clipboard
from pynicotine.gtkgui.widgets.combobox import ComboBox
from pynicotine.gtkgui.widgets.dialogs import Dialog, MessageDialog, OptionDialog
from pynicotine.gtkgui.widgets.filechooser import FileChooser, FileChooserSave
from pynicotine.gtkgui.widgets.theme import add_css_class
from pynicotine.gtkgui.widgets.window import Window
from pynicotine.logfacility import log
from pynicotine.shares import PermissionLevel

if "_" not in globals():
    _ = lambda s: s


class GoogleDriveShareDialog(Dialog):
    """Modern configuration dialog for adding Google Drive shares to Nicotine+."""

    def __init__(self, application, shares_page=None) -> None:
        self.application = application
        self.shares_page = shares_page
        configured_key = config.sections.get("transfers", {}).get("gdrive_key_path") or None
        self.auth = get_default_auth(configured_key)

        self.selected_folder_id = ""
        self.selected_folder_name = ""
        self.shared_folders: list[dict[str, str]] = []
        self._closed = False
        self._conflict_check_gen = 0

        # Action buttons
        self.cancel_button = Gtk.Button(label=_("Cancel"))
        self.cancel_button.connect("clicked", self._on_cancel_clicked)

        self.add_button = Gtk.Button(label=_("Add Share"))
        add_css_class(self.add_button, "suggested-action")
        self.add_button.set_sensitive(False)
        self.add_button.connect("clicked", self.on_add_clicked)

        # Label size group ensures all row labels share identical width
        self.label_size_group = Gtk.SizeGroup(mode=Gtk.SizeGroupMode.HORIZONTAL)

        # Content Box
        self.content_box = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=16,
            margin_start=24,
            margin_end=24,
            margin_top=16,
            margin_bottom=24
        )

        self._build_header()
        self._build_auth_card()
        self._build_folder_card()
        self._build_share_name_card()

        super().__init__(
            application=application,
            content_box=self.content_box,
            buttons_start=(self.cancel_button,),
            buttons_end=(self.add_button,),
            default_button=self.add_button,
            close_callback=self._on_dialog_closed,
            title=_("Add Google Drive Share"),
            width=580,
            modal=True,
            resizable=False
        )

        # Initialize credentials and load shared folders
        self._update_auth_ui()
        self.refresh_shared_folders()

    def _create_card(self, title_text: str) -> tuple[Gtk.Box, Gtk.Box]:
        """Creates a styled card box with proper internal padding and a heading."""
        card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        add_css_class(card, "card")
        card.set_margin_top(2)
        card.set_margin_bottom(2)

        inner = Gtk.Box(
            orientation=Gtk.Orientation.VERTICAL,
            spacing=12,
            margin_start=18,
            margin_end=18,
            margin_top=16,
            margin_bottom=16
        )
        card.append(inner)

        heading = Gtk.Label(label=title_text, xalign=0)
        add_css_class(heading, "heading")
        inner.append(heading)

        self.content_box.append(card)
        return card, inner

    def _build_header(self) -> None:
        header_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        title = Gtk.Label(label=_("Connect Google Drive"), xalign=0)
        add_css_class(title, "title-3")
        title.set_hexpand(True)

        subtitle = Gtk.Label(
            label=_("Stream audio and files directly from Google Drive without local disk storage."),
            xalign=0,
            wrap=True
        )
        add_css_class(subtitle, "dim-label")

        header_box.append(title)
        header_box.append(subtitle)
        self.content_box.append(header_box)

    def _build_auth_card(self) -> None:
        _card, inner = self._create_card(_("1. Authentication & Robot Account"))

        # Key file row
        key_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        key_label = Gtk.Label(label=_("Key File:"), xalign=0)
        add_css_class(key_label, "dim-label")
        self.label_size_group.add_widget(key_label)

        self.key_entry = Gtk.Entry(hexpand=True, editable=False)
        self.key_entry.set_placeholder_text(_("Click Browse to select credentials key (.json)…"))

        self.browse_button = Gtk.Button(label=_("Browse…"))
        self.browse_button.connect("clicked", self.on_browse_key_file)

        key_row.append(key_label)
        key_row.append(self.key_entry)
        key_row.append(self.browse_button)
        inner.append(key_row)

        # Status & Robot Email row
        email_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        account_label = Gtk.Label(label=_("Account:"), xalign=0)
        add_css_class(account_label, "dim-label")
        self.label_size_group.add_widget(account_label)

        self.email_entry = Gtk.Entry(hexpand=True, editable=False)
        self.email_entry.set_placeholder_text(_("Robot email address will appear here…"))

        self.copy_email_button = Gtk.Button()
        copy_icon = Gtk.Image.new_from_icon_name("edit-copy-symbolic")
        self.copy_email_button.set_child(copy_icon)
        self.copy_email_button.set_tooltip_text(_("Copy robot email to clipboard"))
        self.copy_email_button.connect("clicked", self.on_copy_email)

        email_row.append(account_label)
        email_row.append(self.email_entry)
        email_row.append(self.copy_email_button)
        inner.append(email_row)

        # Hint note
        self.auth_hint = Gtk.Label(
            label=_("Tip: Create a Service Account in Google Cloud, download its JSON key, and share your folders with that robot email as Viewer."),
            xalign=0,
            wrap=True
        )
        add_css_class(self.auth_hint, "dim-label")
        inner.append(self.auth_hint)

    def _build_folder_card(self) -> None:
        _card, inner = self._create_card(_("2. Select Google Drive Folder"))

        # Dropdown selection row
        picker_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        picker_label = Gtk.Label(label=_("Shared:"), xalign=0)
        add_css_class(picker_label, "dim-label")
        self.label_size_group.add_widget(picker_label)

        self.combobox_container = Gtk.Box(hexpand=True)
        self.folder_combobox = ComboBox(
            container=self.combobox_container,
            items=[],
            item_selected_callback=self.on_folder_selected
        )
        if self.folder_combobox.widget:
            self.folder_combobox.widget.set_hexpand(True)

        self.refresh_button = Gtk.Button()
        refresh_icon = Gtk.Image.new_from_icon_name("view-refresh-symbolic")
        self.refresh_button.set_child(refresh_icon)
        self.refresh_button.set_tooltip_text(_("Refresh shared folders from Google Drive"))
        self.refresh_button.connect("clicked", lambda *_: self.refresh_shared_folders())

        self.spinner = Gtk.Spinner()

        picker_row.append(picker_label)
        picker_row.append(self.combobox_container)
        picker_row.append(self.refresh_button)
        picker_row.append(self.spinner)
        inner.append(picker_row)

        # Or direct link row
        link_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        link_label = Gtk.Label(label=_("Or Link / ID:"), xalign=0)
        add_css_class(link_label, "dim-label")
        self.label_size_group.add_widget(link_label)

        self.link_entry = Gtk.Entry(hexpand=True)
        self.link_entry.set_placeholder_text(_("Paste folder link: https://drive.google.com/drive/folders/..."))
        self.link_entry.connect("changed", self.on_link_entry_changed)

        link_row.append(link_label)
        link_row.append(self.link_entry)
        inner.append(link_row)

    def _build_share_name_card(self) -> None:
        _card, inner = self._create_card(_("3. Soulseek Virtual Share"))

        name_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
        name_label = Gtk.Label(label=_("Share Name:"), xalign=0)
        add_css_class(name_label, "dim-label")
        self.label_size_group.add_widget(name_label)

        self.share_name_entry = Gtk.Entry(hexpand=True)
        self.share_name_entry.set_placeholder_text(_("Virtual folder name seen by peers on Soulseek..."))
        self.share_name_entry.connect("changed", self.on_share_name_changed)

        name_row.append(name_label)
        name_row.append(self.share_name_entry)
        inner.append(name_row)

        helper = Gtk.Label(
            label=_("This is the root folder name displayed in Soulseek search results and user browse."),
            xalign=0,
            wrap=True
        )
        add_css_class(helper, "dim-label")
        inner.append(helper)

        self.link_revealer = Gtk.Revealer()
        link_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)

        self.link_check = Gtk.CheckButton(label=_("Link with existing share (merge into single virtual directory)"))
        self.link_check.connect("toggled", self.on_link_toggled)
        link_box.append(self.link_check)

        self.link_hint = Gtk.Label(
            label=_("When linked, files from both Google Drive folders merge into a single Soulseek directory."),
            xalign=0,
            wrap=True
        )
        add_css_class(self.link_hint, "dim-label")
        link_box.append(self.link_hint)

        self.link_revealer.set_child(link_box)
        inner.append(self.link_revealer)

    def _update_auth_ui(self) -> None:
        """Updates the authentication card widgets based on the current key."""
        email = self.auth.get_email()
        if self.auth.key_path and self.auth.key_path.exists():
            self.key_entry.set_text(str(self.auth.key_path.resolve()))
        else:
            self.key_entry.set_text("")

        if email:
            self.email_entry.set_text(email)
            self.copy_email_button.set_sensitive(True)
            self.refresh_button.set_sensitive(True)
        else:
            self.email_entry.set_text("")
            self.copy_email_button.set_sensitive(False)
            self.refresh_button.set_sensitive(False)

    def on_browse_key_file(self, *_args) -> None:
        FileChooser(
            application=self.application,
            callback=self.on_key_file_chosen,
            title=_("Select Service Account Key File"),
            initial_folder=str(Path.home())
        ).present()

    def on_key_file_chosen(self, selected_paths: list[str], *_args) -> None:
        if not selected_paths:
            return
        file_path = selected_paths[0]
        config.sections["transfers"]["gdrive_key_path"] = file_path
        config.write_configuration()
        self.auth = get_default_auth(key_path=file_path)
        self._update_auth_ui()
        self.refresh_shared_folders()

    def on_copy_email(self, *_args) -> None:
        email = self.auth.get_email()
        if email:
            clipboard.copy_text(email)
            log.add(_("Copied Google Drive service account email to clipboard"))

    def refresh_shared_folders(self) -> None:
        """Fetches top-level shared folders from Google Drive API in a worker thread."""
        if not self.auth.credentials:
            return

        self.spinner.start()
        self.refresh_button.set_sensitive(False)

        def worker():
            try:
                folders = self.auth.list_shared_folders()
            except Exception as err:
                log.add(_("Error listing Google Drive shared folders: %s"), (str(err),))
                folders = []

            GLib.idle_add(self._on_shared_folders_loaded, folders)

        threading.Thread(target=worker, daemon=True).start()

    def _on_cancel_clicked(self, *_args) -> None:
        self._closed = True
        self._conflict_check_gen += 1
        self.spinner.stop()
        self.close()

    def _on_dialog_closed(self, *_args) -> None:
        self._closed = True
        self._conflict_check_gen += 1
        self.spinner.stop()

    def _on_shared_folders_loaded(self, folders: list[dict[str, str]]) -> None:
        if self._closed:
            return
        self.spinner.stop()
        self.refresh_button.set_sensitive(True)
        self.shared_folders = folders

        items = []
        for f in folders:
            display_title = f"{f['name']} ({f['id'][:8]}…)"
            items.append((display_title, f["id"]))

        self.folder_combobox.clear()
        if items:
            for title, folder_id in items:
                self.folder_combobox.append(title, folder_id)

            # Auto-select the first folder
            self.folder_combobox.set_selected_id(items[0][1])
            self.on_folder_selected(self.folder_combobox, items[0][1])
        else:
            self.folder_combobox.append(_("No shared folders found for robot account"), "")

    def on_folder_selected(self, _combobox, folder_id: str) -> None:
        if not folder_id:
            return

        self.selected_folder_id = folder_id
        # Look up folder title
        name = ""
        for f in self.shared_folders:
            if f["id"] == folder_id:
                name = f["name"]
                break

        if not name:
            name = "Google Drive"

        self.selected_folder_name = name
        self.share_name_entry.set_text(name)
        self._check_existing_share_name()
        self._validate()

    def on_link_entry_changed(self, entry: Gtk.Entry) -> None:
        raw_text = entry.get_text().strip()
        if not raw_text:
            return

        folder_id = self._extract_folder_id(raw_text)
        if folder_id:
            self.selected_folder_id = folder_id

            # Query folder name asynchronously
            def fetch_title():
                info = self.auth.get_folder_info(folder_id)
                if info and info.get("name"):
                    GLib.idle_add(self._on_custom_title_fetched, info["name"])

            threading.Thread(target=fetch_title, daemon=True).start()
            self._validate()

    def _on_custom_title_fetched(self, name: str) -> None:
        if self._closed:
            return
        if name and not self.share_name_entry.get_text().strip():
            self.share_name_entry.set_text(name)
        self.selected_folder_name = name
        self._check_existing_share_name()
        self._validate()

    def on_share_name_changed(self, *_args) -> None:
        self._check_existing_share_name()
        self._validate()

    def on_link_toggled(self, *_args) -> None:
        self._validate()

    def _check_existing_share_name(self) -> None:
        name = self.share_name_entry.get_text().strip()
        existing_names = [vn for group in core.shares.get_shared_folders() for vn, *_ in group]
        if name and name in existing_names:
            self.link_revealer.set_reveal_child(True)
        else:
            self.link_revealer.set_reveal_child(False)
            self.link_check.set_active(False)

    def _extract_folder_id(self, text: str) -> str:
        if "drive.google.com" in text and "folders/" in text:
            match = re.search(r"folders/([a-zA-Z0-9_-]+)", text)
            if match:
                return match.group(1)
        elif text.startswith("gdrive://"):
            return text[len("gdrive://"):].strip("/")
        elif len(text) >= 15 and " " not in text:
            return text
        return ""

    def _validate(self) -> None:
        has_id = bool(self.selected_folder_id)
        has_name = bool(self.share_name_entry.get_text().strip())
        self.add_button.set_sensitive(has_id and has_name)

    def on_add_clicked(self, *_args) -> None:
        folder_id = self.selected_folder_id
        virtual_name = self.share_name_entry.get_text().strip()

        if not folder_id or not virtual_name:
            return

        is_linked = self.link_check.get_active()

        if is_linked:
            self._conflict_check_gen += 1
            check_gen = self._conflict_check_gen
            self.spinner.start()
            self.add_button.set_sensitive(False)

            def check_worker():
                error_msg = None
                try:
                    db_path = get_gdrive_db_path() or os.path.join(config.data_folder_path, "gdrive_metadata.db")
                    indexer = GoogleDriveIndexer(db_path, auth=self.auth, init_db=False)
                    conflicts = indexer.detect_conflicts(folder_id, virtual_name)
                except Exception as err:
                    conflicts = []
                    error_msg = str(err)
                    log.add(_("Error checking Google Drive folder conflicts: %s"), (error_msg,))

                GLib.idle_add(self._on_conflict_check_done, conflicts, error_msg, folder_id, virtual_name, check_gen)

            threading.Thread(target=check_worker, daemon=True).start()
            return

        self._complete_add_share(folder_id, virtual_name, allow_duplicate=False)

    def _on_conflict_check_done(
        self,
        conflicts: list[str],
        error_msg: str | None,
        folder_id: str,
        virtual_name: str,
        check_gen: int | None = None,
    ) -> None:
        if self._closed or (check_gen is not None and check_gen != self._conflict_check_gen):
            return

        self.spinner.stop()
        self.add_button.set_sensitive(True)

        if error_msg is not None:
            MessageDialog(
                application=self.application,
                title=_("Conflict Check Failed"),
                message=_(
                    "Could not verify Google Drive folder conflicts. "
                    "Linking was rejected to prevent transfer errors."
                ),
                long_message=error_msg
            ).present()
            return

        if conflicts:
            conflict_sample = "\n".join(f"• {c}" for c in conflicts[:10])
            if len(conflicts) > 10:
                conflict_sample += f"\n…and {len(conflicts) - 10} more"

            MessageDialog(
                application=self.application,
                title=_("Linking Conflict"),
                message=_("Multiple identical file names conflict with each other. Linking rejected to prevent transfer errors."),
                long_message=conflict_sample
            ).present()
            return

        self._complete_add_share(folder_id, virtual_name, allow_duplicate=True)

    def _complete_add_share(self, folder_id: str, virtual_name: str, allow_duplicate: bool) -> None:
        gdrive_uri = f"gdrive://{folder_id}"

        # Add share to global config so scanner process reads it
        added_name = core.shares.add_share(
            gdrive_uri,
            virtual_name=virtual_name,
            validate_path=False,
            allow_duplicate_virtual=allow_duplicate
        )

        # Also sync Preferences SharesPage if dialog was opened from Preferences
        if added_name and self.shares_page:
            core.shares.add_share(
                gdrive_uri,
                virtual_name=virtual_name,
                share_groups=(
                    self.shares_page.shared_folders,
                    self.shares_page.buddy_shared_folders,
                    self.shares_page.trusted_shared_folders
                ),
                validate_path=False,
                allow_duplicate_virtual=allow_duplicate
            )
            if gdrive_uri in self.shares_page.shares_list_view.iterators:
                self.shares_page.shares_list_view.remove_row(
                    self.shares_page.shares_list_view.iterators[gdrive_uri]
                )
            self.shares_page.shares_list_view.add_row([added_name, "", gdrive_uri, _("Public")])
            self.shares_page.refresh_share_link_icons()

        # Persist config to disk
        config.write_configuration()

        if added_name:
            # Spawn background indexer
            def run_indexer():
                try:
                    db_path = get_gdrive_db_path() or os.path.join(config.data_folder_path, "gdrive_metadata.db")
                    indexer = GoogleDriveIndexer(db_path, auth=self.auth)

                    last_reported = [0]
                    def on_progress(count, total_size_bytes):
                        if count - last_reported[0] >= 5000:
                            last_reported[0] = count
                            from pynicotine.utils import human_size, humanize
                            log.add(_("Google Drive indexing '%s': %s files (%s)..."),
                                    (added_name, humanize(count), human_size(total_size_bytes)))

                    total = indexer.index_folder(folder_id, added_name, progress_callback=on_progress)
                    from pynicotine.utils import humanize
                    log.add(_("Google Drive indexing complete for '%s': %s files ready!"), (added_name, humanize(total)))
                    GLib.idle_add(core.shares.rescan_shares)
                except Exception as err:
                    log.add(_("Failed to complete Google Drive indexing: %s"), (str(err),))

            try:
                threading.Thread(target=run_indexer, daemon=True).start()
                log.add(_("Added Google Drive share '%s' (%s), background indexer started"), (added_name, folder_id))
            except Exception as err:
                log.add(_("Failed to start Google Drive indexer: %s"), (str(err),))

        self.close()


def _apply_json_file_filters(chooser: FileChooser) -> None:
    """Adds JSON and All files filters to a FileChooser or FileChooserSave."""
    json_filter = Gtk.FileFilter()
    json_filter.set_name(_("JSON files (*.json)"))
    json_filter.add_pattern("*.json")

    all_filter = Gtk.FileFilter()
    all_filter.set_name(_("All files"))
    all_filter.add_pattern("*")

    if chooser.using_new_api:
        filters = Gio.ListStore(item_type=Gtk.FileFilter)
        filters.append(json_filter)
        filters.append(all_filter)
        chooser.file_chooser.set_filters(filters)
        chooser.file_chooser.set_default_filter(json_filter)
        return

    chooser.file_chooser.add_filter(json_filter)
    chooser.file_chooser.add_filter(all_filter)
    chooser.file_chooser.set_filter(json_filter)


def _visibility_label(visibility: PermissionLevel) -> str:
    if visibility == PermissionLevel.BUDDY:
        return _("Buddies")
    if visibility == PermissionLevel.TRUSTED:
        return _("Trusted")
    return _("Public")


class GoogleDriveImportProgressDialog(Dialog):
    """Compact modal progress dialog shown during read-only import pre-flight checks."""

    def __init__(
        self,
        application,
        cancel_event: threading.Event,
        *,
        initial_status: str | None = None,
    ) -> None:
        self.cancel_event = cancel_event
        self._disposed = False

        self.cancel_button = Gtk.Button(label=_("_Cancel"), use_underline=True)
        self.cancel_button.connect("clicked", self._on_cancel_clicked)

        content_box = Gtk.Box(
            orientation=Gtk.Orientation.HORIZONTAL,
            spacing=12,
            margin_start=24,
            margin_end=24,
            margin_top=20,
            margin_bottom=20,
        )

        self.spinner = Gtk.Spinner()
        self.spinner.start()

        self.status_label = Gtk.Label(
            label=initial_status or _("Checking Google Drive folders and conflicts…"),
            xalign=0,
            wrap=True,
        )
        content_box.append(self.spinner)
        content_box.append(self.status_label)

        super().__init__(
            application=application,
            content_box=content_box,
            buttons_end=(self.cancel_button,),
            close_callback=self._on_dialog_closed,
            title=_("Importing Google Drive Shares"),
            width=420,
            modal=True,
            resizable=False,
        )

    def set_status(self, message: str) -> None:
        """Updates the progress label while the dialog is still active."""
        if getattr(self, "_disposed", True) or not hasattr(self, "status_label"):
            return
        self.status_label.set_text(message)

    def _finish_present(self, present_callback):
        if getattr(self, "_disposed", True) or not hasattr(self, "widget"):
            return
        super()._finish_present(present_callback)

    def dispose(self) -> None:
        """Destroys this one-shot progress dialog so hidden GTK windows never accumulate."""
        if getattr(self, "_disposed", True):
            return
        self._disposed = True
        self.close_callback = None
        if hasattr(self, "spinner"):
            self.spinner.stop()
        if self in Window.active_dialogs:
            Window.active_dialogs.remove(self)
        if hasattr(self, "widget"):
            self.application.remove_window(self.widget)
            self.destroy()

    def _on_cancel_clicked(self, *_args) -> None:
        self.cancel_event.set()
        self.dispose()

    def _on_dialog_closed(self, *_args) -> None:
        # Defer destroy until after Dialog._on_close_request finishes hiding self.widget
        self.cancel_event.set()
        if hasattr(self, "spinner"):
            self.spinner.stop()
        GLib.idle_add(self.dispose)


def _format_import_preview(plan: ImportPlan) -> tuple[str, str]:
    new_folder_count = sum(len(s.folder_ids) for s in plan.new_shares)
    merged_folder_count = sum(len(s.folder_ids) for s in plan.merged_shares)
    already_count = len(plan.already_configured)

    summary_lines = [
        _("New shares: %(shares)s (%(folders)s folder(s))") % {
            "shares": len(plan.new_shares),
            "folders": new_folder_count,
        },
        _("Merged into existing shares: %(shares)s (%(folders)s folder(s))") % {
            "shares": len(plan.merged_shares),
            "folders": merged_folder_count,
        },
        _("Already configured: %(folders)s folder(s)") % {"folders": already_count},
        "",
        _("Imported shares are saved immediately. Cancelling Preferences won't undo them."),
    ]

    detail_lines: list[str] = []
    if plan.new_shares:
        detail_lines.append(_("New shares:"))
        for share in plan.new_shares:
            detail_lines.append(
                f"• {share.virtual_name} ({_visibility_label(share.visibility)}, {len(share.folder_ids)} folder(s))"
            )
    if plan.merged_shares:
        if detail_lines:
            detail_lines.append("")
        detail_lines.append(_("Merged into existing shares:"))
        for share in plan.merged_shares:
            detail_lines.append(
                f"• {share.virtual_name} ({_visibility_label(share.visibility)}, +{len(share.folder_ids)} folder(s))"
            )
    if plan.already_configured:
        if detail_lines:
            detail_lines.append("")
        detail_lines.append(
            _("Already configured (skipped): %(count)s folder(s)") % {"count": already_count}
        )

    return "\n".join(summary_lines), "\n".join(detail_lines)


def _show_manifest_error(application, shares_page, error: ManifestError) -> None:
    long_message = error.format_details() or None

    if error.error_kind in {"service_account_mismatch", "service_account_missing"}:
        def on_response(_dialog, response_id, _data):
            if response_id == "open_settings":
                GoogleDriveShareDialog(application=application, shares_page=shares_page).present()

        OptionDialog(
            application=application,
            title=error.title,
            message=error.message,
            long_message=long_message,
            buttons=[
                ("cancel", _("_Dismiss")),
                ("open_settings", _("Open Google Drive Settings…")),
            ],
            callback=on_response,
        ).present()
        return

    MessageDialog(
        application=application,
        title=error.title,
        message=error.message,
        long_message=long_message,
    ).present()


def _make_progress_callback(
    dialog: GoogleDriveImportProgressDialog,
    cancel_event: threading.Event,
    *,
    min_interval: float = 0.1,
):
    """Creates a rate-limited thread-safe callback updating a progress dialog."""
    lock = threading.Lock()
    last_emit = [0.0]
    last_phase = [""]

    def on_progress(message: str) -> None:
        if cancel_event.is_set():
            return
        phase = message.partition("(")[0]
        now = time.monotonic()
        with lock:
            if phase == last_phase[0] and (now - last_emit[0]) < min_interval:
                return
            last_phase[0] = phase
            last_emit[0] = now
        GLib.idle_add(dialog.set_status, message)

    return on_progress


def _start_batch_indexer(
    application,
    committed: list[tuple[str, PermissionLevel, str]],
    auth: GoogleDriveAuth,
    *,
    preflight_changes_token: str = "",
    preflight_rows: tuple = (),
) -> None:
    """Persists verified preflight rows (or runs a single batch sweep), then rescans shares."""
    roots = [(folder_id, virtual_name) for virtual_name, _vis, folder_id in committed]

    def worker():
        nonlocal preflight_rows
        error_msg: str | None = None
        indexed_count = 0

        try:
            db_path = get_gdrive_db_path() or os.path.join(config.data_folder_path, "gdrive_metadata.db")
            indexer = GoogleDriveIndexer(db_path, auth=auth, cache_folders=True)

            if preflight_changes_token:
                indexed_count = indexer.write_indexed_rows(
                    roots,
                    preflight_rows,
                    preflight_changes_token,
                )
                preflight_rows = ()
            else:
                last_reported = [0]

                def on_progress(count: int, total_size_bytes: int) -> None:
                    if count - last_reported[0] >= 5000:
                        last_reported[0] = count
                        from pynicotine.utils import human_size, humanize
                        log.add(
                            _("Google Drive indexing: %s files (%s)…"),
                            (humanize(count), human_size(total_size_bytes)),
                        )

                indexed_count = indexer.index_folders_batch(roots, progress_cb=on_progress)

            from pynicotine.utils import humanize
            log.add(
                _("Google Drive indexing complete for %s folder(s): %s files ready!"),
                (len(roots), humanize(indexed_count)),
            )
        except Exception as err:
            error_msg = str(err)
            preflight_rows = ()
            log.add(_("Failed to index imported Google Drive shares: %s"), (error_msg,))

        def finish_on_main_thread():
            core.shares.rescan_shares()
            if error_msg is not None:
                MessageDialog(
                    application=application,
                    title=_("Google Drive Indexing Incomplete"),
                    message=_(
                        "Imported shares were saved, but background indexing failed for "
                        "%(total)s folder(s). Run Rescan Shares later to retry."
                    ) % {"total": len(committed)},
                    long_message=error_msg,
                ).present()

        GLib.idle_add(finish_on_main_thread)

    threading.Thread(target=worker, daemon=True, name="gdrive-import-indexer").start()


def export_gdrive_shares(application, shares_page=None) -> None:
    """Exports Google Drive shares from SharesPage draft state to a v1 JSON manifest."""
    if shares_page is not None:
        share_groups = (
            shares_page.shared_folders,
            shares_page.buddy_shared_folders,
            shares_page.trusted_shared_folders,
        )
    else:
        share_groups = core.shares.get_shared_folders()

    try:
        _auth, active_email = resolve_active_service_account(for_import=False)
        payload, share_count, folder_count = build_manifest_from_share_groups(
            share_groups, active_email
        )
    except ManifestError as err:
        _show_manifest_error(application, shares_page, err)
        return

    def on_save_selected(selected: list[str], _data) -> None:
        target_path = next(iter(selected), None)
        if not target_path:
            return

        try:
            saved_path = write_manifest_file(target_path, payload)
        except OSError as err:
            MessageDialog(
                application=application,
                title=_("Export Failed"),
                message=_("Could not write the Google Drive share manifest file."),
                long_message=str(err),
            ).present()
            return

        log.add(
            _("Exported %s Google Drive folder(s) across %s virtual share(s) to %s"),
            (folder_count, share_count, str(saved_path)),
        )
        MessageDialog(
            application=application,
            title=_("Google Drive Shares Exported"),
            message=_(
                "Exported %(folders)s Google Drive folder(s) across %(shares)s virtual share(s). "
                "Local folders aren't included."
            ) % {"folders": folder_count, "shares": share_count},
            long_message=str(saved_path),
        ).present()

    chooser = FileChooserSave(
        application=application,
        callback=on_save_selected,
        title=_("Export Google Drive Shares"),
        initial_folder=str(Path.home()),
        initial_file=DEFAULT_MANIFEST_FILENAME,
    )
    _apply_json_file_filters(chooser)
    chooser.present()


def import_gdrive_shares(application, shares_page=None) -> None:
    """Imports Google Drive shares from a v1 JSON manifest with fail-closed validation."""
    def on_file_selected(selected: list[str], _data) -> None:
        file_path = next(iter(selected), None)
        if not file_path:
            return

        snapshots = [core.shares.get_shared_folders()]
        if shares_page is not None:
            snapshots.append((
                shares_page.shared_folders[:],
                shares_page.buddy_shared_folders[:],
                shares_page.trusted_shared_folders[:],
            ))

        cancel_event = threading.Event()
        progress_dialog = GoogleDriveImportProgressDialog(application, cancel_event)
        progress_dialog.present()
        preflight_progress_cb = _make_progress_callback(progress_dialog, cancel_event)

        def worker():
            plan: ImportPlan | None = None
            auth: GoogleDriveAuth | None = None
            error: Exception | None = None
            try:
                plan, auth = prepare_import_plan(
                    file_path,
                    snapshots,
                    cancel_event=cancel_event,
                    progress_cb=preflight_progress_cb,
                )
            except Exception as err:
                error = err

            GLib.idle_add(_on_preflight_finished, plan, auth, error)

        def _on_preflight_finished(
            plan: ImportPlan | None,
            auth: GoogleDriveAuth | None,
            error: Exception | None,
        ) -> None:
            was_cancelled = isinstance(error, ImportCancelledError) or cancel_event.is_set()
            progress_dialog.dispose()

            if was_cancelled:
                return

            if isinstance(error, ManifestError):
                _show_manifest_error(application, shares_page, error)
                return

            if error is not None:
                MessageDialog(
                    application=application,
                    title=_("Import Failed"),
                    message=_("An unexpected error occurred while validating the manifest. Nothing was imported."),
                    long_message=str(error),
                ).present()
                return

            assert plan is not None and auth is not None

            if not plan.to_add:
                MessageDialog(
                    application=application,
                    title=_("No New Shares to Import"),
                    message=_("All shares in this file are already set up."),
                ).present()
                return

            summary_message, detail_text = _format_import_preview(plan)

            def on_confirm_import(_dialog, response_id, _data) -> None:
                if response_id != "ok":
                    return

                confirm_snapshots = [core.shares.get_shared_folders()]
                if shares_page is not None:
                    confirm_snapshots.append((
                        shares_page.shared_folders[:],
                        shares_page.buddy_shared_folders[:],
                        shares_page.trusted_shared_folders[:],
                    ))

                confirm_cancel = threading.Event()
                confirm_progress = GoogleDriveImportProgressDialog(
                    application,
                    confirm_cancel,
                    initial_status=_("Re-verifying Google Drive shares…"),
                )
                confirm_progress.present()
                reverify_progress_cb = _make_progress_callback(confirm_progress, confirm_cancel)

                def reverify_worker():
                    rechecked_plan: ImportPlan | None = None
                    rechecked_auth: GoogleDriveAuth | None = None
                    reverify_error: Exception | None = None
                    try:
                        rechecked_plan, rechecked_auth = reverify_import_plan(
                            plan,
                            confirm_snapshots,
                            cancel_event=confirm_cancel,
                            progress_cb=reverify_progress_cb,
                        )
                    except Exception as err:
                        reverify_error = err

                    GLib.idle_add(_on_reverify_finished, rechecked_plan, rechecked_auth, reverify_error)

                def _on_reverify_finished(
                    rechecked_plan: ImportPlan | None,
                    rechecked_auth: GoogleDriveAuth | None,
                    reverify_error: Exception | None,
                ) -> None:
                    was_confirm_cancelled = (
                        isinstance(reverify_error, ImportCancelledError) or confirm_cancel.is_set()
                    )
                    confirm_progress.dispose()

                    if was_confirm_cancelled:
                        return

                    if isinstance(reverify_error, ManifestError):
                        _show_manifest_error(application, shares_page, reverify_error)
                        return

                    if reverify_error is not None:
                        MessageDialog(
                            application=application,
                            title=_("Import Failed"),
                            message=_(
                                "An unexpected error occurred while verifying the import. Nothing was imported."
                            ),
                            long_message=str(reverify_error),
                        ).present()
                        return

                    assert rechecked_plan is not None and rechecked_auth is not None

                    draft_groups = None
                    if shares_page is not None:
                        draft_groups = (
                            shares_page.shared_folders,
                            shares_page.buddy_shared_folders,
                            shares_page.trusted_shared_folders,
                        )

                    try:
                        committed, verified_auth = commit_import_plan(
                            rechecked_plan,
                            draft_share_groups=draft_groups,
                        )
                    except ManifestError as commit_err:
                        _show_manifest_error(application, shares_page, commit_err)
                        return

                    preflight_changes_token = rechecked_plan.preflight_changes_token
                    preflight_rows = rechecked_plan.preflight_rows
                    rechecked_plan = None

                    if not committed:
                        preflight_rows = ()
                        MessageDialog(
                            application=application,
                            title=_("No New Shares to Import"),
                            message=_("All shares in this file are already set up."),
                        ).present()
                        return

                    if shares_page is not None:
                        shares_page.shares_list_view.freeze()
                        try:
                            for virtual_name, vis, folder_id in committed:
                                gdrive_uri = canonical_gdrive_uri(folder_id)
                                if gdrive_uri in shares_page.shares_list_view.iterators:
                                    shares_page.shares_list_view.remove_row(
                                        shares_page.shares_list_view.iterators[gdrive_uri]
                                    )
                                shares_page.shares_list_view.add_row(
                                    [virtual_name, "", gdrive_uri, _visibility_label(vis)],
                                    select_row=False,
                                )
                            shares_page.refresh_share_link_icons()
                        finally:
                            shares_page.shares_list_view.unfreeze()

                    unique_virtual = len({vn for vn, _vis, _fid in committed})
                    log.add(
                        _("Imported %s Google Drive folder(s) across %s virtual share(s), background indexer started"),
                        (len(committed), unique_virtual),
                    )
                    _start_batch_indexer(
                        application,
                        committed,
                        verified_auth,
                        preflight_changes_token=preflight_changes_token,
                        preflight_rows=preflight_rows,
                    )
                    preflight_rows = ()

                    MessageDialog(
                        application=application,
                        title=_("Google Drive Shares Imported"),
                        message=_(
                            "Imported %(folders)s Google Drive folder(s) across %(shares)s virtual share(s). "
                            "Indexing is running in the background and shares will go live when finished."
                        ) % {"folders": len(committed), "shares": unique_virtual},
                    ).present()

                threading.Thread(
                    target=reverify_worker,
                    daemon=True,
                    name="gdrive-import-reverify",
                ).start()

            OptionDialog(
                application=application,
                title=_("Import Google Drive Shares?"),
                message=summary_message,
                long_message=detail_text or None,
                buttons=[
                    ("cancel", _("_Cancel")),
                    ("ok", _("_Import")),
                ],
                callback=on_confirm_import,
            ).present()

        threading.Thread(target=worker, daemon=True, name="gdrive-import-preflight").start()

    chooser = FileChooser(
        application=application,
        callback=on_file_selected,
        title=_("Import Google Drive Shares"),
        initial_folder=str(Path.home()),
    )
    _apply_json_file_filters(chooser)
    chooser.present()
