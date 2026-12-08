#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Index a Google Drive folder into a local SQLite metadata database."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from pynicotine.gdrive import GoogleDriveAuth, GoogleDriveIndexer, open_gdrive_db
from tools.gdrive_test_config import get_test_setting, load_test_config, resolve_repo_path


def main() -> int:
    cfg = load_test_config()
    parser = argparse.ArgumentParser(description="Index a Google Drive folder into SQLite.")
    parser.add_argument(
        "--folder-id",
        default=None,
        help="Google Drive folder ID to index (or set GDRIVE_TEST_FOLDER_ID or tests.json).",
    )
    parser.add_argument(
        "--virtual-name",
        default=None,
        help="Virtual share root name in SQLite (default: 'Cloud Test').",
    )
    parser.add_argument("--key-path", default=None, help="Optional path to service account JSON key.")
    parser.add_argument("--db-path", default=None, help="Path to output SQLite metadata database.")
    args = parser.parse_args()

    folder_id = get_test_setting(args.folder_id, "GDRIVE_TEST_FOLDER_ID", cfg, "folder_id")
    virtual_name = get_test_setting(args.virtual_name, "GDRIVE_TEST_SHARE_NAME", cfg, "virtual_name", "Cloud Test")
    key_path = resolve_repo_path(get_test_setting(args.key_path, None, cfg, "key_path"))
    db_path = resolve_repo_path(get_test_setting(args.db_path, None, cfg, "db_path", "gdrive_metadata.db"))
    assert db_path is not None

    if not folder_id:
        print(
            "Error: specify --folder-id, set GDRIVE_TEST_FOLDER_ID, "
            "or copy tools/tests.json.template to tools/tests.json.",
            file=sys.stderr,
        )
        return 1

    print(f"Connecting to Google Drive and initializing indexer at {db_path.name}...")
    auth = GoogleDriveAuth(key_path)
    indexer = GoogleDriveIndexer(db_path, auth=auth)

    print(f"Starting index of folder '{folder_id}' (virtual root: '{virtual_name}')...")
    t0 = time.monotonic()
    count = indexer.index_folder(folder_id, virtual_root_name=virtual_name)
    elapsed = time.monotonic() - t0

    print(f"Indexing completed in {elapsed:.2f}s. Total files recorded: {count}")

    with open_gdrive_db(db_path) as conn:
        row = conn.execute("SELECT count(*), coalesce(sum(size), 0) FROM files").fetchone()
        print(f"Database summary: {row[0]} files, {row[1] / (1024**3):.2f} GB total")

        print("\nSample indexed files:")
        for r in conn.execute("SELECT name, size, bitrate, duration, virtual_path FROM files LIMIT 5").fetchall():
            print(f" - {r[0]} ({r[1] / (1024**2):.2f} MB, {r[2]} kbps, {r[3]}s)")
            print(f"   Virtual: {r[4]}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
