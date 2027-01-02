# SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
# SPDX-License-Identifier: GPL-3.0-or-later

"""Google Drive client, seekable stream adapter, and metadata indexer.

Provides fast, seekable HTTP Range streaming for peer uploads without
local disk storage, and SQLite-backed metadata caching for remote shares.
"""

from __future__ import annotations

import collections
import contextlib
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
    import requests
except ImportError:
    requests = None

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


def is_gdrive_path(folder_path: str) -> bool:
    """Returns True if folder_path uses a Google Drive virtual URI scheme."""
    return isinstance(folder_path, str) and folder_path.startswith("gdrive:")


def extract_gdrive_folder_id(folder_path: str) -> str:
    """Extracts the Google Drive folder ID from a gdrive:// virtual path."""
    return folder_path.replace("gdrive://", "").replace("gdrive:\\", "").replace("gdrive:", "").strip("/\\")


def canonical_gdrive_uri(folder_path_or_id: str) -> str:
    """Returns the canonical gdrive://<folder_id> URI for a Drive path or raw ID."""
    folder_id = extract_gdrive_folder_id(folder_path_or_id)
    return f"gdrive://{folder_id}" if folder_id else folder_path_or_id


def _find_local_credential_key() -> Path | None:
    """Finds a local credential JSON file in credentials/ or repository root."""
    repo_root = Path(__file__).resolve().parent.parent
    search_bases = dict.fromkeys((Path.cwd().resolve(), repo_root))

    for base in search_bases:
        cred_dir = base / "credentials"
        if cred_dir.is_dir():
            preferred = cred_dir / "service_account.json"
            if preferred.is_file():
                return preferred
            for json_file in sorted(cred_dir.glob("*.json")):
                if json_file.is_file():
                    return json_file

    for base in search_bases:
        legacy_key = base / "service_account.json"
        if legacy_key.is_file():
            return legacy_key

    return None


@contextlib.contextmanager
def open_gdrive_db(db_path: str | Path) -> Iterator[sqlite3.Connection]:
    """Opens a Google Drive SQLite connection with transaction handling and deterministic close."""
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn, conn:
        yield conn


