# Guidelines

Coding standards, architecture rules, and agent workflow.

## Code guidelines
- **Self-documenting code.** Write code that reads clearly on its own. Use descriptive names and flat control flow (early returns over multi-layer nesting). Keep comments minimal and concise. Reserve them for *why*, non-obvious constraints, and maintained module invariants. A short local heading is fine when a file needs to explain an ownership, lifecycle, or persistence rule. Do not add commentary that merely narrates the code.
- **Measure twice, cut once.** Read the surrounding code, verify assumptions, and trace downstream impact before editing so changes land cleanly on the first pass. Prefer small, deliberate changes over broad refactors.
- **Reuse existing helpers.** Before writing new logic, search the codebase for an existing helper that already does the job. Prefer intuitive shared helpers over inlining repeated lines of code for identical operations. If a change duplicates logic across callsites, extract it into a shared helper instead.
- **Work in logical slices.** Prioritize small, precise code changes rather than big blocks to prevent tooling and scope failures, especially during large refactors. Be surgical!
- **YAGNI.** Do not add abstractions, features, or complexity without a clear need.

### Performance first
Avoid dynamic evaluations and allocations in hot paths. Cache aggressively. The items below are illustrative examples, not an exhaustive list. Apply what fits the task and carry the same discipline to other hot paths.

1. **Local SQLite metadata cache.** Peer search and browse lookups hit the local SQLite database (`gdrive_metadata.db`) in WAL mode (`PRAGMA journal_mode = WAL`) using the `idx_virtual_path` index (`COLLATE NOCASE`), keeping lookup latency under 1 ms with zero Google Drive API calls on peer traffic.
2. **Bounded HTTP Range streaming.** `GoogleDriveStream` prefetches over HTTP `Range` requests into a 4 MB RAM queue (`MAX_BUFFER_CHUNKS = 16`) with backpressure, avoiding full-file downloads or temporary disk buffers.
3. **Non-blocking seeks and teardown.** Never run blocking thread joins on `NetworkThread` during worker teardown or stream seeks. Use per-worker `threading.Event` cancellation tokens (`stop_event`) so abandoned workers exit cleanly in the background.
4. **Incremental Drive synchronization.** `sync_recent_changes` polls the Google Drive `changes` API feed (`changes_token_*`) with `pageSize=1000` and strict `fields` projection, falling back to `index_folder` when no token exists or on HTTP 410. Reserve explicit full rescans for share rebuilds.
5. **Shared OAuth token reuse.** Upload streams reuse `get_default_auth()` to share cached OAuth2 access tokens and refresh them only on expiry.

## Agent behavior
- Read every rule and referenced skill(s) before proceeding with the session, then confirm adherence.
- Apply `.agents/skills/unslop/SKILL.md` to all writing: docs, prompts, comments, and user-facing copy.
- For documentation edits, write current state only: no change history, migration logs, or "we now..." commentary. Replace stale lines instead of appending clarifications. Trim, split, merge, or reshape sections when text grows dense.

### Guardrails
- **No automated git commits.** Never execute git commit commands or automate commits unless explicitly instructed. The user handles all commits manually or through the commit pipeline.
- **Downstream safety.** When modifying shared code, schemas, configs, or interfaces, trace downstream callers and verify they still work with real checks (typechecks, targeted tests, or runtime runs) rather than speculation.
- **Keep modules decoupled.** Structure code around clean boundaries and extract a focused module when a file outgrows one responsibility rather than letting monoliths accumulate. Avoid unrelated file moves or renames outside the task scope.
- **Preserve behavioral contracts.** Refactors must not alter existing UX or functional behavior, return types, or persisted schemas without a clear UX or performance win. When a contract must change, update all callers and stored-data handling together.
- **Targeted testing.** Run only tests and fast type or syntax checks covering the changed surface during iteration, not the full suite. If no test covers the change, skip unrelated suites. Reserve full suite runs for final verification.
- **No new test harnesses during implementation.** Do not create new test suites or harnesses while implementation is in progress. Runtime tests carry higher value because harnesses written against incomplete code are fragile and waste time. Edit existing tests only when a change breaks them. Running existing test suites, typechecks, or ad-hoc runtime checks to debug active work is allowed.
- **No premature finalization.** Never declare work done, implemented, or complete until the user explicitly says so. Do not write completion summaries or treat a slice as finished on your own.

## Cloud integration invariants

- **Stream name encoding.** `GoogleDriveStream.name` must remain `bytes` (`f"gdrive://{file_id}".encode("utf-8")`) so transfer error handlers in `pynicotine/transfers.py` do not fail on `.decode()`.
- **Upstream merge hooks.** Preserve cloud integration points in `pynicotine/shares.py` (`gdrive://` routing, SQLite lookups, incremental rescans), `pynicotine/uploads.py` (cloud readability checks and `GoogleDriveStream` dispatch), `pynicotine/config.py` (`gdrive_key_path`), and `pynicotine/gtkgui/` (Drive folder picker and cloud link handlers) across upstream merges.
- **Test runtime.** Run the upstream unit test suite with MSYS2 UCRT64 Python (`C:\tools\msys64\ucrt64\bin\python3.exe -m unittest discover pynicotine/tests`) where GTK 4 and PyGObject are installed.
- **Launcher binaries.** After modifying `tools/NicotineLauncher.cs`, assets, or startup scripts, rebuild `Nicotine+.exe` and `nicotine.exe` via `build_binary.bat`.
