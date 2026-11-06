#!/usr/bin/env python3
"""Test Google Drive Service Account access to shared folders."""

import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore")

from google.oauth2.service_account import Credentials
from googleapiclient.discovery import build

KEY_PATH = Path(__file__).resolve().parent.parent / "service_account.json"
SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]

if not KEY_PATH.exists():
    print(f"Key file not found at {KEY_PATH}", file=sys.stderr)
    sys.exit(1)

creds = Credentials.from_service_account_file(str(KEY_PATH), scopes=SCOPES)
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
    # Test listing files inside the first folder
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


def test_range_stream(service, token, file_id, file_name):
    import urllib.request
    print(f"\nTesting seekable HTTP Range streaming on '{file_name}'...")
    url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media&supportsAllDrives=true"
    req = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}", "Range": "bytes=1024-2047"}
    )
    with urllib.request.urlopen(req) as resp:
        chunk = resp.read()
        print(f"HTTP Status: {resp.status} (206 Partial Content expected)")
        print(f"Read {len(chunk)} bytes from offset 1024 to 2047 successfully!")

# Get access token
import google.auth.transport.requests
auth_req = google.auth.transport.requests.Request()
creds.refresh(auth_req)

# Find first real audio/media file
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
    test_range_stream(service, creds.token, sample_files[0]["id"], sample_files[0]["name"])
