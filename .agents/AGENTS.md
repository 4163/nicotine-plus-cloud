# Guidelines

Coding standards, architecture rules, and agent workflow.

## Code guidelines
- **Self-documenting code.** Write code that reads clearly on its own. Use descriptive names and flat control flow (early returns over multi-layer nesting). Keep comments minimal and concise. Reserve them for *why*, non-obvious constraints, and maintained module invariants. A short local heading is fine when a file needs to explain an ownership, lifecycle, or persistence rule. Do not add commentary that merely narrates the code.
- **Performance first.** Avoid dynamic evaluations and allocations in hot paths. Cache aggressively.
  *Practical examples for agents (match the pattern to local SQLite indexing and Google Drive HTTP Range streaming):*
  1. **Local SQLite metadata cache.** Peer search and browse lookups hit the local SQLite database (`gdrive_metadata.db`) in WAL mode (`PRAGMA journal_mode = WAL`) using the `idx_virtual_path` index (`COLLATE NOCASE`), keeping lookup latency under 1 ms with zero Google Drive API calls on peer traffic.
  2. **Bounded HTTP Range streaming.** `GoogleDriveStream` prefetches over HTTP `Range` requests into a 4 MB RAM queue (`MAX_BUFFER_CHUNKS = 16`) with backpressure, avoiding full-file downloads or temporary disk buffers.
  3. **Non-blocking seeks and teardown.** Never run blocking thread joins on `NetworkThread` during worker teardown or stream seeks. Use per-worker `threading.Event` cancellation tokens (`stop_event`) so abandoned workers exit cleanly in the background.
  4. **Incremental Drive synchronization.** `sync_recent_changes` queries only items modified, created, or trashed since `last_sync_iso` with `pageSize=1000` and strict `fields` projection. Reserve full folder rescans for explicit share rebuilds.
  5. **Shared OAuth token reuse.** Upload streams reuse `get_default_auth()` to share cached OAuth2 access tokens and refresh them only on expiry.
- **Measure twice, cut once.** Read the surrounding code, verify assumptions, and trace downstream impact before editing so changes land cleanly on the first pass. Prefer small, deliberate changes over broad refactors.
- **Reuse existing helpers.** Before writing new logic, search the codebase for an existing helper that already does the job. Prefer intuitive shared helpers over inlining repeated lines of code for identical operations. If a change duplicates logic across callsites, extract it into a shared helper instead.
- **Work in logical slices.** Prioritize small, precise code changes rather than big blocks to prevent tooling and scope failures, especially during large refactors. Be surgical!
- **YAGNI.** Do not add abstractions, features, or complexity without a clear need.

## Agent behavior
- Read every rule and referenced skill before starting work. Confirm adherence to the user.
- Keep responses concise and focused on the task.
- Follow existing code style and formatting for each directory and its associated files.
- For writing work, read `.agents/skills/unslop/SKILL.md` and follow it even if the harness does not auto-load always-active skills. This applies to docs, prompts, comments, and user-facing copy.

### Guardrails
- **No automated git commits.** Never execute git commit commands or automate commits unless explicitly instructed. The user handles all commits manually or through the commit pipeline.
- **Downstream safety.** When modifying shared helpers, configurations, command-line interfaces, or core abstractions, stop and verify that downstream callers and consumers remain unbroken. Do not rely on speculation.
- **Respect established structure.** Do not move, rename, or reorganize files, folders, or asset paths. Keep changes localized to the files being edited.
- **Preserve behavioral contracts.** Refactors must not alter existing functionality, return types, or output schemas unless there is an explicit functional win.
- **No test harness creation during implementation.** Do not create new test suites or test harnesses while implementation work is in progress. Manual runtime tests carry higher value because test harnesses written against incomplete code are fragile and waste implementation time.
- **No premature finalization.** Never declare work done, implemented, or complete until the user explicitly says so. Do not write completion summaries or treat a slice as finished on your own.

## Cloud integration invariants

- **Stream name encoding.** `GoogleDriveStream.name` must remain `bytes` (`f"gdrive://{file_id}".encode("utf-8")`) so transfer error handlers in `pynicotine/transfers.py` do not fail on `.decode()`.
- **Upstream merge hooks.** Preserve cloud integration points in `pynicotine/shares.py` (`gdrive://` routing, SQLite lookups, incremental rescans), `pynicotine/uploads.py` (cloud readability checks and `GoogleDriveStream` dispatch), `pynicotine/config.py` (`gdrive_key_path`), and `pynicotine/gtkgui/` (Drive folder picker and cloud link handlers) across upstream merges.
- **Test runtime.** Run the upstream unit test suite with MSYS2 UCRT64 Python (`C:\tools\msys64\ucrt64\bin\python3.exe -m unittest discover pynicotine/tests`) where GTK 4 and PyGObject are installed.
- **Launcher binaries.** After modifying `tools/NicotineLauncher.cs`, assets, or startup scripts, rebuild `Nicotine+.exe` and `nicotine.exe` via `build_binary.bat`.
