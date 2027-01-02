# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Import and export of v1 Google Drive share manifests."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import tempfile
import threading
import urllib.error
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from pynicotine.config import config
from pynicotine.core import core
from pynicotine.gdrive import (
    GoogleDriveAuth,
    GoogleDriveIndexer,
    canonical_gdrive_uri,
    extract_gdrive_folder_id,
    get_default_auth,
    get_gdrive_db_path,
    is_gdrive_path,
    open_gdrive_db_readonly,
)
from pynicotine.shares import PermissionLevel, Shares

MANIFEST_FORMAT = "nicotine-cloud-google-drive-shares"
MANIFEST_VERSION = 1
DEFAULT_MANIFEST_FILENAME = "nicotine-drive-shares.json"
MAX_MANIFEST_BYTES = 5 * 1024 * 1024

FORBIDDEN_SECRET_KEYS = frozenset({
    "private_key",
    "private_key_id",
    "access_token",
    "refresh_token",
    "client_secret",
})
DRIVE_ID_RE = re.compile(r"\A[A-Za-z0-9_-]{1,256}\Z")
DRIVE_FOLDER_MIME = "application/vnd.google-apps.folder"
VISIBILITY_ORDER = (
    PermissionLevel.PUBLIC,
    PermissionLevel.BUDDY,
    PermissionLevel.TRUSTED,
)
VALID_VISIBILITIES = {level.value: level for level in VISIBILITY_ORDER}
MAX_DETAIL_ITEMS = 10

ShareGroupTuple = tuple[list[tuple[str, str]], list[tuple[str, str]], list[tuple[str, str]]]


class ImportCancelledError(Exception):
    """Raised when the user cancels pre-flight import validation."""


class ManifestError(Exception):
    """Structured error surfaced directly to the Preferences UI."""

    def __init__(
        self,
        title: str,
        message: str,
        *,
        error_kind: str = "invalid",
        details: Sequence[str] = (),
        connected_email: str | None = None,
        manifest_email: str | None = None,
    ) -> None:
        super().__init__(message)
        self.title = title
        self.message = message
        self.error_kind = error_kind
        self.details = tuple(details)
        self.connected_email = connected_email
        self.manifest_email = manifest_email

    def format_details(self, max_items: int = MAX_DETAIL_ITEMS) -> str:
        """Formats detail bullets capped at max_items with an overflow summary."""
        if not self.details:
            return ""
        lines = [f"• {item}" for item in self.details[:max_items]]
        remaining = len(self.details) - max_items
        if remaining > 0:
            lines.append(f"…and {remaining} more")
        return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class ManifestShare:
    virtual_name: str
    visibility: PermissionLevel
    folder_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class DriveShareManifest:
    service_account_email: str
    shares: tuple[ManifestShare, ...]


@dataclass(frozen=True, slots=True)
class ImportPlan:
    manifest: DriveShareManifest
    new_shares: tuple[ManifestShare, ...]
    merged_shares: tuple[ManifestShare, ...]
    already_configured: tuple[tuple[str, PermissionLevel, str], ...]
    to_add: tuple[tuple[str, PermissionLevel, str], ...]
    existing_drive_roots: dict[str, tuple[str, PermissionLevel]]
    baseline_snapshots: tuple[tuple[tuple[tuple[str, str], ...], ...], ...]
    verified_incoming_files: tuple[tuple[str, str], ...] = ()


def _freeze_share_groups(
    snapshots: Sequence[ShareGroupTuple],
) -> tuple[tuple[tuple[tuple[str, str], ...], ...], ...]:
    """Produces an immutable snapshot of share groups for change detection before commit."""
    frozen = []
    for snap in snapshots:
        frozen.append(
            tuple(
                tuple((str(entry[0]), str(entry[1])) for entry in bucket if len(entry) >= 2)
                for bucket in snap
            )
        )
    return tuple(frozen)


def _normalize_email(email: str) -> str:
    return email.strip().lower()


