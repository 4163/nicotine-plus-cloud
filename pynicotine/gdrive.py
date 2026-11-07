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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

try:
    import google.auth.transport.requests
    from google.oauth2.service_account import Credentials as ServiceAccountCredentials
except ImportError:
    ServiceAccountCredentials = None


def get_gdrive_db_path() -> Path | None:
    """Finds existing Google Drive metadata database path."""
    try:
        from pynicotine.config import config
        cfg_db = Path(config.data_folder_path) / "gdrive_metadata.db"
        if cfg_db.exists():
            return cfg_db
    except Exception:
        pass

    for candidate in (
        Path("gdrive_metadata.db"),
        Path(__file__).resolve().parent.parent / "gdrive_metadata.db",
    ):
        if candidate.exists():
            return candidate

    return None


class GoogleDriveAuth:
    """Manages Google Drive authentication and token refresh."""

    __slots__ = ("key_path", "credentials", "access_token", "token_expiry", "_lock")

    def __init__(self, key_path: str | Path | None = None, token: str | None = None) -> None:
        self.access_token: str | None = token
        self.token_expiry: float = (time.time() + 86400 * 365) if token else 0.0
        self.credentials: Any = None
        self._lock = threading.Lock()

        # Check environment variable for token if none provided
        if not self.access_token:
            env_token = os.environ.get("GDRIVE_TOKEN")
            if env_token:
                self.access_token = env_token.strip()
                self.token_expiry = time.time() + 86400 * 365

        # Check key path candidates
        if key_path is None and not self.access_token:
            # 1. Explicitly configured path in transfers configuration
            try:
                from pynicotine.config import config
                cfg_path = config.sections.get("transfers", {}).get("gdrive_key_path")
                if cfg_path and Path(cfg_path).exists():
                    key_path = Path(cfg_path)
            except Exception:
                pass

        if key_path is None and not self.access_token:
            # 2. Standard Google Cloud environment variable
            env_cred = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            if env_cred and Path(env_cred).exists():
                key_path = Path(env_cred)

        if key_path is None and not self.access_token:
            # 3. Nicotine data directory credentials
            try:
                from pynicotine.config import config
                data_key = Path(config.data_folder_path) / "service_account.json"
                if data_key.exists():
                    key_path = data_key
            except Exception:
                pass

        if key_path is None and not self.access_token:
            # 4. Local repository credentials
            for candidate in (
                Path("service_account.json"),
                Path(__file__).resolve().parent.parent / "service_account.json",
            ):
                if candidate.exists():
                    key_path = candidate
                    break

        self.key_path = Path(key_path).resolve() if key_path else None

        if self.key_path and self.key_path.exists() and ServiceAccountCredentials:
            try:
                self.credentials = ServiceAccountCredentials.from_service_account_file(
                    str(self.key_path),
                    scopes=["https://www.googleapis.com/auth/drive.readonly"]
                )
            except Exception:
                self.credentials = None

    def get_email(self) -> str | None:
        """Returns the service account email if configured."""
        if self.credentials and hasattr(self.credentials, "service_account_email"):
            return self.credentials.service_account_email
        return None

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

    def list_shared_folders(self) -> list[dict[str, str]]:
        """Queries Google Drive for top-level folders shared with the account."""
        token = self.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        query = "mimeType = 'application/vnd.google-apps.folder' and trashed = false and sharedWithMe = true"
        params = {
            "q": query,
            "fields": "files(id,name)",
            "pageSize": 100,
            "orderBy": "name"
        }
        url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return [{"id": f["id"], "name": f["name"]} for f in data.get("files", [])]

    def get_folder_info(self, folder_id: str) -> dict[str, str] | None:
        """Retrieves folder details for a given folder identifier."""
        try:
            token = self.get_access_token()
            headers = {"Authorization": f"Bearer {token}"}
            url = f"https://www.googleapis.com/drive/v3/files/{folder_id}?fields=id,name,mimeType"
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                return {"id": data["id"], "name": data["name"]}
        except Exception:
            return None


