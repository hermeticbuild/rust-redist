"""Unit tests for draft GitHub release publication and binary assets."""

from __future__ import annotations

import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


TOOLS_DIRECTORY = Path(__file__).resolve().parent
if str(TOOLS_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIRECTORY))
import github_release  # noqa: E402


def response(
    value: object = None, *, stderr: str = "", returncode: int = 0
) -> subprocess.CompletedProcess[bytes]:
    stdout = b"" if value is None else json.dumps(value).encode("utf-8")
    return subprocess.CompletedProcess(
        args=["gh", "api"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr.encode("utf-8"),
    )


def draft(release_id: int = 12, tag: str = "1.97.1") -> dict[str, object]:
    return {"id": release_id, "tag_name": tag, "draft": True}


def asset(
    name: str,
    payload: bytes,
    *,
    asset_id: int = 20,
    state: str = "uploaded",
    include_digest: bool = True,
) -> dict[str, object]:
    result: dict[str, object] = {
        "id": asset_id,
        "name": name,
        "size": len(payload),
        "state": state,
    }
    if include_digest:
        result["digest"] = f"sha256:{hashlib.sha256(payload).hexdigest()}"
    return result


class GitHubReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.stderr = io.StringIO()
        self.stderr_redirect = contextlib.redirect_stderr(self.stderr)
        self.stderr_redirect.__enter__()
        self.addCleanup(self.stderr_redirect.__exit__, None, None, None)

    def test_create_reuses_draft_from_later_release_page(self) -> None:
        releases = [
            [{"id": 2, "tag_name": "1.96.0", "draft": False}],
            [draft(712)],
        ]
        with mock.patch.object(
            github_release.subprocess, "run", return_value=response(releases)
        ) as run:
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                result = github_release.main(
                    [
                        "create",
                        "--repository",
                        "hermeticbuild/rust-redist",
                        "--tag",
                        "1.97.1",
                        "--target",
                        "commit-sha",
                    ]
                )

        self.assertEqual(result, 0)
        self.assertEqual(stdout.getvalue(), "712\n")
        run.assert_called_once()
        self.assertIn("--paginate", run.call_args.args[0])
        self.assertIn("--slurp", run.call_args.args[0])
        self.assertIn("?per_page=100", run.call_args.args[0][2])

    def test_create_rejects_published_tag_without_modifying_release(self) -> None:
        published = {"id": 15, "tag_name": "1.97.1", "draft": False}
        with mock.patch.object(
            github_release.subprocess, "run", return_value=response([[published]])
        ) as run:
            result = github_release.main(
                [
                    "create",
                    "--repository",
                    "hermeticbuild/rust-redist",
                    "--tag",
                    "1.97.1",
                    "--target",
                    "commit-sha",
                ]
            )

        self.assertEqual(result, 1)
        self.assertIn("already published", self.stderr.getvalue())
        run.assert_called_once()
        self.assertNotIn("POST", run.call_args.args[0])

    def test_create_requests_draft_release(self) -> None:
        with mock.patch.object(
            github_release.subprocess,
            "run",
            side_effect=[response([[]]), response(draft(44))],
        ) as run:
            release_id = github_release.create_release(
                "hermeticbuild/rust-redist", "1.97.1", "abc123"
            )

        self.assertEqual(release_id, 44)
        command = run.call_args.args[0]
        self.assertIn("draft=true", command)
        self.assertIn("prerelease=false", command)
        self.assertIn("tag_name=1.97.1", command)
        self.assertIn("target_commitish=abc123", command)

    def test_create_recovers_from_concurrent_draft_creation(self) -> None:
        responses = [
            response([[]]),
            response(stderr="gh: Validation Failed (HTTP 422)", returncode=1),
            response([[draft(91)]]),
        ]
        with (
            mock.patch.object(github_release.subprocess, "run", side_effect=responses),
            mock.patch.object(github_release.time, "sleep") as sleep,
        ):
            release_id = github_release.create_release(
                "hermeticbuild/rust-redist", "1.97.1", "abc123"
            )

        self.assertEqual(release_id, 91)
        sleep.assert_called_once()

    def test_release_assets_deduplicates_asset_repeated_across_pages(self) -> None:
        first = asset("first.tar.zst", b"first", asset_id=21)
        second = asset("second.tar.zst", b"second", asset_id=22)
        with mock.patch.object(
            github_release.subprocess,
            "run",
            return_value=response([[first], [first, second]]),
        ):
            assets = github_release.release_assets("hermeticbuild/rust-redist", 12)

        self.assertEqual(assets, [first, second])

    def test_release_assets_rejects_same_name_with_distinct_ids(self) -> None:
        first = asset("archive.tar.zst", b"first", asset_id=21)
        second = asset("archive.tar.zst", b"second", asset_id=22)
        with (
            mock.patch.object(
                github_release.subprocess,
                "run",
                return_value=response([[first], [second]]),
            ),
            self.assertRaisesRegex(github_release.ReleaseError, "multiple assets named"),
        ):
            github_release.release_assets("hermeticbuild/rust-redist", 12)

    def test_release_assets_rejects_same_id_with_distinct_names(self) -> None:
        first = asset("first.tar.zst", b"first", asset_id=21)
        second = asset("second.tar.zst", b"second", asset_id=21)
        with (
            mock.patch.object(
                github_release.subprocess,
                "run",
                return_value=response([[first], [second]]),
            ),
            self.assertRaisesRegex(github_release.ReleaseError, "asset ID 21 has multiple names"),
        ):
            github_release.release_assets("hermeticbuild/rust-redist", 12)

    def test_upload_lists_assets_once_for_multiple_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            first = Path(directory) / "rustc-1.97.1.tar.zst"
            second = Path(directory) / "manifest.json"
            first.write_bytes(b"compressed")
            second.write_bytes(b"{}")
            responses = [
                response(draft()),
                response([[]]),
                response(asset(first.name, b"compressed", asset_id=31)),
                response(asset(second.name, b"{}", asset_id=32)),
            ]
            with mock.patch.object(
                github_release.subprocess, "run", side_effect=responses
            ) as run:
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(first), str(second)]
                )

        calls = [call.args[0] for call in run.call_args_list]
        listings = [command for command in calls if "/assets?per_page=100" in command[2]]
        self.assertEqual(len(listings), 1)
        first_upload = calls[2]
        self.assertEqual(
            first_upload[2],
            "https://uploads.github.com/repos/hermeticbuild/rust-redist/releases/12/assets",
        )
        self.assertIn("Content-Type: application/zstd", first_upload)
        self.assertIn("--input", first_upload)
        self.assertIn("name=rustc-1.97.1.tar.zst", first_upload)
        self.assertIn("Content-Type: application/json", calls[3])

    def test_upload_passes_filename_to_github_cli_for_url_encoding(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "rust +?% é.tar.zst"
            payload = b"archive"
            path.write_bytes(payload)
            responses = [response(draft()), response([[]]), response(asset(path.name, payload))]
            with mock.patch.object(
                github_release.subprocess, "run", side_effect=responses
            ) as run:
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(path)]
                )

        command = run.call_args.args[0]
        self.assertIn(f"name={path.name}", command)
        self.assertNotIn("?name=", command[2])

    def test_upload_reuses_matching_asset_without_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.tar.zst"
            payload = b"archive"
            path.write_bytes(payload)
            responses = [response(draft()), response([[asset(path.name, payload)]])]
            with mock.patch.object(
                github_release.subprocess, "run", side_effect=responses
            ) as run:
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(path)]
                )

        self.assertEqual(run.call_count, 2)
        self.assertIn("reusing", self.stderr.getvalue())

    def test_upload_replaces_stale_asset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.tar.zst"
            path.write_bytes(b"new")
            stale = asset(path.name, b"old", asset_id=19)
            responses = [
                response(draft()),
                response([[stale]]),
                response(),
                response(asset(path.name, b"new", asset_id=21)),
            ]
            with mock.patch.object(
                github_release.subprocess, "run", side_effect=responses
            ) as run:
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(path)]
                )

        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(commands[2][2], "repos/hermeticbuild/rust-redist/releases/assets/19")
        self.assertIn("DELETE", commands[2])

    def test_upload_removes_starter_asset_after_duplicate_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.tar.zst"
            payload = b"archive"
            path.write_bytes(payload)
            starter = asset(path.name, b"", asset_id=33, state="starter")
            responses = [
                response(draft()),
                response([[]]),
                response(stderr="gh: already_exists (HTTP 422)", returncode=1),
                response([[starter]]),
                response(),
                response(asset(path.name, payload, asset_id=34)),
            ]
            with (
                mock.patch.object(
                    github_release.subprocess, "run", side_effect=responses
                ) as run,
                mock.patch.object(github_release.time, "sleep"),
            ):
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(path)]
                )

        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(
            len([command for command in commands if "/assets?per_page=100" in command[2]]),
            2,
        )
        self.assertIn("DELETE", commands[4])

    def test_upload_retries_secondary_rate_limit_without_relisting_assets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "archive.tar.zst"
            payload = b"archive"
            path.write_bytes(payload)
            responses = [
                response(draft()),
                response([[]]),
                response(
                    stderr="gh: secondary rate limit; Retry-After: 61 (HTTP 403)",
                    returncode=1,
                ),
                response(asset(path.name, payload)),
            ]
            with (
                mock.patch.object(
                    github_release.subprocess, "run", side_effect=responses
                ) as run,
                mock.patch.object(github_release.time, "sleep") as sleep,
            ):
                github_release.upload_assets(
                    "hermeticbuild/rust-redist", 12, [str(path)]
                )

        sleep.assert_called_once_with(61.0)
        listings = [
            call
            for call in run.call_args_list
            if "/assets?per_page=100" in call.args[0][2]
        ]
        self.assertEqual(len(listings), 1)

    def test_list_flattens_every_page_and_preserves_asset_digests(self) -> None:
        first = asset("z.tar.zst", b"z", asset_id=2)
        second = asset("a.tar.zst", b"a", asset_id=3)
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "assets.json"
            with mock.patch.object(
                github_release.subprocess,
                "run",
                return_value=response([[first], [second]]),
            ) as run:
                github_release.list_assets("hermeticbuild/rust-redist", 12, output)
            listing = json.loads(output.read_text(encoding="utf-8"))

        self.assertEqual([entry["name"] for entry in listing], ["a.tar.zst", "z.tar.zst"])
        self.assertEqual(listing[0]["digest"], second["digest"])
        command = run.call_args.args[0]
        self.assertIn("--paginate", command)
        self.assertIn("--slurp", command)

    def test_download_streams_binary_bytes_without_decoding(self) -> None:
        payload = b"\x28\xb5\x2f\xfd\xff\x00binary"
        named_asset = asset("archive.tar.zst", payload, asset_id=82)

        def run(
            command: Sequence[str], **kwargs: object
        ) -> subprocess.CompletedProcess[bytes]:
            if "/assets?per_page=100" in command[2]:
                return response([[named_asset]])
            stream = kwargs["stdout"]
            assert hasattr(stream, "write")
            stream.write(payload)
            return response()

        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "nested" / "archive.tar.zst"
            with mock.patch.object(
                github_release.subprocess, "run", side_effect=run
            ) as subprocess_run:
                github_release.download_asset(
                    "hermeticbuild/rust-redist", 12, named_asset["name"], output
                )
            self.assertEqual(output.read_bytes(), payload)

        command = subprocess_run.call_args.args[0]
        self.assertEqual(command[2], "repos/hermeticbuild/rust-redist/releases/assets/82")
        self.assertIn("Accept: application/octet-stream", command)

    def test_download_failure_preserves_existing_output(self) -> None:
        named_asset = asset("archive.tar.zst", b"new", asset_id=82)
        responses = [
            response([[named_asset]]),
            response(stderr="gh: forbidden (HTTP 403)", returncode=1),
        ]
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "archive.tar.zst"
            output.write_bytes(b"old")
            with (
                mock.patch.object(
                    github_release.subprocess, "run", side_effect=responses
                ),
                self.assertRaises(github_release.GitHubApiError),
            ):
                github_release.download_asset(
                    "hermeticbuild/rust-redist", 12, named_asset["name"], output
                )
            self.assertEqual(output.read_bytes(), b"old")
            self.assertEqual(sorted(path.name for path in Path(directory).iterdir()), [output.name])

    def test_delete_uses_one_paginated_listing_and_rejects_published_release(self) -> None:
        first = asset("release-plan.json", b"{}", asset_id=71)
        second = asset("manifest-host.json", b"{}", asset_id=72)
        responses = [
            response(draft()),
            response([[first], [second]]),
            response(),
            response(),
        ]
        with mock.patch.object(
            github_release.subprocess, "run", side_effect=responses
        ) as run:
            github_release.delete_assets(
                "hermeticbuild/rust-redist",
                12,
                ["release-plan.json", "manifest-host.json", "missing.json"],
            )

        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual(len(commands), 4)
        self.assertIn("DELETE", commands[2])
        self.assertIn("DELETE", commands[3])

        published = {"id": 12, "tag_name": "1.97.1", "draft": False}
        with (
            mock.patch.object(
                github_release.subprocess, "run", return_value=response(published)
            ) as rejected,
            self.assertRaises(github_release.ReleaseError),
        ):
            github_release.delete_assets(
                "hermeticbuild/rust-redist", 12, ["release-plan.json"]
            )
        rejected.assert_called_once()

    def test_publish_marks_first_stable_release_latest(self) -> None:
        published = {"id": 12, "tag_name": "1.97.1", "draft": False}
        with mock.patch.object(
            github_release.subprocess,
            "run",
            side_effect=[response(draft()), response([[]]), response(published)],
        ) as run:
            github_release.publish_release("hermeticbuild/rust-redist", 12)

        command = run.call_args.args[0]
        self.assertIn("PATCH", command)
        self.assertIn("draft=false", command)
        self.assertIn("--raw-field", command)
        self.assertIn("make_latest=true", command)

    def test_publish_marks_current_stable_release_latest(self) -> None:
        previous = {"id": 9, "tag_name": "1.97.0", "draft": False, "prerelease": False}
        published = {"id": 12, "tag_name": "1.97.1", "draft": False}
        with mock.patch.object(
            github_release.subprocess,
            "run",
            side_effect=[response(draft()), response([[previous]]), response(published)],
        ) as run:
            github_release.publish_release("hermeticbuild/rust-redist", 12)

        self.assertIn("make_latest=true", run.call_args.args[0])

    def test_publish_marks_newer_stable_release_latest(self) -> None:
        previous = {"id": 9, "tag_name": "1.97.1", "draft": False, "prerelease": False}
        current = draft(12, "1.98.0")
        published = {"id": 12, "tag_name": "1.98.0", "draft": False}
        with mock.patch.object(
            github_release.subprocess,
            "run",
            side_effect=[response(current), response([[previous]]), response(published)],
        ) as run:
            github_release.publish_release("hermeticbuild/rust-redist", 12)

        self.assertIn("make_latest=true", run.call_args.args[0])

    def test_publish_does_not_mark_older_backfill_latest(self) -> None:
        current = draft(12, "1.9.9")
        newer = {"id": 8, "tag_name": "1.10.0", "draft": False, "prerelease": False}
        ignored = [
            {"id": 2, "tag_name": "99.0.0", "draft": True, "prerelease": False},
            {"id": 3, "tag_name": "98.0.0", "draft": False, "prerelease": True},
            {"id": 4, "tag_name": "v97.0.0", "draft": False, "prerelease": False},
        ]
        published = {"id": 12, "tag_name": "1.9.9", "draft": False}
        with mock.patch.object(
            github_release.subprocess,
            "run",
            side_effect=[
                response(current),
                response([ignored, [newer]]),
                response(published),
            ],
        ) as run:
            github_release.publish_release("hermeticbuild/rust-redist", 12)

        command = run.call_args.args[0]
        self.assertIn("make_latest=false", command)
        self.assertNotIn("make_latest=true", command)
        release_listing = run.call_args_list[1].args[0]
        self.assertIn("--paginate", release_listing)
        self.assertIn("--slurp", release_listing)

    def test_publish_rejects_non_semver_draft_tag(self) -> None:
        unstable = draft(12, "1.97.1-beta.1")
        with (
            mock.patch.object(
                github_release.subprocess, "run", return_value=response(unstable)
            ) as run,
            self.assertRaises(github_release.ReleaseError),
        ):
            github_release.publish_release("hermeticbuild/rust-redist", 12)

        run.assert_called_once()

    def test_errors_redact_known_environment_tokens(self) -> None:
        token = "ghp_SUPER_SECRET_EXAMPLE_TOKEN"
        with (
            mock.patch.dict(os.environ, {"GH_TOKEN": token}, clear=False),
            mock.patch.object(
                github_release.subprocess,
                "run",
                return_value=response(stderr=f"gh: rejected {token} (HTTP 401)", returncode=1),
            ),
        ):
            result = github_release.main(
                [
                    "list",
                    "--repository",
                    "hermeticbuild/rust-redist",
                    "--release-id",
                    "12",
                    "--output",
                    "/tmp/unused-rust-redist-assets.json",
                ]
            )

        self.assertEqual(result, 1)
        self.assertNotIn(token, self.stderr.getvalue())
        self.assertIn("[REDACTED]", self.stderr.getvalue())


class LatestRustVersionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        specification = importlib.util.spec_from_file_location(
            "latest_rust_version", TOOLS_DIRECTORY / "latest-rust-version.py"
        )
        assert specification is not None and specification.loader is not None
        cls.module = importlib.util.module_from_spec(specification)
        specification.loader.exec_module(cls.module)

    def test_latest_version_accepts_published_stable_release(self) -> None:
        release = {"tag_name": "1.97.1", "draft": False, "prerelease": False}
        reply = io.BytesIO(json.dumps(release).encode("utf-8"))
        with mock.patch.object(self.module, "urlopen", return_value=reply) as request:
            self.assertEqual(self.module.latest_stable_version(), "1.97.1")

        self.assertEqual(
            request.call_args.args[0].full_url,
            "https://api.github.com/repos/rust-lang/rust/releases/latest",
        )

    def test_latest_version_rejects_unstable_tags(self) -> None:
        for tag in ("1.97.1-beta.1", "v1.97.1", "1.97", "01.97.1"):
            with self.subTest(tag=tag):
                reply = io.BytesIO(json.dumps({"tag_name": tag}).encode("utf-8"))
                with (
                    mock.patch.object(self.module, "urlopen", return_value=reply),
                    self.assertRaises(ValueError),
                ):
                    self.module.latest_stable_version()


if __name__ == "__main__":
    unittest.main()
