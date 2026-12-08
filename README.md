<!--
  SPDX-FileCopyrightText: 2026 Nicotine+ Contributors
  SPDX-License-Identifier: GPL-3.0-or-later
-->

# Nicotine+ Cloud

Nicotine+ Cloud extends the Nicotine+ Soulseek client with native Google Drive storage integration. It shares files stored in Google Drive folders directly to the Soulseek peer-to-peer network over HTTP Range streaming, without downloading files to local disk or mounting virtual file systems.

> This repository is an unofficial fork of [Nicotine+](https://github.com/nicotine-plus/nicotine-plus) and is not affiliated with or endorsed by upstream Nicotine+. Original project documentation is preserved in [NICOTINE+.md](NICOTINE+.md).

## How it works

- **Local metadata cache.** Shared Google Drive folder trees and inferred audio metadata live in a local SQLite database, `gdrive_metadata.db`, running in WAL mode. Lookups use a case-insensitive virtual path index, `COLLATE NOCASE`, keeping search and transfer lookup latency under 1 ms and reducing metadata API lookups during peer browsing.
- **Seekable HTTP streaming.** When a peer requests a cloud file, Nicotine+ opens a `GoogleDriveStream` rather than reading from disk. The stream prefetches data over HTTP Range requests into a 4 MB RAM queue, and non-sequential seeks restart the prefetch worker in the background without blocking the client network thread.
- **Incremental synchronization.** Rescans pull updates through the Google Drive `changes` API feed using a stored change token, falling back to a full scan when no token exists or a token expires. Full folder rescans also run on explicit share rebuilds.
- **Token caching.** A shared authentication instance reuses OAuth2 access tokens across active upload streams and refreshes them only on expiry.

## Sharing scope

Per the [Soulseek rules](https://www.slsknet.org/news/node/681), share only files and Google Drive folders you have permission to share. Virtual folder names, file names, file sizes, and inferred audio metadata are visible to whichever audience you select in `Preferences > Shares`, such as Public, Buddies, or Trusted.

## Setup

### Prerequisites

- **Upstream runtime:** Install upstream Nicotine+ dependencies listed in [DEPENDENCIES.md](doc/DEPENDENCIES.md). On Windows, use MSYS2 UCRT64 for Python, GTK 4, and PyGObject; launchers default to `C:\tools\msys64`, or use `MSYS2_ROOT` when installed elsewhere.
- **Cloud Python packages:** Install `google-auth` and `requests` into the runtime Python environment, plus `google-api-python-client` if running `tools/test_drive_access.py`:
  ```sh
  pip install google-auth requests
  ```
- **Windows launcher compiler:** Building `Nicotine+.exe` and `nicotine.exe` requires the .NET Framework 4 C# compiler, `csc.exe`.

### Adding a Google Drive share

1. **Create a service account key.** Create a Google Cloud service account key in `.json` format with read-only Drive scope, `https://www.googleapis.com/auth/drive.readonly`, and share your target Google Drive folders with that service account email as Viewer.
2. **Provide credentials.** Either place your `.json` key file inside `credentials/` for automatic detection, or open `Preferences > Shares`, click **Google Drive...**, and select any `.json` key file with **Browse...**
3. **Add the share.** Pick an accessible folder from the dropdown or paste a folder URL or ID, set the virtual share name, and click **Add Share**.

Environment overrides `GOOGLE_APPLICATION_CREDENTIALS` and `GDRIVE_TOKEN`, as well as `%APPDATA%\nicotine\service_account.json`, are also supported.

## Windows launchers and startup

Compile `tools/NicotineLauncher.cs` into `Nicotine+.exe` for windowed GUI launches and `nicotine.exe` for console launches:

```cmd
.\build_binary.bat
.\nicotine.exe --version
```

Rebuild these binaries whenever `tools/NicotineLauncher.cs`, icons, or startup scripts change.

To launch Nicotine+ Cloud in the background at Windows startup:

```powershell
powershell -ExecutionPolicy Bypass -File tools/setup_startup.ps1
```

To remove the startup shortcut:

```powershell
powershell -ExecutionPolicy Bypass -File tools/setup_startup.ps1 -Uninstall
```

## Upstream synchronization and maintenance

### 1. Synchronizing upstream changes

1. **Check remotes.** Confirm `upstream` points to `https://github.com/nicotine-plus/nicotine-plus.git` and fetch upstream branches:
   ```cmd
   git fetch upstream
   ```
2. **Review incoming commits.** Check upstream changes for overlaps with cloud-patched files:
   ```cmd
   git log --oneline HEAD..upstream/master
   ```
3. **Preserve cloud integration points.** During merges or rebases, keep cloud hooks intact in these files:
   - `pynicotine/shares.py`: Virtual-to-cloud `gdrive://` path routing, SQLite metadata lookups, incremental rescans, and union share linking.
   - `pynicotine/uploads.py`: Upload candidate readability checks and `GoogleDriveStream` dispatch for cloud URIs.
   - `pynicotine/config.py`: Default `gdrive_key_path` setting.
   - `pynicotine/gtkgui/`: Google Drive folder picker dialog and browser link handlers for cloud paths.
4. **Keep `.github/workflows/` deleted.** Upstream GitHub Actions workflows were intentionally removed on this fork to prevent push email alerts and CI runs. When merging upstream commits that add or edit files under `.github/workflows/`, keep that directory deleted.

### 2. Testing and validation

Copy `tools/tests.json.template` to `tools/tests.json` and fill in your `folder_id`, `virtual_name`, `virtual_path`, and `key_path` to run the live Drive scripts without passing flags each time.

1. **Core test suite.** Run upstream tests with MSYS2 UCRT64 Python, or `%MSYS2_ROOT%\ucrt64\bin\python3.exe` if installed elsewhere:
   ```cmd
   C:\tools\msys64\ucrt64\bin\python3.exe -m unittest discover pynicotine/tests
   ```
2. **Shares integration check.** Always runs synthetic SQLite `gdrive://` resolution and readability checks; automatically runs live `GoogleDriveStream` reads when `tools/tests.json` sets `folder_id` and `gdrive_metadata.db` exists, or when `--live --folder-id <FOLDER_ID>` is passed:
   ```cmd
   C:\tools\msys64\ucrt64\bin\python3.exe tools/test_shares_integration.py
   ```
3. **Drive access and indexing checks.** Verify service account folder access and index your configured Drive folder into `gdrive_metadata.db` using `tools/tests.json`, or pass `--folder-id <FOLDER_ID>` to `test_index_archive.py`:
   ```cmd
   python tools/test_drive_access.py
   C:\tools\msys64\ucrt64\bin\python3.exe tools/test_index_archive.py
   ```
4. **Streaming performance check.** Benchmark upload throughput and seek latency against a Drive file using `tools/tests.json` or `--file-id` / `--ext`:
   ```cmd
   C:\tools\msys64\ucrt64\bin\python3.exe tools/test_stream_perf.py
   ```

### 3. Integration invariants

- **Stream name encoding.** `GoogleDriveStream.name` must stay `bytes`, `f"gdrive://{file_id}".encode("utf-8")`, so transfer error handlers in `pynicotine/transfers.py` do not fail on `.decode()`.
- **Non-blocking network thread.** Worker teardown and stream seeks must never run blocking thread joins on `NetworkThread`. Use per-worker `threading.Event` cancellation tokens.
- **Index collation.** The SQLite `idx_virtual_path` index in `gdrive_metadata.db` must use `COLLATE NOCASE` so peer lookups use index scans regardless of casing.
- **Shared authentication.** Upload streams must use `get_default_auth()` to share cached OAuth2 tokens across concurrent transfers.
