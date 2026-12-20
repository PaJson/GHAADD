# Downloads

From a notification email to a finished release folder.

## Mailbox

- `modules/mailbox_listener.py`: Ingests incoming notifications, handles initial parsing, and hands tasks off immediately to the job queue.

## Queue worker

- `modules/queue_worker.py`: Core processing daemon engine executing jobs via `PENDING`, `COMPLETED`, `FAILED`, or `SUPERSEDED` lifecycles.
- A fully staged job that a newer notification supersedes is finalized like any other: it gets a `COMPLETED_MOVE` event (so it shows in the Completed tab) plus a `SUPERSEDE_FINALIZE` warning that says why it was finalized by the replacement.
- When a job's folder is finalized (`_finalize_staged_release_folder(connection=, job_id=)`, all four finalize paths) `_record_folder_size` measures it (`asset_downloader.measure_folder`) and ADDS it to `job_queue.folder_bytes` / `folder_files` (`db_manager.add_job_folder_size`, additive because a job can have a quarantined Partial folder as well as its finished one: both are measured after their move; NULL = jobs from before 2.4 or never moved; a failure is a `FOLDER_SIZE` warning, a dry run records nothing).
- `--purge-jobs` copies the measured sizes of the rows it deletes into the `job_size_archive` table first (`db_manager._archive_job_sizes`), and `get_job_folder_sizes` returns rows and archive together, so Stats data volumes survive a purge.
- Measuring is the daemon's job, never the GUI's.
- Not-found wording: a 404 on the release lookup is always worded neutrally ("not found on GitHub", with "attempt N of M"), never "not found yet" or "no longer exists", because the code cannot tell a late tag from a replaced one (a rolling pre-release is usually the latter); a commit lookup answering 404/422 (the tag does not resolve) is an info line without a stored `API` warning (`queue_worker._report_unresolved_commit`, `TAG_DOES_NOT_RESOLVE_REASONS`); other reasons still warn.
- Ending of a job whose release is gone (`_finalize_terminal_skip_job`): files all accounted for = finalized + `PREMATURE_FINALIZE` warning; half staged = Partial folder + Partial event; no file ever seen (`total_items` 0, nothing staged) = closed with no files + `NOTHING_DOWNLOADED` warning (it used to end silently); both paths, the schedule's last attempt and the manual-check one, go through it.

## Asset downloader

