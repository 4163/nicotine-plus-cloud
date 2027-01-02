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
import random
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import AbstractSet, Any, Callable, Iterator, Sequence

try:
    import requests
    from requests.adapters import HTTPAdapter
except ImportError:
    requests = None
    HTTPAdapter = None

try:
    import google.auth.transport.requests
    from google.oauth2.service_account import Credentials as ServiceAccountCredentials
except ImportError:
    ServiceAccountCredentials = None


class DriveCancelledError(Exception):
    """Raised when a cancellable Google Drive operation is cancelled."""


RETRYABLE_403_REASONS = frozenset({
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "sharingRateLimitExceeded",
    "backendError",
    "internalError",
})
DEFAULT_API_TIMEOUT = (10.0, 45.0)
DEFAULT_STREAM_TIMEOUT = (10.0, 30.0)
_thread_local = threading.local()


def _get_thread_session() -> Any:
    """Returns a thread-local pooled requests.Session, or None if requests is unavailable."""
    if requests is None:
        return None
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        if HTTPAdapter is not None:
            adapter = HTTPAdapter(pool_connections=16, pool_maxsize=16)
            session.mount("https://", adapter)
            session.mount("http://", adapter)
        _thread_local.session = session
    return session


def _extract_drive_error_reason(payload: bytes | str | None) -> str | None:
    """Extracts the Google Drive API error reason from a JSON error body."""
    if not payload:
        return None
    try:
        text = payload.decode("utf-8", "replace") if isinstance(payload, (bytes, bytearray)) else str(payload)
        data = json.loads(text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    err_obj = data.get("error")
    if not isinstance(err_obj, dict):
        return None
    errors = err_obj.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        reason = errors[0].get("reason")
        if isinstance(reason, str) and reason:
            return reason
    status = err_obj.get("status")
    return status if isinstance(status, str) and status else None


def _attach_drive_error_reason(err: urllib.error.HTTPError, reason: str | None) -> urllib.error.HTTPError:
    """Attaches a parsed Drive error reason onto an HTTPError without losing HTTP details."""
    setattr(err, "drive_error_reason", reason)
    if reason and reason not in str(err.msg or ""):
        base_msg = str(err.msg or "").strip()
        err.msg = f"{base_msg} ({reason})" if base_msg else reason
    return err


def is_access_denied_http_error(err: Exception) -> bool:
    """Returns True for HTTP 404 or non-rate-limit HTTP 403 access rejections."""
    if not isinstance(err, urllib.error.HTTPError):
        return False
    if err.code == 404:
        return True
    if err.code == 403:
        reason = getattr(err, "drive_error_reason", None)
        if reason is None:
            msg = str(err)
            for retryable_reason in RETRYABLE_403_REASONS:
                if retryable_reason in msg:
                    reason = retryable_reason
                    break
        return reason not in RETRYABLE_403_REASONS
    return False


def _parse_retry_after(headers: Any) -> float | None:
    """Parses a numeric Retry-After header clamped to [0.5, 30.0] seconds."""
    if not headers:
        return None
    raw = headers.get("Retry-After") if hasattr(headers, "get") else None
    if raw is None and hasattr(headers, "get"):
        raw = headers.get("retry-after")
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if seconds <= 0:
        return None
    return max(0.5, min(30.0, seconds))


def _backoff_delay(
    attempt: int,
    retry_after: float | None = None,
    *,
    base: float = 0.75,
    cap: float = 15.0,
) -> float:
    """Computes retry delay honoring Retry-After or jittered exponential backoff."""
    if retry_after is not None:
        return retry_after
    return min(cap, base * (2 ** attempt)) * random.uniform(0.75, 1.25)


def _check_cancelled(cancel_event: threading.Event | None) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise DriveCancelledError("Google Drive operation cancelled.")


def _sleep_cancellable(delay: float, cancel_event: threading.Event | None) -> None:
    if cancel_event is not None:
        if cancel_event.wait(delay) or cancel_event.is_set():
            raise DriveCancelledError("Google Drive operation cancelled.")
        return
    time.sleep(delay)


def _read_urllib_error_body(err: urllib.error.HTTPError) -> bytes:
    """Safely reads the response body from a urllib HTTPError."""
    try:
        if err.fp is not None:
            return err.read()
    except Exception:
        pass
    return b""


def _is_retryable_http_status(status: int, drive_reason: str | None) -> bool:
    if status in {429, 500, 502, 503, 504}:
        return True
    return status == 403 and drive_reason in RETRYABLE_403_REASONS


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
def open_gdrive_db(db_path: str | Path, *, timeout: float = 30.0) -> Iterator[sqlite3.Connection]:
    """Opens a Google Drive SQLite connection with transaction handling and deterministic close."""
    conn = sqlite3.connect(str(db_path), timeout=timeout)
    with contextlib.closing(conn), conn:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        yield conn


@contextlib.contextmanager
def open_gdrive_db_fast_ro(db_path: str | Path, *, timeout: float = 10.0) -> Iterator[sqlite3.Connection]:
    """Opens an existing Google Drive SQLite database read-only without copying WAL files."""
    resolved = Path(db_path).resolve()
    uri = f"{resolved.as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=timeout)
    with contextlib.closing(conn):
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        conn.execute("PRAGMA query_only = ON")
        yield conn


def _stat_file_signature(path: Path) -> tuple[bool, int, int]:
    """Returns (exists, size, mtime_ns) for consistent snapshot checks."""
    try:
        st = path.stat()
        return (True, st.st_size, st.st_mtime_ns)
    except FileNotFoundError:
        return (False, 0, 0)


def get_gdrive_db_signature(db_path: str | Path) -> tuple[tuple[bool, int, int], tuple[bool, int, int]]:
    """Returns (db_stat_sig, wal_stat_sig) for change detection between verification and commit."""
    resolved = Path(db_path).resolve()
    return (_stat_file_signature(resolved), _stat_file_signature(Path(f"{resolved}-wal")))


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
        "_configured_key_path", "_missing_explicit_key", "_auth_request",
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
        self._auth_request: Any = None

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

    @staticmethod
    def _expiry_to_timestamp(expiry: Any, fallback: float) -> float:
        """Converts google-auth expiry (naive UTC in google-auth) to a UTC Unix timestamp."""
        if expiry is None:
            return fallback
        if getattr(expiry, "tzinfo", None) is None:
            expiry = expiry.replace(tzinfo=timezone.utc)
        return float(expiry.timestamp())

    def _refresh_locked(self, now: float) -> str:
        """Refreshes OAuth2 credentials. Caller must hold self._lock."""
        if not self.credentials:
            if self._missing_google_auth:
                raise RuntimeError("Google Drive authentication requires the 'google-auth' Python package.")
            raise RuntimeError("Google Drive credentials not configured or key file missing.")

        if self._auth_request is None:
            if requests is not None:
                self._auth_request = google.auth.transport.requests.Request(session=requests.Session())
            else:
                self._auth_request = google.auth.transport.requests.Request()

        self.credentials.refresh(self._auth_request)
        self.access_token = self.credentials.token
        self.token_expiry = self._expiry_to_timestamp(self.credentials.expiry, now + 3600)
        return self.access_token

    def get_access_token(self) -> str:
        """Returns a valid access token, refreshing if necessary."""
        with self._lock:
            now = time.time()
            if self.access_token and now < (self.token_expiry - 60):
                return self.access_token
            return self._refresh_locked(now)

    def refresh_access_token(self, failed_token: str | None = None) -> str:
        """Forces a single-flight OAuth2 token refresh after HTTP 401."""
        with self._lock:
            if self._using_env_token or not self.credentials:
                raise RuntimeError("Google Drive access token expired and cannot be refreshed.")
            now = time.time()
            if (
                failed_token is not None
                and self.access_token
                and self.access_token != failed_token
                and now < (self.token_expiry - 60)
            ):
                return self.access_token
            return self._refresh_locked(now)

    def _request_json(
        self,
        url: str,
        *,
        timeout: tuple[float, float] = DEFAULT_API_TIMEOUT,
        max_retries: int = 4,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Fetches JSON from Google Drive API with pooling, retries, 403/429 backoff, and 401 refresh."""
        _check_cancelled(cancel_event)
        token = self.get_access_token()
        transient_attempt = 0
        refreshed_401 = False

        while True:
            _check_cancelled(cancel_event)
            headers = {"Authorization": f"Bearer {token}"}

            try:
                session = _get_thread_session()
                if session is not None:
                    resp = session.get(url, headers=headers, timeout=timeout)
                    if resp.status_code >= 400:
                        drive_reason = _extract_drive_error_reason(resp.content)
                        err = urllib.error.HTTPError(
                            url, resp.status_code, resp.reason or "", resp.headers, None
                        )
                        _attach_drive_error_reason(err, drive_reason)
                        raise err
                    return resp.json()

                req = urllib.request.Request(url, headers=headers)
                read_timeout = timeout[1] if isinstance(timeout, tuple) else float(timeout)
                with urllib.request.urlopen(req, timeout=read_timeout) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            except urllib.error.HTTPError as err:
                status = err.code
                if status == 401 and not refreshed_401:
                    refreshed_401 = True
                    token = self.refresh_access_token(failed_token=token)
                    continue

                drive_reason = getattr(err, "drive_error_reason", None)
                if drive_reason is None:
                    drive_reason = _extract_drive_error_reason(_read_urllib_error_body(err))
                    _attach_drive_error_reason(err, drive_reason)

                if not _is_retryable_http_status(status, drive_reason) or transient_attempt >= max_retries - 1:
                    raise

                delay = _backoff_delay(transient_attempt, _parse_retry_after(err.headers))
                transient_attempt += 1
                _sleep_cancellable(delay, cancel_event)

            except DriveCancelledError:
                raise

            except Exception as err:
                is_transient = (
                    (requests is not None and isinstance(err, requests.RequestException))
                    or isinstance(err, (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError))
                )
                if not is_transient or transient_attempt >= max_retries - 1:
                    raise

                delay = _backoff_delay(transient_attempt)
                transient_attempt += 1
                _sleep_cancellable(delay, cancel_event)

    def list_shared_folders(self) -> list[dict[str, str]]:
        """Queries Google Drive for top-level folders shared with the account."""
        query = "mimeType = 'application/vnd.google-apps.folder' and trashed = false and sharedWithMe = true"
        params: dict[str, Any] = {
            "q": query,
            "fields": "nextPageToken,files(id,name)",
            "pageSize": "1000",
            "orderBy": "name",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        folders: list[dict[str, str]] = []
        page_token: str | None = None

        while True:
            if page_token:
                params["pageToken"] = page_token
            else:
                params.pop("pageToken", None)
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
            data = self._request_json(url)
            for item in data.get("files", []):
                folders.append({"id": item["id"], "name": item["name"]})
            page_token = data.get("nextPageToken")
            if not page_token:
                break

        return folders

    def get_folder_metadata(
        self,
        folder_id: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Retrieves Drive metadata for folder_id, raising on API or network failure."""
        encoded_id = urllib.parse.quote(folder_id, safe="")
        url = (
            f"https://www.googleapis.com/drive/v3/files/{encoded_id}"
            "?supportsAllDrives=true&fields=id,name,mimeType,trashed,parents"
        )
        return self._request_json(url, cancel_event=cancel_event)

    def verify_folders_metadata(
        self,
        folder_ids: Sequence[str],
        *,
        max_workers: int = 6,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, Exception]]:
        """Concurrently verifies folder metadata for a batch of folder IDs using daemon workers."""
        unique_ids = list(dict.fromkeys(folder_ids))
        total = len(unique_ids)
        if total == 0:
            return ({}, {})

        _check_cancelled(cancel_event)

        work_queue: queue.Queue[str | None] = queue.Queue()
        for fid in unique_ids:
            work_queue.put(fid)

        worker_count = max(1, min(max_workers, total))
        for _ in range(worker_count):
            work_queue.put(None)

        results_queue: queue.Queue[tuple[str, dict[str, Any] | None, Exception | None]] = queue.Queue()
        local_cancel = threading.Event()

        def _is_cancelled() -> bool:
            return local_cancel.is_set() or (cancel_event is not None and cancel_event.is_set())

        def _worker() -> None:
            while not _is_cancelled():
                try:
                    fid = work_queue.get_nowait()
                except queue.Empty:
                    return
                if fid is None:
                    return
                try:
                    meta = self.get_folder_metadata(fid, cancel_event=cancel_event)
                    results_queue.put((fid, meta, None))
                except DriveCancelledError as err:
                    results_queue.put((fid, None, err))
                    return
                except Exception as err:
                    results_queue.put((fid, None, err))

        threads: list[threading.Thread] = []
        for idx in range(worker_count):
            thread = threading.Thread(
                target=_worker,
                name=f"gdrive-verify-{idx}",
                daemon=True,
            )
            thread.start()
            threads.append(thread)

        metadata_by_id: dict[str, dict[str, Any]] = {}
        errors_by_id: dict[str, Exception] = {}
        completed = 0

        try:
            while completed < total:
                if _is_cancelled():
                    local_cancel.set()
                    raise DriveCancelledError("Google Drive folder verification cancelled.")

                try:
                    fid, meta, err = results_queue.get(timeout=0.05)
                except queue.Empty:
                    if not any(t.is_alive() for t in threads) and results_queue.empty():
                        break
                    continue

                if isinstance(err, DriveCancelledError) or _is_cancelled():
                    local_cancel.set()
                    raise DriveCancelledError("Google Drive folder verification cancelled.")

                if err is not None:
                    errors_by_id[fid] = err
                elif meta is not None:
                    metadata_by_id[fid] = meta

                completed += 1
                if progress_cb is not None:
                    try:
                        progress_cb(completed, total)
                    except Exception:
                        pass
        finally:
            local_cancel.set()

        if cancel_event is not None and cancel_event.is_set():
            raise DriveCancelledError("Google Drive folder verification cancelled.")

        for thread in threads:
            thread.join(timeout=0.2)

        return (metadata_by_id, errors_by_id)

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
    MAX_STREAM_RETRIES = 4   # Consecutive transient failures without forward progress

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
        self._worker_done = False
        self._expected_etag: str | None = None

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
        with self._queue_lock:
            if self.closed:
                raise ValueError("I/O operation on closed GoogleDriveStream")

            if self._worker_thread is not None:
                self._worker_stop.set()
                self._queue_cond.notify_all()
                self._worker_thread = None

            self._queue.clear()
            self._queue_bytes = 0
            self._error = None
            self._worker_done = False

            worker_stop = threading.Event()
            self._worker_stop = worker_stop
            self._worker_offset = offset
            worker = threading.Thread(
                target=self._worker_loop,
                args=(offset, worker_stop),
                name=f"gdrive-stream-{self.file_id[:8]}",
                daemon=True,
            )
            self._worker_thread = worker

        worker.start()

    def _stop_prefetch_worker(self) -> None:
        """Stops the active background prefetch worker without blocking."""
        with self._queue_lock:
            self._worker_stop.set()
            self._worker_thread = None
            self._queue_cond.notify_all()

    @staticmethod
    def _parse_unsigned_int(raw: str) -> int | None:
        if not raw or not raw.isascii() or not raw.isdigit():
            return None
        return int(raw)

    @classmethod
    def _parse_content_range(cls, content_range: str | None) -> tuple[int, int, int] | None:
        """Parses 'bytes <start>-<end>/<total>' strictly with an exact single space after 'bytes'."""
        if not content_range:
            return None
        value = content_range.strip()
        if len(value) < 7 or value[:6].lower() != "bytes ":
            return None
        rest = value[6:]
        if "/" not in rest:
            return None
        range_part, total_part = rest.split("/", 1)
        if "-" not in range_part:
            return None
        start_str, end_str = range_part.split("-", 1)
        start = cls._parse_unsigned_int(start_str)
        end = cls._parse_unsigned_int(end_str)
        total = cls._parse_unsigned_int(total_part)
        if start is None or end is None or total is None:
            return None
        if start > end or end >= total:
            return None
        return (start, end, total)

    @staticmethod
    def _normalize_etag(headers: Any) -> str | None:
        if not headers or not hasattr(headers, "get"):
            return None
        raw = headers.get("ETag") or headers.get("etag")
        if not raw:
            return None
        etag = str(raw).strip()
        return etag or None

    def _validate_stream_headers(
        self,
        status: int,
        headers: Any,
        current_offset: int,
        expected_etag: str | None,
    ) -> tuple[str | None, int | None, str | None]:
        """Validates Range, total size, Content-Length, and ETag invariants.

        Returns (updated_etag, allowed_response_bytes, error_msg).
        """
        resp_etag = self._normalize_etag(headers)
        if expected_etag is not None:
            if resp_etag is None:
                return (
                    expected_etag,
                    None,
                    f"Google Drive omitted ETag on resume at byte {current_offset}",
                )
            if resp_etag != expected_etag:
                return (
                    expected_etag,
                    None,
                    f"Google Drive file changed mid-transfer (ETag mismatch at byte {current_offset})",
                )
        updated_etag = expected_etag or resp_etag

        content_range = headers.get("Content-Range") if headers and hasattr(headers, "get") else None
        content_length_raw = headers.get("Content-Length") if headers and hasattr(headers, "get") else None
        content_length: int | None = None
        if content_length_raw is not None:
            content_length = self._parse_unsigned_int(str(content_length_raw).strip())
            if content_length is None:
                return (
                    updated_etag,
                    None,
                    f"Google Drive returned malformed Content-Length '{content_length_raw}'",
                )

        if current_offset > 0:
            if status != 206:
                return (
                    updated_etag,
                    None,
                    f"Google Drive ignored Range resume at byte {current_offset} (HTTP {status})",
                )
            parsed = self._parse_content_range(content_range)
            if parsed is None:
                return (
                    updated_etag,
                    None,
                    f"Google Drive omitted or returned invalid Content-Range on resume at byte {current_offset}",
                )
            start, end, total = parsed
            if start != current_offset or total != self.file_size:
                return (
                    updated_etag,
                    None,
                    f"Google Drive Content-Range mismatch at byte {current_offset} "
                    f"(got start={start}, total={total}, expected total={self.file_size})",
                )
            expected_span = end - start + 1
            if content_length is not None and content_length != expected_span:
                return (
                    updated_etag,
                    None,
                    f"Google Drive Content-Length mismatch on resume at byte {current_offset} "
                    f"(Content-Length={content_length}, Content-Range span={expected_span})",
                )
            return (updated_etag, expected_span, None)

        if status == 206:
            parsed = self._parse_content_range(content_range)
            if parsed is None:
                return (updated_etag, None, "Google Drive returned HTTP 206 with invalid Content-Range")
            start, end, total = parsed
            if start != 0 or total != self.file_size:
                return (
                    updated_etag,
                    None,
                    f"Google Drive file size mismatch (Content-Range start={start}, total={total}, "
                    f"expected={self.file_size})",
                )
            expected_span = end - start + 1
            if content_length is not None and content_length != expected_span:
                return (
                    updated_etag,
                    None,
                    f"Google Drive Content-Length mismatch (Content-Length={content_length}, "
                    f"Content-Range span={expected_span})",
                )
            return (updated_etag, expected_span, None)

        if content_length is not None and content_length != self.file_size:
            return (
                updated_etag,
                None,
                f"Google Drive file size mismatch (Content-Length={content_length}, expected={self.file_size})",
            )

        return (updated_etag, self.file_size, None)

    def _enqueue_chunk(self, chunk: bytes, stop_event: threading.Event) -> bool:
        """Appends a chunk to the bounded prefetch queue with backpressure."""
        with self._queue_lock:
            while len(self._queue) >= self.MAX_BUFFER_CHUNKS and not stop_event.is_set():
                self._queue_cond.wait(timeout=0.1)
            if stop_event.is_set() or stop_event is not self._worker_stop or self.closed:
                return False
            self._queue.append(chunk)
            self._queue_bytes += len(chunk)
            self._queue_cond.notify()
            return True

    def _worker_loop(self, start_offset: int, stop_event: threading.Event) -> None:
        """Background loop streaming chunks over HTTP Range with resume and bounded retries."""
        fatal_error: Exception | None = None
        current_offset = start_offset
        consecutive_failures = 0
        refreshed_401 = False
        token: str | None = None
        encoded_id = urllib.parse.quote(self.file_id, safe="")
        url = f"https://www.googleapis.com/drive/v3/files/{encoded_id}?alt=media&supportsAllDrives=true"

        def _validate_and_persist_etag(
            status: int,
            resp_headers: Any,
            offset: int,
        ) -> tuple[int | None, str | None]:
            with self._queue_lock:
                cur_etag = self._expected_etag
            new_etag, allowed, err_msg = self._validate_stream_headers(
                status, resp_headers, offset, cur_etag
            )
            if err_msg is not None or allowed is None:
                return (None, err_msg or "Invalid Google Drive stream headers")
            if new_etag is not None and new_etag != cur_etag:
                with self._queue_lock:
                    if stop_event is self._worker_stop and not stop_event.is_set():
                        if self._expected_etag is None:
                            self._expected_etag = new_etag
                        elif self._expected_etag != new_etag:
                            return (
                                None,
                                f"Google Drive file changed mid-transfer (ETag mismatch at byte {offset})",
                            )
            return (allowed, None)

        try:
            while current_offset < self.file_size and not stop_event.is_set():
                if token is None:
                    token = self.auth.get_access_token()

                headers = {
                    "Authorization": f"Bearer {token}",
                    "Range": f"bytes={current_offset}-",
                }
                received_bytes = False
                session = _get_thread_session()

                try:
                    if session is not None:
                        with session.get(
                            url, headers=headers, stream=True, timeout=DEFAULT_STREAM_TIMEOUT
                        ) as resp:
                            status = resp.status_code
                            if status == 401 and not refreshed_401:
                                refreshed_401 = True
                                token = self.auth.refresh_access_token(failed_token=token)
                                continue

                            if status >= 400:
                                drive_reason = _extract_drive_error_reason(resp.content)
                                suffix = f" ({drive_reason})" if drive_reason else ""
                                if _is_retryable_http_status(status, drive_reason):
                                    if consecutive_failures >= self.MAX_STREAM_RETRIES:
                                        fatal_error = OSError(
                                            f"Google Drive stream failed after retries (HTTP {status}{suffix})"
                                        )
                                        break
                                    delay = _backoff_delay(
                                        consecutive_failures, _parse_retry_after(resp.headers)
                                    )
                                    consecutive_failures += 1
                                    if stop_event.wait(delay):
                                        break
                                    continue

                                fatal_error = OSError(
                                    f"Google Drive stream rejected (HTTP {status}{suffix})"
                                )
                                break

                            allowed_bytes, header_err = _validate_and_persist_etag(
                                status, resp.headers, current_offset
                            )
                            if header_err is not None or allowed_bytes is None:
                                fatal_error = OSError(header_err or "Invalid Google Drive stream headers")
                                break

                            response_bytes_read = 0
                            for chunk in resp.iter_content(chunk_size=self.CHUNK_SIZE):
                                if stop_event.is_set():
                                    break
                                if not chunk:
                                    continue
                                if (
                                    response_bytes_read + len(chunk) > allowed_bytes
                                    or current_offset + len(chunk) > self.file_size
                                ):
                                    fatal_error = OSError(
                                        f"Google Drive stream exceeded declared length "
                                        f"({response_bytes_read + len(chunk)} > {allowed_bytes})"
                                    )
                                    break
                                received_bytes = True
                                response_bytes_read += len(chunk)
                                current_offset += len(chunk)
                                consecutive_failures = 0
                                refreshed_401 = False
                                if not self._enqueue_chunk(chunk, stop_event):
                                    break
                            if fatal_error is not None:
                                break
                    else:
                        req = urllib.request.Request(url, headers=headers)
                        with urllib.request.urlopen(req, timeout=DEFAULT_STREAM_TIMEOUT[1]) as resp:
                            status = getattr(resp, "status", 200)
                            allowed_bytes, header_err = _validate_and_persist_etag(
                                status, resp.headers, current_offset
                            )
                            if header_err is not None or allowed_bytes is None:
                                fatal_error = OSError(header_err or "Invalid Google Drive stream headers")
                                break

                            response_bytes_read = 0
                            while not stop_event.is_set():
                                chunk = resp.read(self.CHUNK_SIZE)
                                if not chunk:
                                    break
                                if (
                                    response_bytes_read + len(chunk) > allowed_bytes
                                    or current_offset + len(chunk) > self.file_size
                                ):
                                    fatal_error = OSError(
                                        f"Google Drive stream exceeded declared length "
                                        f"({response_bytes_read + len(chunk)} > {allowed_bytes})"
                                    )
                                    break
                                received_bytes = True
                                response_bytes_read += len(chunk)
                                current_offset += len(chunk)
                                consecutive_failures = 0
                                refreshed_401 = False
                                if not self._enqueue_chunk(chunk, stop_event):
                                    break
                            if fatal_error is not None:
                                break

                    if stop_event.is_set() or current_offset >= self.file_size:
                        break

                    # Premature clean EOF before file_size: resume from current_offset
                    if not received_bytes:
                        if consecutive_failures >= self.MAX_STREAM_RETRIES:
                            fatal_error = OSError(
                                f"Google Drive stream ended prematurely at byte {current_offset}/{self.file_size}"
                            )
                            break
                        delay = _backoff_delay(consecutive_failures)
                        consecutive_failures += 1
                        if stop_event.wait(delay):
                            break

                except urllib.error.HTTPError as err:
                    status = err.code
                    if status == 401 and not refreshed_401:
                        refreshed_401 = True
                        token = self.auth.refresh_access_token(failed_token=token)
                        continue

                    drive_reason = getattr(err, "drive_error_reason", None)
                    if drive_reason is None:
                        drive_reason = _extract_drive_error_reason(_read_urllib_error_body(err))
                    suffix = f" ({drive_reason})" if drive_reason else ""

                    if _is_retryable_http_status(status, drive_reason):
                        if consecutive_failures >= self.MAX_STREAM_RETRIES:
                            fatal_error = OSError(
                                f"Google Drive stream failed after retries (HTTP {status}{suffix})"
                            )
                            break
                        delay = _backoff_delay(consecutive_failures, _parse_retry_after(err.headers))
                        consecutive_failures += 1
                        if stop_event.wait(delay):
                            break
                        continue

                    fatal_error = OSError(f"Google Drive stream rejected (HTTP {status}{suffix})")
                    break

                except Exception as err:
                    if stop_event.is_set():
                        break
                    is_transient = (
                        (requests is not None and isinstance(err, requests.RequestException))
                        or isinstance(err, (urllib.error.URLError, TimeoutError, OSError))
                    )
                    if not is_transient or consecutive_failures >= self.MAX_STREAM_RETRIES:
                        fatal_error = err
                        break
                    delay = _backoff_delay(consecutive_failures)
                    consecutive_failures += 1
                    if stop_event.wait(delay):
                        break

        except Exception as err:
            if not stop_event.is_set():
                fatal_error = err
        finally:
            with self._queue_lock:
                if stop_event is self._worker_stop:
                    if fatal_error is not None and not stop_event.is_set():
                        self._error = fatal_error
                    self._worker_done = True
                self._queue_cond.notify_all()

    def _drain_queue_locked(self, max_bytes: int) -> bytes:
        """Drains up to max_bytes from self._queue. Caller must hold self._queue_lock."""
        first = self._queue[0]
        if len(first) >= max_bytes:
            if len(first) == max_bytes:
                chunk = self._queue.popleft()
            else:
                chunk = first[:max_bytes]
                self._queue[0] = first[max_bytes:]
            self._queue_bytes -= len(chunk)
            self._queue_cond.notify_all()
            return chunk

        result = bytearray()
        remaining = max_bytes
        while self._queue and remaining > 0:
            head = self._queue[0]
            if len(head) <= remaining:
                self._queue.popleft()
                result.extend(head)
                self._queue_bytes -= len(head)
                remaining -= len(head)
            else:
                result.extend(head[:remaining])
                self._queue[0] = head[remaining:]
                self._queue_bytes -= remaining
                remaining = 0

        self._queue_cond.notify_all()
        return bytes(result)

    def read_nowait(self, size: int = -1) -> bytes | None:
        """Non-blocking read for NetworkThread.

        Returns buffered bytes, b'' at EOF, None while waiting on the prefetch worker,
        or raises OSError if the prefetch worker failed.
        """
        with self._queue_lock:
            if self.closed:
                raise ValueError("I/O operation on closed GoogleDriveStream")

            if self.position >= self.file_size:
                return b""

            bytes_to_read = (self.file_size - self.position) if size < 0 else min(size, self.file_size - self.position)
            if bytes_to_read <= 0:
                return b""

            if self._queue:
                data = self._drain_queue_locked(bytes_to_read)
                self.position += len(data)
                return data

            if self._error is not None:
                raise OSError(f"Google Drive stream failed: {self._error}") from self._error

            if self._worker_done:
                raise OSError("Google Drive stream ended prematurely")

            return None

    def read(self, size: int = -1) -> bytes:
        """Reads up to size bytes from the seekable stream."""
        with self._queue_lock:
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

        while remaining > 0:
            chunk_to_take = b""

            with self._queue_lock:
                while (
                    not self._queue
                    and not self.closed
                    and not self._worker_stop.is_set()
                    and not self._worker_done
                ):
                    self._queue_cond.wait(timeout=0.2)

                if self.closed:
                    break

                if self._queue:
                    chunk_to_take = self._drain_queue_locked(remaining)
                else:
                    worker_err = self._error

            if not chunk_to_take:
                if self.position < self.file_size:
                    msg = (
                        f"Google Drive stream ended prematurely: {worker_err}"
                        if worker_err
                        else "Google Drive stream ended prematurely"
                    )
                    if worker_err:
                        raise OSError(msg) from worker_err
                    raise OSError(msg)
                break

            result.extend(chunk_to_take)
            remaining -= len(chunk_to_take)
            self.position += len(chunk_to_take)

        return bytes(result)

    def seek(self, offset: int, whence: int = os.SEEK_SET) -> int:
        """Moves stream position. Restarts prefetch worker if non-sequential."""
        with self._queue_lock:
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

            self.position = target

        self._start_prefetch_worker(target)
        return self.position

    def tell(self) -> int:
        """Returns current stream offset."""
        return self.position

    def close(self) -> None:
        """Closes the stream and terminates the prefetch worker."""
        with self._queue_lock:
            if self.closed:
                return
            self.closed = True
            self._worker_stop.set()
            self._worker_thread = None
            self._queue_cond.notify_all()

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
        self._db_initialized = False
        if init_db:
            self._init_db()

    @staticmethod
    def _dedupe_roots(roots: Sequence[tuple[str, str]]) -> list[tuple[str, str]]:
        """Deduplicates (root_folder_id, virtual_root_name) pairs keeping the first entry per root ID."""
        seen: set[str] = set()
        deduped: list[tuple[str, str]] = []
        for root_id, vname in roots:
            if not root_id or root_id in seen:
                continue
            seen.add(root_id)
            deduped.append((root_id, vname))
        return deduped

    def _fetch_json(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        max_retries: int = 4,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, Any]:
        """Fetches JSON from Drive API via the shared retryable auth transport."""
        del headers
        return self.auth._request_json(url, max_retries=max_retries, cancel_event=cancel_event)

    def get_start_page_token(
        self,
        headers: dict[str, str] | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Fetches the current Google Drive changes startPageToken."""
        url = "https://www.googleapis.com/drive/v3/changes/startPageToken?supportsAllDrives=true"
        data = self._fetch_json(url, headers, cancel_event=cancel_event)
        return str(data["startPageToken"])

    def _get_changes_start_token(
        self,
        headers: dict[str, str] | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """Fetches the current Google Drive changes startPageToken."""
        return self.get_start_page_token(headers, cancel_event=cancel_event)

    def _ensure_db_initialized(self) -> None:
        if not self._db_initialized or not self.db_path.is_file():
            self._init_db()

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
        self._db_initialized = True

    def fetch_folder_graph(
        self,
        headers: dict[str, str] | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> dict[str, tuple[str, tuple[str, ...]]]:
        """Fetches all accessible non-trashed Drive folders as id -> (name, parents)."""
        _check_cancelled(cancel_event)
        if self._cache_folders and self._folders_cache is not None:
            return self._folders_cache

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
            _check_cancelled(cancel_event)
            if page_token:
                folder_params["pageToken"] = page_token
            else:
                folder_params.pop("pageToken", None)
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(folder_params)}"
            data = self._fetch_json(url, headers, cancel_event=cancel_event)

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

    @staticmethod
    def _build_children_map(
        folder_graph: dict[str, tuple[str, tuple[str, ...]]]
    ) -> dict[str, list[tuple[str, str]]]:
        """Builds a single-pass parent -> [(child_id, child_name)] adjacency map."""
        children_by_parent: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
        for fid, (fname, fparents) in folder_graph.items():
            if fparents:
                children_by_parent[fparents[0]].append((fid, fname))
        return children_by_parent

    def _discover_external_subfolders(
        self,
        seed_folders: Sequence[tuple[str, str, str]],
        folder_map: dict[str, tuple[str, str]],
        external_folder_ids: set[str],
        *,
        boundary_root_ids: AbstractSet[str] = frozenset(),
        cancel_event: threading.Event | None = None,
    ) -> None:
        """Runs parent-chunked BFS folder discovery for roots absent from the global folder graph."""
        frontier: list[tuple[str, str, str]] = list(seed_folders)
        visited: set[str] = {fid for fid, _, _ in seed_folders}

        while frontier:
            _check_cancelled(cancel_event)
            batch_by_id = {fid: (root_id, vpath) for fid, root_id, vpath in frontier}
            frontier_ids = list(batch_by_id.keys())
            next_frontier: list[tuple[str, str, str]] = []

            for i in range(0, len(frontier_ids), 25):
                _check_cancelled(cancel_event)
                chunk = frontier_ids[i:i + 25]
                query = (
                    f"({' or '.join(f'{chr(39)}{fid}{chr(39)} in parents' for fid in chunk)}) "
                    "and trashed = false and mimeType = 'application/vnd.google-apps.folder'"
                )
                params: dict[str, Any] = {
                    "q": query,
                    "pageSize": "1000",
                    "fields": "nextPageToken,files(id,name,parents)",
                    "supportsAllDrives": "true",
                    "includeItemsFromAllDrives": "true",
                }
                page_token = None
                while True:
                    _check_cancelled(cancel_event)
                    if page_token:
                        params["pageToken"] = page_token
                    else:
                        params.pop("pageToken", None)
                    url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
                    data = self._fetch_json(url, cancel_event=cancel_event)
                    for item in data.get("files", []):
                        child_id = item["id"]
                        if child_id in visited:
                            continue
                        parents = item.get("parents", [])
                        pid = parents[0] if parents else None
                        if not pid or pid not in batch_by_id:
                            continue
                        root_id, parent_vpath = batch_by_id[pid]
                        # Never steal another configured root or any folder already mapped to another root
                        if (child_id in boundary_root_ids and child_id != root_id) or (
                            child_id in folder_map and folder_map[child_id][0] != root_id
                        ):
                            continue
                        child_name = item.get("name", "Untitled")
                        child_vpath = f"{parent_vpath}\\{child_name}"
                        visited.add(child_id)
                        folder_map[child_id] = (root_id, child_vpath)
                        external_folder_ids.add(child_id)
                        next_frontier.append((child_id, root_id, child_vpath))

                    page_token = data.get("nextPageToken")
                    if not page_token:
                        break

            frontier = next_frontier

    def build_roots_folder_map(
        self,
        roots: Sequence[tuple[str, str]],
        folder_graph: dict[str, tuple[str, tuple[str, ...]]] | None = None,
        *,
        external_roots: set[str] | None = None,
        removed_roots: set[str] | None = None,
        excluded_root_ids: AbstractSet[str] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[dict[str, tuple[str, str]], set[str]]:
        """Maps all folders descending from roots as folder_id -> (root_folder_id, virtual_path)."""
        deduped = self._dedupe_roots(roots)
        if not deduped:
            return ({}, set())

        _check_cancelled(cancel_event)
        if folder_graph is None:
            folder_graph = self.fetch_folder_graph(cancel_event=cancel_event)

        children_by_parent = self._build_children_map(folder_graph)
        folder_map: dict[str, tuple[str, str]] = {}
        external_folder_ids: set[str] = set()
        external_seed_set = set(external_roots or ())
        removed_root_set = set(removed_roots or ())
        configured_root_ids = {rid for rid, _vname in deduped}
        boundary_root_ids = configured_root_ids | set(excluded_root_ids or ())
        external_seeds: list[tuple[str, str, str]] = []

        for root_id, virtual_root_name in deduped:
            if root_id in removed_root_set:
                continue
            folder_map[root_id] = (root_id, virtual_root_name)
            queue_bfs: collections.deque[tuple[str, str]] = collections.deque([(root_id, virtual_root_name)])
            while queue_bfs:
                curr_id, curr_vpath = queue_bfs.popleft()
                for child_id, child_name in children_by_parent.get(curr_id, ()):
                    # Never descend into another configured/excluded root so each root owns its subtree boundary
                    if child_id in folder_map or (child_id in boundary_root_ids and child_id != root_id):
                        continue
                    child_vpath = f"{curr_vpath}\\{child_name}"
                    folder_map[child_id] = (root_id, child_vpath)
                    queue_bfs.append((child_id, child_vpath))

            if root_id in external_seed_set or root_id not in folder_graph:
                external_folder_ids.add(root_id)
                external_seeds.append((root_id, root_id, virtual_root_name))

        if external_seeds:
            self._discover_external_subfolders(
                external_seeds,
                folder_map,
                external_folder_ids,
                boundary_root_ids=boundary_root_ids,
                cancel_event=cancel_event,
            )

        return (folder_map, external_folder_ids)

    def _build_file_row(
        self,
        item: dict[str, Any],
        parent_id: str,
        parent_path: str,
        root_folder_id: str | None,
    ) -> tuple[Any, ...]:
        """Constructs a 13-column FileRow tuple for a Drive file item."""
        item_id = item["id"]
        item_name = item.get("name", "Untitled")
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
            parent_id,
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
            root_folder_id,
        )

    def _parse_file_row_from_map(
        self,
        item: dict[str, Any],
        folder_map: dict[str, tuple[str, str]],
    ) -> tuple[Any, ...] | None:
        """Constructs a 13-column FileRow tuple if item's parent belongs to folder_map."""
        parents = item.get("parents", [])
        pid = parents[0] if parents else None
        if not pid or pid not in folder_map:
            return None
        root_folder_id, parent_path = folder_map[pid]
        return self._build_file_row(item, pid, parent_path, root_folder_id)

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
        return self._build_file_row(item, pid, folder_paths[pid], root_folder_id)

    def _iter_root_file_pages(
        self,
        folder_map: dict[str, tuple[str, str]],
        external_folder_ids: set[str],
        *,
        include_full_rows: bool,
        cancel_event: threading.Event | None = None,
    ) -> Iterator[list[dict[str, Any]]]:
        """Streams Drive API file pages across all normal and external folders in one shared pass."""
        normal_fids = [fid for fid in folder_map if fid not in external_folder_ids]
        queries: list[str] = []

        if normal_fids:
            if len(normal_fids) <= 150:
                queries.extend(
                    f"({' or '.join(f'{chr(39)}{fid}{chr(39)} in parents' for fid in normal_fids[i:i + 25])}) "
                    "and trashed = false and mimeType != 'application/vnd.google-apps.folder'"
                    for i in range(0, len(normal_fids), 25)
                )
            else:
                queries.append("trashed = false and mimeType != 'application/vnd.google-apps.folder'")

        if external_folder_ids:
            ext_fids = sorted(external_folder_ids)
            queries.extend(
                f"({' or '.join(f'{chr(39)}{fid}{chr(39)} in parents' for fid in ext_fids[i:i + 25])}) "
                "and trashed = false and mimeType != 'application/vnd.google-apps.folder'"
                for i in range(0, len(ext_fids), 25)
            )

        fields = (
            "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)"
            if include_full_rows
            else "nextPageToken,files(id,name,parents)"
        )

        for query in queries:
            _check_cancelled(cancel_event)
            file_params: dict[str, Any] = {
                "q": query,
                "pageSize": "1000",
                "fields": fields,
                "supportsAllDrives": "true",
                "includeItemsFromAllDrives": "true",
            }
            page_token = None
            while True:
                _check_cancelled(cancel_event)
                if page_token:
                    file_params["pageToken"] = page_token
                else:
                    file_params.pop("pageToken", None)
                url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(file_params)}"
                data = self._fetch_json(url, cancel_event=cancel_event)
                yield data.get("files", [])
                page_token = data.get("nextPageToken")
                if not page_token:
                    break

    def scan_roots_metadata(
        self,
        roots: Sequence[tuple[str, str]],
        *,
        folder_graph: dict[str, tuple[str, tuple[str, ...]]] | None = None,
        external_roots: set[str] | None = None,
        excluded_root_ids: AbstractSet[str] | None = None,
        start_page_token: str | None = None,
        include_full_rows: bool = False,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
    ) -> tuple[str, list[Any], dict[str, tuple[str, str]]]:
        """Scans all roots in one shared pass, returning (start_page_token, items, folder_map)."""
        _check_cancelled(cancel_event)
        deduped = self._dedupe_roots(roots)
        if start_page_token is None:
            start_page_token = self.get_start_page_token(cancel_event=cancel_event)
        if not deduped:
            return (start_page_token, [], {})

        folder_map, external_folder_ids = self.build_roots_folder_map(
            deduped,
            folder_graph=folder_graph,
            external_roots=external_roots,
            excluded_root_ids=excluded_root_ids,
            cancel_event=cancel_event,
        )

        items: list[Any] = []
        seen_file_ids: set[str] = set()
        total_size = 0

        for page_files in self._iter_root_file_pages(
            folder_map,
            external_folder_ids,
            include_full_rows=include_full_rows,
            cancel_event=cancel_event,
        ):
            page_added = 0
            for item in page_files:
                item_id = item.get("id")
                if not item_id or item_id in seen_file_ids:
                    continue
                if include_full_rows:
                    row = self._parse_file_row_from_map(item, folder_map)
                    if row is None:
                        continue
                    seen_file_ids.add(item_id)
                    items.append(row)
                    total_size += row[4]
                    page_added += 1
                else:
                    parents = item.get("parents", [])
                    pid = parents[0] if parents else None
                    if not pid or pid not in folder_map:
                        continue
                    seen_file_ids.add(item_id)
                    item_name = item.get("name", "Untitled")
                    items.append((f"{folder_map[pid][1]}\\{item_name}", item_id))
                    page_added += 1

            if page_added and progress_cb is not None:
                try:
                    progress_cb(len(items), total_size)
                except Exception:
                    pass

        return (start_page_token, items, folder_map)

    def list_folder_virtual_files(
        self,
        root_folder_id: str,
        target_virtual_name: str,
        headers: dict[str, str] | None = None,
    ) -> list[tuple[str, str]]:
        """Lists live (virtual_path, file_id) pairs under root_folder_id, failing closed on errors."""
        del headers
        _token, items, _folder_map = self.scan_roots_metadata(
            [(root_folder_id, target_virtual_name)], include_full_rows=False
        )
        return items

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
        if not self.db_path.is_file():
            return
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
        headers: dict[str, str] | None = None,
        *,
        cancel_event: threading.Event | None = None,
    ) -> list[tuple[Any, ...]]:
        """Fetches live non-folder files directly inside folder_id."""
        params: dict[str, Any] = {
            "q": f"'{folder_id}' in parents and trashed = false and mimeType != 'application/vnd.google-apps.folder'",
            "pageSize": "1000",
            "fields": "nextPageToken,files(id,name,parents,size,mimeType,modifiedTime,createdTime)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        rows: list[tuple[Any, ...]] = []
        page_token = None
        while True:
            _check_cancelled(cancel_event)
            if page_token:
                params["pageToken"] = page_token
            else:
                params.pop("pageToken", None)
            url = f"https://www.googleapis.com/drive/v3/files?{urllib.parse.urlencode(params)}"
            data = self._fetch_json(url, headers, cancel_event=cancel_event)
            for item in data.get("files", []):
                row = self._parse_file_row(item, folder_paths, root_folder_id=root_folder_id)
                if row:
                    rows.append(row)
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        return rows

    def write_indexed_rows(
        self,
        roots: Sequence[tuple[str, str]],
        rows: Sequence[tuple[Any, ...]],
        start_page_token: str,
        folder_map: dict[str, tuple[str, str]] | None = None,
        *,
        commit_batch_size: int = 5000,
    ) -> int:
        """Writes pre-fetched FileRow tuples for roots in batched commits, pruning stale rows."""
        deduped = self._dedupe_roots(roots)
        if not deduped:
            return 0

        self._ensure_db_initialized()
        incoming_root_ids = {root_id for root_id, _vname in deduped}
        filtered_rows = [row for row in rows if len(row) >= 13 and row[12] in incoming_root_ids]

        seen_ids_by_root: dict[str, set[str]] = {root_id: set() for root_id, _vname in deduped}
        folder_paths_by_root: dict[str, dict[str, str]] = {
            root_id: {root_id: vname} for root_id, vname in deduped
        }
        if folder_map:
            for fid, (rid, vpath) in folder_map.items():
                if rid in folder_paths_by_root:
                    folder_paths_by_root[rid][fid] = vpath

        for row in filtered_rows:
            rid = row[12]
            seen_ids_by_root[rid].add(row[0])
            folder_paths_by_root[rid].setdefault(row[1], "")

        iso_now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        batch_size = max(1, commit_batch_size)

        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        with contextlib.closing(conn):
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")

            for i in range(0, len(filtered_rows), batch_size):
                conn.executemany(self._UPSERT_FILES_SQL, filtered_rows[i:i + batch_size])
                conn.commit()

            state_updates: list[tuple[str, str]] = []
            for root_id, vname in deduped:
                self._prune_stale_rows(
                    conn,
                    root_id,
                    vname,
                    folder_paths_by_root[root_id],
                    seen_ids_by_root[root_id],
                )
                state_updates.append((f"last_sync_{root_id}", iso_now))
                state_updates.append((f"changes_token_{root_id}", start_page_token))

            conn.executemany("INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)", state_updates)
            conn.commit()

        return len(filtered_rows)

    def index_folders_batch(
        self,
        roots: Sequence[tuple[str, str]],
        *,
        folder_graph: dict[str, tuple[str, tuple[str, ...]]] | None = None,
        external_roots: set[str] | None = None,
        excluded_root_ids: AbstractSet[str] | None = None,
        start_page_token: str | None = None,
        cancel_event: threading.Event | None = None,
        progress_cb: Callable[[int, int], None] | None = None,
        commit_batch_size: int = 5000,
    ) -> int:
        """Streams a single-sweep batch index for multiple roots using one persistent SQLite connection."""
        deduped = self._dedupe_roots(roots)
        if not deduped:
            return 0

        _check_cancelled(cancel_event)
        self._ensure_db_initialized()
        start_sync_time = datetime.now(timezone.utc)

        # Capture the changes token before scanning so mid-scan mutations replay on next sync
        if start_page_token is None:
            start_page_token = self.get_start_page_token(cancel_event=cancel_event)
        folder_map, external_folder_ids = self.build_roots_folder_map(
            deduped,
            folder_graph=folder_graph,
            external_roots=external_roots,
            excluded_root_ids=excluded_root_ids,
            cancel_event=cancel_event,
        )

        folder_paths_by_root: dict[str, dict[str, str]] = {
            root_id: {root_id: vname} for root_id, vname in deduped
        }
        for fid, (rid, vpath) in folder_map.items():
            if rid in folder_paths_by_root:
                folder_paths_by_root[rid][fid] = vpath

        seen_ids_by_root: dict[str, set[str]] = {root_id: set() for root_id, _vname in deduped}
        seen_file_ids: set[str] = set()
        pending_rows: list[tuple[Any, ...]] = []
        total_indexed = 0
        total_size = 0
        batch_size = max(1, commit_batch_size)

        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        with contextlib.closing(conn):
            conn.execute("PRAGMA busy_timeout = 30000")
            conn.execute("PRAGMA synchronous = NORMAL")

            for page_files in self._iter_root_file_pages(
                folder_map,
                external_folder_ids,
                include_full_rows=True,
                cancel_event=cancel_event,
            ):
                page_added = 0
                for item in page_files:
                    item_id = item.get("id")
                    if not item_id or item_id in seen_file_ids:
                        continue
                    row = self._parse_file_row_from_map(item, folder_map)
                    if row is None:
                        continue
                    seen_file_ids.add(item_id)
                    seen_ids_by_root[row[12]].add(item_id)
                    pending_rows.append(row)
                    total_indexed += 1
                    total_size += row[4]
                    page_added += 1

                if len(pending_rows) >= batch_size:
                    conn.executemany(self._UPSERT_FILES_SQL, pending_rows)
                    conn.commit()
                    pending_rows.clear()

                if page_added and progress_cb is not None:
                    try:
                        progress_cb(total_indexed, total_size)
                    except Exception:
                        pass

            if pending_rows:
                conn.executemany(self._UPSERT_FILES_SQL, pending_rows)
                conn.commit()
                pending_rows.clear()

            iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")
            state_updates: list[tuple[str, str]] = []
            for root_id, vname in deduped:
                self._prune_stale_rows(
                    conn,
                    root_id,
                    vname,
                    folder_paths_by_root[root_id],
                    seen_ids_by_root[root_id],
                )
                state_updates.append((f"last_sync_{root_id}", iso_now))
                state_updates.append((f"changes_token_{root_id}", start_page_token))

            conn.executemany("INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)", state_updates)
            conn.commit()

        return total_indexed

    def index_folder(
        self,
        root_folder_id: str,
        virtual_root_name: str = "Cloud",
        progress_callback: Callable[[int, int], None] | None = None
    ) -> int:
        """Fast batch indexing of Google Drive folder hierarchy and audio metadata."""
        return self.index_folders_batch(
            [(root_folder_id, virtual_root_name)],
            progress_cb=progress_callback,
        )

    def has_drive_changes(
        self,
        page_token: str,
        *,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, str | None]:
        """Lightweight fail-closed check for whether any Drive changes occurred since page_token."""
        _check_cancelled(cancel_event)
        params = {
            "pageToken": page_token,
            "pageSize": "1",
            "fields": "nextPageToken,newStartPageToken,changes(fileId)",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
            "includeRemoved": "true",
        }
        url = f"https://www.googleapis.com/drive/v3/changes?{urllib.parse.urlencode(params)}"
        try:
            data = self._fetch_json(url, cancel_event=cancel_event)
        except urllib.error.HTTPError as err:
            if err.code == 410:
                return (True, None)
            raise

        if not data.get("changes") and not data.get("nextPageToken") and "newStartPageToken" in data:
            return (False, str(data["newStartPageToken"]))
        return (True, None)

    def sync_changes_batch(
        self,
        roots: Sequence[tuple[str, str]],
        *,
        cancel_event: threading.Event | None = None,
    ) -> int:
        """Incrementally syncs multiple roots by grouping identical changes tokens into one API poll."""
        deduped = self._dedupe_roots(roots)
        if not deduped:
            return 0

        _check_cancelled(cancel_event)
        self._ensure_db_initialized()

        tokens_by_root: dict[str, str | None] = {}
        with open_gdrive_db(self.db_path) as conn:
            for root_id, _vname in deduped:
                row = conn.execute(
                    "SELECT val FROM sync_state WHERE key = ?",
                    (f"changes_token_{root_id}",),
                ).fetchone()
                tokens_by_root[root_id] = row[0] if row else None

        uninitialized_roots: list[tuple[str, str]] = []
        token_groups: dict[str, list[tuple[str, str]]] = collections.defaultdict(list)
        for root_id, vname in deduped:
            tok = tokens_by_root.get(root_id)
            if not tok:
                uninitialized_roots.append((root_id, vname))
            else:
                token_groups[tok].append((root_id, vname))

        all_synced_root_ids = {rid for rid, _vname in deduped}
        total_changed = 0
        expired_roots: list[tuple[str, str]] = []

        # Poll ALL initialized token groups FIRST before any folder_graph fetch or full batch index
        if token_groups:
            initialized_roots = [pair for grp in token_groups.values() for pair in grp]
            initialized_root_ids = {rid for rid, _vname in initialized_roots}
            polled_groups: list[tuple[set[str], list[tuple[str, str]], list[dict[str, Any]], str | None]] = []
            candidate_removed_roots: set[str] = set()
            any_changes = False

            for changes_token, group_roots in token_groups.items():
                _check_cancelled(cancel_event)
                group_root_ids = {rid for rid, _vname in group_roots}
                params: dict[str, Any] = {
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

                group_changes: list[dict[str, Any]] = []
                new_start_token: str | None = None
                token_expired = False
                page_token: str | None = changes_token

                while page_token:
                    _check_cancelled(cancel_event)
                    params["pageToken"] = page_token
                    url = f"https://www.googleapis.com/drive/v3/changes?{urllib.parse.urlencode(params)}"
                    try:
                        data = self._fetch_json(url, cancel_event=cancel_event)
                    except urllib.error.HTTPError as err:
                        if err.code == 410:
                            token_expired = True
                            break
                        raise

                    for change in data.get("changes", []):
                        file_id = change.get("fileId")
                        if not file_id:
                            continue
                        any_changes = True
                        item = change.get("file") or {}
                        if (change.get("removed") or item.get("trashed")) and file_id in initialized_root_ids:
                            candidate_removed_roots.add(file_id)
                        group_changes.append(change)

                    if "newStartPageToken" in data:
                        new_start_token = str(data["newStartPageToken"])
                        break
                    page_token = data.get("nextPageToken")

                if token_expired:
                    expired_roots.extend(group_roots)
                else:
                    polled_groups.append((group_root_ids, group_roots, group_changes, new_start_token))

            removed_roots: set[str] = set()
            full_folder_map: dict[str, tuple[str, str]] = {}
            if any_changes:
                # Fetch a fresh folder graph AFTER polling changes.list so moves/removals are never missed
                self._folders_cache = None
                folder_graph = self.fetch_folder_graph(cancel_event=cancel_event)
                removed_roots = {rid for rid in candidate_removed_roots if rid not in folder_graph}
                full_folder_map, _ext = self.build_roots_folder_map(
                    deduped,
                    folder_graph=folder_graph,
                    removed_roots=removed_roots,
                    excluded_root_ids=all_synced_root_ids,
                    cancel_event=cancel_event,
                )

            start_sync_time = datetime.now(timezone.utc)
            iso_now = start_sync_time.strftime("%Y-%m-%dT%H:%M:%SZ")

            conn = sqlite3.connect(str(self.db_path), timeout=30.0)
            with contextlib.closing(conn):
                conn.execute("PRAGMA busy_timeout = 30000")
                conn.execute("PRAGMA synchronous = NORMAL")
                conn.execute("CREATE TEMP TABLE IF NOT EXISTS _batch_roots (root_id TEXT PRIMARY KEY)")

                if expired_roots:
                    conn.executemany(
                        "DELETE FROM sync_state WHERE key = ?",
                        [(f"changes_token_{rid}",) for rid, _vname in expired_roots],
                    )
                    conn.commit()

                for group_root_ids, _group_roots, group_changes, new_start_token in polled_groups:
                    _check_cancelled(cancel_event)
                    upsert_rows: list[tuple[Any, ...]] = []
                    delete_ids: list[tuple[str]] = []
                    moved_out_ids: list[tuple[str]] = []
                    changed_folders: set[str] = set()
                    folder_changed = bool(group_root_ids & removed_roots)

                    for change in group_changes:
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
                            if file_id in full_folder_map:
                                changed_folders.add(file_id)
                            continue

                        row = self._parse_file_row_from_map(item, full_folder_map)
                        if row is not None:
                            upsert_rows.append(row)
                        else:
                            moved_out_ids.append((file_id,))

                    if changed_folders:
                        fetched_folders: set[str] = set()
                        folder_paths_by_root: dict[str, dict[str, str]] = collections.defaultdict(dict)
                        for fid, (rid, vpath) in full_folder_map.items():
                            folder_paths_by_root[rid][fid] = vpath

                        def _has_rows_for_root(fid: str, expected_root_id: str) -> bool:
                            return conn.execute(
                                "SELECT 1 FROM files WHERE folder_id = ? AND root_folder_id = ? LIMIT 1",
                                (fid, expected_root_id),
                            ).fetchone() is not None

                        def _has_any_rows(fid: str) -> bool:
                            return conn.execute(
                                "SELECT 1 FROM files WHERE folder_id = ? LIMIT 1",
                                (fid,),
                            ).fetchone() is not None

                        for cfid in changed_folders:
                            crid, cvpath = full_folder_map[cfid]
                            if cfid in fetched_folders or _has_rows_for_root(cfid, crid):
                                continue
                            # If rows already exist under another synced root, reconciliation updates root_folder_id
                            if _has_any_rows(cfid):
                                continue
                            prefix = f"{cvpath}\\"
                            root_fpaths = folder_paths_by_root[crid]
                            targets = [cfid] + [
                                dfid for dfid, dvpath in root_fpaths.items()
                                if dfid not in fetched_folders
                                and dvpath.startswith(prefix)
                                and not _has_any_rows(dfid)
                            ]
                            for target_fid in targets:
                                if target_fid not in fetched_folders:
                                    fetched_folders.add(target_fid)
                                    upsert_rows.extend(
                                        self._fetch_folder_files(
                                            target_fid, root_fpaths, crid, cancel_event=cancel_event
                                        )
                                    )

                    conn.execute("DELETE FROM _batch_roots")
                    conn.executemany(
                        "INSERT INTO _batch_roots (root_id) VALUES (?)",
                        [(rid,) for rid in group_root_ids],
                    )

                    changed_count = len(upsert_rows)
                    if upsert_rows:
                        for i in range(0, len(upsert_rows), 5000):
                            conn.executemany(self._UPSERT_FILES_SQL, upsert_rows[i:i + 5000])
                    if delete_ids:
                        cursor = conn.executemany("DELETE FROM files WHERE file_id = ?", delete_ids)
                        changed_count += max(cursor.rowcount, 0)
                    if moved_out_ids:
                        cursor = conn.executemany(
                            "DELETE FROM files WHERE file_id = ? AND root_folder_id IN (SELECT root_id FROM _batch_roots)",
                            moved_out_ids,
                        )
                        changed_count += max(cursor.rowcount, 0)

                    if folder_changed:
                        pruned_ids: list[tuple[str]] = []
                        relocated_rows: list[tuple[str, str, str]] = []
                        reconcile_roots = group_root_ids | (all_synced_root_ids if changed_folders else set())
                        conn.execute("DELETE FROM _batch_roots")
                        conn.executemany(
                            "INSERT INTO _batch_roots (root_id) VALUES (?)",
                            [(rid,) for rid in reconcile_roots],
                        )
                        for fid, folder_id, vpath, name, cur_root_id in conn.execute(
                            "SELECT file_id, folder_id, virtual_path, name, root_folder_id FROM files "
                            "WHERE root_folder_id IN (SELECT root_id FROM _batch_roots)"
                        ):
                            entry = full_folder_map.get(folder_id)
                            if entry is None:
                                pruned_ids.append((fid,))
                            else:
                                new_root_id, parent_vpath = entry
                                expected_vpath = f"{parent_vpath}\\{name}"
                                if vpath != expected_vpath or cur_root_id != new_root_id:
                                    relocated_rows.append((expected_vpath, new_root_id, fid))

                        if pruned_ids:
                            conn.executemany("DELETE FROM files WHERE file_id = ?", pruned_ids)
                            changed_count += len(pruned_ids)
                        if relocated_rows:
                            conn.executemany(
                                "UPDATE files SET virtual_path = ?, root_folder_id = ? WHERE file_id = ?",
                                relocated_rows,
                            )
                            changed_count += len(relocated_rows)

                    group_removed = group_root_ids & removed_roots
                    if group_removed:
                        cursor = conn.executemany(
                            "DELETE FROM files WHERE root_folder_id = ? OR folder_id = ?",
                            [(rid, rid) for rid in group_removed],
                        )
                        changed_count += max(cursor.rowcount, 0)

                    state_updates: list[tuple[str, str]] = []
                    for rid in group_root_ids:
                        state_updates.append((f"last_sync_{rid}", iso_now))
                        if new_start_token:
                            state_updates.append((f"changes_token_{rid}", new_start_token))
                    conn.executemany("INSERT OR REPLACE INTO sync_state (key, val) VALUES (?, ?)", state_updates)
                    conn.commit()
                    total_changed += changed_count

        roots_to_reindex = uninitialized_roots + expired_roots
        if roots_to_reindex:
            # Capture startPageToken strictly BEFORE fetching a fresh folder_graph; enforce all root boundaries
            self._folders_cache = None
            reindex_start_token = self.get_start_page_token(cancel_event=cancel_event)
            total_changed += self.index_folders_batch(
                roots_to_reindex,
                folder_graph=None,
                excluded_root_ids=all_synced_root_ids,
                start_page_token=reindex_start_token,
                cancel_event=cancel_event,
            )

        return total_changed

    def sync_recent_changes(
        self,
        root_folder_id: str,
        virtual_root_name: str = "Cloud"
    ) -> int:
        """Incrementally syncs added, modified, moved, or deleted files via the Drive changes feed."""
        return self.sync_changes_batch([(root_folder_id, virtual_root_name)])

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
