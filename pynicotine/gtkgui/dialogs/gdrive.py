# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Google Drive Share configuration dialog."""

import os
import re
import threading
from pathlib import Path

import gi
try:
    gi.require_version("Gtk", "4.0")
except ValueError:
    pass

from gi.repository import GLib
from gi.repository import Gtk
from gi.repository import Pango

from pynicotine.config import config
from pynicotine.core import core
from pynicotine.gdrive import GoogleDriveAuth, GoogleDriveIndexer, get_default_auth, get_gdrive_db_path
from pynicotine.gtkgui.widgets import clipboard
from pynicotine.gtkgui.widgets.combobox import ComboBox
from pynicotine.gtkgui.widgets.dialogs import Dialog, MessageDialog
from pynicotine.gtkgui.widgets.filechooser import FileChooser
from pynicotine.gtkgui.widgets.theme import add_css_class
from pynicotine.logfacility import log

if "_" not in globals():
    _ = lambda s: s


class GoogleDriveShareDialog(Dialog):
    """Modern configuration dialog for adding Google Drive shares to Nicotine+."""

    def __init__(self, application, shares_page=None) -> None:
        self.application = application
        self.shares_page = shares_page
        self.auth = get_default_auth()

        self.selected_folder_id = ""
        self.selected_folder_name = ""
        self.shared_folders: list[dict[str, str]] = []

        # Action buttons
        self.cancel_button = Gtk.Button(label=_("Cancel"))
        self.cancel_button.connect("clicked", lambda *_: self.close())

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
            log.add(_("Copied Google Drive robot email to clipboard: %s"), (email,))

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

    def _on_shared_folders_loaded(self, folders: list[dict[str, str]]) -> None:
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
            self.spinner.start()
            self.add_button.set_sensitive(False)

            def check_worker():
                try:
                    db_path = get_gdrive_db_path() or os.path.join(config.data_folder_path, "gdrive_metadata.db")
                    indexer = GoogleDriveIndexer(db_path, auth=self.auth)
                    conflicts = indexer.detect_conflicts(folder_id, virtual_name)
                except Exception as err:
                    conflicts = []
                    log.add(_("Error checking Google Drive folder conflicts: %s"), (str(err),))

                GLib.idle_add(self._on_conflict_check_done, conflicts, folder_id, virtual_name)

            threading.Thread(target=check_worker, daemon=True).start()
            return

        self._complete_add_share(folder_id, virtual_name, allow_duplicate=False)

    def _on_conflict_check_done(self, conflicts: list[str], folder_id: str, virtual_name: str) -> None:
        self.spinner.stop()
        self.add_button.set_sensitive(True)

        if conflicts:
            conflict_sample = "\n".join(f"• {c}" for c in conflicts[:5])
            if len(conflicts) > 5:
                conflict_sample += f"\n... and {len(conflicts) - 5} more"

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
            icon = "insert-link-symbolic" if allow_duplicate else ""
            self.shares_page.shares_list_view.add_row([added_name, icon, gdrive_uri, _("Public")])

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
