# Open work

Everything else is built: core, structured logging, job lifecycle, the GUI, dry-run, start-up diagnostics and the web viewer.

## Performance pass

Run `python main.py --perf-report` after a period of use, compare with the figures below, and optimise only what got slower or is felt as slow. The JSON files are local and gitignored (`perf_baseline_*.json`).

| Measure | 2.0-RC1 (about 60 days of history) | 2.13.2 (94 days) |
| --- | --- | --- |
| `state.db` size | 30.5 MB (about 0.53 MB/day) | 48.0 MB (0.51 MB/day), 5,303 `job_queue` rows |
| Queue summary per repository | 3.1 ms | 5.2 ms |
| Mappings table refresh, database changed | 15.8 ms | 20.6 ms |
| Mappings table refresh, unchanged | 3.6 ms | 0.9 ms |
| 1 s GUI tick | 0.56 ms | 0.66 ms |
| Config load / `mapping.json` load | 0.09 ms / 0.6 ms | not noted |

Worth watching:

- The queue summary as `job_queue` grows: add an index on `repo` if it passes about 50 ms.
- `state.db` growth (`--purge-jobs` and the Database window exist).
- The Completed tab filling up.

## Web viewer, not yet verified

- The Docker image build.
- A real daemon pushing to a viewer on another machine (Debian over the LAN).

## Deliberately not built

- Viewer control buttons, internet access or TLS, a pull mode.
- A restore command for backups (unzip over the originals).
