#!/usr/bin/env python3
"""Offline tests for Rust release planning, redistribution, and manifests."""

from __future__ import annotations

import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import tomllib
import unittest
from unittest import mock


sys.path.insert(0, str(Path(__file__).resolve().parent))
import rust_redist


VERSION = "1.97.1"
REPOSITORY = "hermeticbuild/rust-redist"
HOST = "x86_64-unknown-linux-gnu"
DOTTED_TARGET = "thumbv8m.main-none-eabi"
SOURCE_FILENAME = f"rustc-{VERSION}-src.tar.xz"


def digest(value: str | bytes) -> str:
    if isinstance(value, str):
        value = value.encode("utf-8")
    return hashlib.sha256(value).hexdigest()


def archive_section(package: str, target: str, filename: str, *, available: bool = True) -> str:
    key = target if target.replace("-", "").replace("_", "").isalnum() else json.dumps(target)
    header = f"[pkg.{package}.target.{key}]\n"
    if not available:
        return header + "available = false\n\n"
    basename = filename.removesuffix(".tar.xz")
    return (
        header
        + "available = true\n"
        + f'url = "https://static.rust-lang.org/dist/2026-07-16/{basename}.tar.gz"\n'
        + f'hash = "{digest(basename + ".gz")}"\n'
        + f'xz_url = "https://static.rust-lang.org/dist/2026-07-16/{filename}"\n'
        + f'xz_hash = "{digest(filename)}"\n\n'
    )


def fixture_manifest() -> str:
    parts = [
        'manifest-version = "2"\n',
        'date = "2026-07-16"\n\n',
        '[pkg.rust]\nversion = "1.97.1 (fixture 2026-07-14)"\n\n',
        '[pkg.rustc]\nversion = "1.97.1"\n\n',
        archive_section("rustc", HOST, f"rustc-{VERSION}-{HOST}.tar.xz"),
        archive_section("rustc", "aarch64-unknown-linux-gnu", "unavailable.tar.xz", available=False),
        '[pkg.cargo]\nversion = "1.97.1"\n\n',
        archive_section("cargo", HOST, f"cargo-{VERSION}-{HOST}.tar.xz"),
        '[pkg.clippy-preview]\nversion = "1.97.1"\n\n',
        archive_section("clippy-preview", HOST, f"clippy-{VERSION}-{HOST}.tar.xz"),
        '[pkg.rust-std]\nversion = "1.97.1"\n\n',
        archive_section("rust-std", HOST, f"rust-std-{VERSION}-{HOST}.tar.xz"),
        archive_section(
            "rust-std",
            DOTTED_TARGET,
            f"rust-std-{VERSION}-{DOTTED_TARGET}.tar.xz",
        ),
        archive_section("rust-std", "unavailable-target", "unavailable.tar.xz", available=False),
        '[pkg.rust-src]\nversion = "1.97.1"\n\n',
        archive_section("rust-src", "*", f"rust-src-{VERSION}.tar.xz"),
        '[[artifacts.source-code.target."*"]]\n',
        f'url = "https://static.rust-lang.org/dist/2026-07-16/rustc-{VERSION}-src.tar.gz"\n',
        f'hash-sha256 = "{digest("compiler-source-gzip")}"\n\n',
        '[[artifacts.source-code.target."*"]]\n',
        f'url = "https://static.rust-lang.org/dist/2026-07-16/{SOURCE_FILENAME}"\n',
        f'hash-sha256 = "{digest(SOURCE_FILENAME)}"\n\n',
        '[renames.clippy]\nto = "clippy-preview"\n',
    ]
    return "".join(parts)


def fixture_configuration() -> dict[str, list[str]]:
    return {
        "execution_hosts": [HOST, "aarch64-unknown-linux-gnu"],
        "host_components": ["rustc", "cargo", "clippy-preview", "rustc-dev"],
        "stdlib_targets": [HOST, DOTTED_TARGET, "unavailable-target"],
    }


