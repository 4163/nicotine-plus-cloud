#!/usr/bin/env python3
"""Benchmark GoogleDriveStream reading throughput and seek behavior."""

import sys
import time
import warnings
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

from pynicotine.gdrive import GoogleDriveAuth, GoogleDriveStream, GoogleDriveIndexer

KEY_PATH = Path(__file__).resolve().parent.parent / "service_account.json"
auth = GoogleDriveAuth(KEY_PATH)

print("Fetching an audio file from Google Drive to benchmark...")
token = auth.get_access_token()

import urllib.request
import json

req = urllib.request.Request(
    "https://www.googleapis.com/drive/v3/files?q=name+contains+'.flac'+and+trashed=false&pageSize=5&fields=files(id,name,size)&supportsAllDrives=true&includeItemsFromAllDrives=true",
    headers={"Authorization": f"Bearer {token}"}
)
with urllib.request.urlopen(req) as resp:
    files = json.loads(resp.read().decode("utf-8")).get("files", [])

if not files:
    print("No files found to benchmark.")
    sys.exit(1)

target = files[0]
file_id = target["id"]
file_name = target["name"]
file_size = int(target["size"])

print(f"Target: {file_name} ({file_size / (1024**2):.2f} MB)")
print("Opening GoogleDriveStream with asynchronous prefetch...")

stream = GoogleDriveStream(file_id, file_size, auth=auth)

# Give prefetch worker a split second to fill initial buffer
time.sleep(0.3)

chunk_size = 64 * 1024  # Standard Nicotine+ 64 KB upload chunk
total_read = 0
start_time = time.monotonic()

# Read first 5 MB (or entire file if smaller)
limit = min(file_size, 5 * 1024 * 1024)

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
print(f"Read {total_read / (1024**2):.2f} MB in {len(read_times)} chunks. Avg chunk read time: {avg_read_ms:.3f} ms (Max: {max_read_ms:.3f} ms)")

elapsed = time.monotonic() - start_time
speed_mb = (total_read / (1024**2)) / elapsed if elapsed > 0 else 0
print(f"Read {total_read / (1024**2):.2f} MB in {elapsed:.3f}s -> Throughput: {speed_mb:.2f} MB/s ({speed_mb * 8:.2f} Mbps)")

# Test seek backwards and read
print("\nTesting seek(0) and reading from byte 0...")
seek_start = time.monotonic()
stream.seek(0)
data = stream.read(128 * 1024)
seek_elapsed = time.monotonic() - seek_start
print(f"Seek and read 128 KB completed in {seek_elapsed * 1000:.2f} ms")

stream.close()
print("Stream closed successfully.")
