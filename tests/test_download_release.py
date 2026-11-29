"""The download engine against a faked GitHub: asset_downloader.download_release / download_all_assets.

No network is used. `FakeGitHub` answers the API calls (release JSON, commit hash, expanded assets page) and
the file downloads (HEAD and streamed GET), and records every request. Everything is stored inside temporary
folders (config.json, mapping.json and state.db are replaced for each test).
Run from the project root: python -m unittest discover -s tests -t .
"""
import contextlib
import datetime
import io
import json
import os
import tempfile
import time
import types
import unittest
from email.utils import formatdate
from typing import Any, cast, Iterator, NoReturn, Self
from unittest import mock

import requests

from modules import asset_downloader, config_manager, db_manager, mapping_manager

REPO = "owner/app"
TAG = "v1.0"
BASE = "https://example.invalid"
API = "https://api.github.com/repos/owner/app/releases/assets"
LAST_MODIFIED_EPOCH = 1_700_000_000  # 2023-11-14, well before "now"


class FakeResponse:
    def __init__(self, status_code: int = 200, body: Any = b"", headers: Any = None, json_data: Any = None, text: Any = None, fail_after: Any = None) -> None:
        self.status_code = status_code
        self.content = body
        self.headers = headers or {}
        self._json = json_data
        self.text = text if text is not None else body.decode("utf-8", errors="replace")
        self.fail_after = fail_after  # raise this error while streaming

    def json(self) -> Any:
        return self._json

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error", response=self)  # type: ignore[arg-type]

    def iter_content(self, chunk_size: int = 8192) -> Iterator[bytes]:
        if self.fail_after is not None:
            yield self.content[:2]
            raise self.fail_after
        for start in range(0, len(self.content), chunk_size):
            yield self.content[start:start + chunk_size]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: Any) -> bool:
        return False


class FakeGitHub:
    """Routes for one release. `files` maps a download URL to its bytes."""

    def __init__(self) -> None:
        self.release = {
            "tag_name": TAG,
            "name": "First release",
            "published_at": "2026-10-06T13:24:00Z",
            "prerelease": False,
            "html_url": f"{BASE}/{REPO}/releases/tag/{TAG}",
            "assets": [
                {"id": 1, "name": "app.zip", "browser_download_url": f"{BASE}/dl/app.zip", "url": f"{API}/1", "size": 7,
                 "updated_at": "2026-10-06T13:00:00Z"},
                {"id": 2, "name": "app.exe", "browser_download_url": f"{BASE}/dl/app.exe", "url": f"{API}/2", "size": 3,
                 "updated_at": "2026-10-06T13:00:00Z"},
            ],
            "zipball_url": f"{BASE}/dl/source.zip",
            "tarball_url": f"{BASE}/dl/source.tar.gz",
            "target_commitish": "main",
        }
        self.release_status = 200
        self.files = {
            f"{BASE}/dl/app.zip": b"payload",
            f"{BASE}/dl/app.exe": b"exe",
            f"{API}/1": b"payload",
            f"{API}/2": b"exe",
            f"{BASE}/dl/source.zip": b"srczip",
            f"{BASE}/dl/source.tar.gz": b"srctgz",
        }
        self.file_headers: dict[str, dict] = {}
        self.attestation_href: str | None = None
        self.get_errors: dict[str, list] = {}  # url -> errors to raise, one per attempt
        self.get_failures: dict[str, FakeResponse] = {}
        self.release_failures: list[Any] = []  # answers (status code or error) served before the real release answer
        self.expanded_failures: list[Any] = []  # the same for the attestation page
        self.failures_allowed: dict[str, int] = {}  # url -> how many times its failure is served (default: always)
        self.requests: list[tuple[str, str]] = []
        self.private = False  # a private repository: the github.com download addresses answer 404
        self.file_request_headers: list[tuple[str, Any]] = []  # url, the headers a file request carried

    # --- API (requests.get) -------------------------------------------------------------
    def api_get(self, url: Any, headers: Any = None, timeout: Any = None, **kwargs: Any) -> Any:
        self.requests.append(("GET", url))
        queue = self.release_failures if "/releases/tags/" in url else (
            self.expanded_failures if "/releases/expanded_assets/" in url else [])
        if queue:
            served = queue.pop(0)
            if isinstance(served, Exception):
                raise served
            return FakeResponse(served, text="<html>Unicorn</html>")
        if "/releases/tags/" in url:
            if self.release_status == 200:
                return FakeResponse(200, json_data=self.release)
            return FakeResponse(self.release_status, text="nope")
        if "/commits/" in url:
            return FakeResponse(200, json_data={"sha": "abcdef1234567"})
        if "/releases/expanded_assets/" in url:
            html = ""
            if self.attestation_href:
                html = f'<a href="{self.attestation_href}">attestation</a>'
            return FakeResponse(200, body=html.encode())
        return FakeResponse(404)

    # --- Session ------------------------------------------------------------------------
    def make_session(self) -> Any:
        github = self

        class Session:
            def __init__(self) -> None:
                self.headers = {}

            def __enter__(self) -> Self:
                return self

            def __exit__(self, *exc: Any) -> bool:
                return False

            def head(self, url: Any, **kwargs: Any) -> Any:
                github.requests.append(("HEAD", url))
                github.file_request_headers.append((url, kwargs.get("headers")))
                if url not in github.files or (github.private and url.startswith(f"{BASE}/dl/app")):
                    return FakeResponse(404)
                return FakeResponse(200, headers=github.headers_for(url))

            def get(self, url: Any, **kwargs: Any) -> Any:
                github.requests.append(("GET", url))
                github.file_request_headers.append((url, kwargs.get("headers")))
                if url not in github.files or (github.private and url.startswith(f"{BASE}/dl/app")):
                    return FakeResponse(404)
                errors = github.get_errors.get(url)
                if errors:
                    raise errors.pop(0)
                if url in github.get_failures and github.failures_allowed.get(url, 1) > 0:
                    if url in github.failures_allowed:
                        github.failures_allowed[url] -= 1
                    return github.get_failures[url]
                return FakeResponse(200, body=github.files[url], headers=github.headers_for(url))

        return Session()

    def headers_for(self, url: Any) -> Any:
        headers = {
            "Content-Length": str(len(self.files[url])),
            "Last-Modified": formatdate(LAST_MODIFIED_EPOCH, usegmt=True),
            "ETag": f'"etag-{url.rsplit("/", 1)[-1]}"',
        }
        headers.update(self.file_headers.get(url, {}))
        return {key: value for key, value in headers.items() if value is not None}  # None = leave the header out

    def module(self) -> Any:
        return types.SimpleNamespace(
            get=self.api_get,
            Session=self.make_session,
            RequestException=requests.RequestException,
        )


class DownloadTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self._temp_dir.cleanup)
        self.root = self._temp_dir.name
        self.downloads = os.path.join(self.root, "downloads")
        config_path = os.path.join(self.root, "config.json")
        mapping_path = os.path.join(self.root, "mapping.json")
        db_path = os.path.join(self.root, "state.db")
        with open(config_path, "w", encoding="utf-8") as handle:
            json.dump({"paths": {"default_download_dir": self.downloads}}, handle)
        with open(mapping_path, "w", encoding="utf-8") as handle:
            json.dump({"repositories": []}, handle)
        self.github = FakeGitHub()
        self.dry_run = False
        self.sleeps: list[float] = []
        for target, name, value in (
            (db_manager, "get_state_db_path", lambda: db_path),
            (config_manager, "_config_file_path", lambda: config_path),
            (mapping_manager, "_mapping_file_path", lambda: mapping_path),
            (asset_downloader, "is_dry_run", lambda: self.dry_run),
            (asset_downloader, "requests", self.github.module()),
            (asset_downloader, "GITHUB_TOKEN", None),
            (asset_downloader.time, "sleep", self.sleeps.append),
        ):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @property
    def release_dir(self) -> str:
        return os.path.join(
            self.downloads, "GHAADD", "Processing", "app (owner)", "Release",
            "2026-10-06_13-24, First release, v1.0, abcdef1",
        )

    def run_download(self, release_type: str | None = "Release") -> dict[str, Any]:
        """The detailed result (a dict); `run_download_legacy` gives the old True / "SKIP" / False values."""
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = asset_downloader.download_release(REPO, TAG, release_type, include_stats=True)
        self.output = output.getvalue()
        return cast(dict[str, Any], result)

    def run_download_legacy(self) -> bool | str:
        with contextlib.redirect_stdout(io.StringIO()) as output:
            result = asset_downloader.download_release(REPO, TAG, "Release", include_stats=False)
        self.output = output.getvalue()
        return cast("bool | str", result)

    def files_in_release_dir(self) -> list[str]:
        if not os.path.isdir(self.release_dir):
            return []
        return sorted(os.listdir(self.release_dir))

    def saved_state(self) -> dict:
        connection = db_manager.open_database()
        try:
            return db_manager.load_release_state(connection, f"{REPO}|{TAG}")
        finally:
            connection.close()