def fake_download(url: str, destination: Path, *, expected_sha256: str | None = None) -> str:
    manifest = fixture_manifest().encode("utf-8")
    if url.endswith(f"channel-rust-{VERSION}.toml"):
        content = manifest
    elif url.endswith(f"channel-rust-{VERSION}.toml.sha256"):
        content = f"{digest(manifest)}  channel-rust-{VERSION}.toml\n".encode("utf-8")
    elif url.endswith(f"{SOURCE_FILENAME}.sha256"):
        content = f"{digest(SOURCE_FILENAME)}  {SOURCE_FILENAME}\n".encode("utf-8")
    elif url.endswith(".asc"):
        content = b"fixture detached signature\n"
    else:
        content = Path(url).name.encode("utf-8")
    if expected_sha256 is not None and digest(content) != expected_sha256:
        raise rust_redist.RedistError("fixture checksum mismatch")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(content)
    return digest(content)


class ChecksumTests(unittest.TestCase):
    def test_checksum_accepts_text_and_binary_filenames(self) -> None:
        expected = "a" * 64
        self.assertEqual(rust_redist.parse_checksum(f"{expected}  archive.tar.xz\n"), expected)
        self.assertEqual(
            rust_redist.parse_checksum(
                f"{expected.upper()} *archive.tar.xz\n",
                expected_filename="archive.tar.xz",
            ),
            expected,
        )

    def test_checksum_rejects_wrong_filename_and_multiple_lines(self) -> None:
        with self.assertRaisesRegex(rust_redist.RedistError, "expected 'correct'"):
            rust_redist.parse_checksum("a" * 64 + "  wrong\n", expected_filename="correct")
        with self.assertRaisesRegex(rust_redist.RedistError, "exactly one line"):
            rust_redist.parse_checksum("a" * 64 + "\n" + "b" * 64 + "\n")

    def test_download_uses_curl_and_verifies_content(self) -> None:
        content = b"authenticated archive bytes"

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[command.index("--output") + 1]).write_bytes(content)
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive.tar.xz"
            with mock.patch.object(rust_redist.subprocess, "run", side_effect=run) as curl:
                actual = rust_redist.download(
                    "https://static.rust-lang.org/dist/archive.tar.xz",
                    destination,
                    expected_sha256=digest(content),
                )
            self.assertEqual(actual, digest(content))
            self.assertEqual(destination.read_bytes(), content)
            command = curl.call_args.args[0]
            self.assertEqual(command[0], "curl")
            self.assertIn("--fail", command)
            self.assertIn("--retry", command)

    def test_download_rejects_invalid_checksum_without_retaining_file(self) -> None:
        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[command.index("--output") + 1]).write_bytes(b"unexpected bytes")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive.tar.xz"
            with mock.patch.object(rust_redist.subprocess, "run", side_effect=run):
                with self.assertRaisesRegex(rust_redist.RedistError, "SHA-256 mismatch"):
                    rust_redist.download(
                        "https://static.rust-lang.org/dist/archive.tar.xz",
                        destination,
                        expected_sha256="a" * 64,
                    )
            self.assertFalse(destination.exists())
            self.assertEqual(list(Path(temporary).iterdir()), [])

    def test_download_encodes_unsafe_url_path_and_preserves_existing_escapes(self) -> None:
        content = b"historical llvm-tools archive"

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[command.index("--output") + 1]).write_bytes(content)
            return subprocess.CompletedProcess(command, 0, "", "")

        signed_url = (
            "https://static.rust-lang.org/dist/already%20encoded/"
            f"llvm-tools-1.35.0 (3c235d560 2019-05-20)-{HOST}.tar.xz"
        )
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(rust_redist.subprocess, "run", side_effect=run) as curl:
                rust_redist.download(signed_url, Path(temporary) / "llvm-tools.tar.xz")
        self.assertEqual(
            curl.call_args.args[0][-1],
            "https://static.rust-lang.org/dist/already%20encoded/"
            f"llvm-tools-1.35.0%20%283c235d560%202019-05-20%29-{HOST}.tar.xz",
        )

    def test_gpg_always_uses_explicit_home(self) -> None:
        with mock.patch.object(
            rust_redist.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, "", ""),
        ) as run:
            rust_redist.run_gpg(Path("/temporary/private-gpg"), "--verify", "signature", "payload")
        self.assertEqual(
            run.call_args.args[0],
            [
                "gpg",
                "--batch",
                "--no-options",
                "--homedir",
                "/temporary/private-gpg",
                "--verify",
                "signature",
                "payload",
            ],
        )