def _stat_file_signature(path: Path) -> tuple[bool, int, int]:
    """Returns (exists, size, mtime_ns) for consistent snapshot checks."""
    try:
        st = path.stat()
        return (True, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return (False, 0, 0)


@contextlib.contextmanager
def open_gdrive_db_readonly(db_path: str | Path, *, max_attempts: int = 5) -> Iterator[sqlite3.Connection]:
    """Opens an existing Google Drive SQLite database without mutating its directory.

    When no active -wal data exists, opens directly with mode=ro&immutable=1 so SQLite
    never creates -shm or -wal sidecar files. When committed -wal frames are present,
    copies (db, -wal) into a short-lived TemporaryDirectory with before/after stat
    verification and retries on concurrent checkpoints or writer closes.
    """
    import shutil
    import tempfile

    resolved = Path(db_path).resolve()
    wal_path = Path(f"{resolved}-wal")

    for attempt in range(max_attempts):
        before_db = _stat_file_signature(resolved)
        if not before_db[0]:
            raise FileNotFoundError(str(resolved))
        before_wal = _stat_file_signature(wal_path)

        if not before_wal[0] or before_wal[1] == 0:
            # Confirm no WAL appeared right before opening immutable
            recheck_db = _stat_file_signature(resolved)
            recheck_wal = _stat_file_signature(wal_path)
            if recheck_db != before_db or recheck_wal != before_wal:
                continue

            uri = f"{resolved.as_uri()}?mode=ro&immutable=1"
            with contextlib.closing(sqlite3.connect(uri, uri=True)) as conn:
                yield conn
            return

        tmp_dir = Path(tempfile.mkdtemp(prefix="nicotine_gdrive_ro_"))
        consistent = False
        try:
            tmp_db = tmp_dir / resolved.name
            tmp_wal = Path(f"{tmp_db}-wal")
            try:
                shutil.copy2(resolved, tmp_db)
                shutil.copy2(wal_path, tmp_wal)
            except FileNotFoundError:
                # Writer closed and removed -wal mid-copy; retry cleanly
                continue

            after_db = _stat_file_signature(resolved)
            after_wal = _stat_file_signature(wal_path)
            copied_db = _stat_file_signature(tmp_db)
            copied_wal = _stat_file_signature(tmp_wal)

            if (
                after_db != before_db
                or after_wal != before_wal
                or not copied_db[0]
                or not copied_wal[0]
                or copied_db[1] != before_db[1]
                or copied_wal[1] != before_wal[1]
            ):
                # Checkpoint or concurrent write occurred mid-copy; discard and retry
                continue

            consistent = True
            with contextlib.closing(sqlite3.connect(str(tmp_db))) as conn:
                yield conn
            return
        finally:
            if not consistent or tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

    raise sqlite3.OperationalError(
        "Could not obtain a consistent read-only snapshot of Google Drive metadata database."
    )


class GoogleDriveAuth:
    """Manages Google Drive authentication and token refresh.

    Supports service account JSON files (configured path, GOOGLE_APPLICATION_CREDENTIALS,
    Nicotine+ data folder, or repository root) and an optional static GDRIVE_TOKEN
    environment override for short-lived testing without refresh.
    """

    __slots__ = (
        "key_path", "credentials", "access_token", "token_expiry",
        "_lock", "_missing_google_auth", "_key_mtime_ns", "_using_env_token",
        "_configured_key_path", "_missing_explicit_key",
    )

    def __init__(self, key_path: str | Path | None = None, token: str | None = None) -> None:
        self.access_token: str | None = token
        self.token_expiry: float = (time.time() + 86400 * 365) if token else 0.0
        self.credentials: Any = None
        self._lock = threading.Lock()
        self._missing_google_auth = False
        self._key_mtime_ns: int | None = None
        self._using_env_token = False
        self._configured_key_path: Path | None = None
        self._missing_explicit_key = False

        # Check environment variable for token if none provided
        if not self.access_token:
            env_token = os.environ.get("GDRIVE_TOKEN")
            if env_token:
                self.access_token = env_token.strip()
                self.token_expiry = time.time() + 86400 * 365
                self._using_env_token = True

        explicit_key: Path | None = None
        if key_path is not None and str(key_path).strip():
            explicit_key = Path(key_path).resolve()
            self._configured_key_path = explicit_key
        elif not self.access_token:
            # 1. Explicitly configured path in transfers configuration
            try:
                from pynicotine.config import config
                cfg_path = (config.sections.get("transfers", {}).get("gdrive_key_path") or "").strip()
                if cfg_path:
                    explicit_key = Path(cfg_path).resolve()
                    self._configured_key_path = explicit_key
            except Exception:
                pass

        resolved_key: Path | None = None
        if explicit_key is not None:
            # Explicit key path never falls back to ambient credentials when missing
            resolved_key = explicit_key
            if not explicit_key.is_file():
                self._missing_explicit_key = True
        elif not self.access_token:
            # 2. Standard Google Cloud environment variable
            env_cred = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            if env_cred and Path(env_cred).is_file():
                resolved_key = Path(env_cred).resolve()

            if resolved_key is None:
                # 3. Nicotine data directory credentials
                try:
                    from pynicotine.config import config
                    data_key = Path(config.data_folder_path) / "service_account.json"
                    if data_key.is_file():
                        resolved_key = data_key.resolve()
                except Exception:
                    pass

            if resolved_key is None:
                # 4. Local repository credentials
                local_key = _find_local_credential_key()
                if local_key is not None:
                    resolved_key = local_key.resolve()

        self.key_path = resolved_key

        if self.key_path and self.key_path.is_file():
            try:
                self._key_mtime_ns = self.key_path.stat().st_mtime_ns
            except OSError:
                self._key_mtime_ns = None

            if ServiceAccountCredentials is None:
                self._missing_google_auth = True
            else:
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
                if self._missing_google_auth:
                    raise RuntimeError("Google Drive authentication requires the 'google-auth' Python package.")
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

    def get_folder_metadata(self, folder_id: str) -> dict[str, Any]:
        """Retrieves Drive metadata for folder_id, raising on API or network failure."""
        token = self.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}
        encoded_id = urllib.parse.quote(folder_id, safe="")
        url = (
            f"https://www.googleapis.com/drive/v3/files/{encoded_id}"
            "?supportsAllDrives=true&fields=id,name,mimeType,trashed,parents"
        )
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15.0) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def get_folder_info(self, folder_id: str) -> dict[str, str] | None:
        """Retrieves folder details for a given folder identifier."""
        try:
            data = self.get_folder_metadata(folder_id)
            return {"id": data["id"], "name": data["name"]}
        except Exception:
            return None


