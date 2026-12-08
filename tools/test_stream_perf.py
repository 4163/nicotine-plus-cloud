#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Benchmark GoogleDriveStream reading throughput and seek behavior."""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from pynicotine.gdrive import GoogleDriveAuth, GoogleDriveStream
from tools.gdrive_test_config import get_test_setting, load_test_config, resolve_repo_path


def resolve_target(auth: GoogleDriveAuth, file_id: str | None, query_ext: str) -> tuple[str, str, int]:
    """Fetches metadata for a specified file ID or searches for a sample file."""
    token = auth.get_access_token()
    headers = {"Authorization": f"Bearer {token}"}

    if file_id:
        url = f"https://www.googleapis.com/drive/v3/files/{file_id}?fields=id,name,size&supportsAllDrives=true"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            target = json.loads(resp.read().decode("utf-8"))
        return target["id"], target["name"], int(target.get("size", 0))

    params = {
        "q": f"name contains '{query_ext}' and trashed = false",
        "pageSize": "5",
        "fields": "files(id,name,size)",
        "supportsAllDrives": "true",
        "includeItemsFromAllDrives": "true",
    }
    url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=15.0) as resp:
        files = json.loads(resp.read().decode("utf-8")).get("files", [])

    if not files:
        raise LookupError(f"No matching '{query_ext}' files found in Google Drive.")

    target = files[0]
    return target["id"], target["name"], int(target.get("size", 0))


def main() -> int:
    cfg = load_test_config()
    parser = argparse.ArgumentParser(description="Benchmark GoogleDriveStream throughput and seek latency.")
    parser.add_argument("--key-path", default=None, help="Optional path to service account JSON key.")
    parser.add_argument("--file-id", default=None, help="Optional Google Drive file ID to benchmark.")
    parser.add_argument("--ext", default=None, help="File extension filter when searching Drive (default: .flac).")
    args = parser.parse_args()

    key_path = resolve_repo_path(get_test_setting(args.key_path, None, cfg, "key_path"))
    file_id_cfg = get_test_setting(args.file_id, None, cfg, "perf_file_id") or None
    query_ext = get_test_setting(args.ext, None, cfg, "perf_ext", ".flac")

    auth = GoogleDriveAuth(key_path)
    print("Fetching a target file from Google Drive to benchmark...")
    try:
        file_id, file_name, file_size = resolve_target(auth, file_id_cfg, query_ext)
    except LookupError as err:
        print(str(err))
        return 1

    print(f"Target: {file_name} ({file_size / (1024**2):.2f} MB)")
    print("Opening GoogleDriveStream with asynchronous prefetch...")

    chunk_size = 64 * 1024  # Standard Nicotine+ 64 KB upload chunk
    limit = min(file_size, 5 * 1024 * 1024)

    with GoogleDriveStream(file_id, file_size, auth=auth) as stream:
        time.sleep(0.3)

        total_read = 0
        start_time = time.monotonic()
        read_times = []

        while total_read < limit:
            t0 = time.monotonic()
            data = stream.read(chunk_size)
            dt = time.monotonic() - t0
            read_times.append(dt)
            if not data:
                break
            total_read += len(data)

        avg_read_ms = (sum(read_times) / len(read_times)) * 1000 if read_times else 0
        max_read_ms = max(read_times) * 1000 if read_times else 0
        print(
            f"Read {total_read / (1024**2):.2f} MB in {len(read_times)} chunks. "
            f"Avg chunk read time: {avg_read_ms:.3f} ms (Max: {max_read_ms:.3f} ms)"
        )

        elapsed = time.monotonic() - start_time
        speed_mb = (total_read / (1024**2)) / elapsed if elapsed > 0 else 0
        print(
            f"Read {total_read / (1024**2):.2f} MB in {elapsed:.3f}s -> "
            f"Throughput: {speed_mb:.2f} MB/s ({speed_mb * 8:.2f} Mbps)"
        )

        print("\nTesting seek(0) and reading from byte 0...")
        seek_start = time.monotonic()
        stream.seek(0)
        stream.read(128 * 1024)
        seek_elapsed = time.monotonic() - seek_start
        print(f"Seek and read 128 KB completed in {seek_elapsed * 1000:.2f} ms")

    print("Stream closed successfully.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
