# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Google Drive client, seekable stream adapter, and metadata indexer.

Provides fast, seekable HTTP Range streaming for peer uploads without
local disk storage, and SQLite-backed metadata caching for remote shares.
"""

from __future__ import annotations

import collections
import json
import os
import queue
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Iterator

try:
    import google.auth.transport.requests
    from google.oauth2.service_account import Credentials as ServiceAccountCredentials
except ImportError:
    ServiceAccountCredentials = None


class GoogleDriveAuth:
    """Manages Google Drive authentication and token refresh."""

    __slots__ = ("key_path", "credentials", "access_token", "token_expiry", "_lock")

    def __init__(self, key_path: str | Path | None = None) -> None:
        if key_path is None:
            # Default lookup paths
            candidates = [
                Path("service_account.json"),
                Path.home() / ".config" / "nicotine" / "service_account.json",
                Path(__file__).resolve().parent.parent / "service_account.json",
            ]
            for c in candidates:
                if c.exists():
                    key_path = c
                    break

        self.key_path = Path(key_path) if key_path else None
        self.credentials: Any = None
        self.access_token: str | None = None
        self.token_expiry: float = 0.0
        self._lock = threading.Lock()

        if self.key_path and self.key_path.exists() and ServiceAccountCredentials:
            self.credentials = ServiceAccountCredentials.from_service_account_file(
                str(self.key_path),
                scopes=["https://www.googleapis.com/auth/drive.readonly"]
            )

    def get_access_token(self) -> str:
        """Returns a valid access token, refreshing if necessary."""
        with self._lock:
            now = time.time()
            if self.access_token and now < (self.token_expiry - 60):
                return self.access_token

            if not self.credentials:
                raise RuntimeError("Google Drive credentials not configured or key file missing.")

            request = google.auth.transport.requests.Request()
            self.credentials.refresh(request)
            self.access_token = self.credentials.token
            self.token_expiry = self.credentials.expiry.timestamp() if self.credentials.expiry else (now + 3600)
            return self.access_token


class GoogleDriveStream:
    """Seekable, buffered binary stream for Google Drive files.

    Implements a file-like interface (read, seek, tell, close) expected by
    Nicotine+ upload workers. Uses a background prefetch worker to stream
    chunks ahead into memory so Soulseek leechers experience wire-speed
    transfers without blocking the network loop.
    """

    CHUNK_SIZE = 256 * 1024  # 256 KB read chunks from HTTP stream
    MAX_BUFFER_CHUNKS = 16   # 4 MB prefetch buffer in RAM

    def __init__(
        self,
        file_id: str,
        file_size: int,
        auth: GoogleDriveAuth | None = None,
        key_path: str | Path | None = None,
    ) -> None:
        self.file_id = file_id
        self.file_size = file_size
        self.auth = auth or GoogleDriveAuth(key_path)
        self.position = 0
        self.closed = False

        # Internal prefetch buffer
        self._queue: collections.deque[bytes] = collections.deque()
        self._queue_bytes = 0
        self._queue_lock = threading.Lock()
        self._queue_cond = threading.Condition(self._queue_lock)

        # Worker thread controls
        self._worker_thread: threading.Thread | None = None
        self._worker_stop = threading.Event()
        self._worker_offset = 0

        self._start_prefetch_worker(0)

    def _start_prefetch_worker(self, offset: int) -> None:
        """Starts or restarts the background HTTP streaming worker at offset."""
        self._stop_prefetch_worker()

        with self._queue_lock:
            self._queue.clear()
            self._queue_bytes = 0

        self._worker_stop.clear()
        self._worker_offset = offset
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            args=(offset,),
            name=f"gdrive-stream-{self.file_id[:8]}",
            daemon=True,
        )
        self._worker_thread.start()

    def _stop_prefetch_worker(self) -> None:
        """Stops the active background prefetch worker."""
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_stop.set()
            with self._queue_lock:
                self._queue_cond.notify_all()
            self._worker_thread.join(timeout=2.0)
        self._worker_thread = None

    def _worker_loop(self, start_offset: int) -> None:
        """Background loop streaming chunks over HTTP Range from Google Drive."""
        if start_offset >= self.file_size or self._worker_stop.is_set():
            return

        token = self.auth.get_access_token()
        url = (
            f"https://www.googleapis.com/drive/v3/files/{self.file_id}"
            f"?alt=media&supportsAllDrives=true"
        )
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {token}",
                "Range": f"bytes={start_offset}-",
            },
        )

        try:
            with urllib.request.urlopen(req) as resp:
                while not self._worker_stop.is_set():
                    # Backpressure: pause reading from HTTP if buffer exceeds limit
                    with self._queue_lock:
                        while len(self._queue) >= self.MAX_BUFFER_CHUNKS and not self._worker_stop.is_set():
                            self._queue_cond.wait(timeout=0.1)

                    if self._worker_stop.is_set():
                        break

                    chunk = resp.read(self.CHUNK_SIZE)
                    if not chunk:
                        break

                    with self._queue_lock:
                        self._queue.append(chunk)
                        self._queue_bytes += len(chunk)
                        self._queue_cond.notify()

        except Exception as err:
            # Transfer ended or stream interrupted
            pass

    def read(self, size: int = -1) -> bytes:
        """Reads up to size bytes from the seekable stream."""
        if self.closed:
            raise ValueError("I/O operation on closed GoogleDriveStream")

        if self.position >= self.file_size:
            return b""

        if size < 0:
            bytes_to_read = self.file_size - self.position
        else:
            bytes_to_read = min(size, self.file_size - self.position)

        if bytes_to_read == 0:
            return b""

        result = bytearray()
        remaining = bytes_to_read

        while remaining > 0 and not self.closed:
            chunk_to_take = b""

            with self._queue_lock:
                while not self._queue and not self.closed and not self._worker_stop.is_set():
                    # Wait for worker to push bytes into queue
                    if not self._worker_thread or not self._worker_thread.is_alive():
                        break
                    self._queue_cond.wait(timeout=0.2)

                if self._queue:
                    first = self._queue.popleft()
                    if len(first) <= remaining:
                        chunk_to_take = first
                        self._queue_bytes -= len(first)
                    else:
                        # Split chunk
                        chunk_to_take = first[:remaining]
                        leftover = first[remaining:]
                        self._queue.appendleft(leftover)
                        self._queue_bytes -= len(chunk_to_take)

                    self._queue_cond.notify_all()

            if not chunk_to_take:
                # No more data available from worker
                break

            result.extend(chunk_to_take)
            remaining -= len(chunk_to_take)
            self.position += len(chunk_to_take)

        return bytes(result)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """Moves stream position. Restarts prefetch worker if non-sequential."""
        if self.closed:
            raise ValueError("I/O operation on closed GoogleDriveStream")

        if whence == os.SEEK_SET:
            target = offset
        elif whence == os.SEEK_CUR:
            target = self.position + offset
        elif whence == os.SEEK_END:
            target = self.file_size + offset
        else:
            raise ValueError(f"Invalid whence argument: {whence}")

        target = max(0, min(target, self.file_size))

        if target == self.position:
            return self.position

        # Re-position stream
        self.position = target
        self._start_prefetch_worker(target)
        return self.position

    def tell(self) -> int:
        """Returns current stream offset."""
        return self.position

    def close(self) -> None:
        """Closes the stream and terminates the prefetch worker."""
        if not self.closed:
            self.closed = True
            self._stop_prefetch_worker()

    def __enter__(self) -> GoogleDriveStream:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()


class GoogleDriveIndexer:
    """Recursively scans Google Drive folders and maintains SQLite cache."""

    def __init__(self, db_path: str | Path, auth: GoogleDriveAuth | None = None) -> None:
        self.db_path = Path(db_path)
        self.auth = auth or GoogleDriveAuth()
        self._init_db()

    def _init_db(self) -> None:
        """Creates the metadata tables and indices if not present."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS files (
                    file_id TEXT PRIMARY KEY,
                    folder_id TEXT NOT NULL,
                    virtual_path TEXT NOT NULL,
                    name TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mime_type TEXT,
                    bitrate INTEGER,
                    vbr INTEGER,
                    samplerate INTEGER,
                    bitdepth INTEGER,
                    duration INTEGER,
                    mtime REAL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_folder_id ON files(folder_id)")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_virtual_path ON files(virtual_path)")

    def index_folder(self, root_folder_id: str, virtual_root_name: str = "Cloud") -> int:
        """Recursively lists all files in root_folder_id and indexes them."""
        token = self.auth.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        # BFS folder traversal
        folders_to_visit: list[tuple[str, str]] = [(root_folder_id, virtual_root_name)]
        total_indexed = 0

        while folders_to_visit:
            current_id, current_virtual = folders_to_visit.pop(0)

            # Query files and subfolders in this folder
            page_token = None
            try:
                while True:
                    params = {
                        "q": f"'{current_id}' in parents and trashed = false",
                        "pageSize": "1000",
                        "fields": "nextPageToken,files(id,name,size,mimeType,modifiedTime)",
                        "supportsAllDrives": "true",
                        "includeItemsFromAllDrives": "true",
                    }
                    if page_token:
                        params["pageToken"] = page_token

                    url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
                    req = urllib.request.Request(url, headers=headers)

                    data = None
                    for attempt in range(5):
                        try:
                            with urllib.request.urlopen(req) as resp:
                                data = json.loads(resp.read().decode("utf-8"))
                                break
                        except urllib.error.HTTPError as err:
                            if err.code in (429, 500, 502, 503, 504) and attempt < 4:
                                time.sleep(1.5 * (2 ** attempt))
                                continue
                            raise

                    if data is None:
                        break

                    files = data.get("files", [])
                    subfolders: list[tuple[str, str]] = []
                    file_rows: list[tuple] = []

                    for item in files:
                        item_id = item["id"]
                        item_name = item.get("name", "Untitled")
                        mime = item.get("mimeType", "")

                        if mime == "application/vnd.google-apps.folder":
                            sub_virtual = f"{current_virtual}\\{item_name}"
                            subfolders.append((item_id, sub_virtual))
                        else:
                            size = int(item.get("size", 0)) if "size" in item else 0
                            virtual_path = f"{current_virtual}\\{item_name}"

                            # Fast default quality inference based on extension
                            bitrate, vbr, samplerate, bitdepth, duration = self._infer_metadata(item_name, size)

                            file_rows.append((
                                item_id,
                                current_id,
                                virtual_path,
                                item_name,
                                size,
                                mime,
                                bitrate,
                                vbr,
                                samplerate,
                                bitdepth,
                                duration,
                                time.time()
                            ))

                    if file_rows:
                        with sqlite3.connect(str(self.db_path)) as conn:
                            conn.executemany("""
                                INSERT OR REPLACE INTO files (
                                    file_id, folder_id, virtual_path, name, size, mime_type,
                                    bitrate, vbr, samplerate, bitdepth, duration, mtime
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """, file_rows)
                        total_indexed += len(file_rows)

                    folders_to_visit.extend(subfolders)
                    page_token = data.get("nextPageToken")
                    if not page_token:
                        break

            except Exception as err:
                print(f"Warning: could not index folder {current_id} ({current_virtual}): {err}", file=sys.stderr)
                continue

        return total_indexed

    @staticmethod
    def _infer_metadata(name: str, size: int) -> tuple[int | None, int, int | None, int | None, int | None]:
        """Provides instant standard audio metadata based on file extension."""
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext == "mp3":
            bitrate = 320
            vbr = 0
            samplerate = 44100
            bitdepth = None
            duration = int(size / (320 * 1000 / 8)) if size > 0 else 180
            return (bitrate, vbr, samplerate, bitdepth, duration)
        elif ext in {"flac", "wav"}:
            bitrate = 1411
            vbr = 0
            samplerate = 44100
            bitdepth = 16
            duration = int(size / (1411 * 1000 / 8)) if size > 0 else 240
            return (bitrate, vbr, samplerate, bitdepth, duration)
        elif ext in {"ogg", "m4a", "aac"}:
            bitrate = 256
            vbr = 1
            samplerate = 44100
            bitdepth = None
            duration = int(size / (256 * 1000 / 8)) if size > 0 else 200
            return (bitrate, vbr, samplerate, bitdepth, duration)
        return (None, 0, None, None, None)