_default_auth: GoogleDriveAuth | None = None
_default_auth_lock = threading.Lock()


def get_default_auth(key_path: str | Path | None = None) -> GoogleDriveAuth:
    """Returns a shared GoogleDriveAuth instance, reusing cached tokens."""
    global _default_auth
    with _default_auth_lock:
        if _default_auth is None:
            _default_auth = GoogleDriveAuth(key_path)
        elif key_path is not None:
            resolved = Path(key_path).resolve()
            if _default_auth.key_path != resolved:
                _default_auth = GoogleDriveAuth(resolved)
        return _default_auth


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
        self.auth = auth or get_default_auth(key_path)
        self.name = f"gdrive://{file_id}".encode("utf-8")
        self.position = 0
        self.closed = False
        self._error: Exception | None = None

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

        worker_stop = threading.Event()
        self._worker_stop = worker_stop
        self._worker_offset = offset
        self._worker_thread = threading.Thread(
            target=self._worker_loop,
            args=(offset, worker_stop),
            name=f"gdrive-stream-{self.file_id[:8]}",
            daemon=True,
        )
        self._worker_thread.start()

    def _stop_prefetch_worker(self) -> None:
        """Stops the active background prefetch worker without blocking."""
        if self._worker_thread and self._worker_thread.is_alive():
            self._worker_stop.set()
            with self._queue_lock:
                self._queue_cond.notify_all()
        self._worker_thread = None

    def _worker_loop(self, start_offset: int, stop_event: threading.Event) -> None:
        """Background loop streaming chunks over HTTP Range from Google Drive."""
        if start_offset >= self.file_size or stop_event.is_set():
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
            with urllib.request.urlopen(req, timeout=15.0) as resp:
                while not stop_event.is_set():
                    # Backpressure: pause reading from HTTP if buffer exceeds limit
                    with self._queue_lock:
                        while len(self._queue) >= self.MAX_BUFFER_CHUNKS and not stop_event.is_set():
                            self._queue_cond.wait(timeout=0.1)

                    if stop_event.is_set():
                        break

                    chunk = resp.read(self.CHUNK_SIZE)
                    if not chunk:
                        break

                    with self._queue_lock:
                        if stop_event.is_set():
                            break
                        self._queue.append(chunk)
                        self._queue_bytes += len(chunk)
                        self._queue_cond.notify()

        except Exception as err:
            if not stop_event.is_set():
                self._error = err
        finally:
            with self._queue_lock:
                self._queue_cond.notify_all()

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
                if self.position < self.file_size:
                    msg = (
                        f"Google Drive stream ended prematurely: {self._error}"
                        if self._error
                        else "Google Drive stream ended prematurely"
                    )
                    if self._error:
                        raise OSError(msg) from self._error
                    raise OSError(msg)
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
        self._error = None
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
                    mtime REAL,
                    root_folder_id TEXT
                )
            """)
            col_info = conn.execute("PRAGMA table_info(files)").fetchall()
            col_names = [c[1] for c in col_info]
            if "root_folder_id" not in col_names:
                conn.execute("ALTER TABLE files ADD COLUMN root_folder_id TEXT")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_root_folder_id ON files(root_folder_id)")
            conn.execute("""
                CREATE TABLE IF NOT EXISTS sync_state (
                    key TEXT PRIMARY KEY,
                    val TEXT NOT NULL
                )
            """)
            conn.execute("CREATE INDEX IF NOT EXISTS idx_folder_id ON files(folder_id)")
            idx_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type = ? AND name = ?",
                ("index", "idx_virtual_path")
            ).fetchone()
            if idx_row and "COLLATE NOCASE" not in (idx_row[0] or "").upper():
                conn.execute("DROP INDEX IF EXISTS idx_virtual_path")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_virtual_path ON files(virtual_path COLLATE NOCASE)")

    def _discover_folder_paths(
        self,
        root_folder_id: str,
        virtual_root_name: str,
        headers: dict[str, str]
    ) -> dict[str, str]:
        """Discovers folder hierarchy descending from root_folder_id."""
        folder_params = {
            "q": "trashed = false and mimeType = 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        folders: dict[str, tuple[str, str | None]] = {}
        page_token = None

        while True:
            if page_token:
                folder_params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(folder_params)}"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                break

            for f in data.get("files", []):
                fid = f["id"]
                name = f.get("name", "Untitled")
                parents = f.get("parents", [])
                pid = parents[0] if parents else None
                folders[fid] = (name, pid)

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        folder_paths: dict[str, str] = {root_folder_id: virtual_root_name}

        def resolve_path(fid: str) -> str | None:
            if fid in folder_paths:
                return folder_paths[fid]
            if fid not in folders:
                return None
            fname, fpid = folders[fid]
            if not fpid:
                return None
            parent_resolved = resolve_path(fpid)
            if parent_resolved:
                path = f"{parent_resolved}\\{fname}"
                folder_paths[fid] = path
                return path
            return None

        for fid in list(folders.keys()):
            resolve_path(fid)

        return folder_paths

    def _parse_file_row(
        self,
        item: dict[str, Any],
        folder_paths: dict[str, str],
        root_folder_id: str | None = None
    ) -> tuple[Any, ...] | None:
        """Constructs a database row tuple for an item if it belongs to folder_paths."""
        parents = item.get("parents", [])
        pid = parents[0] if parents else None
        if not pid or pid not in folder_paths:
            return None

        item_id = item["id"]
        item_name = item.get("name", "Untitled")
        parent_path = folder_paths[pid]
        virtual_path = f"{parent_path}\\{item_name}"
        size = int(item.get("size", 0)) if "size" in item else 0
        mime = item.get("mimeType", "")
        bitrate, vbr, samplerate, bitdepth, duration = self._infer_metadata(item_name, size)

        mtime_str = item.get("modifiedTime") or item.get("createdTime")
        try:
            mtime = datetime.fromisoformat(mtime_str.replace("Z", "+00:00")).timestamp() if mtime_str else time.time()
        except Exception:
            mtime = time.time()

        return (
            item_id,
            pid,
            virtual_path,
            item_name,
            size,
            mime,
            bitrate,
            vbr,
            samplerate,
            bitdepth,
            duration,
            mtime,
            root_folder_id
        )

    def detect_conflicts(self, root_folder_id: str, target_virtual_name: str) -> list[str]:
        """Checks for conflicting virtual paths between root_folder_id and existing indexed files."""
        token = self.auth.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        folder_paths = self._discover_folder_paths(root_folder_id, target_virtual_name, headers)

        file_params = {
            "q": "trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        page_token = None
        conflicts: list[str] = []

        with sqlite3.connect(str(self.db_path)) as conn:
            while True:
                if page_token:
                    file_params["pageToken"] = page_token
                url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
                req = urllib.request.Request(url, headers=headers)
                try:
                    with urllib.request.urlopen(req, timeout=15.0) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                except Exception:
                    break

                candidate_paths = []
                for item in data.get("files", []):
                    parents = item.get("parents", [])
                    pid = parents[0] if parents else None
                    if pid and pid in folder_paths:
                        item_name = item.get("name", "Untitled")
                        parent_path = folder_paths[pid]
                        vpath = f"{parent_path}\\{item_name}"
                        candidate_paths.append((vpath, item["id"]))

                if candidate_paths:
                    for vpath, item_id in candidate_paths:
                        row = conn.execute(
                            "SELECT virtual_path FROM files WHERE virtual_path = ? COLLATE NOCASE AND file_id != ? LIMIT 1",
                            (vpath, item_id)
                        ).fetchone()
                        if row:
                            conflicts.append(row[0])
                            if len(conflicts) >= 10:
                                return conflicts

                page_token = data.get("nextPageToken")
                if not page_token:
                    break

        return conflicts

    def remove_folder_index(self, root_folder_id: str) -> None:
        """Removes all indexed files and sync state for a specific root folder."""
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "DELETE FROM files WHERE root_folder_id = ? OR folder_id = ?",
                (root_folder_id, root_folder_id)
            )
            conn.execute("DELETE FROM sync_state WHERE key = ?", (f"last_sync_{root_folder_id}",))

    def index_folder(
        self,
        root_folder_id: str,
        virtual_root_name: str = "Cloud",
        progress_callback: Callable[[int, int], None] | None = None
    ) -> int:
        """Fast batch indexing of Google Drive folder hierarchy and audio metadata."""
        start_sync_time = datetime.now(timezone.utc)
        token = self.auth.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        # Step 1: Rapidly discover all folders
        folder_paths = self._discover_folder_paths(root_folder_id, virtual_root_name, headers)

        # Step 2: Paginate through all files across the drive
        file_params = {
            "q": "trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        page_token = None
        total_indexed = 0
        total_size = 0

        while True:
            if page_token:
                file_params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                time.sleep(1.0)
                continue

            batch_rows = []
            for item in data.get("files", []):
                row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                if row:
                    batch_rows.append(row)
                    total_size += row[4]

            if batch_rows:
                with sqlite3.connect(str(self.db_path)) as conn:
                    conn.executemany("""
                        INSERT OR REPLACE INTO files (
                            file_id, folder_id, virtual_path, name, size, mime_type,
                            bitrate, vbr, samplerate, bitdepth, duration, mtime, root_folder_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, batch_rows)
                total_indexed += len(batch_rows)

                if progress_callback:
                    try:
                        progress_callback(total_indexed, total_size)
                    except Exception:
                        pass

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        # Record initial sync timestamp
        iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)",
                (f"last_sync_{root_folder_id}", iso_now)
            )

        return total_indexed

    def sync_recent_changes(
        self,
        root_folder_id: str,
        virtual_root_name: str = "Cloud"
    ) -> int:
        """Incrementally syncs newly added, modified, or trashed files from Google Drive."""
        sync_key = f"last_sync_{root_folder_id}"

        with sqlite3.connect(str(self.db_path)) as conn:
            row = conn.execute("SELECT val FROM sync_state WHERE key = ?", (sync_key,)).fetchone()
            last_sync_iso = row[0] if row else None

        if not last_sync_iso:
            return self.index_folder(root_folder_id, virtual_root_name)

        start_sync_time = datetime.now(timezone.utc)

        token = self.auth.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        # Step 1: Discover all folders to capture any newly created subfolders
        folder_paths = self._discover_folder_paths(root_folder_id, virtual_root_name, headers)

        # Step 2: Query files modified or created since last sync
        file_params = {
            "q": (
                f"trashed = false and mimeType != 'application/vnd.google-apps.folder' and "
                f"(modifiedTime > '{last_sync_iso}' or createdTime > '{last_sync_iso}')"
            ),
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }

        page_token = None
        new_count = 0

        while True:
            if page_token:
                file_params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                break

            batch_rows = []
            for item in data.get("files", []):
                row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                if row:
                    batch_rows.append(row)

            if batch_rows:
                with sqlite3.connect(str(self.db_path)) as conn:
                    conn.executemany("""
                        INSERT OR REPLACE INTO files (
                            file_id, folder_id, virtual_path, name, size, mime_type,
                            bitrate, vbr, samplerate, bitdepth, duration, mtime, root_folder_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, batch_rows)
                new_count += len(batch_rows)

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        # Step 3: Remove recently trashed files
        trash_params = {
            "q": f"trashed = true and modifiedTime > '{last_sync_iso}'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        page_token = None
        trashed_ids = []
        while True:
            if page_token:
                trash_params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(trash_params)}"
            req = urllib.request.Request(url, headers=headers)
            try:
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
            except Exception:
                break

            for item in data.get("files", []):
                trashed_ids.append((item["id"],))

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        if trashed_ids:
            with sqlite3.connect(str(self.db_path)) as conn:
                conn.executemany("DELETE FROM files WHERE file_id = ?", trashed_ids)

        # Update last sync timestamp
        iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        with sqlite3.connect(str(self.db_path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)",
                (sync_key, iso_now)
            )

        return new_count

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