class GitHubLookupTests(DownloadTestCase):
    def test_release_data_is_returned_on_200(self) -> None:
        with contextlib.redirect_stdout(io.StringIO()):
            data = asset_downloader.get_release_data(REPO, TAG)
        self.assertIsNotNone(data)
        self.assertEqual((data or {})["tag_name"], TAG)

    def test_a_missing_tag_gives_none(self) -> None:
        self.github.release_status = 404
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertIsNone(asset_downloader.get_release_data(REPO, TAG))
        self.assertIn("not found on GitHub", output.getvalue())
        self.assertNotIn("yet", output.getvalue())

    def test_a_server_error_is_retried_and_then_the_release_is_returned(self) -> None:
        self.github.release_failures = [504, 503]
        with contextlib.redirect_stdout(io.StringIO()) as output:
            data = asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual((data or {})["tag_name"], TAG)
        self.assertEqual(self.sleeps, [5, 15])
        self.assertIn("HTTP 504", output.getvalue())

    def test_a_timeout_is_retried_too(self) -> None:
        self.github.release_failures = [requests.ReadTimeout("slow")]
        with contextlib.redirect_stdout(io.StringIO()):
            data = asset_downloader.get_release_data(REPO, TAG)
        self.assertIsNotNone(data)
        self.assertEqual(self.sleeps, [5])

    def test_a_server_error_that_never_clears_is_not_a_missing_release(self) -> None:
        self.github.release_status = 504
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(asset_downloader.ReleaseLookupError) as caught:
            asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual(self.sleeps, [5, 15, 30])
        self.assertIn("4 tries", str(caught.exception))

    def test_a_refusal_is_reported_without_retrying(self) -> None:
        self.github.release_status = 403
        with contextlib.redirect_stdout(io.StringIO()) as output, self.assertRaises(asset_downloader.ReleaseLookupError):
            asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual(self.sleeps, [])
        self.assertIn("API Error (403)", output.getvalue())

    def test_the_lookup_has_a_timeout(self) -> None:
        seen = {}

        def capture(url: Any, headers: Any = None, **kwargs: Any) -> Any:
            seen.update(kwargs)
            return FakeResponse(200, json_data={})

        with mock.patch.object(asset_downloader, "requests", types.SimpleNamespace(get=capture)):
            asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual(seen["timeout"], asset_downloader.API_TIMEOUT)

    def test_the_token_is_sent_when_there_is_one(self) -> None:
        seen = {}

        def capture(url: Any, headers: Any = None, **kwargs: Any) -> Any:
            seen.update(headers or {})
            return FakeResponse(200, json_data={})

        module = types.SimpleNamespace(get=capture)
        with mock.patch.object(asset_downloader, "requests", module), \
                mock.patch.object(asset_downloader, "GITHUB_TOKEN", "secret"):
            asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual(seen["Authorization"], "Bearer secret")

    def test_short_commit_hash(self) -> None:
        self.assertEqual(asset_downloader.get_short_commit_hash(REPO, TAG, {}), "abcdef1")

    def test_short_commit_hash_when_github_does_not_know_the_tag(self) -> None:
        module = types.SimpleNamespace(get=lambda *a, **k: FakeResponse(404))
        with mock.patch.object(asset_downloader, "requests", module):
            self.assertEqual(asset_downloader.get_short_commit_hash(REPO, TAG, {}), "unknown-commit")


class AttestationLookupTests(DownloadTestCase):
    def test_no_release_page_means_no_attestation(self) -> None:
        self.assertIsNone(asset_downloader.get_release_attestation_url({}, {}))

    def test_the_download_link_is_read_from_the_expanded_assets_page(self) -> None:
        self.github.attestation_href = "/owner/app/attestations/99/download"
        url = asset_downloader.get_release_attestation_url(self.github.release, {})
        self.assertEqual(url, "https://github.com/owner/app/attestations/99/download")
        self.assertIn(("GET", f"{BASE}/{REPO}/releases/expanded_assets/{TAG}"), self.github.requests)

    def test_a_page_without_a_link_gives_none(self) -> None:
        self.assertIsNone(asset_downloader.get_release_attestation_url(self.github.release, {}))

    def test_a_busy_page_is_retried(self) -> None:
        self.github.attestation_href = "/owner/app/attestations/99/download"
        self.github.expanded_failures = [502]
        with contextlib.redirect_stdout(io.StringIO()):
            url = asset_downloader.get_release_attestation_url(self.github.release, {})
        self.assertEqual(url, "https://github.com/owner/app/attestations/99/download")
        self.assertEqual(self.sleeps, [5])

    def test_a_page_that_stays_down_does_not_fail_the_release(self) -> None:
        self.github.expanded_failures = [requests.ReadTimeout("slow")] * 4
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["downloaded_count"], 4)
        self.assertEqual(self.sleeps, [5, 15, 30])
        self.assertIn("continuing without it", self.output)


