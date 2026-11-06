# Nicotine+ Cloud

Nicotine+ Cloud extends the Nicotine+ Soulseek client with native Google Drive storage integration. It shares files stored in Google Drive folders directly to the Soulseek peer-to-peer network using HTTP Range streaming, without downloading files to local storage or mounting virtual file systems.

## Nicotine+

Nicotine+ Cloud is built on [Nicotine+](NICOTINE+.md), the graphical Python and GTK client for the Soulseek network. All standard Soulseek protocols, search indexing, chat systems, and transfer queue rules are preserved from upstream.

## How it works

- **Local metadata cache.** Shared Google Drive folder trees and audio metadata are indexed into a local SQLite database (`gdrive_metadata.db`) operating in WAL mode. Lookups use a case-insensitive virtual path index (`COLLATE NOCASE`), keeping search and transfer lookup latency under 1 ms and reducing metadata API lookups during peer browsing.
- **Seekable HTTP streaming.** When a peer requests a cloud file, Nicotine+ opens a `GoogleDriveStream` rather than reading from disk. The stream prefetches data over HTTP Range requests into a 4 MB RAM ring buffer. Non-sequential seeks restart the prefetch thread in the background without blocking the client network thread.
- **Incremental synchronization.** Rescans inspect only items modified, created, or trashed since the last sync timestamp. Full folder rescans only run when explicitly requested via share rebuilds.
- **Token caching.** A shared authentication instance reuses OAuth2 access tokens across all active upload streams and refreshes them only when expired.

## Setup

1. **Obtain credentials.** Create a Google Cloud service account key in JSON format with read-only Drive permissions (`https://www.googleapis.com/auth/drive.readonly`). Share your target Google Drive folders with the service account email.
2. **Install credentials.** Save the key as `service_account.json` in the repository root or Nicotine+ data directory (`%APPDATA%\nicotine\`). Alternatively, select the key file directly using the **Browse…** button in the Google Drive Share dialog.
3. **Add a share.** Navigate to `Preferences > Shares`, click the **Google Drive…** button, choose an accessible shared folder from the dropdown (or enter a folder ID), specify the virtual share name, and click **Add Share**.

## Building launchers

The repository includes a C# launcher (`tools/NicotineLauncher.cs`) that attaches to MSYS2 UCRT64 Python and routes standard console streams.

To compile native executables:

```cmd
build_binary.bat
```

This outputs:
- `Nicotine+.exe` (windowed GUI launcher)
- `nicotine.exe` (console launcher)

## Windows startup

To run Nicotine+ Cloud automatically in the background at Windows startup:

```powershell
powershell -ExecutionPolicy Bypass -File tools/setup_startup.ps1
```

To remove the startup shortcut:

```powershell
powershell -ExecutionPolicy Bypass -File tools/setup_startup.ps1 -Uninstall
```

## Upstream synchronization and maintenance

Procedures for pulling changes from upstream Nicotine+, testing cloud features, and building project binaries.

### 1. Synchronizing upstream changes

1. **Check remotes.** Confirm that `upstream` points to `https://github.com/nicotine-plus/nicotine-plus.git` and fetch upstream branches:
   ```cmd
   git fetch upstream
   ```
2. **Review incoming commits.** Identify what upstream modified and check for overlaps with customized cloud files:
   ```cmd
   git log --oneline HEAD..upstream/master
   ```
3. **Preserve modified hook points.** When merging or rebasing upstream commits, ensure the following integration points are preserved:
   - `pynicotine/shares.py`: `Scanner.scan_gdrive_folder()`, `Shares.get_gdrive_file_id()`, `Shares.virtual2real()` routing for `gdrive://`, `Shares.add_share()`, `Shares.check_shares()`, and `Shares.sync_gdrive_shares()`.
   - `pynicotine/uploads.py`: `Uploads._open_file()` handling of `gdrive://` URIs and `(OSError, RuntimeError)` exceptions.
   - `pynicotine/config.py`: `gdrive_key_path` default configuration entry.
   - `pynicotine/gtkgui/dialogs/preferences.py`: `on_add_gdrive_folder()` and browser link handling for `gdrive://` paths.
   - `pynicotine/gtkgui/ui/settings/shares.ui`: `_add_gdrive_folder_button` toolbar button.

### 2. Testing and validation

1. **Core test suite.** Run the upstream test suite using MSYS2 UCRT64 Python where GTK 4 and PyGObject are installed:
   ```cmd
   C:\tools\msys64\ucrt64\bin\python3.exe -m unittest discover pynicotine/tests
   ```
2. **Shares integration test.** Verify that virtual share resolution maps correctly to `gdrive://{file_id}` and reads remote file bytes:
   ```cmd
   python tools/test_shares_integration.py
   ```
3. **Streaming performance test.** Benchmark upload throughput and seek latency:
   ```cmd
   python tools/test_stream_perf.py
   ```

### 3. Compiling native binaries

Whenever changes to launcher code, assets, or startup scripts occur, recompile the Windows binaries:

```cmd
.\build_binary.bat
```

This compiles `tools/NicotineLauncher.cs` into `Nicotine+.exe` (windowed) and `nicotine.exe` (console) using the system C# compiler (`csc.exe`). Verify that `.\nicotine.exe --version` reports the expected version.

### 4. Integration invariants

- **Stream name encoding.** `GoogleDriveStream.name` must always be `bytes` (`f"gdrive://{file_id}".encode("utf-8")`) so that transfer error handlers in `pynicotine/transfers.py` do not fail on `.decode()`.
- **Non-blocking network thread.** Worker teardown and stream seeks must never execute blocking thread joins on `NetworkThread`. Use per-worker cancellation events.
- **Index collation.** The SQLite virtual path index (`idx_virtual_path`) in `gdrive_metadata.db` must use `COLLATE NOCASE` to ensure searches use binary index scans regardless of peer casing.
- **Shared authentication.** Upload streams must use `get_default_auth()` to reuse cached OAuth2 tokens and prevent redundant token refresh calls.