class TargetConfigurationTests(unittest.TestCase):
    def test_rules_rs_execution_hosts_components_and_targets(self) -> None:
        configuration = rust_redist.load_target_configuration()
        self.assertEqual(len(configuration["execution_hosts"]), 6)
        self.assertEqual(len(configuration["host_components"]), 7)
        self.assertEqual(len(configuration["stdlib_targets"]), 70)
        self.assertIn("llvm-tools-preview", configuration["host_components"])
        self.assertIn("rustc-dev", configuration["host_components"])
        self.assertIn("wasm32-wasip2", configuration["stdlib_targets"])
        self.assertIn(DOTTED_TARGET, configuration["stdlib_targets"])

    def test_unavailable_historical_component_is_skipped(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        self.assertIsNone(
            rust_redist.archive_from_package(
                manifest,
                "rustc",
                "aarch64-unknown-linux-gnu",
                group="host-aarch64-unknown-linux-gnu",
            )
        )
        self.assertIsNone(
            rust_redist.archive_from_package(manifest, "rustc-dev", HOST, group="host")
        )

    def test_selected_archive_preserves_exact_upstream_basename(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        archive = rust_redist.archive_from_package(
            manifest,
            "clippy-preview",
            HOST,
            group=f"host-{HOST}",
        )
        assert archive is not None
        filename, metadata = archive
        self.assertEqual(filename, f"clippy-{VERSION}-{HOST}.tar.zst")
        self.assertEqual(metadata["component"], "clippy-preview")
        self.assertEqual(metadata["manifest_target"], HOST)

    def test_historical_gzip_only_component_uses_signed_gzip_hash(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        target = manifest["pkg"]["cargo"]["target"][HOST]
        del target["xz_url"]
        del target["xz_hash"]
        archive = rust_redist.archive_from_package(
            manifest,
            "cargo",
            HOST,
            group=f"host-{HOST}",
        )
        assert archive is not None
        filename, metadata = archive
        self.assertEqual(filename, f"cargo-{VERSION}-{HOST}.tar.zst")
        self.assertEqual(metadata["source_url"], target["url"])
        self.assertEqual(metadata["source_sha256"], target["hash"])

    def test_historical_cargo_nightly_basename_is_normalized(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        target = manifest["pkg"]["cargo"]["target"][HOST]
        del target["xz_url"]
        del target["xz_hash"]
        target["url"] = f"https://static.rust-lang.org/cargo-dist/cargo-nightly-{HOST}.tar.gz"
        target["hash"] = digest("historical-cargo")
        archive = rust_redist.archive_from_package(
            manifest,
            "cargo",
            HOST,
            group=f"host-{HOST}",
        )
        assert archive is not None
        filename, metadata = archive
        self.assertEqual(filename, f"cargo-{VERSION}-{HOST}.tar.zst")
        self.assertEqual(metadata["source_url"], target["url"])

    def test_historical_xz_cargo_version_is_normalized_to_rust_release(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        manifest["pkg"]["rust"]["version"] = "1.35.0 (fixture 2019-05-23)"
        target = manifest["pkg"]["cargo"]["target"][HOST]
        target["xz_url"] = (
            f"https://static.rust-lang.org/dist/2019-05-23/cargo-0.36.0-{HOST}.tar.xz"
        )
        target["xz_hash"] = digest("cargo-0.36.0")
        archive = rust_redist.archive_from_package(
            manifest,
            "cargo",
            HOST,
            group=f"host-{HOST}",
        )
        assert archive is not None
        filename, metadata = archive
        self.assertEqual(filename, f"cargo-1.35.0-{HOST}.tar.zst")
        self.assertEqual(metadata["source_url"], target["xz_url"])
        self.assertEqual(metadata["source_sha256"], target["xz_hash"])

    def test_historical_xz_components_are_normalized_to_rust_release(self) -> None:
        for package, upstream_basename, output_basename in (
            ("clippy-preview", f"clippy-0.0.212-{HOST}", f"clippy-1.35.0-{HOST}"),
            ("rustfmt-preview", f"rustfmt-1.2.0-{HOST}", f"rustfmt-1.35.0-{HOST}"),
            (
                "llvm-tools-preview",
                f"llvm-tools-1.35.0 (3c235d560 2019-05-20)-{HOST}",
                f"llvm-tools-1.35.0-{HOST}",
            ),
        ):
            with self.subTest(package=package):
                manifest = tomllib.loads(fixture_manifest())
                manifest["pkg"]["rust"]["version"] = "1.35.0 (fixture 2019-05-23)"
                signed_url = (
                    "https://static.rust-lang.org/dist/2019-05-23/"
                    + upstream_basename
                    + ".tar.xz"
                )
                signed_hash = digest(upstream_basename)
                manifest["pkg"][package] = {
                    "target": {
                        HOST: {
                            "available": True,
                            "xz_url": signed_url,
                            "xz_hash": signed_hash,
                        }
                    }
                }
                archive = rust_redist.archive_from_package(
                    manifest,
                    package,
                    HOST,
                    group=f"host-{HOST}",
                )
                assert archive is not None
                filename, metadata = archive
                self.assertEqual(filename, output_basename + ".tar.zst")
                self.assertEqual(metadata["source_url"], signed_url)
                self.assertEqual(metadata["source_sha256"], signed_hash)

    def test_configuration_rejects_path_traversal_identifiers(self) -> None:
        invalid = fixture_configuration()
        invalid["execution_hosts"][0] = "../escape"
        with mock.patch.object(rust_redist, "read_json", return_value=invalid):
            with self.assertRaisesRegex(rust_redist.RedistError, "execution_hosts"):
                rust_redist.load_target_configuration()


class PlanTests(unittest.TestCase):
    def create_fixture_plan(self, directory: Path) -> dict[str, object]:
        with (
            mock.patch.object(
                rust_redist,
                "load_target_configuration",
                return_value=fixture_configuration(),
            ),
            mock.patch.object(rust_redist, "download", side_effect=fake_download),
            mock.patch.object(rust_redist, "create_gpg_home", side_effect=lambda path: path),
            mock.patch.object(rust_redist, "verify_detached_signature"),
            mock.patch.object(sys, "stderr", io.StringIO()),
        ):
            return rust_redist.create_plan(
                VERSION,
                directory / "release-plan.json",
                directory,
                REPOSITORY,
            )

    def test_plan_verifies_provenance_and_groups_available_components(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = self.create_fixture_plan(directory)
            self.assertEqual(plan["compression"], rust_redist.COMPRESSION)
            self.assertEqual(len(plan["archives"]), 7)
            self.assertEqual(
                [group["group"] for group in plan["groups"]],
                ["sources", f"host-{HOST}", "std-01"],
            )
            self.assertNotIn("host-aarch64-unknown-linux-gnu", str(plan["groups"]))
            provenance_filename = f"channel-rust-{VERSION}.upstream.toml"
            self.assertEqual(
                (directory / (provenance_filename + ".sha256")).read_text(encoding="utf-8"),
                f"{digest(fixture_manifest())}  {provenance_filename}\n",
            )
            self.assertTrue((directory / (provenance_filename + ".asc")).is_file())
            source = plan["archives"][f"rustc-{VERSION}-src.tar.zst"]
            self.assertEqual(source["source_sha256"], digest(SOURCE_FILENAME))
            self.assertEqual(source["signature_url"], source["source_url"] + ".asc")

    def test_matrix_contains_group_records_without_archive_data(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_fixture_plan(directory)
            self.assertEqual(
                rust_redist.matrix(directory / "release-plan.json"),
                {
                    "include": [
                        {"group": "sources"},
                        {"group": f"host-{HOST}"},
                        {"group": "std-01"},
                    ]
                },
            )

    def test_sources_group_runs_first_without_reordering_other_groups(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = self.create_fixture_plan(directory)
            groups = plan["groups"]
            self.assertEqual(groups[0]["group"], "sources")
            self.assertEqual(
                [group["group"] for group in groups[1:]],
                [f"host-{HOST}", "std-01"],
            )
            self.assertEqual(
                {filename for group in groups for filename in group["archives"]},
                set(plan["archives"]),
            )

    def test_signed_compiler_source_hash_must_match_checksum(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        manifest["artifacts"]["source-code"]["target"]["*"][1]["hash-sha256"] = "f" * 64
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(rust_redist, "download", side_effect=fake_download):
                with self.assertRaisesRegex(rust_redist.RedistError, "signed channel manifest"):
                    rust_redist.source_archive_from_manifest(manifest, VERSION, Path(temporary))

    def test_historical_manifest_without_source_artifacts_uses_detached_signature(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        del manifest["artifacts"]
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(rust_redist, "download", side_effect=fake_download):
                filename, metadata = rust_redist.source_archive_from_manifest(
                    manifest,
                    VERSION,
                    Path(temporary),
                )
        self.assertEqual(filename, f"rustc-{VERSION}-src.tar.zst")
        self.assertEqual(metadata["source_url"], f"{rust_redist.RUST_DIST_URL}/{SOURCE_FILENAME}")
        self.assertEqual(metadata["signature_url"], metadata["source_url"] + ".asc")

    def test_historical_compiler_source_falls_back_to_signed_gzip(self) -> None:
        manifest = tomllib.loads(fixture_manifest())
        del manifest["artifacts"]
        gzip_filename = f"rustc-{VERSION}-src.tar.gz"

        def gzip_download(
            url: str,
            destination: Path,
            *,
            expected_sha256: str | None = None,
        ) -> str:
            if ".tar.xz" in url:
                raise rust_redist.RedistError(f"could not download {url}: HTTP 404")
            if url.endswith(".sha256"):
                content = f"{digest(gzip_filename)}  {gzip_filename}\n".encode("utf-8")
            else:
                content = b"gzip detached signature"
            destination.write_bytes(content)
            return digest(content)

        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.object(rust_redist, "download", side_effect=gzip_download):
                filename, metadata = rust_redist.source_archive_from_manifest(
                    manifest,
                    VERSION,
                    Path(temporary),
                )
        self.assertEqual(filename, f"rustc-{VERSION}-src.tar.zst")
        self.assertEqual(metadata["source_url"], f"{rust_redist.RUST_DIST_URL}/{gzip_filename}")
        self.assertEqual(metadata["source_sha256"], digest(gzip_filename))


class CompressionTests(unittest.TestCase):
    def test_compression_streams_xz_directly_to_maximum_zstd(self) -> None:
        decompressor = mock.Mock()
        decompressor.stdout = io.BytesIO(b"uncompressed tar bytes")
        decompressor.stderr = io.BytesIO()
        decompressor.wait.return_value = 0

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[-1]).write_bytes(b"compressed tar bytes")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "archive.tar.xz"
            destination = Path(temporary) / "archive.tar.zst"
            source.write_bytes(b"xz archive")
            with (
                mock.patch.object(rust_redist.subprocess, "Popen", return_value=decompressor) as xz,
                mock.patch.object(rust_redist.subprocess, "run", side_effect=run) as zstd,
            ):
                rust_redist.compress_archive(source, destination)
            self.assertEqual(xz.call_args.args[0], ["xz", "-dc", str(source)])
            self.assertEqual(
                zstd.call_args.args[0],
                ["zstd", "--ultra", "-22", "-T2", "-o", str(destination)],
            )
            self.assertIs(zstd.call_args.kwargs["stdin"], decompressor.stdout)

    def test_failed_compression_removes_partial_archive(self) -> None:
        decompressor = mock.Mock()
        decompressor.stdout = io.BytesIO()
        decompressor.stderr = io.BytesIO()
        decompressor.wait.return_value = 0

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[-1]).write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1, "", "compression failed")

        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary) / "archive.tar.zst"
            with (
                mock.patch.object(rust_redist.subprocess, "Popen", return_value=decompressor),
                mock.patch.object(rust_redist.subprocess, "run", side_effect=run),
            ):
                with self.assertRaisesRegex(rust_redist.RedistError, "compression failed"):
                    rust_redist.compress_archive(Path(temporary) / "archive.tar.xz", destination)
            self.assertFalse(destination.exists())

    def test_historical_gzip_archive_streams_directly_to_maximum_zstd(self) -> None:
        decompressor = mock.Mock()
        decompressor.stdout = io.BytesIO(b"uncompressed tar bytes")
        decompressor.stderr = io.BytesIO()
        decompressor.wait.return_value = 0

        def run(command: list[str], **_: object) -> subprocess.CompletedProcess[str]:
            Path(command[-1]).write_bytes(b"compressed tar bytes")
            return subprocess.CompletedProcess(command, 0, "", "")

        with tempfile.TemporaryDirectory() as temporary:
            source = Path(temporary) / "archive.tar.gz"
            destination = Path(temporary) / "archive.tar.zst"
            source.write_bytes(b"gzip archive")
            with (
                mock.patch.object(rust_redist.subprocess, "Popen", return_value=decompressor) as gzip,
                mock.patch.object(rust_redist.subprocess, "run", side_effect=run) as zstd,
            ):
                rust_redist.compress_archive(source, destination)
            self.assertEqual(gzip.call_args.args[0], ["gzip", "-dc", str(source)])
            self.assertEqual(zstd.call_args.args[0][1:4], ["--ultra", "-22", "-T2"])


class RepackAndFinalizeTests(PlanTests):
    def repack_fixture_group(self, directory: Path, group: str) -> dict[str, object]:
        def compress(source: Path, destination: Path) -> None:
            destination.write_bytes(b"redistributed:" + source.read_bytes())

        with (
            mock.patch.object(rust_redist, "download", side_effect=fake_download),
            mock.patch.object(rust_redist, "compress_archive", side_effect=compress),
            mock.patch.object(rust_redist, "create_gpg_home", side_effect=lambda path: path),
            mock.patch.object(rust_redist, "verify_detached_signature") as verify,
            mock.patch.object(sys, "stderr", io.StringIO()),
        ):
            fragment = rust_redist.repack(
                directory / "release-plan.json",
                group,
                directory / "fragments" / group,
            )
            if group == "sources":
                verify.assert_called_once()
            else:
                verify.assert_not_called()
            return fragment

    def test_source_group_verifies_detached_signature_and_writes_checksums(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_fixture_plan(directory)
            fragment = self.repack_fixture_group(directory, "sources")
            self.assertEqual(len(fragment["archives"]), 2)
            for filename, metadata in fragment["archives"].items():
                archive_path = directory / "fragments" / "sources" / filename
                self.assertEqual(rust_redist.sha256_file(archive_path), metadata["sha256"])
                self.assertEqual(
                    (archive_path.parent / (filename + ".sha256")).read_text(encoding="utf-8"),
                    f"{metadata['sha256']}  {filename}\n",
                )

    def test_finalize_preserves_upstream_fallbacks_and_adds_source_artifact(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = self.create_fixture_plan(directory)
            for group in plan["groups"]:
                self.repack_fixture_group(directory, group["group"])

            output = directory / "out"
            with mock.patch.object(sys, "stderr", io.StringIO()):
                result = rust_redist.finalize(
                    directory / "release-plan.json",
                    directory / "fragments",
                    output,
                    REPOSITORY,
                    VERSION,
                )
            self.assertEqual(result["compression"]["level"], 22)
            self.assertEqual(result["compression"]["arguments"], ["--ultra", "-22", "-T2"])
            self.assertEqual(set(result["archives"]), set(plan["archives"]))
            channel_path = output / f"channel-rust-{VERSION}.toml"
            rewritten = tomllib.loads(channel_path.read_text(encoding="utf-8"))
            target = rewritten["pkg"]["rust-std"]["target"][DOTTED_TARGET]
            filename = f"rust-std-{VERSION}-{DOTTED_TARGET}.tar.zst"
            self.assertEqual(target["zst_hash"], result["archives"][filename]["sha256"])
            self.assertEqual(
                target["zst_url"],
                f"https://github.com/{REPOSITORY}/releases/download/{VERSION}/{filename}",
            )
            self.assertTrue(target["url"].endswith(".tar.gz"))
            self.assertTrue(target["xz_url"].endswith(".tar.xz"))
            source_entries = rewritten["artifacts"]["source-code"]["target"]["*"]
            self.assertEqual(len(source_entries), 3)
            self.assertTrue(source_entries[-1]["url"].endswith(f"rustc-{VERSION}-src.tar.zst"))
            self.assertEqual(
                {path.name for path in output.iterdir()},
                {
                    "manifest.json",
                    "manifest.json.sha256",
                    "SHA256SUMS",
                    f"channel-rust-{VERSION}.toml",
                    f"channel-rust-{VERSION}.toml.sha256",
                },
            )
            checksum_text = (output / "SHA256SUMS").read_text(encoding="utf-8")
            self.assertIn(f"channel-rust-{VERSION}.upstream.toml", checksum_text)

    def test_finalize_rejects_missing_fragments_and_wrong_release_tag(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_fixture_plan(directory)
            (directory / "fragments").mkdir()
            with self.assertRaisesRegex(rust_redist.RedistError, "missing redistribution fragments"):
                rust_redist.finalize(
                    directory / "release-plan.json",
                    directory / "fragments",
                    directory / "out",
                    REPOSITORY,
                    VERSION,
                )
            with self.assertRaisesRegex(rust_redist.RedistError, "must equal Rust version"):
                rust_redist.finalize(
                    directory / "release-plan.json",
                    directory / "fragments",
                    directory / "out",
                    REPOSITORY,
                    "v" + VERSION,
                )

    def test_finalize_rejects_fragment_metadata_that_disagrees_with_plan(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = self.create_fixture_plan(directory)
            for group in plan["groups"]:
                self.repack_fixture_group(directory, group["group"])
            fragment_path = directory / "fragments" / "sources" / "manifest-sources.json"
            fragment = json.loads(fragment_path.read_text(encoding="utf-8"))
            first_archive = next(iter(fragment["archives"].values()))
            first_archive["source_url"] = "https://static.rust-lang.org/dist/tampered.tar.xz"
            fragment_path.write_text(json.dumps(fragment), encoding="utf-8")
            with self.assertRaisesRegex(rust_redist.RedistError, "source_url"):
                rust_redist.finalize(
                    directory / "release-plan.json",
                    directory / "fragments",
                    directory / "out",
                    REPOSITORY,
                    VERSION,
                )

    def test_repack_rejects_path_traversal_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            self.create_fixture_plan(directory)
            with self.assertRaisesRegex(rust_redist.RedistError, "group"):
                rust_redist.repack(
                    directory / "release-plan.json",
                    "../escape",
                    directory / "out",
                )

    def test_finalize_rejects_release_assets_at_github_size_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            plan = self.create_fixture_plan(directory)
            for group in plan["groups"]:
                self.repack_fixture_group(directory, group["group"])
            fragment_path = directory / "fragments" / "sources" / "manifest-sources.json"
            fragment = json.loads(fragment_path.read_text(encoding="utf-8"))
            next(iter(fragment["archives"].values()))["size"] = 2 * 1024 * 1024 * 1024
            fragment_path.write_text(json.dumps(fragment), encoding="utf-8")
            with self.assertRaisesRegex(rust_redist.RedistError, "2 GiB"):
                rust_redist.finalize(
                    directory / "release-plan.json",
                    directory / "fragments",
                    directory / "out",
                    REPOSITORY,
                    VERSION,
                )


if __name__ == "__main__":
    unittest.main()