- `modules/asset_downloader.py`: Independent component routing downloads via `mapping.json` paths.
- Per-file retries: a dropped connection/timeout gets 3 tries (2 s, 4 s); an HTTP 429/500/502/503/504 gets 4 tries (`HTTP_RETRY_DELAYS` 5/15/30 s, `Retry-After` honoured up to `MAX_RETRY_AFTER_SECONDS`); other HTTP errors (404, 403) are not retried.
- A failed file no longer ends the attempt (the result is FAILED at the end), except after `STOP_AFTER_FAILED_FILES` (2) files in a row that used up their retries, or a write error (`OSError`).
- Before 2.11.2 a 504 failed the file at once and skipped the rest, which on the last re-check finalized a nearly empty folder.
- Lookups: `get_release_data` and `get_release_attestation_url` go through `_get_with_retries` (30 s `API_TIMEOUT`, same schedule); only a 404 returns None (= `release_not_found` SKIP), any other answer after the retries raises `ReleaseLookupError`, which `download_all_assets` turns into a FAILED result (retried at the next re-check, FAILED on the last), `queue_worker` ingest ignores (keeps the email's release type) and `release_fetch` reports; the attestation is optional and a failure there is only a warning.
- `queue_worker._warn_failed_job` records a `JOB_FAILED` warning whenever a job is marked FAILED (both code paths; text from `_failed_job_message`: "failed its last re-check, but earlier checks had all N files" / "X of N files" / "before any file was known", then a pointer to Fetch again; a dry run records nothing); the job is still finalized and still shows in the Completed tab; `JOB_FAILED` is in `WARNING_TYPES` (own tick in Choose warnings…, not silenced by default); `short_retry_pauses()` also cuts `API_TIMEOUT` to 10 s for the smoke test.
- Before 2.11.3 a 504 on the lookup was a terminal SKIP, which on the last re-check closed the job as "release not found".
- Source archives (zipball/tarball, queued after the regular assets) are saved under the name GitHub gives the release page's own archive link plus " (source)" (`_probe_archive_name`: a HEAD on `github.com/<repo>/archive/refs/tags/<tag>.zip`, fallback `_github_archive_name` = repo + tag with a slash as dash and no leading v; the download itself still uses the API `zipball_url`, whose own name differs), and get the release's `created_at` as file time (they send no Last-Modified).
- They are only refreshed when a regular asset was downloaded in the same run.
- Private repositories: an asset's `browser_download_url` (github.com) answers 404 to a token, so a 404 on the HEAD or GET of an asset, with a token set, retries ONCE through the asset's API address (`asset["url"]`, `Accept: application/octet-stream`, `_api_asset_fallback`); public repositories never use it (no extra API calls, which count against the rate limit).
- Known gap: the attestation link is read from the github.com release page (`expanded_assets` HTML), which does not accept a token (it answers 404 for a private repository, while a browser with a login session sees it), so a private repository gets no attestation; `get_release_attestation_url` prints a note (`ATTESTATION_UNREACHABLE_NOTE`) instead of a warning for that 404.
- Enterprise Cloud matters only for CREATING attestations in private repositories, not for this failure (checked live: the API route `/repos/<o>/<r>/attestations/<digest>` also gave 404 for the maintainer's private repo, which has none).
- If a private repository with real attestations turns up, fetch them through that API route (asset `digest`, token needs `repo` or fine-grained Attestations: read).
- Tests `PrivateRepositoryTests`.

## Fetch a release by link

- `modules/release_fetch.py`: queue ONE release by its GitHub link, GUI "Fetch…" button (Polling group, `main_gui.FetchReleaseDialog`, runs in a thread) and CLI `--fetch-release URL [--fetch-keep-rechecks]`.
- `parse_release_url` accepts only `/owner/repo/releases/tag/<tag>` (tags with slashes/percent codes; the releases list, `latest` and a bare repo are refused, so a paste can never mean all releases).
- `fetch_release`: `asset_downloader.get_release_data` must find the release (type Release/Pre-release and GitHub's spelling of the repo come from it), an unmapped repo is added by `mapping_manager.upsert_repository_mapping` (no destination: the Unmapped tab/UNMAPPED warning ask for one, like a notification for an unmapped repo), then `queue_worker.queue_release_job` (the supersede-and-enqueue block shared with the notification ingest) and, by default, `db_manager.finish_job_now` so the next poll is the final check.
- The Skiplist and the Active flag are deliberately ignored (a manual override; `is_repository_active`/`is_release_type_skipped` are only checked at ingest).
- Refused while the daemon shows a cycle in progress (`busy_reason`: the worker would overwrite a superseded job); a running daemon is then asked to poll (`request_poll_now`, in both the GUI's `_on_release_fetched` and the CLI handler; a dry run asks for nothing).
- That is a FULL cycle like Poll now (mailbox ingest and every due job, not only the fetched one; a paused daemon still runs it); the tooltip said "Nothing is polled from the mailbox" until 2.10.1.
- `queue_worker` is imported lazily inside `fetch_release` because it needs the Gmail variables of `.env`; `_make_output_safe` sets `errors="replace"` on stdout/stderr because the GUI (unlike the daemon) does not force UTF-8 and a cp1252 console raised on the checkmark AFTER the job row was written (found in a live run).
- Tests `tests/test_release_fetch.py`.

## Queue reports

- `modules/queue_reports.py`: Queue status/report/CSV output used by the CLI (and a candidate data source for the GUI).
- A job's `downloaded`/`skipped` counters describe its LAST check (later checks find everything unchanged, so a finished job reads `downloaded=0`); the job lines say "last check:" and add `brought_in=13 files / 398.2 MB` from the measured `folder_bytes`/`folder_files` (also `folder_bytes`/`folder_files` in `--json`).
- The counters themselves stay per-check on purpose: the worker's completeness test and the cycle summary rely on that.

## Shared types

- `modules/payload_types.py`: Shared typed structures (e.g. ingest/queue cycle stats).