class ShortRetryPausesTests(DownloadTestCase):
    def test_the_pauses_shrink_inside_the_block_and_come_back(self) -> None:
        self.github.release_status = 504
        with asset_downloader.short_retry_pauses(), contextlib.redirect_stdout(io.StringIO()):
            self.assertRaises(asset_downloader.ReleaseLookupError, asset_downloader.get_release_data, REPO, TAG)
        self.assertEqual(self.sleeps, [1, 1, 1])  # still four tries
        self.assertEqual(asset_downloader.HTTP_RETRY_DELAYS, (5, 15, 30))
        self.assertEqual(asset_downloader.MAX_RETRY_AFTER_SECONDS, 60)
        self.assertEqual(asset_downloader.API_TIMEOUT, 30)

    def test_the_lookup_timeout_is_shorter_inside_the_block(self) -> None:
        seen = []

        def capture(url: Any, headers: Any = None, **kwargs: Any) -> Any:
            seen.append(kwargs["timeout"])
            return FakeResponse(200, json_data={})

        with mock.patch.object(asset_downloader, "requests", types.SimpleNamespace(get=capture)):
            with asset_downloader.short_retry_pauses():
                asset_downloader.get_release_data(REPO, TAG)
            asset_downloader.get_release_data(REPO, TAG)
        self.assertEqual(seen, [10, 30])

    def test_retry_after_is_cut_too(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.zip"] = FakeResponse(429, headers={"Retry-After": "50"})
        with asset_downloader.short_retry_pauses():
            self.run_download()
        self.assertEqual(self.sleeps, [1, 1, 1])


class LookupFailureTests(DownloadTestCase):
    def test_a_release_lookup_that_stays_down_fails_the_download_instead_of_skipping_it(self) -> None:
        self.github.release_status = 504
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertIsNone(result["skip_reason"])
        self.assertNotIn("no longer exists", self.output)
        self.assertEqual(self.sleeps, [5, 15, 30])

    def test_a_missing_release_is_still_a_skip(self) -> None:
        self.github.release_status = 404
        result = self.run_download()
        self.assertEqual((result["status"], result["skip_reason"]), ("SKIP", "release_not_found"))
        self.assertEqual(self.sleeps, [])


class ResultShapeTests(unittest.TestCase):
    def test_legacy_values(self) -> None:
        build = asset_downloader._build_download_result
        self.assertIs(build("SUCCESS", 1, 0, 1, False), True)
        self.assertEqual(build("SKIP", 0, 0, 0, False), "SKIP")
        self.assertIs(build("FAILED", 0, 0, 0, False), False)

    def test_detailed_payload(self) -> None:
        result = asset_downloader._build_download_result(
            "FAILED", 1, 2, 5, True, working_dir="x", skip_reason="why")
        self.assertEqual(result, {
            "status": "FAILED", "downloaded_count": 1, "skipped_count": 2, "total_items": 5,
            "skipped_items": [], "working_dir": "x", "skip_reason": "why",
        })


class SuccessfulDownloadTests(DownloadTestCase):
    def test_everything_is_downloaded_into_the_processing_folder(self) -> None:
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual((result["downloaded_count"], result["skipped_count"], result["total_items"]), (4, 0, 4))
        self.assertEqual(result["working_dir"], self.release_dir)
        self.assertEqual(
            self.files_in_release_dir(),
            sorted(["app.exe", "app.zip", "app-1.0 (source).zip",
                    "app-1.0 (source).tar.gz"]),
        )

    def test_a_tag_with_a_slash_does_not_make_the_source_name_a_sub_path(self) -> None:
        tag = "version/1.0"
        self.github.release["tag_name"] = tag
        with contextlib.redirect_stdout(io.StringIO()):
            result = cast(dict[str, Any], asset_downloader.download_release(REPO, tag, "Release", include_stats=True))
        self.assertEqual(result["status"], "SUCCESS")
        names = sorted(os.listdir(result["working_dir"]))
        self.assertIn("app-version-1.0 (source).zip", names)
        self.assertIn("app-version-1.0 (source).tar.gz", names)

    def test_the_source_name_is_the_one_github_sends_for_the_archive_link(self) -> None:
        archive = f"https://github.com/{REPO}/archive/refs/tags/{TAG}.zip"
        self.github.files[archive] = b""
        self.github.file_headers[archive] = {"Content-Disposition": "attachment; filename=their-name.zip"}
        self.run_download()
        names = self.files_in_release_dir()
        self.assertIn("their-name (source).zip", names)
        self.assertIn("app-1.0 (source).tar.gz", names)  # no answer for this one: GitHub's naming rule

    def test_source_files_get_the_creation_time_of_the_release(self) -> None:
        self.github.release["created_at"] = "2026-10-06T13:10:00Z"
        for url in (f"{BASE}/dl/source.zip", f"{BASE}/dl/source.tar.gz"):
            self.github.file_headers[url] = {"Last-Modified": None}
        self.run_download()
        expected = datetime.datetime(2026, 10, 6, 13, 10, tzinfo=datetime.timezone.utc).timestamp()
        path = os.path.join(self.release_dir, "app-1.0 (source).zip")
        self.assertEqual(int(os.path.getmtime(path)), int(expected))

    def test_the_file_content_and_the_remote_timestamp_are_kept(self) -> None:
        self.run_download()
        path = os.path.join(self.release_dir, "app.zip")
        with open(path, "rb") as handle:
            self.assertEqual(handle.read(), b"payload")
        self.assertEqual(int(os.path.getmtime(path)), LAST_MODIFIED_EPOCH)

    def test_no_part_files_are_left_behind(self) -> None:
        self.run_download()
        self.assertFalse([name for name in self.files_in_release_dir() if name.endswith(".part")])

    def test_the_legacy_return_value_is_true(self) -> None:
        self.assertIs(self.run_download_legacy(), True)

    def test_the_state_is_saved_for_every_item(self) -> None:
        self.run_download()
        state = self.saved_state()
        self.assertEqual(set(state), {"asset:1", "asset:2", "source:zipball", "source:tarball"})
        self.assertEqual(state["asset:1"]["size"], 7)
        self.assertEqual(state["asset:1"]["etag"], '"etag-app.zip"')

    def test_a_prerelease_goes_to_the_prerelease_folder_even_if_the_mail_said_release(self) -> None:
        self.github.release["prerelease"] = True
        result = self.run_download(release_type="Release")
        self.assertIn(os.sep + "Pre-release" + os.sep, result["working_dir"])

    def test_the_staging_folders_are_created_even_before_anything_is_downloaded(self) -> None:
        self.github.release_status = 404
        self.run_download()
        self.assertTrue(os.path.isdir(os.path.join(self.downloads, "GHAADD", "Processing")))

    def test_a_download_without_source_archives(self) -> None:
        del self.github.release["zipball_url"]
        del self.github.release["tarball_url"]
        result = self.run_download()
        self.assertEqual(result["total_items"], 2)

    def test_source_files_come_last(self) -> None:
        self.run_download()
        order = [url for method, url in self.github.requests if method == "GET" and "/dl/" in url]
        self.assertEqual([u.rsplit("/", 1)[-1] for u in order],
                         ["app.zip", "app.exe", "source.zip", "source.tar.gz"])

    def test_the_attestation_is_named_from_content_disposition(self) -> None:
        href = "/owner/app/attestations/99/download"
        full = "https://github.com" + href
        self.github.attestation_href = href
        self.github.files[full] = b"{}"
        self.github.file_headers[full] = {"Content-Disposition": 'attachment; filename="proof.sigstore"'}
        result = self.run_download()
        self.assertEqual(result["total_items"], 5)
        self.assertIn("proof.sigstore", self.files_in_release_dir())

    def test_an_attestation_without_a_name_gets_a_numbered_json_name(self) -> None:
        href = "/owner/app/attestations/99/download"
        full = "https://github.com" + href
        self.github.attestation_href = href
        self.github.files[full] = b"{}"
        self.run_download()
        self.assertIn("attestation-3.json", self.files_in_release_dir())

    def test_state_persistence_can_be_switched_off(self) -> None:
        with mock.patch.object(asset_downloader, "is_state_persistence_enabled", lambda: False):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.saved_state(), {})


