#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify Nicotine+ Shares and Uploads integration with Google Drive URIs."""

from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from pynicotine.config import config
from pynicotine.gdrive import GoogleDriveIndexer, GoogleDriveStream, get_gdrive_db_path, open_gdrive_db
from pynicotine.shares import Shares
from pynicotine.uploads import Uploads
from tools.gdrive_test_config import get_test_setting, load_test_config, resolve_repo_path


def run_synthetic_verification() -> None:
    """Verify gdrive:// path resolution and upload readability using a temporary SQLite DB."""
    sample_share = "Cloud Test"
    sample_folder_id = "example-folder-id"
    sample_file_id = "example-file-id"
    sample_virtual = rf"{sample_share}\Album\01 - Sample Track.flac"

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        db_path = temp_path / "gdrive_metadata.db"
        GoogleDriveIndexer(db_path)

        with open_gdrive_db(db_path) as conn:
            conn.execute(
                """
                INSERT INTO files (
                    file_id, folder_id, virtual_path, name, size, mime_type,
                    bitrate, vbr, samplerate, bitdepth, duration, mtime, root_folder_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sample_file_id,
                    sample_folder_id,
                    sample_virtual,
                    "01 - Sample Track.flac",
                    1024 * 1024,
                    "audio/flac",
                    1411,
                    0,
                    44100,
                    16,
                    180,
                    0.0,
                    sample_folder_id,
                ),
            )

        orig_data_dir = config.data_folder_path
        orig_shared = list(config.sections["transfers"].get("shared", []))
        orig_buddy = list(config.sections["transfers"].get("buddyshared", []))
        orig_trusted = list(config.sections["transfers"].get("trustedshared", []))

        try:
            config.set_data_folder(str(temp_path))
            Shares.get_gdrive_file_id.cache_clear()
            shares = Shares()
            config.sections["transfers"]["shared"] = [(sample_share, f"gdrive://{sample_folder_id}")]
            config.sections["transfers"]["buddyshared"] = []
            config.sections["transfers"]["trustedshared"] = []

            file_id = shares.get_gdrive_file_id(sample_virtual)
            assert file_id == sample_file_id, f"Expected {sample_file_id}, got {file_id}"

            real_path = shares.virtual2real(sample_virtual)
            assert real_path == f"gdrive://{sample_file_id}", f"Expected gdrive://{sample_file_id}, got {real_path}"
            assert Uploads.is_file_readable(sample_virtual, real_path), (
                "Uploads.is_file_readable should return True for gdrive:// paths"
            )
            print("Synthetic virtual2real and Uploads.is_file_readable verification passed.")
        finally:
            Shares.get_gdrive_file_id.cache_clear()
            config.set_data_folder(orig_data_dir)
            config.sections["transfers"]["shared"] = orig_shared
            config.sections["transfers"]["buddyshared"] = orig_buddy
            config.sections["transfers"]["trustedshared"] = orig_trusted


def run_live_verification(
    folder_id: str,
    virtual_name: str,
    virtual_path: str | None,
    db_path: Path | None,
    key_path: Path | None,
) -> None:
    """Verify virtual2real mapping and live GoogleDriveStream reads against indexed Drive data."""
    if db_path:
        config.set_data_folder(str(db_path.parent))

    Shares.get_gdrive_file_id.cache_clear()
    shares = Shares()

    resolved_db = db_path if db_path else get_gdrive_db_path()
    if not resolved_db or not resolved_db.exists():
        raise FileNotFoundError("gdrive_metadata.db not found. Run tools/test_index_archive.py first.")

    with open_gdrive_db(resolved_db) as conn:
        if virtual_path:
            row = conn.execute(
                "SELECT file_id, virtual_path, size FROM files WHERE virtual_path = ? COLLATE NOCASE",
                (virtual_path,),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT file_id, virtual_path, size FROM files "
                "WHERE (virtual_path = ? OR virtual_path LIKE ? || '\\%') AND size > 0 LIMIT 1",
                (virtual_name, virtual_name),
            ).fetchone()

    if not row:
        raise LookupError("No matching indexed file found in gdrive_metadata.db.")

    expected_file_id, target_virtual, file_size = row
    config.sections["transfers"]["shared"] = [(virtual_name, f"gdrive://{folder_id}")]
    config.sections["transfers"]["buddyshared"] = []
    config.sections["transfers"]["trustedshared"] = []

    file_id = shares.get_gdrive_file_id(target_virtual)
    assert file_id == expected_file_id, f"Expected {expected_file_id}, got {file_id}"

    real_path = shares.virtual2real(target_virtual)
    assert real_path == f"gdrive://{file_id}", f"Expected gdrive://{file_id}, got {real_path}"
    assert Uploads.is_file_readable(target_virtual, real_path), (
        "Uploads.is_file_readable should return True for gdrive:// paths"
    )

    read_bytes = min(max(int(file_size), 1), 64 * 1024)
    with GoogleDriveStream(file_id=file_id, file_size=int(file_size), key_path=key_path) as stream:
        chunk = stream.read(read_bytes)
        print(f"Live stream verification read {len(chunk)} bytes from {real_path}.")


def main() -> int:
    cfg = load_test_config()
    parser = argparse.ArgumentParser(description="Verify Nicotine+ Shares and Drive stream integration.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Run live GoogleDriveStream reads using an indexed gdrive_metadata.db.",
    )
    parser.add_argument("--folder-id", default=None, help="Google Drive folder ID for live mode.")
    parser.add_argument("--virtual-name", default=None, help="Virtual share root name (default: 'Cloud Test').")
    parser.add_argument("--virtual-path", default=None, help="Optional virtual path to resolve in live mode.")
    parser.add_argument("--db-path", default=None, help="Optional path to gdrive_metadata.db.")
    parser.add_argument("--key-path", default=None, help="Optional path to service account JSON key.")
    args = parser.parse_args()

    run_synthetic_verification()

    folder_id = get_test_setting(args.folder_id, "GDRIVE_TEST_FOLDER_ID", cfg, "folder_id")
    virtual_name = get_test_setting(args.virtual_name, "GDRIVE_TEST_SHARE_NAME", cfg, "virtual_name", "Cloud Test")
    virtual_path = get_test_setting(args.virtual_path, "GDRIVE_TEST_VIRTUAL_PATH", cfg, "virtual_path") or None
    db_path = resolve_repo_path(get_test_setting(args.db_path, None, cfg, "db_path"))
    key_path = resolve_repo_path(get_test_setting(args.key_path, None, cfg, "key_path"))

    should_run_live = args.live or (bool(folder_id) and ((db_path and db_path.exists()) or bool(get_gdrive_db_path())))

    if should_run_live:
        if not folder_id:
            print(
                "Error: --live mode requires --folder-id, GDRIVE_TEST_FOLDER_ID, or tools/tests.json.",
                file=sys.stderr,
            )
            return 1
        run_live_verification(
            folder_id=folder_id,
            virtual_name=virtual_name,
            virtual_path=virtual_path,
            db_path=db_path,
            key_path=key_path,
        )

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
