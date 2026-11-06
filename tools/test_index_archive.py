#!/usr/bin/env python3
"""Test Google Drive folder indexing into SQLite metadata database."""

import sys
import time
import warnings
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

warnings.filterwarnings("ignore")

from pynicotine.gdrive import GoogleDriveAuth, GoogleDriveIndexer

KEY_PATH = ROOT_DIR / "service_account.json"
DB_PATH = ROOT_DIR / "gdrive_metadata.db"
ARCHIVE_ID = "YOUR_GOOGLE_DRIVE_FOLDER_ID"  # Cloud Test

print(f"Connecting to Google Drive and initializing indexer at {DB_PATH.name}...")
auth = GoogleDriveAuth(KEY_PATH)
indexer = GoogleDriveIndexer(DB_PATH, auth=auth)

print(f"Starting index of folder '{ARCHIVE_ID}' (virtual root: 'Cloud Test')...")
t0 = time.monotonic()
count = indexer.index_folder(ARCHIVE_ID, virtual_root_name="Cloud Test")
elapsed = time.monotonic() - t0

print(f"Indexing completed in {elapsed:.2f}s! Total files recorded: {count}")

# Query SQLite summary
import sqlite3
with sqlite3.connect(str(DB_PATH)) as conn:
    row = conn.execute("SELECT count(*), sum(size) FROM files").fetchone()
    print(f"Database summary: {row[0]} files, {row[1] / (1024**3):.2f} GB total")

    print("\nSample indexed files:")
    for r in conn.execute("SELECT name, size, bitrate, duration, virtual_path FROM files LIMIT 5").fetchall():
        print(f" - {r[0]} ({r[1] / (1024**2):.2f} MB, {r[2]} kbps, {r[3]}s)")
        print(f"   Virtual: {r[4]}")