_default_auth: GoogleDriveAuth | None = None
_default_auth_lock = threading.Lock()


def _resolve_configured_key_path() -> Path | None:
    """Returns the resolved configured gdrive_key_path if set."""
    try:
        from pynicotine.config import config
        cfg_path = (config.sections.get("transfers", {}).get("gdrive_key_path") or "").strip()
        if cfg_path:
            return Path(cfg_path).resolve()
    except Exception:
        pass
    return None


def _resolve_ambient_key_path() -> Path | None:
    """Returns the ambient fallback service account key path, if any exists."""
    env_cred = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
    if env_cred and Path(env_cred).is_file():
        return Path(env_cred).resolve()

    try:
        from pynicotine.config import config
        data_key = Path(config.data_folder_path) / "service_account.json"
        if data_key.is_file():
            return data_key.resolve()
    except Exception:
        pass

    local_key = _find_local_credential_key()
    return local_key.resolve() if local_key is not None else None


def get_default_auth(key_path: str | Path | None = None) -> GoogleDriveAuth:
    """Returns a shared GoogleDriveAuth instance, refreshing whenever key state changes."""
    global _default_auth
    env_token = (os.environ.get("GDRIVE_TOKEN") or "").strip()

    requested_key: Path | None = None
    if key_path is not None and str(key_path).strip():
        requested_key = Path(key_path).resolve()
    elif not env_token:
        requested_key = _resolve_configured_key_path()

    with _default_auth_lock:
        rebuild = _default_auth is None

        if not rebuild and _default_auth is not None:
            if bool(env_token) != _default_auth._using_env_token:
                rebuild = True
            elif env_token and _default_auth.access_token != env_token:
                rebuild = True
            elif not env_token:
                if _default_auth._configured_key_path != requested_key:
                    rebuild = True
                elif requested_key is not None:
                    exists_now = requested_key.is_file()
                    if exists_now == _default_auth._missing_explicit_key:
                        rebuild = True
                    elif exists_now:
                        try:
                            if requested_key.stat().st_mtime_ns != _default_auth._key_mtime_ns:
                                rebuild = True
                        except OSError:
                            rebuild = True
                else:
                    ambient_key = _resolve_ambient_key_path()
                    if _default_auth.key_path != ambient_key:
                        rebuild = True
                    elif ambient_key is not None:
                        try:
                            if ambient_key.stat().st_mtime_ns != _default_auth._key_mtime_ns:
                                rebuild = True
                        except OSError:
                            rebuild = True

        if rebuild:
            _default_auth = GoogleDriveAuth(requested_key if not env_token else None)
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

    _UPSERT_FILES_SQL = """
        INSERT OR REPLACE INTO files (
            file_id, folder_id, virtual_path, name, size, mime_type,
            bitrate, vbr, samplerate, bitdepth, duration, mtime, root_folder_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    def __init__(
        self,
        db_path: str | Path,
        auth: GoogleDriveAuth | None = None,
        cache_folders: bool = False,
        *,
        init_db: bool = True,
    ) -> None:
        self.db_path = Path(db_path)
        self.auth = auth or get_default_auth()
        self._cache_folders = cache_folders
        self._folders_cache: dict[str, tuple[str, tuple[str, ...]]] | None = None
        self._session = requests.Session() if requests is not None else None
        if init_db:
            self._init_db()

    def _fetch_json(self, url: str, headers: dict[str, str], max_retries: int = 3) -> dict[str, Any]:
        """Fetches JSON from Drive API with keep-alive and bounded retries for transient errors."""
        last_error: Exception | None = None
        for attempt in range(max_retries):
            try:
                if self._session is not None:
                    resp = self._session.get(url, headers=headers, timeout=15.0)
                    if resp.status_code >= 400:
                        raise urllib.error.HTTPError(
                            url, resp.status_code, resp.reason or "", resp.headers, None
                        )
                    return resp.json()

                req = urllib.request.Request(url, headers=headers)
                with urllib.request.urlopen(req, timeout=15.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                if err.code < 500 and err.code != 429:
                    raise
                last_error = err
            except Exception as err:
                if requests is not None and isinstance(err, requests.RequestException):
                    last_error = err
                elif isinstance(err, (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError)):
                    last_error = err
                else:
                    raise

            if attempt < max_retries - 1:
                time.sleep(0.5 * (attempt + 1))

        assert last_error is not None
        raise last_error

    def _get_changes_start_token(self, headers: dict[str, str]) -> str:
        """Fetches the current Google Drive changes startPageToken."""
        url = "https://www.googleapis.com/drive/v3/changes/startPageToken?supportsAllDrives=true"
        data = self._fetch_json(url, headers)
        return str(data["startPageToken"])

    def _init_db(self) -> None:
        """Creates the metadata tables and indices if not present."""
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with open_gdrive_db(self.db_path) as conn:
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

    def fetch_folder_graph(
        self,
        headers: dict[str, str] | None = None,
    ) -> dict[str, tuple[str, tuple[str, ...]]]:
        """Fetches all accessible non-trashed Drive folders as id -> (name, parents)."""
        if self._cache_folders and self._folders_cache is not None:
            return self._folders_cache

        if headers is None:
            token = self.auth.get_access_token()
            headers = {"Authorization": f"Bearer {token}"}

        folder_params = {
            "q": "trashed = false and mimeType = 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        folders: dict[str, tuple[str, tuple[str, ...]]] = {}
        page_token = None

        while True:
            if page_token:
                folder_params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(folder_params)}"
            data = self._fetch_json(url, headers)

            for f in data.get("files", []):
                fid = f["id"]
                name = f.get("name", "Untitled")
                parents = tuple(p for p in f.get("parents", []) if isinstance(p, str))
                folders[fid] = (name, parents)

            page_token = data.get("nextPageToken")
            if not page_token:
                break

        if self._cache_folders:
            self._folders_cache = folders

        return folders

    def _discover_folder_paths(
        self,
        root_folder_id: str,
        virtual_root_name: str,
        headers: dict[str, str]
    ) -> dict[str, str]:
        """Discovers folder hierarchy descending from root_folder_id."""
        folders = self.fetch_folder_graph(headers)
        folder_paths: dict[str, str] = {root_folder_id: virtual_root_name}
        visiting: set[str] = set()

        def resolve_path(fid: str) -> str | None:
            if fid in folder_paths:
                return folder_paths[fid]
            if fid not in folders or fid in visiting:
                return None
            fname, fparents = folders[fid]
            fpid = fparents[0] if fparents else None
            if not fpid:
                return None
            visiting.add(fid)
            try:
                parent_resolved = resolve_path(fpid)
            finally:
                visiting.discard(fid)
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

    def list_folder_virtual_files(
        self,
        root_folder_id: str,
        target_virtual_name: str,
        headers: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        """Lists live (virtual_path, file_id) pairs under root_folder_id, failing closed on errors."""
        if headers is None:
            token = self.auth.get_access_token()
            headers = {"Authorization": f"Bearer {token}"}

        folder_paths = self._discover_folder_paths(root_folder_id, target_virtual_name, headers)

        if len(folder_paths) <= 150:
            folder_ids = list(folder_paths.keys())
            queries = [
                f"({' or '.join(f'{chr(39)}{fid}{chr(39)} in parents' for fid in folder_ids[i:i + 25])}) "
                "and trashed = false and mimeType != 'application/vnd.google-apps.folder'"
                for i in range(0, len(folder_ids), 25)
            ]
        else:
            queries = ["trashed = false and mimeType != 'application/vnd.google-apps.folder'"]

        results: list[tuple[str, str]] = []
        for query in queries:
            file_params = {
                "q": query,
                "pageSize": "1000",
                "fields": "nextPageToken,files(id,name,parents)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            page_token = None

            while True:
                if page_token:
                    file_params["pageToken"] = page_token
                url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
                data = self._fetch_json(url, headers)

                for item in data.get("files", []):
                    parents = item.get("parents", [])
                    pid = parents[0] if parents else None
                    if pid and pid in folder_paths:
                        item_name = item.get("name", "Untitled")
                        results.append((f"{folder_paths[pid]}\\{item_name}", item["id"]))

                page_token = data.get("nextPageToken")
                if not page_token:
                    break

        return results

    def detect_conflicts(self, root_folder_id: str, target_virtual_name: str, limit: int = 10) -> list[str]:
        """Checks for conflicting virtual paths between root_folder_id and existing indexed files.

        Raises on Google Drive API or network errors so callers fail closed.
        Uses Python Unicode casefold comparison and avoids creating the SQLite file if absent.
        """
        candidate_paths = self.list_folder_virtual_files(root_folder_id, target_virtual_name)
        if not candidate_paths or not self.db_path.is_file():
            return []

        prefix = f"{target_virtual_name}\\"
        prefix_cf = prefix.casefold()
        target_cf = target_virtual_name.casefold()
        existing_by_cf: dict[str, list[tuple[str, str]]] = {}

        with open_gdrive_db_readonly(self.db_path) as conn:
            table_exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'files'"
            ).fetchone()
            if table_exists is None:
                return []

            for row_vpath, row_fid in conn.execute("SELECT virtual_path, file_id FROM files"):
                vpath_cf = row_vpath.casefold()
                if vpath_cf == target_cf or vpath_cf.startswith(prefix_cf):
                    existing_by_cf.setdefault(vpath_cf, []).append((row_vpath, row_fid))

        conflicts: list[str] = []
        seen: set[str] = set()
        for vpath, item_id in candidate_paths:
            key = vpath.casefold()
            for row_vpath, row_fid in existing_by_cf.get(key, ()):
                if row_fid != item_id:
                    if key not in seen:
                        seen.add(key)
                        conflicts.append(row_vpath)
                        if len(conflicts) >= limit:
                            return conflicts
                    break

        return conflicts

    def remove_folder_index(self, root_folder_id: str) -> None:
        """Removes all indexed files and sync state for a specific root folder."""
        with open_gdrive_db(self.db_path) as conn:
            conn.execute(
                "DELETE FROM files WHERE root_folder_id = ? OR folder_id = ?",
                (root_folder_id, root_folder_id)
            )
            conn.execute(
                "DELETE FROM sync_state WHERE key IN (?, ?)",
                (f"last_sync_{root_folder_id}", f"changes_token_{root_folder_id}")
            )

    def _prune_stale_rows(
        self,
        conn: sqlite3.Connection,
        root_folder_id: str,
        virtual_root_name: str,
        folder_paths: dict[str, str],
        seen_ids: set[str],
    ) -> int:
        """Deletes rows for root_folder_id that were absent from a full live scan."""
        stale_ids = [
            (fid,)
            for (fid,) in conn.execute(
                "SELECT file_id FROM files WHERE root_folder_id = ?", (root_folder_id,)
            ).fetchall()
            if fid not in seen_ids
        ]

        prefix = f"{virtual_root_name}\\"
        other_roots = conn.execute(
            "SELECT 1 FROM files WHERE (virtual_path = ? OR substr(virtual_path, 1, ?) = ?) "
            "AND root_folder_id IS NOT NULL AND root_folder_id != ? LIMIT 1",
            (virtual_root_name, len(prefix), prefix, root_folder_id),
        ).fetchone()

        for fid, folder_id, vpath in conn.execute(
            "SELECT file_id, folder_id, virtual_path FROM files WHERE root_folder_id IS NULL"
        ).fetchall():
            if fid in seen_ids:
                continue
            if folder_id in folder_paths or (
                not other_roots and (vpath == virtual_root_name or vpath.startswith(prefix))
            ):
                stale_ids.append((fid,))

        if stale_ids:
            conn.executemany("DELETE FROM files WHERE file_id = ?", stale_ids)

        return len(stale_ids)

    def _fetch_folder_files(
        self,
        folder_id: str,
        folder_paths: dict[str, str],
        root_folder_id: str,
        headers: dict[str, str],
    ) -> list[tuple[Any, ...]]:
        """Fetches live non-folder files directly inside folder_id."""
        params = {
            "q": f"'{folder_id}' in parents and trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        rows: list[tuple[Any, ...]] = []
        page_token = None
        while True:
            if page_token:
                params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
            data = self._fetch_json(url, headers)
            for item in data.get("files", []):
                row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                if row:
                    rows.append(row)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return rows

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

        # Capture the changes token before scanning so changes made mid-scan replay next sync
        start_page_token = self._get_changes_start_token(headers)

        # Step 1: Rapidly discover all folders
        folder_paths = self._discover_folder_paths(root_folder_id, virtual_root_name, headers)

        # Step 2: Query scoped by parents for small/medium trees, else full Drive sweep
        total_indexed = 0
        total_size = 0
        seen_ids: set[str] = set()

        if len(folder_paths) <= 150:
            folder_ids = list(folder_paths.keys())
            queries = [
                f"({' or '.join(f'{chr(39)}{fid}{chr(39)} in parents' for fid in folder_ids[i:i + 25])}) "
                "and trashed = false and mimeType != 'application/vnd.google-apps.folder'"
                for i in range(0, len(folder_ids), 25)
            ]
        else:
            queries = ["trashed = false and mimeType != 'application/vnd.google-apps.folder'"]

        for query in queries:
            file_params = {
                "q": query,
                "pageSize": "1000",
                "fields": "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)",
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            page_token = None

            while True:
                if page_token:
                    file_params["pageToken"] = page_token
                url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
                data = self._fetch_json(url, headers)

                batch_rows = []
                for item in data.get("files", []):
                    row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                    if row:
                        batch_rows.append(row)
                        seen_ids.add(row[0])
                        total_size += row[4]

                if batch_rows:
                    with open_gdrive_db(self.db_path) as conn:
                        conn.executemany(self._UPSERT_FILES_SQL, batch_rows)
                    total_indexed += len(batch_rows)

                    if progress_callback:
                        try:
                            progress_callback(total_indexed, total_size)
                        except Exception:
                            pass

                page_token = data.get("nextPageToken")
                if not page_token:
                    break

        # Prune files removed or moved out since the previous scan and record sync state
        iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        with open_gdrive_db(self.db_path) as conn:
            self._prune_stale_rows(conn, root_folder_id, virtual_root_name, folder_paths, seen_ids)
            conn.executemany(
                "INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)",
                [
                    (f"last_sync_{root_folder_id}", iso_now),
                    (f"changes_token_{root_folder_id}", start_page_token),
                ],
            )

        return total_indexed

    def sync_recent_changes(
        self,
        root_folder_id: str,
        virtual_root_name: str = "Cloud"
    ) -> int:
        """Incrementally syncs added, modified, moved, or deleted files via the Drive changes feed."""
        sync_key = f"last_sync_{root_folder_id}"
        token_key = f"changes_token_{root_folder_id}"

        with open_gdrive_db(self.db_path) as conn:
            row = conn.execute("SELECT val FROM sync_state WHERE key = ?", (token_key,)).fetchone()
            changes_token = row[0] if row else None

        if not changes_token:
            return self.index_folder(root_folder_id, virtual_root_name)

        start_sync_time = datetime.now(timezone.utc)
        token = self.auth.get_access_token()
        headers = {"Authorization": f"Bearer {token}"}

        folder_paths = self._discover_folder_paths(root_folder_id, virtual_root_name, headers)

        params = {
            "pageToken": changes_token,
            "pageSize": "1000",
            "fields": (
                "nextPageToken,newStartPageToken,"
                "changes(fileId,removed,file(id,name,parents,size,mimeType,modifiedTime,createdTime,trashed))"
            ),
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "includeRemoved": "true",
        }

        upsert_rows: list[tuple[Any, ...]] = []
        delete_ids: list[tuple[str]] = []
        moved_out_ids: list[tuple[str, str]] = []
        changed_folders: set[str] = set()
        folder_changed = False
        new_start_token: str | None = None
        page_token: str | None = changes_token

        while page_token:
            params["pageToken"] = page_token
            url = f"https://www.googleapis.com/drive/v3/changes?{urllib.parse.urlencode(params)}"
            try:
                data = self._fetch_json(url, headers)
            except urllib.error.HTTPError as err:
                if err.code == 410:
                    with open_gdrive_db(self.db_path) as conn:
                        conn.execute("DELETE FROM sync_state WHERE key = ?", (token_key,))
                    return self.index_folder(root_folder_id, virtual_root_name)
                raise

            for change in data.get("changes", []):
                file_id = change.get("fileId")
                if not file_id:
                    continue

                item = change.get("file") or {}
                if change.get("removed") or item.get("trashed"):
                    delete_ids.append((file_id,))
                    folder_changed = True
                    continue

                if item.get("mimeType") == "application/vnd.google-apps.folder":
                    folder_changed = True
                    if file_id in folder_paths:
                        changed_folders.add(file_id)
                    continue

                row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                if row:
                    upsert_rows.append(row)
                else:
                    moved_out_ids.append((file_id, root_folder_id))

            if "newStartPageToken" in data:
                new_start_token = str(data["newStartPageToken"])
                break
            page_token = data.get("nextPageToken")

        if changed_folders:
            fetched_folders: set[str] = set()
            with open_gdrive_db(self.db_path) as conn:
                def _has_rows(fid: str) -> bool:
                    return conn.execute(
                        "SELECT 1 FROM files WHERE folder_id = ? LIMIT 1", (fid,)
                    ).fetchone() is not None

                for cfid in changed_folders:
                    if cfid in fetched_folders or _has_rows(cfid):
                        continue
                    prefix = f"{folder_paths[cfid]}\\"
                    targets = [cfid] + [
                        dfid for dfid, dvpath in folder_paths.items()
                        if dfid not in fetched_folders and dvpath.startswith(prefix) and not _has_rows(dfid)
                    ]
                    for target_fid in targets:
                        if target_fid not in fetched_folders:
                            fetched_folders.add(target_fid)
                            upsert_rows.extend(
                                self._fetch_folder_files(target_fid, folder_paths, root_folder_id, headers)
                            )

        iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")
        changed_count = len(upsert_rows)

        with open_gdrive_db(self.db_path) as conn:
            if upsert_rows:
                conn.executemany(self._UPSERT_FILES_SQL, upsert_rows)
            if delete_ids:
                cursor = conn.executemany("DELETE FROM files WHERE file_id = ?", delete_ids)
                changed_count += max(cursor.rowcount, 0)
            if moved_out_ids:
                cursor = conn.executemany(
                    "DELETE FROM files WHERE file_id = ? AND root_folder_id = ?", moved_out_ids
                )
                changed_count += max(cursor.rowcount, 0)

            if folder_changed:
                pruned_ids: list[tuple[str]] = []
                renamed_rows: list[tuple[str, str]] = []
                for fid, folder_id, vpath, name in conn.execute(
                    "SELECT file_id, folder_id, virtual_path, name FROM files WHERE root_folder_id = ?",
                    (root_folder_id,),
                ).fetchall():
                    parent_vpath = folder_paths.get(folder_id)
                    if parent_vpath is None:
                        pruned_ids.append((fid,))
                    else:
                        expected_vpath = f"{parent_vpath}\\{name}"
                        if vpath != expected_vpath:
                            renamed_rows.append((expected_vpath, fid))

                if pruned_ids:
                    conn.executemany("DELETE FROM files WHERE file_id = ?", pruned_ids)
                    changed_count += len(pruned_ids)
                if renamed_rows:
                    conn.executemany("UPDATE files SET virtual_path = ? WHERE file_id = ?", renamed_rows)
                    changed_count += len(renamed_rows)

            updates = [(sync_key, iso_now)]
            if new_start_token:
                updates.append((token_key, new_start_token))
            conn.executemany("INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)", updates)

        return changed_count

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