class SecondRunTests(DownloadTestCase):
    def test_unchanged_files_are_skipped_on_the_second_run(self) -> None:
        self.run_download()
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["downloaded_count"], 0)
        self.assertEqual(result["skipped_count"], 4)
        downloads = [url for method, url in self.github.requests if method == "GET" and "/dl/" in url]
        self.assertEqual(len(downloads), 4)  # the second run fetched nothing

    def test_a_changed_asset_is_fetched_again_and_the_source_archives_are_refreshed(self) -> None:
        self.run_download()
        self.github.files[f"{BASE}/dl/app.zip"] = b"payload-2"
        self.github.release["assets"][0]["size"] = 9
        self.github.release["assets"][0]["updated_at"] = "2026-10-07T00:00:00Z"
        self.github.file_headers[f"{BASE}/dl/app.zip"] = {"ETag": '"new"', "Last-Modified": formatdate(LAST_MODIFIED_EPOCH + 5000, usegmt=True)}
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        with open(os.path.join(self.release_dir, "app.zip"), "rb") as handle:
            self.assertEqual(handle.read(), b"payload-2")
        self.assertEqual(result["skipped_count"], 1)  # app.exe unchanged
        self.assertEqual(result["downloaded_count"], 3)  # app.zip + both source archives refreshed
        self.assertIn("Refreshing", self.output)

    def test_unchanged_source_archives_are_skipped_when_no_asset_changed(self) -> None:
        self.run_download()
        self.run_download()
        self.assertIn("no normal assets changed", self.output)

    def test_a_deleted_local_file_is_downloaded_again(self) -> None:
        self.run_download()
        os.remove(os.path.join(self.release_dir, "app.exe"))
        result = self.run_download()
        # app.exe plus both source archives, which are refreshed whenever a normal asset was fetched.
        self.assertEqual(result["downloaded_count"], 3)
        self.assertIn("app.exe", self.files_in_release_dir())