def _is_valid_email(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    cleaned = value.strip()
    if not cleaned or any(ch.isspace() for ch in cleaned):
        return False
    local, sep, domain = cleaned.partition("@")
    return bool(sep and local and domain and "@" not in domain and "." in domain)


def validate_virtual_name(raw_name: Any) -> str:
    """Validates a virtual folder name against Nicotine+ share naming rules."""
    if not isinstance(raw_name, str) or not raw_name:
        raise ManifestError(
            "Invalid Share Manifest",
            "A share entry has an empty or invalid virtualName. Nothing was imported.",
        )

    if any(ord(ch) < 32 for ch in raw_name):
        raise ManifestError(
            "Invalid Share Manifest",
            f"Virtual folder name '{raw_name}' contains control characters. Nothing was imported.",
        )

    if "/" in raw_name or "\\" in raw_name:
        raise ManifestError(
            "Invalid Share Manifest",
            f"Virtual folder name '{raw_name}' cannot contain slashes. Nothing was imported.",
        )

    if raw_name != raw_name.strip(' "') or raw_name in {".", ".."}:
        raise ManifestError(
            "Invalid Share Manifest",
            f"Virtual folder name '{raw_name}' is not valid in Nicotine+. Nothing was imported.",
        )

    # Confirm exact match against Nicotine+'s own normalizer
    normalized = Shares.get_normalized_virtual_name(
        core.shares, raw_name, shared_folders=(), allow_duplicate=True
    )
    if normalized != raw_name:
        raise ManifestError(
            "Invalid Share Manifest",
            f"Virtual folder name '{raw_name}' is not normalized for Nicotine+. Nothing was imported.",
        )

    return raw_name


def _scan_forbidden_keys(obj: Any, found: set[str]) -> None:
    if isinstance(obj, dict):
        for key, value in obj.items():
            if isinstance(key, str) and key in FORBIDDEN_SECRET_KEYS:
                found.add(key)
            _scan_forbidden_keys(value, found)
    elif isinstance(obj, list):
        for item in obj:
            _scan_forbidden_keys(item, found)


def parse_manifest_bytes(raw_bytes: bytes) -> DriveShareManifest:
    """Parses and validates a v1 Google Drive share manifest payload."""
    if len(raw_bytes) > MAX_MANIFEST_BYTES:
        raise ManifestError(
            "Invalid Share Manifest",
            "The selected file is larger than the 5 MiB limit. Nothing was imported.",
        )

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as err:
        raise ManifestError(
            "Invalid Share Manifest",
            "The selected file is not valid UTF-8 text. Nothing was imported.",
            details=(str(err),),
        ) from err

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as err:
        raise ManifestError(
            "Invalid Share Manifest",
            "The selected file is not valid JSON. Nothing was imported.",
            details=(str(err),),
        ) from err

    if not isinstance(payload, dict):
        raise ManifestError(
            "Invalid Share Manifest",
            "The share manifest must be a JSON object. Nothing was imported.",
        )

    forbidden_found: set[str] = set()
    _scan_forbidden_keys(payload, forbidden_found)

    if payload.get("type") == "service_account" or "private_key" in forbidden_found:
        raise ManifestError(
            "Wrong File Type",
            "This looks like a Google Cloud service account key file, not a share manifest. "
            "Nothing was imported.",
        )

    if forbidden_found:
        raise ManifestError(
            "Invalid Share Manifest",
            "This file contains secret or credential fields and cannot be imported. "
            "Nothing was imported.",
            details=tuple(sorted(forbidden_found)),
        )

    if payload.get("format") != MANIFEST_FORMAT:
        raise ManifestError(
            "Invalid Share Manifest",
            "This file is not a Nicotine+ Cloud Google Drive share manifest. Nothing was imported.",
        )

    version = payload.get("version")
    if type(version) is not int or version != MANIFEST_VERSION:
        raise ManifestError(
            "Unsupported Manifest Version",
            f"Unsupported manifest version '{version}'. Only version {MANIFEST_VERSION} is supported. "
            "Nothing was imported.",
        )

    raw_email = payload.get("serviceAccountEmail")
    if not _is_valid_email(raw_email):
        raise ManifestError(
            "Invalid Share Manifest",
            "The manifest is missing a valid serviceAccountEmail. Nothing was imported.",
        )
    service_account_email = _normalize_email(raw_email)

    raw_shares = payload.get("shares")
    if not isinstance(raw_shares, list) or not raw_shares:
        raise ManifestError(
            "Invalid Share Manifest",
            "The manifest does not contain any Google Drive shares. Nothing was imported.",
        )

    seen_virtual_names: dict[str, str] = {}
    seen_folder_ids: dict[str, str] = {}
    shares: list[ManifestShare] = []

    for index, entry in enumerate(raw_shares, start=1):
        if not isinstance(entry, dict):
            raise ManifestError(
                "Invalid Share Manifest",
                f"Share entry #{index} must be a JSON object. Nothing was imported.",
            )

        virtual_name = validate_virtual_name(entry.get("virtualName"))
        vn_key = virtual_name.casefold()
        if vn_key in seen_virtual_names:
            raise ManifestError(
                "Invalid Share Manifest",
                f"Duplicate virtual folder name '{virtual_name}' in manifest. Nothing was imported.",
                details=(f"Conflicts with '{seen_virtual_names[vn_key]}'",),
            )
        seen_virtual_names[vn_key] = virtual_name

        raw_visibility = entry.get("visibility")
        if not isinstance(raw_visibility, str) or raw_visibility not in VALID_VISIBILITIES:
            raise ManifestError(
                "Invalid Share Manifest",
                f"Share '{virtual_name}' has an invalid visibility value '{raw_visibility}'. "
                "Expected public, buddy, or trusted. Nothing was imported.",
            )
        visibility = VALID_VISIBILITIES[raw_visibility]

        raw_folder_ids = entry.get("folderIds")
        if not isinstance(raw_folder_ids, list) or not raw_folder_ids:
            raise ManifestError(
                "Invalid Share Manifest",
                f"Share '{virtual_name}' must contain at least one folder ID. Nothing was imported.",
            )

        parsed_ids: list[str] = []
        for raw_fid in raw_folder_ids:
            if not isinstance(raw_fid, str) or DRIVE_ID_RE.fullmatch(raw_fid) is None:
                raise ManifestError(
                    "Invalid Share Manifest",
                    f"Share '{virtual_name}' contains an invalid Google Drive folder ID. "
                    "Nothing was imported.",
                    details=(repr(raw_fid),),
                )
            if raw_fid in seen_folder_ids:
                raise ManifestError(
                    "Invalid Share Manifest",
                    f"Duplicate Google Drive folder ID '{raw_fid}' found in manifest. "
                    "Nothing was imported.",
                    details=(
                        f"Already listed under '{seen_folder_ids[raw_fid]}'",
                        f"Repeated under '{virtual_name}'",
                    ),
                )
            seen_folder_ids[raw_fid] = virtual_name
            parsed_ids.append(raw_fid)

        shares.append(
            ManifestShare(
                virtual_name=virtual_name,
                visibility=visibility,
                folder_ids=tuple(sorted(parsed_ids)),
            )
        )

    return DriveShareManifest(
        service_account_email=service_account_email,
        shares=tuple(shares),
    )


def load_manifest_file(file_path: str | Path) -> DriveShareManifest:
    """Reads and validates a v1 Google Drive share manifest file from disk."""
    path = Path(file_path)
    try:
        file_size = path.stat().st_size
    except OSError as err:
        raise ManifestError(
            "Cannot Read Share Manifest",
            "The selected manifest file could not be read. Nothing was imported.",
            details=(str(err),),
        ) from err

    if file_size > MAX_MANIFEST_BYTES:
        raise ManifestError(
            "Invalid Share Manifest",
            "The selected file is larger than the 5 MiB limit. Nothing was imported.",
        )

    try:
        raw_bytes = path.read_bytes()
    except OSError as err:
        raise ManifestError(
            "Cannot Read Share Manifest",
            "The selected manifest file could not be read. Nothing was imported.",
            details=(str(err),),
        ) from err

    return parse_manifest_bytes(raw_bytes)


def resolve_active_service_account(
    auth: GoogleDriveAuth | None = None,
    *,
    for_import: bool = True,
    manifest_email: str | None = None,
) -> tuple[GoogleDriveAuth, str]:
    """Resolves the active Google Drive service account email or raises ManifestError."""
    suffix = " Nothing was imported." if for_import else ""

    if auth is None:
        configured_key = config.sections.get("transfers", {}).get("gdrive_key_path") or None
        auth = get_default_auth(configured_key)

    if getattr(auth, "_missing_google_auth", False):
        raise ManifestError(
            "Google Drive Support Unavailable",
            "Google Drive authentication requires the 'google-auth' Python package." + suffix,
            error_kind="service_account_missing",
            manifest_email=manifest_email,
        )

    if getattr(auth, "_missing_explicit_key", False):
        details = [f"Configured key file not found: {auth.key_path}"]
        if manifest_email:
            details.append(f"Expected service account: {manifest_email}")
        raise ManifestError(
            "Service Account Key Missing",
            "The configured Google Drive service account key file could not be found. "
            "Select a valid service account JSON key under Google Drive > Add Share first." + suffix,
            error_kind="service_account_missing",
            details=details,
            manifest_email=manifest_email,
        )

    email = auth.get_email()
    if not email:
        if auth.access_token:
            details = [
                "Static GDRIVE_TOKEN overrides do not identify the connected service account."
            ]
            if manifest_email:
                details.append(f"Expected service account: {manifest_email}")
            raise ManifestError(
                "Service Account Key Required",
                "Cannot verify the Google Drive service account while using a static GDRIVE_TOKEN. "
                "Configure the matching service account JSON key first." + suffix,
                error_kind="service_account_missing",
                details=details,
                manifest_email=manifest_email,
            )

        details = []
        if manifest_email:
            details.append(f"Expected service account: {manifest_email}")
        raise ManifestError(
            "Google Drive Account Required",
            "No Google Drive service account key is connected. "
            "Select your service account JSON key under Google Drive > Add Share first." + suffix,
            error_kind="service_account_missing",
            details=details,
            manifest_email=manifest_email,
        )

    return auth, _normalize_email(email)


def verify_service_account_match(
    manifest: DriveShareManifest,
    auth: GoogleDriveAuth | None = None,
) -> tuple[GoogleDriveAuth, str]:
    """Ensures the connected service account matches manifest.service_account_email."""
    resolved_auth, active_email = resolve_active_service_account(
        auth,
        for_import=True,
        manifest_email=manifest.service_account_email,
    )
    if active_email != manifest.service_account_email:
        raise ManifestError(
            "Service Account Mismatch",
            "This manifest belongs to a different Google Drive service account. "
            "Changing the key can affect your existing Google Drive shares. Nothing was imported.",
            error_kind="service_account_mismatch",
            details=(
                f"Connected account: {active_email}",
                f"Manifest account: {manifest.service_account_email}",
            ),
            connected_email=active_email,
            manifest_email=manifest.service_account_email,
        )

    return resolved_auth, active_email


def build_manifest_from_share_groups(
    share_groups: ShareGroupTuple,
    service_account_email: str,
) -> tuple[dict[str, Any], int, int]:
    """Serializes Google Drive shares from share_groups into the v1 JSON dict.

    Returns (payload, share_count, folder_count). Local shares are excluded.
    """
    if not _is_valid_email(service_account_email):
        raise ManifestError(
            "Google Drive Account Required",
            "A connected Google Drive service account email is required before exporting.",
            error_kind="service_account_missing",
        )
    normalized_email = _normalize_email(service_account_email)

    grouped: dict[tuple[PermissionLevel, str], set[str]] = defaultdict(set)
    seen_virtual_names: dict[str, tuple[str, PermissionLevel]] = {}
    seen_folder_ids: dict[str, tuple[str, PermissionLevel]] = {}
    conflicts: list[str] = []

    for visibility, bucket in zip(VISIBILITY_ORDER, share_groups):
        for entry in bucket:
            if len(entry) < 2:
                continue
            raw_vname, folder_path = str(entry[0]), str(entry[1])
            if not is_gdrive_path(folder_path):
                continue

            folder_id = extract_gdrive_folder_id(folder_path)
            if not folder_id or DRIVE_ID_RE.fullmatch(folder_id) is None:
                conflicts.append(f"Invalid Google Drive path '{folder_path}' under '{raw_vname}'")
                continue

            virtual_name = Shares.get_normalized_virtual_name(
                core.shares, raw_vname, shared_folders=(), allow_duplicate=True
            )
            vn_key = virtual_name.casefold()

            if vn_key in seen_virtual_names:
                existing_vn, existing_vis = seen_virtual_names[vn_key]
                if existing_vn != virtual_name or existing_vis != visibility:
                    conflicts.append(
                        f"Virtual folder '{virtual_name}' ({visibility.value}) conflicts with "
                        f"'{existing_vn}' ({existing_vis.value})"
                    )
                    continue
            else:
                seen_virtual_names[vn_key] = (virtual_name, visibility)

            if folder_id in seen_folder_ids:
                existing_vn, existing_vis = seen_folder_ids[folder_id]
                if existing_vn != virtual_name or existing_vis != visibility:
                    conflicts.append(
                        f"Folder ID '{folder_id}' is assigned to both '{existing_vn}' ({existing_vis.value}) "
                        f"and '{virtual_name}' ({visibility.value})"
                    )
                    continue
            else:
                seen_folder_ids[folder_id] = (virtual_name, visibility)

            grouped[(visibility, virtual_name)].add(folder_id)

    if conflicts:
        raise ManifestError(
            "Cannot Export Google Drive Shares",
            "Resolve conflicting Google Drive share entries before exporting.",
            error_kind="conflict",
            details=conflicts,
        )

    if not grouped:
        raise ManifestError(
            "No Google Drive Shares to Export",
            "Add at least one Google Drive share before exporting.",
            error_kind="invalid",
        )

    visibility_rank = {level: idx for idx, level in enumerate(VISIBILITY_ORDER)}
    ordered_keys = sorted(
        grouped.keys(),
        key=lambda item: (visibility_rank[item[0]], item[1].casefold(), item[1]),
    )

    shares_payload = []
    total_folders = 0
    for visibility, virtual_name in ordered_keys:
        folder_ids = sorted(grouped[(visibility, virtual_name)])
        total_folders += len(folder_ids)
        shares_payload.append({
            "virtualName": virtual_name,
            "visibility": visibility.value,
            "folderIds": folder_ids,
        })

    payload = {
        "format": MANIFEST_FORMAT,
        "version": MANIFEST_VERSION,
        "serviceAccountEmail": normalized_email,
        "shares": shares_payload,
    }
    return payload, len(shares_payload), total_folders


def write_manifest_file(file_path: str | Path, payload: dict[str, Any]) -> Path:
    """Writes a manifest dict as pretty-printed UTF-8 JSON with a trailing newline."""
    raw_path = str(file_path)
    if not raw_path.lower().endswith(".json"):
        raw_path = f"{raw_path}.json"

    target = Path(raw_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(prefix=".gdrive_manifest_", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise

    return target


def _collect_group_index(
    share_groups: ShareGroupTuple,
) -> tuple[
    dict[str, set[tuple[str, PermissionLevel]]],
    dict[str, list[tuple[str, PermissionLevel, bool, str]]],
    set[tuple[str, PermissionLevel, str]],
]:
    """Indexes one share_groups snapshot by Drive folder ID and virtual name."""
    by_folder_id: dict[str, set[tuple[str, PermissionLevel]]] = defaultdict(set)
    by_vname_lower: dict[str, list[tuple[str, PermissionLevel, bool, str]]] = defaultdict(list)
    exact_drive_tuples: set[tuple[str, PermissionLevel, str]] = set()

    for visibility, bucket in zip(VISIBILITY_ORDER, share_groups):
        for entry in bucket:
            if len(entry) < 2:
                continue
            vname, folder_path = str(entry[0]), str(entry[1])
            is_drive = is_gdrive_path(folder_path)
            if is_drive:
                fid = extract_gdrive_folder_id(folder_path)
                if fid:
                    by_folder_id[fid].add((vname, visibility))
                    exact_drive_tuples.add((vname, visibility, fid))
                by_vname_lower[vname.casefold()].append((vname, visibility, True, fid))
            else:
                by_vname_lower[vname.casefold()].append((vname, visibility, False, folder_path))

    return by_folder_id, by_vname_lower, exact_drive_tuples


def validate_against_share_groups(
    manifest: DriveShareManifest,
    share_groups_snapshots: Sequence[ShareGroupTuple],
) -> ImportPlan:
    """Validates manifest against saved config and optional SharesPage draft lists."""
    if not share_groups_snapshots:
        share_groups_snapshots = (core.shares.get_shared_folders(),)

    per_snapshot_exact: list[set[tuple[str, PermissionLevel, str]]] = []
    union_by_folder_id: dict[str, set[tuple[str, PermissionLevel]]] = defaultdict(set)
    union_by_vname_lower: dict[str, list[tuple[str, PermissionLevel, bool, str]]] = defaultdict(list)

    for snapshot in share_groups_snapshots:
        by_fid, by_vn, exact_tuples = _collect_group_index(snapshot)
        per_snapshot_exact.append(exact_tuples)
        for fid, mappings in by_fid.items():
            union_by_folder_id[fid].update(mappings)
        for vn_key, entries in by_vn.items():
            union_by_vname_lower[vn_key].extend(entries)

    conflicts: list[str] = []
    new_shares: list[ManifestShare] = []
    merged_shares: list[ManifestShare] = []
    already_configured: list[tuple[str, PermissionLevel, str]] = []
    to_add: list[tuple[str, PermissionLevel, str]] = []

    for share in manifest.shares:
        vn = share.virtual_name
        vis = share.visibility
        vn_key = vn.casefold()
        existing_for_vn = union_by_vname_lower.get(vn_key, [])

        has_local_clash = False
        has_level_or_case_clash = False
        existing_drive_for_vn = False

        for ex_vn, ex_vis, ex_is_drive, ex_path in existing_for_vn:
            if not ex_is_drive:
                conflicts.append(
                    f"Virtual folder '{vn}' conflicts with existing local share '{ex_vn}' ({ex_path})"
                )
                has_local_clash = True
                break
            if ex_vis != vis:
                conflicts.append(
                    f"Virtual folder '{vn}' ({vis.value}) conflicts with existing share "
                    f"'{ex_vn}' ({ex_vis.value})"
                )
                has_level_or_case_clash = True
                break
            if ex_vn != vn:
                conflicts.append(
                    f"Virtual folder '{vn}' conflicts in letter case with existing share '{ex_vn}'"
                )
                has_level_or_case_clash = True
                break
            existing_drive_for_vn = True

        if has_local_clash or has_level_or_case_clash:
            continue

        share_new_ids: list[str] = []
        for fid in share.folder_ids:
            existing_mappings = union_by_folder_id.get(fid, set())
            mismatched = [
                (ex_vn, ex_vis)
                for ex_vn, ex_vis in existing_mappings
                if ex_vn != vn or ex_vis != vis
            ]
            if mismatched:
                ex_vn, ex_vis = sorted(mismatched)[0]
                conflicts.append(
                    f"Folder ID '{fid}' is already shared as '{ex_vn}' ({ex_vis.value}), "
                    f"cannot map to '{vn}' ({vis.value})"
                )
                continue

            if all((vn, vis, fid) in snap_exact for snap_exact in per_snapshot_exact):
                already_configured.append((vn, vis, fid))
                continue

            share_new_ids.append(fid)
            to_add.append((vn, vis, fid))

        if share_new_ids:
            planned_share = ManifestShare(
                virtual_name=vn,
                visibility=vis,
                folder_ids=tuple(share_new_ids),
            )
            if existing_drive_for_vn:
                merged_shares.append(planned_share)
            else:
                new_shares.append(planned_share)

    if conflicts:
        raise ManifestError(
            "Import Rejected",
            "One or more shares in this manifest conflict with your existing shares. "
            "Nothing was imported.",
            error_kind="conflict",
            details=conflicts,
        )

    existing_drive_roots: dict[str, tuple[str, PermissionLevel]] = {}
    for fid, mappings in union_by_folder_id.items():
        if mappings:
            existing_drive_roots[fid] = next(iter(sorted(mappings)))

    return ImportPlan(
        manifest=manifest,
        new_shares=tuple(new_shares),
        merged_shares=tuple(merged_shares),
        already_configured=tuple(already_configured),
        to_add=tuple(to_add),
        existing_drive_roots=existing_drive_roots,
        baseline_snapshots=_freeze_share_groups(share_groups_snapshots),
    )


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ImportCancelledError()


def _detect_root_overlaps(
    all_roots: set[str],
    incoming_roots: set[str],
    folder_graph: dict[str, tuple[str, tuple[str, ...]]],
) -> list[str]:
    """Detects ancestor/descendant overlap involving any incoming Google Drive share root."""
    overlaps: list[str] = []
    seen_pairs: set[tuple[str, str]] = set()

    for root_id in sorted(all_roots):
        stack = list(folder_graph.get(root_id, ("", ()))[1])
        visited: set[str] = {root_id}

        while stack:
            parent_id = stack.pop()
            if not parent_id or parent_id in visited:
                continue
            visited.add(parent_id)

            if parent_id in all_roots and (parent_id in incoming_roots or root_id in incoming_roots):
                pair = (parent_id, root_id)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    parent_name = folder_graph.get(parent_id, (parent_id, ()))[0]
                    child_name = folder_graph.get(root_id, (root_id, ()))[0]
                    overlaps.append(
                        f"Folder '{child_name}' ({root_id}) is inside '{parent_name}' ({parent_id})"
                    )

            if parent_id in folder_graph:
                stack.extend(folder_graph[parent_id][1])

    return overlaps


def _read_sqlite_linked_rows(
    linked_vns: Sequence[str],
    db_path: str | Path,
) -> dict[str, list[tuple[str, str]]]:
    """Reads existing SQLite rows for linked_vns read-only, failing closed as ManifestError."""
    db_file = Path(db_path)
    if not linked_vns or not db_file.is_file():
        return {}

    linked_prefixes = [(vn.casefold(), f"{vn}\\".casefold()) for vn in linked_vns]
    sqlite_rows_by_cf: dict[str, list[tuple[str, str]]] = defaultdict(list)

    try:
        with open_gdrive_db_readonly(db_file) as conn:
            has_table = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
            ).fetchone()
            if has_table is None:
                return {}
            for row_vpath, row_fid in conn.execute("SELECT virtual_path, file_id FROM files"):
                vpath_cf = row_vpath.casefold()
                if any(vpath_cf == vn_cf or vpath_cf.startswith(pref_cf) for vn_cf, pref_cf in linked_prefixes):
                    sqlite_rows_by_cf[vpath_cf].append((row_vpath, row_fid))
    except (OSError, sqlite3.Error) as err:
        raise ManifestError(
            "Metadata Database Verification Failed",
            "Could not read the local Google Drive metadata database to verify conflicts. "
            "Nothing was imported.",
            error_kind="drive_error",
            details=(str(err),),
        ) from err

    return sqlite_rows_by_cf


def _check_sqlite_linked_conflicts(
    linked_vns: Sequence[str],
    candidate_files: Sequence[tuple[str, str]],
    db_path: str | Path,
) -> list[str]:
    """Checks candidate (virtual_path, file_id) pairs against existing SQLite rows read-only."""
    if not linked_vns or not candidate_files:
        return []

    sqlite_rows_by_cf = _read_sqlite_linked_rows(linked_vns, db_path)
    if not sqlite_rows_by_cf:
        return []

    conflicts: list[str] = []
    seen: set[str] = set()
    for vpath, file_id in candidate_files:
        key = vpath.casefold()
        for row_vpath, row_fid in sqlite_rows_by_cf.get(key, ()):
            if row_fid != file_id:
                if key not in seen:
                    seen.add(key)
                    conflicts.append(row_vpath)
                break
    return conflicts


def verify_drive_access_and_conflicts(
    plan: ImportPlan,
    auth: GoogleDriveAuth,
    db_path: str | Path,
    cancel_event: threading.Event | None = None,
) -> tuple[tuple[str, str], ...]:
    """Runs fail-closed Drive access, ancestry overlap, and linked path conflict checks.

    Returns the verified (virtual_path, file_id) pairs for incoming linked roots.
    """
    if not plan.to_add:
        return ()

    _check_cancelled(cancel_event)

    # Read-only pre-flight must never create or migrate gdrive_metadata.db
    indexer = GoogleDriveIndexer(db_path, auth=auth, cache_folders=True, init_db=False)
    try:
        folder_graph = dict(indexer.fetch_folder_graph())
    except Exception as err:
        raise ManifestError(
            "Google Drive Verification Failed",
            "Could not query Google Drive to verify folders and conflicts. Nothing was imported.",
            error_kind="drive_error",
            details=(str(err),),
        ) from err

    _check_cancelled(cancel_event)

    # Verify every incoming folder ID is accessible, non-trashed, and a folder
    access_errors: list[str] = []
    for vn, _vis, fid in plan.to_add:
        _check_cancelled(cancel_event)
        if fid in folder_graph:
            continue

        try:
            meta = auth.get_folder_metadata(fid)
        except urllib.error.HTTPError as err:
            if err.code in {403, 404}:
                access_errors.append(
                    f"Folder '{fid}' (for '{vn}') is not accessible to {plan.manifest.service_account_email}"
                )
                continue
            raise ManifestError(
                "Google Drive Verification Failed",
                "Google Drive returned an error while checking folder access. Nothing was imported.",
                error_kind="drive_error",
                details=(f"HTTP {err.code} for folder '{fid}': {err.reason}",),
            ) from err
        except Exception as err:
            raise ManifestError(
                "Google Drive Verification Failed",
                "Could not verify Google Drive folder access. Nothing was imported.",
                error_kind="drive_error",
                details=(str(err),),
            ) from err

        if meta.get("trashed"):
            access_errors.append(f"Folder '{fid}' (for '{vn}') is in the Google Drive trash")
            continue

        if meta.get("mimeType") != DRIVE_FOLDER_MIME:
            access_errors.append(f"ID '{fid}' (for '{vn}') is not a Google Drive folder")
            continue

        parents = tuple(p for p in meta.get("parents", []) if isinstance(p, str))
        folder_graph[fid] = (meta.get("name", fid), parents)

    if access_errors:
        raise ManifestError(
            "Import Rejected",
            "One or more Google Drive folders could not be accessed as valid folders. "
            "Nothing was imported.",
            error_kind="conflict",
            details=access_errors,
        )

    indexer._folders_cache = folder_graph  # Reuse verified graph for path checks

    # Check ancestor/descendant overlap across all existing and incoming Drive roots
    _check_cancelled(cancel_event)
    incoming_roots = {fid for _, _, fid in plan.to_add}
    all_roots = set(plan.existing_drive_roots.keys()) | incoming_roots
    overlaps = _detect_root_overlaps(all_roots, incoming_roots, folder_graph)
    if overlaps:
        raise ManifestError(
            "Import Rejected",
            "Overlapping parent and subfolder Google Drive roots cannot be shared together. "
            "Nothing was imported.",
            error_kind="conflict",
            details=overlaps,
        )

    # Check linked virtual directories (2+ Drive folders) for colliding virtual paths
    existing_by_vn: dict[str, list[str]] = defaultdict(list)
    for fid, (ex_vn, _ex_vis) in plan.existing_drive_roots.items():
        existing_by_vn[ex_vn].append(fid)

    incoming_by_vn: dict[str, list[str]] = defaultdict(list)
    for vn, _vis, fid in plan.to_add:
        incoming_by_vn[vn].append(fid)

    # Load existing SQLite rows read-only if the database file already exists
    linked_vns = [
        vn for vn, inc_fids in incoming_by_vn.items()
        if len([f for f in existing_by_vn.get(vn, ()) if f not in inc_fids]) + len(inc_fids) >= 2
    ]
    sqlite_rows_by_cf = _read_sqlite_linked_rows(linked_vns, db_path)

    path_conflicts: list[str] = []
    seen_conflict_keys: set[str] = set()
    verified_incoming_files: list[tuple[str, str]] = []

    for vn in linked_vns:
        incoming_fids = incoming_by_vn[vn]
        existing_fids = [fid for fid in existing_by_vn.get(vn, ()) if fid not in incoming_fids]

        _check_cancelled(cancel_event)

        # Check live files across ALL existing linked roots, not just unindexed ones
        existing_vpaths: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for ex_fid in existing_fids:
            _check_cancelled(cancel_event)
            try:
                ex_files = indexer.list_folder_virtual_files(ex_fid, vn)
            except Exception as err:
                raise ManifestError(
                    "Google Drive Verification Failed",
                    "Could not verify linked folder conflicts on Google Drive. Nothing was imported.",
                    error_kind="drive_error",
                    details=(str(err),),
                ) from err
            for vpath, file_id in ex_files:
                existing_vpaths[vpath.casefold()].append((vpath, file_id))

        incoming_seen: dict[str, tuple[str, str]] = {}
        for fid in incoming_fids:
            _check_cancelled(cancel_event)
            try:
                candidate_files = indexer.list_folder_virtual_files(fid, vn)
            except Exception as err:
                raise ManifestError(
                    "Google Drive Verification Failed",
                    "Could not verify linked folder conflicts on Google Drive. Nothing was imported.",
                    error_kind="drive_error",
                    details=(str(err),),
                ) from err

            for vpath, file_id in candidate_files:
                verified_incoming_files.append((vpath, file_id))
                key = vpath.casefold()
                conflict_path: str | None = None

                if key in incoming_seen:
                    prev_id, prev_vpath = incoming_seen[key]
                    if prev_id != file_id:
                        conflict_path = prev_vpath

                if conflict_path is None:
                    for ex_vpath, ex_file_id in existing_vpaths.get(key, ()):
                        if ex_file_id != file_id:
                            conflict_path = ex_vpath
                            break

                if conflict_path is None:
                    for row_vpath, row_fid in sqlite_rows_by_cf.get(key, ()):
                        if row_fid != file_id:
                            conflict_path = row_vpath
                            break

                if conflict_path is not None:
                    if key not in seen_conflict_keys:
                        seen_conflict_keys.add(key)
                        path_conflicts.append(conflict_path)
                    continue

                incoming_seen[key] = (file_id, vpath)

    if path_conflicts:
        raise ManifestError(
            "Linking Conflict",
            "Linked Google Drive folders contain files with conflicting virtual paths. "
            "Nothing was imported.",
            error_kind="conflict",
            details=path_conflicts,
        )

    return tuple(verified_incoming_files)


def _with_verified_files(plan: ImportPlan, verified_files: tuple[tuple[str, str], ...]) -> ImportPlan:
    return ImportPlan(
        manifest=plan.manifest,
        new_shares=plan.new_shares,
        merged_shares=plan.merged_shares,
        already_configured=plan.already_configured,
        to_add=plan.to_add,
        existing_drive_roots=plan.existing_drive_roots,
        baseline_snapshots=plan.baseline_snapshots,
        verified_incoming_files=verified_files,
    )


def prepare_import_plan(
    file_path: str | Path,
    share_groups_snapshots: Sequence[ShareGroupTuple],
    *,
    auth: GoogleDriveAuth | None = None,
    db_path: str | Path | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[ImportPlan, GoogleDriveAuth]:
    """Runs full read-only pre-flight validation and returns (plan, auth)."""
    _check_cancelled(cancel_event)
    manifest = load_manifest_file(file_path)

    _check_cancelled(cancel_event)
    resolved_auth, _active_email = verify_service_account_match(manifest, auth=auth)

    _check_cancelled(cancel_event)
    plan = validate_against_share_groups(manifest, share_groups_snapshots)

    if plan.to_add:
        resolved_db = (
            Path(db_path)
            if db_path is not None
            else (get_gdrive_db_path() or Path(config.data_folder_path) / "gdrive_metadata.db")
        )
        verified_files = verify_drive_access_and_conflicts(
            plan,
            auth=resolved_auth,
            db_path=resolved_db,
            cancel_event=cancel_event,
        )
        plan = _with_verified_files(plan, verified_files)

    return plan, resolved_auth


def reverify_import_plan(
    plan: ImportPlan,
    share_groups_snapshots: Sequence[ShareGroupTuple],
    *,
    auth: GoogleDriveAuth | None = None,
    db_path: str | Path | None = None,
    cancel_event: threading.Event | None = None,
) -> tuple[ImportPlan, GoogleDriveAuth]:
    """Re-verifies snapshot identity, service account, Drive access, and SQLite conflicts before commit."""
    _check_cancelled(cancel_event)
    if _freeze_share_groups(share_groups_snapshots) != plan.baseline_snapshots:
        raise ManifestError(
            "Shares Changed",
            "Your shared folders changed while the import preview was open. "
            "Run Import again to verify the updated folders. Nothing was imported.",
            error_kind="conflict",
        )

    _check_cancelled(cancel_event)
    resolved_auth, _active_email = verify_service_account_match(plan.manifest, auth=auth)

    _check_cancelled(cancel_event)
    rechecked_plan = validate_against_share_groups(plan.manifest, share_groups_snapshots)
    if set(rechecked_plan.to_add) != set(plan.to_add):
        raise ManifestError(
            "Shares Changed",
            "Your shared folders changed while the import preview was open. "
            "Run Import again to verify the updated folders. Nothing was imported.",
            error_kind="conflict",
        )

    if rechecked_plan.to_add:
        resolved_db = (
            Path(db_path)
            if db_path is not None
            else (get_gdrive_db_path() or Path(config.data_folder_path) / "gdrive_metadata.db")
        )
        verified_files = verify_drive_access_and_conflicts(
            rechecked_plan,
            auth=resolved_auth,
            db_path=resolved_db,
            cancel_event=cancel_event,
        )
        rechecked_plan = _with_verified_files(rechecked_plan, verified_files)

    return rechecked_plan, resolved_auth


def commit_import_plan(
    plan: ImportPlan,
    *,
    auth: GoogleDriveAuth | None = None,
    draft_share_groups: ShareGroupTuple | None = None,
    db_path: str | Path | None = None,
) -> tuple[list[tuple[str, PermissionLevel, str]], GoogleDriveAuth]:
    """Re-validates live auth, share state, and SQLite conflicts, then commits and persists config."""
    # Always re-verify active service account fresh right before mutating anything
    fresh_auth = auth
    if fresh_auth is not None and getattr(fresh_auth, "key_path", None) is not None:
        fresh_auth = get_default_auth(fresh_auth.key_path)
    verified_auth, _active_email = verify_service_account_match(plan.manifest, auth=fresh_auth)

    snapshots: list[ShareGroupTuple] = [core.shares.get_shared_folders()]
    if draft_share_groups is not None:
        snapshots.append(draft_share_groups)

    if _freeze_share_groups(snapshots) != plan.baseline_snapshots:
        raise ManifestError(
            "Shares Changed",
            "Your shared folders changed while the import preview was open. "
            "Run Import again to verify the updated folders. Nothing was imported.",
            error_kind="conflict",
        )

    rechecked_plan = validate_against_share_groups(plan.manifest, snapshots)

    if set(rechecked_plan.to_add) != set(plan.to_add):
        raise ManifestError(
            "Shares Changed",
            "Your shared folders changed while the import preview was open. "
            "Run Import again to verify the updated folders. Nothing was imported.",
            error_kind="conflict",
        )

    # Guard against SQLite rows inserted between preview and commit
    if plan.verified_incoming_files:
        resolved_db = (
            Path(db_path)
            if db_path is not None
            else (get_gdrive_db_path() or Path(config.data_folder_path) / "gdrive_metadata.db")
        )
        linked_vns = sorted({vn for vn, _vis, _fid in rechecked_plan.to_add})
        sqlite_conflicts = _check_sqlite_linked_conflicts(
            linked_vns, plan.verified_incoming_files, resolved_db
        )
        if sqlite_conflicts:
            raise ManifestError(
                "Linking Conflict",
                "Linked Google Drive folders contain files with conflicting virtual paths. "
                "Nothing was imported.",
                error_kind="conflict",
                details=sqlite_conflicts,
            )

    committed: list[tuple[str, PermissionLevel, str]] = []
    for vn, vis, fid in rechecked_plan.to_add:
        gdrive_uri = canonical_gdrive_uri(fid)
        added_name = core.shares.add_share(
            gdrive_uri,
            permission_level=vis,
            virtual_name=vn,
            validate_path=False,
            allow_duplicate_virtual=True,
        )
        if added_name and draft_share_groups is not None:
            core.shares.add_share(
                gdrive_uri,
                permission_level=vis,
                virtual_name=vn,
                share_groups=draft_share_groups,
                validate_path=False,
                allow_duplicate_virtual=True,
            )
        if added_name:
            committed.append((added_name, vis, fid))

    if committed:
        config.write_configuration()

    return committed, verified_auth
