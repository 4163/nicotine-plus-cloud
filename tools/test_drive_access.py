#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Test Google Drive Service Account access to shared folders."""

from __future__ import annotations

import argparse
import sys
import urllib.request
from pathlib import Path

import google.auth.transport.requests
from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from pynicotine.gdrive import _find_local_credential_key
from tools.gdrive_test_config import get_test_setting, load_test_config, resolve_repo_path

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]


def test_range_stream(token: str, file_id: str, file_name: str) -> None:
    print(f"\nTesting seekable HTTP Range streaming on '{file_name}'...")
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Range": "bytes=1024-2047"},
    )
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        chunk = resp.read()
        print(f"HTTP Status: {resp.status} (206 Partial Content expected)")
        print(f"Read {len(chunk)} bytes from offset 1024 to 2047 successfully.")


def main() -> int:
    cfg = load_test_config()
    parser = argparse.ArgumentParser(description="Verify Google Drive service account folder and Range access.")
    parser.add_argument(
        "--key-path",
        default=None,
        help="Path to service account JSON key (default: credentials/ or tests.json).",
    )
    args = parser.parse_args()

    configured_key = resolve_repo_path(get_test_setting(args.key_path, None, cfg, "key_path"))
    key_path = configured_key if (configured_key and configured_key.exists()) else _find_local_credential_key()

    if not key_path or not key_path.exists():
        print("No service account JSON key found in --key-path, tools/tests.json, or credentials/.", file=sys.stderr)
        return 1

    creds = Credentials.from_service_account_file(str(key_path), scopes=SCOPES)
    service = build("drive", "v3", credentials=creds)

    print("Querying shared folders in Google Drive...")
    results = (
        service.files()
        .list(
            q="mimeType = 'application/vnd.google-apps.folder' and trashed = false",
            fields="files(id, name, owners)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
    )

    folders = results.get("files", [])
    print(f"Total accessible folders found: {len(folders)}")
    for folder in folders:
        print(f" - Folder: {folder.get('name')} | ID: {folder.get('id')}")

    if folders:
        target_id = folders[0]["id"]
        target_name = folders[0]["name"]
        print(f"\nQuerying top files inside '{target_name}' [{target_id}]...")
        file_results = (
            service.files()
            .list(
                q=f"'{target_id}' in parents and trashed = false",
                pageSize=10,
                fields="files(id, name, size, mimeType)",
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            )
            .execute()
        )
        items = file_results.get("files", [])
        print(f"Visible items inside folder: {len(items)}")
        for item in items:
            size_mb = f"{int(item.get('size', 0)) / (1024**2):.2f} MB" if "size" in item else "DIR"
            print(f"   * {item.get('name')} ({size_mb}) [{item.get('id')}]")

    auth_req = google.auth.transport.requests.Request()
    creds.refresh(auth_req)

    sample_files = (
        service.files()
        .list(
            q="mimeType != 'application/vnd.google-apps.folder' and trashed = false",
            pageSize=1,
            fields="files(id, name, size)",
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        )
        .execute()
        .get("files", [])
    )

    if sample_files:
        test_range_stream(creds.token, sample_files[0]["id"], sample_files[0]["name"])

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
