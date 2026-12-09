# CI and releases

The short version of the workflow is in `CLAUDE.md`.

## Commit messages and release notes

- **Commit messages and release notes:** write them in Markdown where possible (a short imperative subject line, then a body with bullet lists and `code` names).
- A release is an annotated tag `vX.Y` ("GHAADD X.Y") on a commit that sets `modules/app_info.py` `__version__`; pushing the tag makes the GitHub release by itself (`.github/workflows/release.yml`): the title is "GHAADD X.Y", the **message of the annotated tag is the release notes** and `GHAADD-X.Y.zip` is attached (`git archive` of the tag with an explicit list, in the "Build the zip" step: `main.py`, `main_gui.py`, `modules/`, `assets/`, `viewer/`, `requirements.txt`, `requirements-optional.txt`, `config.example.json`/`mapping.example.json`, `README.md`, `LICENSE`; a new file the app needs at run time must be added to that list).
- So hand over the release notes as raw Markdown inside a fenced code block (use a four-backtick fence; the terminal renders plain Markdown, so a copy would lose the `##`/`-` characters); the user saves them to `GHAADD_RELEASE_NOTES.md` in the project folder (gitignored, so it never gets committed) and runs `git tag -a vX.Y -F GHAADD_RELEASE_NOTES.md --cleanup=verbatim`, then `git push origin vX.Y` (`--cleanup=verbatim` is required: git deletes every line that starts with `#` otherwise, i.e. all Markdown headings).
- The workflow fails, without making a release, on a lightweight tag, an empty tag message or a tag that does not match `__version__`; a release made by mistake is deleted on the GitHub Releases page (and the tag with `git push origin :refs/tags/vX.Y`).

## Release workflow

- **Release workflow (who does what):** Claude works on a branch (never on `main`), bumps `modules/app_info.py` for a release, writes `GHAADD_RELEASE_NOTES.md`, commits, pushes the branch, opens the pull request with `gh pr create` (`gh` is installed; call it by full path `C:\Program Files\GitHub CLI\gh.exe` when a terminal has a stale PATH) and hands over the link to the pull request.
- The maintainer waits for a green CI, squash-merges the PR and deletes the branch.
- Claude then pulls `main`, creates the annotated tag `vX.Y` from the notes (command above) and pushes it, without asking again; afterwards it deletes the local branch.

## Continuous integration

- **Continuous integration:** `.github/workflows/ci.yml` runs on every pull request and every push to `main`: the unit tests on Windows, macOS and Linux with Python 3.11 and 3.14 (Linux under `xvfb`), `python main.py --smoke-test`, and Pyright (must report 0 errors) as a separate job.
- The runner has no `.env`, so the test job sets dummy `GMAIL_USER` / `GMAIL_APP_PASSWORD` (`modules/mailbox_listener.py` raises at import without them; the tests fake IMAP).
- `requirements-dev.txt` also installs `requirements-optional.txt`, because Pyright and the tests check the code that uses `pystray`, `Pillow` and `tkcalendar`.
- The CI is the only place the code runs on other systems and on Python 3.11: it found that `typing.NotRequired` made 3.10 unusable, which is why 3.11 is the minimum.
- A red CI means the Verification rule above is not met.
- GitHub only shows the full logs to a signed-in user; to read a failure without them, a temporary step that prints failing tests as `::error::` annotations works (the annotations are public through the API).
