#!/usr/bin/env python3
"""Test Nicotine+ Shares and Scanner integration with Google Drive."""

import sys
import warnings
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT_DIR))

warnings.filterwarnings("ignore")

from pynicotine.shares import Shares
from pynicotine.config import config

print("Initializing Shares instance...")
shares = Shares()

print("Testing virtual2real mapping for an indexed file...")
virtual_sample = r"Cloud Test\Album\Sample Track.flac"
file_id = shares.get_gdrive_file_id(virtual_sample)
print(f"File ID lookup for '{virtual_sample}': {file_id}")
assert file_id is not None, "File ID should not be None"

# Configure share in config
config.sections["transfers"]["shared"] = [("Cloud Test", "gdrive://YOUR_GOOGLE_DRIVE_FOLDER_ID")]
config.sections["transfers"]["buddyshared"] = []
config.sections["transfers"]["trustedshared"] = []

real_path = shares.virtual2real(virtual_sample)
print(f"virtual2real result: {real_path}")

assert real_path == f"gdrive://{file_id}", f"Expected gdrive://{file_id}, got {real_path}"
print("virtual2real verification passed successfully!")

from pynicotine.uploads import Uploads
assert Uploads.is_file_readable(virtual_sample, real_path), "Uploads.is_file_readable should return True for gdrive:// paths"
print("Uploads.is_file_readable verification passed successfully!")

print("\nTesting GoogleDriveStream instantiation as performed in uploads.py...")
from pynicotine.gdrive import GoogleDriveStream
stream = GoogleDriveStream(file_id=file_id, file_size=1024 * 1024)
chunk = stream.read(64 * 1024)
print(f"Successfully read {len(chunk)} bytes from {real_path} via GoogleDriveStream!")
stream.close()
print("All shares and upload streaming components verified successfully!")