class NothingToDownloadTests(DownloadTestCase):
    def test_a_release_that_no_longer_exists_is_skipped(self) -> None:
        self.github.release_status = 404
        result = self.run_download()
        self.assertEqual(result["status"], "SKIP")
        self.assertEqual(result["skip_reason"], "release_not_found")

    def test_the_legacy_value_for_a_vanished_release(self) -> None:
        self.github.release_status = 404
        self.assertEqual(self.run_download_legacy(), "SKIP")

    def test_a_release_with_no_assets_and_no_source_fails_after_waiting(self) -> None:
        self.github.release["assets"] = []
        del self.github.release["zipball_url"]
        del self.github.release["tarball_url"]
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.sleeps, [10])
        self.assertIn("Timed out", self.output)


class FailureTests(DownloadTestCase):
    URL = f"{BASE}/dl/app.zip"

    def test_a_network_error_is_retried_and_then_succeeds(self) -> None:
        self.github.get_errors[self.URL] = [requests.ConnectionError("reset")]
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.sleeps, [2])
        self.assertIn("Retrying in 2s", self.output)

    def test_three_network_errors_in_a_row_fail_the_download(self) -> None:
        self.github.get_errors[self.URL] = [requests.Timeout("slow")] * 3
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.sleeps, [2, 4])
        self.assertEqual(result["working_dir"], self.release_dir)
        self.assertIn("after 3 attempts", self.output)

    def test_a_connection_lost_mid_file_removes_the_part_file(self) -> None:
        self.github.get_failures[self.URL] = FakeResponse(
            200, body=b"payload", headers={"Content-Length": "7"}, fail_after=requests.ConnectionError("cut"))
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertFalse([name for name in self.files_in_release_dir() if name.endswith(".part")])
        self.assertNotIn("app.zip", self.files_in_release_dir())

    def test_an_http_error_stops_at_once_without_retrying(self) -> None:
        self.github.get_failures[self.URL] = FakeResponse(403)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.sleeps, [])
        self.assertIn("Request error", self.output)

    def test_a_server_error_is_retried_with_growing_pauses_and_then_succeeds(self) -> None:
        self.github.get_failures[self.URL] = FakeResponse(504)
        self.github.failures_allowed[self.URL] = 2  # the third try finds GitHub back
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.sleeps, [5, 15])
        self.assertIn("Server error 504", self.output)
        self.assertIn("Retrying in 5s", self.output)

    def test_a_server_error_that_never_clears_gives_up_after_four_tries(self) -> None:
        self.github.get_failures[self.URL] = FakeResponse(503)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.sleeps, [5, 15, 30])
        self.assertIn("after 4 attempts", self.output)

    def test_every_retried_status_code_is_retried_and_the_others_are_not(self) -> None:
        for status in (429, 500, 502, 503, 504):
            with self.subTest(status=status):
                self.sleeps.clear()
                self.github.get_failures[self.URL] = FakeResponse(status)
                self.run_download()
                self.assertEqual(self.sleeps[:1], [5])
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                self.sleeps.clear()
                self.github.get_failures[self.URL] = FakeResponse(status)
                self.run_download()
                self.assertEqual(self.sleeps, [])

    def test_retry_after_lengthens_the_pause_but_not_beyond_a_minute(self) -> None:
        self.github.get_failures[self.URL] = FakeResponse(429, headers={"Retry-After": "20"})
        self.run_download()
        self.assertEqual(self.sleeps, [20, 20, 30])  # never shorter than the schedule
        self.sleeps.clear()
        self.github.get_failures[self.URL] = FakeResponse(503, headers={"Retry-After": "3600"})
        self.run_download()
        self.assertEqual(self.sleeps, [60, 60, 60])
        self.sleeps.clear()
        self.github.get_failures[self.URL] = FakeResponse(503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        self.run_download()
        self.assertEqual(self.sleeps, [5, 15, 30])

    def test_a_refused_file_does_not_stop_the_others(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.zip"] = FakeResponse(404)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["downloaded_count"], 3)  # app.exe and both source archives came in
        self.assertIn("app.exe", self.files_in_release_dir())
        self.assertIn("1 file(s) could not be downloaded", self.output)

    def test_one_file_that_gives_up_does_not_stop_the_others(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.zip"] = FakeResponse(504)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["downloaded_count"], 3)

    def test_two_files_in_a_row_that_give_up_end_the_attempt(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.zip"] = FakeResponse(504)
        self.github.get_failures[f"{BASE}/dl/app.exe"] = FakeResponse(504)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["downloaded_count"], 0)  # the two source archives were never tried
        self.assertEqual(self.sleeps, [5, 15, 30, 5, 15, 30])
        self.assertIn("2 files in a row", self.output)
        self.assertFalse([url for method, url in self.github.requests if method == "GET" and "/dl/source" in url])

    def test_a_write_error_fails_the_download(self) -> None:
        with mock.patch.object(asset_downloader.os, "replace", side_effect=OSError("disk full")):
            result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertIn("File write error", self.output)
        self.assertFalse([name for name in self.files_in_release_dir() if name.endswith(".part")])

    def test_a_failed_head_request_does_not_stop_the_download(self) -> None:
        # The HEAD is only an optimisation: without it the file is simply downloaded.
        session_factory = self.github.make_session

        def session_with_failing_head() -> Any:
            session = session_factory()

            def head(url: Any, **kwargs: Any) -> NoReturn:
                raise requests.ConnectionError("no head")

            session.head = head  # pyright: ignore[reportAttributeAccessIssue]  # the test swaps in a fake
            return session

        module = self.github.module()
        module.Session = session_with_failing_head
        with mock.patch.object(asset_downloader, "requests", module):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["downloaded_count"], 4)

    def test_a_current_file_is_still_skipped_when_only_the_get_response_can_tell(self) -> None:
        self.run_download()
        session_factory = self.github.make_session

        def session_with_failing_head() -> Any:
            session = session_factory()

            def head(url: Any, **kwargs: Any) -> NoReturn:
                raise requests.ConnectionError("no head")

            session.head = head  # pyright: ignore[reportAttributeAccessIssue]  # the test swaps in a fake
            return session

        module = self.github.module()
        module.Session = session_with_failing_head
        with mock.patch.object(asset_downloader, "requests", module):
            result = self.run_download()
        self.assertEqual(result["downloaded_count"], 0)
        self.assertEqual(result["skipped_count"], 4)

    def test_the_items_already_done_are_counted_when_one_fails(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.exe"] = FakeResponse(500)
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(result["downloaded_count"], 3)  # app.zip and both source archives; only app.exe failed


class SkipDecisionTests(DownloadTestCase):
    """The ways a file already on disk can be recognised as current."""

    def test_a_changed_signature_with_the_same_etag_and_size_is_still_current(self) -> None:
        self.run_download()
        for asset in self.github.release["assets"]:
            asset["updated_at"] = "2026-10-09T00:00:00Z"  # the signature changes, the file's ETag does not
        result = self.run_download()
        self.assertEqual((result["downloaded_count"], result["skipped_count"]), (0, 4))

    def test_without_saved_state_the_size_and_the_timestamp_decide(self) -> None:
        with mock.patch.object(asset_downloader, "is_state_persistence_enabled", lambda: False):
            self.run_download()
            result = self.run_download()
        self.assertEqual((result["downloaded_count"], result["skipped_count"]), (0, 4))

    def test_a_file_of_another_size_is_downloaded_again_without_saved_state(self) -> None:
        with mock.patch.object(asset_downloader, "is_state_persistence_enabled", lambda: False):
            self.run_download()
            with open(os.path.join(self.release_dir, "app.exe"), "wb") as handle:
                handle.write(b"truncated-and-longer")
            result = self.run_download()
        self.assertIn("app.exe", self.files_in_release_dir())
        self.assertGreaterEqual(result["downloaded_count"], 1)
        with open(os.path.join(self.release_dir, "app.exe"), "rb") as handle:
            self.assertEqual(handle.read(), b"exe")


class HeaderFallbackTests(DownloadTestCase):
    def test_a_garbled_last_modified_falls_back_to_the_publish_time(self) -> None:
        self.github.file_headers[f"{BASE}/dl/app.zip"] = {"Last-Modified": "not a date"}
        self.run_download()
        published = 1_791_293_040  # 2026-10-06T13:24:00Z
        self.assertEqual(int(os.path.getmtime(os.path.join(self.release_dir, "app.zip"))), published)

    def test_a_missing_last_modified_falls_back_to_the_publish_time(self) -> None:
        self.github.file_headers[f"{BASE}/dl/app.zip"] = {"Last-Modified": None}
        self.run_download()
        self.assertEqual(int(os.path.getmtime(os.path.join(self.release_dir, "app.zip"))), 1_791_293_040)

    def test_a_release_without_a_publish_date_uses_the_current_time(self) -> None:
        del self.github.release["published_at"]
        self.github.file_headers[f"{BASE}/dl/app.zip"] = {"Last-Modified": None}
        before = time.time()
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertGreaterEqual(os.path.getmtime(os.path.join(result["working_dir"], "app.zip")), before - 2)
        self.assertIn("unknown-date", result["working_dir"])

    def test_an_attestation_with_an_unreadable_content_disposition_gets_a_numbered_name(self) -> None:
        href = "/owner/app/attestations/99/download"
        full = "https://github.com" + href
        self.github.attestation_href = href
        self.github.files[full] = b"{}"
        self.github.file_headers[full] = {"Content-Disposition": "attachment; filename="}
        self.run_download()
        self.assertIn("attestation-3.json", self.files_in_release_dir())

    def test_the_token_is_sent_with_the_api_calls_of_a_download(self) -> None:
        seen = []
        original = self.github.api_get

        def spy(url: Any, headers: Any = None, **kwargs: Any) -> Any:
            seen.append((headers or {}).get("Authorization"))
            return original(url, headers=headers, **kwargs)

        module = self.github.module()
        module.get = spy
        with mock.patch.object(asset_downloader, "requests", module), mock.patch.object(asset_downloader, "GITHUB_TOKEN", "tok"):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertTrue(seen and all(value == "Bearer tok" for value in seen))

    def test_a_request_error_in_the_middle_of_a_file_removes_the_part_file(self) -> None:
        self.github.get_failures[f"{BASE}/dl/app.zip"] = FakeResponse(
            200, body=b"payload", headers={"Content-Length": "7"}, fail_after=requests.HTTPError("boom"))
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertFalse([name for name in self.files_in_release_dir() if name.endswith(".part")])


class PrivateRepositoryTests(DownloadTestCase):
    def api_urls_asked(self) -> list[str]:
        return [url for _, url in self.github.requests if url.startswith(API)]

    def test_a_public_repository_never_touches_the_api_address(self) -> None:
        with mock.patch.object(asset_downloader, "GITHUB_TOKEN", "tok"):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(self.api_urls_asked(), [])
        self.assertTrue(all(headers is None for _, headers in self.github.file_request_headers))

    def test_a_404_on_the_download_address_falls_back_to_the_api_address_with_a_token(self) -> None:
        self.github.private = True
        with mock.patch.object(asset_downloader, "GITHUB_TOKEN", "tok"):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("app.zip", self.files_in_release_dir())
        with open(os.path.join(self.release_dir, "app.zip"), "rb") as handle:
            self.assertEqual(handle.read(), b"payload")
        self.assertIn("GitHub API address", self.output)
        api_headers = [headers for url, headers in self.github.file_request_headers if url.startswith(API)]
        self.assertTrue(api_headers)
        self.assertTrue(all(headers == {"Accept": "application/octet-stream"} for headers in api_headers))

    def test_a_404_on_the_release_page_is_a_note_not_a_warning(self) -> None:
        self.github.expanded_failures = [404]
        with mock.patch.object(asset_downloader, "GITHUB_TOKEN", "tok"):
            result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertIn("No attestation lookup", self.output)
        self.assertIn("private repository", self.output)
        self.assertNotIn("Attestation lookup failed", self.output)
        self.assertEqual(self.sleeps, [])

    def test_without_a_token_a_404_stays_a_failure(self) -> None:
        self.github.private = True
        result = self.run_download()
        self.assertEqual(result["status"], "FAILED")
        self.assertEqual(self.api_urls_asked(), [])

    def test_the_fallback_is_tried_once_per_file(self) -> None:
        self.github.private = True
        self.github.files.pop(f"{API}/1")  # the API address does not know the file either
        with mock.patch.object(asset_downloader, "GITHUB_TOKEN", "tok"):
            self.run_download()
        asked = [url for method, url in self.github.requests if method == "GET" and url == f"{API}/1"]
        self.assertLessEqual(len(asked), 1)


class DryRunTests(DownloadTestCase):
    def test_a_dry_run_fetches_no_bytes_and_creates_no_folder(self) -> None:
        self.dry_run = True
        result = self.run_download()
        self.assertEqual(result["status"], "SUCCESS")
        self.assertEqual(result["downloaded_count"], 4)
        self.assertFalse(os.path.exists(self.release_dir))
        self.assertEqual(self.saved_state(), {})
        downloads = [url for method, url in self.github.requests if method == "GET" and "/dl/" in url]
        self.assertEqual(downloads, [])
        self.assertIn("[DRY-RUN]", self.output)


if __name__ == "__main__":
    unittest.main()
