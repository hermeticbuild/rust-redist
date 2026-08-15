#!/usr/bin/env python3
"""Verify Rust release artifacts and redistribute their tar streams as Zstandard."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import tomllib
from typing import Any
import urllib.parse


RUST_DIST_URL = "https://static.rust-lang.org/dist"
RUST_RELEASE_KEY_URL = "https://static.rust-lang.org/rust-key.gpg.ascii"
RUST_RELEASE_KEY_SHA256 = (
    "e54b09a439647e006b4831eec9785cbaaf3e07ab371c3a6ee6a68e1bdb9fbc6b"
)
COMPRESSION = {
    "format": "zstd",
    "level": 22,
    "arguments": ["--ultra", "-22", "-T2"],
}
STDLIB_GROUP_SIZE = 10
DOWNLOAD_CHUNK_SIZE = 1024 * 1024
MAX_GITHUB_ASSET_SIZE = 2 * 1024 * 1024 * 1024
SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")
VERSION_PATTERN = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")
REPOSITORY_PATTERN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
IDENTIFIER_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
BARE_TOML_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]+")


class RedistError(Exception):
    """An invalid Rust release, release plan, or redistribution artifact."""


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(DOWNLOAD_CHUNK_SIZE), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_sha256(value: Any, description: str) -> str:
    if not isinstance(value, str) or SHA256_PATTERN.fullmatch(value) is None:
        raise RedistError(f"invalid SHA-256 for {description}: {value!r}")
    return value


def validate_repository(repository: str) -> str:
    if not isinstance(repository, str) or REPOSITORY_PATTERN.fullmatch(repository) is None:
        raise RedistError(f"invalid GitHub repository: {repository!r}")
    return repository


def validate_version(version: str) -> str:
    if not isinstance(version, str) or VERSION_PATTERN.fullmatch(version) is None:
        raise RedistError(f"expected a stable Rust release version, got {version!r}")
    return version


def validate_identifier(value: Any, description: str) -> str:
    if not isinstance(value, str) or IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise RedistError(f"invalid {description}: {value!r}")
    return value


def validate_archive_filename(value: Any) -> str:
    filename = validate_identifier(value, "archive filename")
    if not filename.endswith(".tar.zst"):
        raise RedistError(f"invalid archive filename: {filename!r}")
    return filename


def validate_asset_size(size: Any, filename: str) -> int:
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        raise RedistError(f"invalid redistributed archive size for {filename}")
    if size >= MAX_GITHUB_ASSET_SIZE:
        raise RedistError(f"redistributed archive {filename} exceeds GitHub's 2 GiB asset limit")
    return size


def validate_source_url(url: Any, description: str) -> str:
    if not isinstance(url, str):
        raise RedistError(f"missing upstream URL for {description}")
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "static.rust-lang.org":
        raise RedistError(f"unexpected upstream URL for {description}: {url!r}")
    if parsed.query or parsed.fragment:
        raise RedistError(f"unexpected query or fragment in upstream URL: {url!r}")
    return url


def source_basename(url: str) -> str:
    filename = Path(urllib.parse.unquote(urllib.parse.urlparse(url).path)).name
    if not filename or "/" in filename or "\\" in filename:
        raise RedistError(f"invalid upstream archive filename in {url!r}")
    return filename


def write_json(path: Path, content: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise RedistError(f"could not read JSON file {path}: {error}") from error


def parse_checksum(content: str, *, expected_filename: str | None = None) -> str:
    lines = content.splitlines()
    if len(lines) != 1:
        raise RedistError("expected a SHA-256 checksum file containing exactly one line")
    match = re.fullmatch(r"([0-9a-fA-F]{64})(?:[ \t]+\*?(.+))?", lines[0])
    if match is None:
        raise RedistError(f"invalid SHA-256 checksum line: {lines[0]!r}")
    filename = match.group(2)
    if expected_filename is not None and filename not in (None, expected_filename):
        raise RedistError(
            f"SHA-256 checksum names {filename!r}, expected {expected_filename!r}"
        )
    return match.group(1).lower()


def write_checksum(path: Path, digest: str) -> Path:
    digest = validate_sha256(digest, str(path))
    checksum_path = path.with_name(path.name + ".sha256")
    checksum_path.write_text(f"{digest}  {path.name}\n", encoding="utf-8")
    return checksum_path


def download(url: str, destination: Path, *, expected_sha256: str | None = None) -> str:
    validate_source_url(url, str(destination))
    parsed_url = urllib.parse.urlsplit(url)
    transport_url = urllib.parse.urlunsplit(
        (
            parsed_url.scheme,
            parsed_url.netloc,
            urllib.parse.quote(parsed_url.path, safe="/%"),
            parsed_url.query,
            parsed_url.fragment,
        )
    )
    if expected_sha256 is not None:
        validate_sha256(expected_sha256, url)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent,
            prefix=".rust-redist-download-",
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
        command = [
            "curl",
            "--fail",
            "--location",
            "--retry",
            "5",
            "--retry-delay",
            "2",
            "--retry-all-errors",
            "--connect-timeout",
            "30",
            "--speed-limit",
            "1024",
            "--speed-time",
            "60",
            "--silent",
            "--show-error",
            "--output",
            str(temporary_path),
            "--",
            transport_url,
        ]
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False)
        except OSError as error:
            raise RedistError(f"could not execute curl: {error}") from error
        if result.returncode != 0:
            details = result.stderr.strip() or f"exit status {result.returncode}"
            raise RedistError(f"could not download {url}: {details}")
        actual_sha256 = sha256_file(temporary_path)
        if expected_sha256 is not None and actual_sha256 != expected_sha256:
            raise RedistError(
                f"SHA-256 mismatch for {url}: expected {expected_sha256}, got "
                f"{actual_sha256}"
            )
        temporary_path.replace(destination)
        temporary_path = None
        return actual_sha256
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def create_gpg_home(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    path.chmod(0o700)
    key_path = path / "rust-key.gpg.ascii"
    download(RUST_RELEASE_KEY_URL, key_path, expected_sha256=RUST_RELEASE_KEY_SHA256)
    run_gpg(path, "--import", str(key_path))
    return path


def run_gpg(home: Path, *arguments: str) -> None:
    command = ["gpg", "--batch", "--no-options", "--homedir", str(home), *arguments]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=False)
    except OSError as error:
        raise RedistError(f"could not execute gpg: {error}") from error
    if result.returncode != 0:
        details = result.stderr.strip() or f"exit status {result.returncode}"
        raise RedistError(f"GPG verification failed: {details}")


def verify_detached_signature(home: Path, signature: Path, payload: Path) -> None:
    run_gpg(home, "--verify", str(signature), str(payload))


def load_target_configuration() -> dict[str, list[str]]:
    configuration = read_json(Path(__file__).with_name("targets.json"))
    if not isinstance(configuration, dict):
        raise RedistError("tools/targets.json must contain an object")
    for key in ("execution_hosts", "host_components", "stdlib_targets"):
        values = configuration.get(key)
        if not isinstance(values, list) or not values or any(
            not isinstance(value, str) or not value for value in values
        ):
            raise RedistError(f"tools/targets.json has an invalid {key!r} list")
        if len(values) != len(set(values)):
            raise RedistError(f"tools/targets.json contains duplicate {key}")
        for value in values:
            validate_identifier(value, f"tools/targets.json {key} identifier")
    return configuration


def archive_from_package(
    manifest: dict[str, Any],
    package: str,
    target: str,
    *,
    group: str,
) -> tuple[str, dict[str, Any]] | None:
    validate_identifier(package, "component")
    if target != "*":
        validate_identifier(target, "target")
    validate_identifier(group, "group")
    package_data = manifest.get("pkg", {}).get(package)
    if not isinstance(package_data, dict):
        return None
    target_data = package_data.get("target", {}).get(target)
    if not isinstance(target_data, dict) or not target_data.get("available", False):
        return None

    description = f"{package} for {target}"
    if target_data.get("xz_url") is not None and target_data.get("xz_hash") is not None:
        source_url = validate_source_url(target_data["xz_url"], description)
        source_sha256 = validate_sha256(target_data["xz_hash"], description)
        source_extension = ".tar.xz"
    else:
        source_url = validate_source_url(target_data.get("url"), description)
        source_sha256 = validate_sha256(target_data.get("hash"), description)
        source_extension = ".tar.gz"
    source_filename = source_basename(source_url)
    if not source_filename.endswith(source_extension):
        raise RedistError(f"expected a {source_extension} upstream archive for {description}")
    rust_package = manifest.get("pkg", {}).get("rust", {})
    release_version = validate_version(rust_package.get("version", "").split(" ", 1)[0])
    archive_component = package.removesuffix("-preview")
    target_suffix = "" if target == "*" else f"-{target}"
    filename = f"{archive_component}-{release_version}{target_suffix}.tar.zst"
    validate_archive_filename(filename)
    return filename, {
        "component": package,
        "target": None if target == "*" else target,
        "source_url": source_url,
        "source_sha256": source_sha256,
        "group": group,
        "manifest_package": package,
        "manifest_target": target,
    }


def source_archive_from_manifest(
    manifest: dict[str, Any],
    version: str,
    temporary_directory: Path,
) -> tuple[str, dict[str, Any]]:
    source_filenames = [f"rustc-{version}-src.tar.xz", f"rustc-{version}-src.tar.gz"]
    signed_sources: dict[str, tuple[str, str]] = {}
    artifacts = manifest.get("artifacts", {})
    if isinstance(artifacts, dict):
        source_code = artifacts.get("source-code", {})
        if isinstance(source_code, dict):
            source_targets = source_code.get("target", {})
            if isinstance(source_targets, dict):
                for entry in source_targets.get("*", []):
                    if not isinstance(entry, dict):
                        continue
                    candidate_url = entry.get("url")
                    if not isinstance(candidate_url, str):
                        continue
                    candidate_filename = source_basename(candidate_url)
                    if candidate_filename in source_filenames:
                        signed_sources[candidate_filename] = (
                            validate_source_url(candidate_url, "rustc source"),
                            validate_sha256(
                                entry.get("hash-sha256"), "signed rustc source manifest entry"
                            ),
                        )

    candidates = [
        (
            filename,
            signed_sources.get(filename, (f"{RUST_DIST_URL}/{filename}", None)),
        )
        for filename in source_filenames
        if not signed_sources or filename in signed_sources
    ]
    missing_candidates: list[str] = []
    for source_filename, (source_url, signed_source_hash) in candidates:
        checksum_path = temporary_directory / f"{source_filename}.sha256"
        signature_path = temporary_directory / f"{source_filename}.asc"
        try:
            download(source_url + ".sha256", checksum_path)
            download(source_url + ".asc", signature_path)
        except RedistError as error:
            if "404" not in str(error):
                raise
            missing_candidates.append(source_filename)
            continue

        source_sha256 = parse_checksum(
            checksum_path.read_text(encoding="utf-8"), expected_filename=source_filename
        )
        if signed_source_hash is not None and source_sha256 != signed_source_hash:
            raise RedistError(
                f"rustc source checksum disagrees with the signed channel manifest: "
                f"{source_sha256} != {signed_source_hash}"
            )
        return f"rustc-{version}-src.tar.zst", {
            "component": "rustc-src",
            "target": None,
            "source_url": source_url,
            "source_sha256": source_sha256,
            "group": "sources",
            "manifest_package": None,
            "manifest_target": None,
            "signature_url": source_url + ".asc",
        }

    raise RedistError(
        "no signed compiler-source archive is available; tried " + ", ".join(missing_candidates)
    )


def create_plan(
    version: str,
    output: Path,
    manifest_directory: Path,
    repository: str,
) -> dict[str, Any]:
    version = validate_version(version)
    repository = validate_repository(repository)
    configuration = load_target_configuration()
    manifest_directory.mkdir(parents=True, exist_ok=True)

    upstream_filename = f"channel-rust-{version}.toml"
    provenance_filename = f"channel-rust-{version}.upstream.toml"
    manifest_path = manifest_directory / provenance_filename
    checksum_path = manifest_directory / f"{provenance_filename}.sha256"
    signature_path = manifest_directory / f"{provenance_filename}.asc"
    manifest_url = f"{RUST_DIST_URL}/{upstream_filename}"

    download(manifest_url, manifest_path)
    download(manifest_url + ".sha256", checksum_path)
    download(manifest_url + ".asc", signature_path)
    expected_manifest_sha256 = parse_checksum(
        checksum_path.read_text(encoding="utf-8"), expected_filename=upstream_filename
    )
    actual_manifest_sha256 = sha256_file(manifest_path)
    if actual_manifest_sha256 != expected_manifest_sha256:
        raise RedistError(
            f"channel manifest SHA-256 mismatch: expected {expected_manifest_sha256}, "
            f"got {actual_manifest_sha256}"
        )
    write_checksum(manifest_path, actual_manifest_sha256)

    with tempfile.TemporaryDirectory(prefix="rust-redist-plan-") as temporary:
        temporary_directory = Path(temporary)
        gpg_home = create_gpg_home(temporary_directory / "gnupg")
        verify_detached_signature(gpg_home, signature_path, manifest_path)
        try:
            manifest = tomllib.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as error:
            raise RedistError(f"invalid signed Rust channel manifest: {error}") from error

        rust_package = manifest.get("pkg", {}).get("rust", {})
        rust_package_version = rust_package.get("version", "").split(" ", 1)[0]
        if rust_package_version != version:
            raise RedistError(
                f"signed Rust channel manifest contains {rust_package_version!r}, "
                f"expected {version!r}"
            )
        release_date = manifest.get("date")
        if release_date is None:
            raise RedistError("signed Rust channel manifest does not specify a release date")

        archives: dict[str, dict[str, Any]] = {}
        groups: list[dict[str, Any]] = []

        def add_archive(archive: tuple[str, dict[str, Any]] | None) -> str | None:
            if archive is None:
                return None
            filename, metadata = archive
            if filename in archives:
                raise RedistError(f"duplicate upstream archive basename: {filename}")
            archives[filename] = metadata
            return filename

        for host in configuration["execution_hosts"]:
            group = f"host-{host}"
            filenames = [
                filename
                for component in configuration["host_components"]
                if (
                    filename := add_archive(
                        archive_from_package(manifest, component, host, group=group)
                    )
                )
                is not None
            ]
            if filenames:
                groups.append({"group": group, "archives": filenames})

        stdlib_archives: list[tuple[str, dict[str, Any]]] = []
        for target in configuration["stdlib_targets"]:
            archive = archive_from_package(manifest, "rust-std", target, group="std-pending")
            if archive is not None:
                stdlib_archives.append(archive)

        for index in range(0, len(stdlib_archives), STDLIB_GROUP_SIZE):
            group = f"std-{index // STDLIB_GROUP_SIZE + 1:02d}"
            filenames = []
            for filename, metadata in stdlib_archives[index : index + STDLIB_GROUP_SIZE]:
                metadata["group"] = group
                added_filename = add_archive((filename, metadata))
                assert added_filename is not None
                filenames.append(added_filename)
            groups.append({"group": group, "archives": filenames})

        source_filenames = []
        rust_source = add_archive(archive_from_package(manifest, "rust-src", "*", group="sources"))
        if rust_source is not None:
            source_filenames.append(rust_source)
        compiler_source = add_archive(source_archive_from_manifest(manifest, version, temporary_directory))
        assert compiler_source is not None
        source_filenames.append(compiler_source)
        groups.insert(0, {"group": "sources", "archives": source_filenames})

    plan = {
        "format_version": 1,
        "rust_version": version,
        "release_date": str(release_date),
        "repository": repository,
        "compression": COMPRESSION,
        "upstream_manifest": {
            "filename": provenance_filename,
            "sha256_filename": checksum_path.name,
            "signature_filename": signature_path.name,
            "sha256": actual_manifest_sha256,
            "source_url": manifest_url,
        },
        "groups": groups,
        "archives": archives,
    }
    write_json(output, plan)
    print(
        f"Planned {len(archives)} Rust {version} archives across {len(groups)} groups",
        file=sys.stderr,
    )
    return plan


def load_plan(path: Path) -> dict[str, Any]:
    plan = read_json(path)
    if not isinstance(plan, dict) or plan.get("format_version") != 1:
        raise RedistError(f"unsupported release plan format in {path}")
    validate_version(plan.get("rust_version", ""))
    validate_repository(plan.get("repository", ""))
    if plan.get("compression") != COMPRESSION:
        raise RedistError("release plan does not require zstd --ultra -22 -T2")
    if not isinstance(plan.get("archives"), dict) or not isinstance(plan.get("groups"), list):
        raise RedistError(f"release plan {path} has invalid archives or groups")

    groups: set[str] = set()
    grouped_archives: set[str] = set()
    for group in plan["groups"]:
        if not isinstance(group, dict):
            raise RedistError(f"invalid group in release plan {path}")
        group_name = validate_identifier(group.get("group"), "group")
        if group_name in groups:
            raise RedistError(f"duplicate release plan group: {group_name}")
        groups.add(group_name)
        filenames = group.get("archives")
        if not isinstance(filenames, list) or not filenames:
            raise RedistError(f"release plan group {group_name} has no archives")
        for filename in filenames:
            filename = validate_archive_filename(filename)
            if filename in grouped_archives:
                raise RedistError(f"archive belongs to multiple release plan groups: {filename}")
            grouped_archives.add(filename)

    for filename, metadata in plan["archives"].items():
        validate_archive_filename(filename)
        if not isinstance(metadata, dict):
            raise RedistError(f"invalid release plan archive metadata for {filename}")
        validate_identifier(metadata.get("component"), f"component for {filename}")
        target = metadata.get("target")
        if target is not None:
            validate_identifier(target, f"target for {filename}")
        group_name = validate_identifier(metadata.get("group"), f"group for {filename}")
        if group_name not in groups:
            raise RedistError(f"archive {filename} belongs to unknown group {group_name}")
        manifest_package = metadata.get("manifest_package")
        if manifest_package is not None:
            validate_identifier(manifest_package, f"manifest component for {filename}")
        manifest_target = metadata.get("manifest_target")
        if manifest_target not in (None, "*"):
            validate_identifier(manifest_target, f"manifest target for {filename}")
        validate_source_url(metadata.get("source_url"), filename)
        validate_sha256(metadata.get("source_sha256"), filename)

    if grouped_archives != set(plan["archives"]):
        raise RedistError("release plan groups do not match planned archives")
    return plan


def matrix(plan_path: Path) -> dict[str, list[dict[str, str]]]:
    plan = load_plan(plan_path)
    included = []
    for group in plan["groups"]:
        if not isinstance(group, dict) or not isinstance(group.get("group"), str):
            raise RedistError(f"invalid group in release plan {plan_path}")
        included.append({"group": group["group"]})
    return {"include": included}


def compress_archive(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.unlink(missing_ok=True)
    if source.name.endswith(".tar.xz"):
        decompressor_name = "xz"
    elif source.name.endswith(".tar.gz"):
        decompressor_name = "gzip"
    else:
        raise RedistError(f"unsupported upstream archive compression for {source.name}")
    try:
        decompressor = subprocess.Popen(
            [decompressor_name, "-dc", str(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        raise RedistError(f"could not execute {decompressor_name}: {error}") from error

    assert decompressor.stdout is not None
    try:
        compressor = subprocess.run(
            ["zstd", "--ultra", "-22", "-T2", "-o", str(destination)],
            stdin=decompressor.stdout,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=False,
            text=True,
        )
    except OSError as error:
        decompressor.stdout.close()
        decompressor.wait()
        destination.unlink(missing_ok=True)
        raise RedistError(f"could not execute zstd: {error}") from error
    finally:
        decompressor.stdout.close()

    decompressor_error = decompressor.stderr.read() if decompressor.stderr is not None else b""
    decompressor_status = decompressor.wait()
    if compressor.returncode != 0:
        destination.unlink(missing_ok=True)
        details = compressor.stderr.strip() or f"exit status {compressor.returncode}"
        raise RedistError(f"zstd compression failed for {source.name}: {details}")
    if decompressor_status != 0:
        destination.unlink(missing_ok=True)
        details = decompressor_error.decode("utf-8", errors="replace").strip()
        raise RedistError(f"{decompressor_name} decompression failed for {source.name}: {details}")


def repack(plan_path: Path, group_name: str, output_directory: Path) -> dict[str, Any]:
    plan = load_plan(plan_path)
    validate_identifier(group_name, "group")
    matching_groups = [group for group in plan["groups"] if group.get("group") == group_name]
    if len(matching_groups) != 1:
        raise RedistError(f"release plan has no unique group named {group_name!r}")
    group = matching_groups[0]
    output_directory.mkdir(parents=True, exist_ok=True)
    results: dict[str, dict[str, Any]] = {}

    with tempfile.TemporaryDirectory(prefix="rust-redist-repack-") as temporary:
        temporary_directory = Path(temporary)
        gpg_home: Path | None = None
        for filename in group["archives"]:
            archive = plan["archives"].get(filename)
            if not isinstance(archive, dict) or archive.get("group") != group_name:
                raise RedistError(f"invalid archive {filename!r} in group {group_name!r}")
            if filename != Path(filename).name or not filename.endswith(".tar.zst"):
                raise RedistError(f"invalid output archive filename: {filename!r}")

            source_url = validate_source_url(archive.get("source_url"), filename)
            source_sha256 = validate_sha256(archive.get("source_sha256"), filename)
            source_path = temporary_directory / source_basename(source_url)
            print(f"Downloading {source_url}", file=sys.stderr)
            download(source_url, source_path, expected_sha256=source_sha256)

            signature_url = archive.get("signature_url")
            if signature_url is not None:
                signature_url = validate_source_url(signature_url, f"{filename} signature")
                signature_path = temporary_directory / f"{source_path.name}.asc"
                download(signature_url, signature_path)
                if gpg_home is None:
                    gpg_home = create_gpg_home(temporary_directory / "gnupg")
                verify_detached_signature(gpg_home, signature_path, source_path)
                signature_path.unlink()

            output_path = output_directory / filename
            print(f"Compressing {filename} with zstd --ultra -22 -T2", file=sys.stderr)
            compress_archive(source_path, output_path)
            source_path.unlink()
            try:
                output_size = validate_asset_size(output_path.stat().st_size, filename)
            except RedistError:
                output_path.unlink(missing_ok=True)
                raise
            compressed_sha256 = sha256_file(output_path)
            write_checksum(output_path, compressed_sha256)
            results[filename] = {
                "sha256": compressed_sha256,
                "size": output_size,
                "source_sha256": source_sha256,
                "source_url": source_url,
                "component": archive["component"],
                "target": archive["target"],
            }

    fragment = {
        "format_version": 1,
        "rust_version": plan["rust_version"],
        "group": group_name,
        "archives": results,
    }
    write_json(output_directory / f"manifest-{group_name}.json", fragment)
    return fragment


def read_fragments(plan: dict[str, Any], fragments_directory: Path) -> dict[str, dict[str, Any]]:
    expected_groups = {group["group"]: set(group["archives"]) for group in plan["groups"]}
    fragments: dict[str, dict[str, Any]] = {}
    archives: dict[str, dict[str, Any]] = {}
    for fragment_path in sorted(fragments_directory.rglob("manifest-*.json")):
        fragment = read_json(fragment_path)
        if not isinstance(fragment, dict) or fragment.get("format_version") != 1:
            raise RedistError(f"invalid redistribution fragment {fragment_path}")
        if fragment.get("rust_version") != plan["rust_version"]:
            raise RedistError(f"incorrect Rust version in redistribution fragment {fragment_path}")
        group = fragment.get("group")
        if not isinstance(group, str) or group not in expected_groups:
            raise RedistError(f"unexpected redistribution fragment group {group!r}")
        if group in fragments:
            raise RedistError(f"duplicate redistribution fragment for {group}")
        group_archives = fragment.get("archives")
        if not isinstance(group_archives, dict) or set(group_archives) != expected_groups[group]:
            raise RedistError(f"redistribution fragment {group} does not match its planned archives")

        for filename, metadata in group_archives.items():
            if not isinstance(metadata, dict):
                raise RedistError(f"invalid redistribution metadata for {filename}")
            expected = plan["archives"][filename]
            for field in ("component", "target", "source_url", "source_sha256"):
                if metadata.get(field) != expected.get(field):
                    raise RedistError(f"redistribution metadata disagrees with plan for {filename}: {field}")
            validate_sha256(metadata.get("sha256"), filename)
            validate_asset_size(metadata.get("size"), filename)
            if filename in archives:
                raise RedistError(f"duplicate redistributed archive: {filename}")
            archives[filename] = metadata
        fragments[group] = fragment

    missing_groups = sorted(set(expected_groups) - set(fragments))
    if missing_groups:
        raise RedistError(f"missing redistribution fragments: {', '.join(missing_groups)}")
    if set(archives) != set(plan["archives"]):
        raise RedistError("redistribution fragments do not contain every planned archive")
    return archives


def release_archive_url(repository: str, release_tag: str, filename: str) -> str:
    return (
        f"https://github.com/{repository}/releases/download/"
        f"{urllib.parse.quote(release_tag, safe='')}/{urllib.parse.quote(filename, safe='')}"
    )


def toml_key(value: str) -> str:
    return value if BARE_TOML_KEY_PATTERN.fullmatch(value) else json.dumps(value)


def rewrite_channel_manifest(
    original: str,
    plan: dict[str, Any],
    archives: dict[str, dict[str, Any]],
    repository: str,
    release_tag: str,
) -> str:
    sections: dict[str, tuple[str, str]] = {}
    source_archive: tuple[str, str] | None = None
    for filename, metadata in archives.items():
        planned = plan["archives"][filename]
        package = planned.get("manifest_package")
        target = planned.get("manifest_target")
        url = release_archive_url(repository, release_tag, filename)
        if package is None:
            if planned.get("component") == "rustc-src":
                source_archive = (url, metadata["sha256"])
            continue
        if not isinstance(package, str) or not isinstance(target, str):
            raise RedistError(f"invalid channel manifest location for {filename}")
        section = f"[pkg.{toml_key(package)}.target.{toml_key(target)}]"
        if section in sections:
            raise RedistError(f"duplicate channel manifest section: {section}")
        sections[section] = (url, metadata["sha256"])

    rewritten: list[str] = []
    current_section: str | None = None
    updated_sections: set[str] = set()

    def finish_section() -> None:
        if current_section is not None and current_section in sections:
            url, digest = sections[current_section]
            rewritten.append(f"zst_url = {json.dumps(url)}\n")
            rewritten.append(f"zst_hash = {json.dumps(digest)}\n")
            updated_sections.add(current_section)

    for line in original.splitlines(keepends=True):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            finish_section()
            current_section = stripped
        if current_section in sections and re.match(r"\s*zst_(?:url|hash)\s*=", line):
            continue
        rewritten.append(line if line.endswith("\n") else line + "\n")
    finish_section()

    missing_sections = sorted(set(sections) - updated_sections)
    if missing_sections:
        raise RedistError(
            "signed channel manifest is missing selected sections: " + ", ".join(missing_sections)
        )

    if source_archive is not None:
        source_url, source_sha256 = source_archive
        rewritten.extend(
            [
                '\n[[artifacts.source-code.target."*"]]\n',
                f"url = {json.dumps(source_url)}\n",
                f"hash-sha256 = {json.dumps(source_sha256)}\n",
            ]
        )

    result = "".join(rewritten)
    try:
        parsed = tomllib.loads(result)
    except tomllib.TOMLDecodeError as error:
        raise RedistError(f"rewritten Rust channel manifest is invalid: {error}") from error
    for filename, metadata in archives.items():
        planned = plan["archives"][filename]
        package = planned.get("manifest_package")
        if package is None:
            continue
        target = planned["manifest_target"]
        target_data = parsed["pkg"][package]["target"][target]
        if target_data.get("zst_hash") != metadata["sha256"]:
            raise RedistError(f"rewritten Rust channel manifest omits zstd hash for {filename}")
        if target_data.get("zst_url") != release_archive_url(repository, release_tag, filename):
            raise RedistError(f"rewritten Rust channel manifest omits zstd URL for {filename}")
    if source_archive is not None:
        source_entries = parsed["artifacts"]["source-code"]["target"]["*"]
        if not any(
            entry.get("url") == source_archive[0]
            and entry.get("hash-sha256") == source_archive[1]
            for entry in source_entries
        ):
            raise RedistError("rewritten Rust channel manifest omits redistributed compiler source")
    return result


def find_upstream_manifest(plan_path: Path, fragments_directory: Path, filename: str) -> Path:
    candidates = [plan_path.parent / filename, fragments_directory / filename]
    candidates.extend(fragments_directory.rglob(filename))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise RedistError(f"could not find signed upstream channel manifest {filename}")


def finalize(
    plan_path: Path,
    fragments_directory: Path,
    output_directory: Path,
    repository: str,
    release_tag: str,
) -> dict[str, Any]:
    plan = load_plan(plan_path)
    repository = validate_repository(repository)
    if repository != plan["repository"]:
        raise RedistError(f"release repository {repository!r} does not match release plan")
    if release_tag != plan["rust_version"]:
        raise RedistError(
            f"release tag {release_tag!r} must equal Rust version {plan['rust_version']!r}"
        )
    archives = read_fragments(plan, fragments_directory)
    upstream = plan.get("upstream_manifest")
    if not isinstance(upstream, dict) or not isinstance(upstream.get("filename"), str):
        raise RedistError("release plan has invalid upstream channel manifest metadata")
    upstream_path = find_upstream_manifest(plan_path, fragments_directory, upstream["filename"])
    expected_upstream_sha256 = validate_sha256(upstream.get("sha256"), upstream["filename"])
    actual_upstream_sha256 = sha256_file(upstream_path)
    if actual_upstream_sha256 != expected_upstream_sha256:
        raise RedistError(
            f"upstream channel manifest SHA-256 mismatch: {actual_upstream_sha256} "
            f"!= {expected_upstream_sha256}"
        )

    output_directory.mkdir(parents=True, exist_ok=True)
    release_manifest = {
        "format_version": 1,
        "rust_version": plan["rust_version"],
        "release_date": plan["release_date"],
        "compression": COMPRESSION,
        "archives": dict(sorted(archives.items())),
    }
    manifest_path = output_directory / "manifest.json"
    write_json(manifest_path, release_manifest)
    manifest_sha256 = sha256_file(manifest_path)
    write_checksum(manifest_path, manifest_sha256)

    channel_path = output_directory / f"channel-rust-{plan['rust_version']}.toml"
    channel_path.write_text(
        rewrite_channel_manifest(
            upstream_path.read_text(encoding="utf-8"),
            plan,
            archives,
            repository,
            release_tag,
        ),
        encoding="utf-8",
    )
    channel_sha256 = sha256_file(channel_path)
    write_checksum(channel_path, channel_sha256)

    checksum_entries = {filename: metadata["sha256"] for filename, metadata in archives.items()}
    checksum_entries[manifest_path.name] = manifest_sha256
    checksum_entries[channel_path.name] = channel_sha256
    checksum_entries[upstream["filename"]] = expected_upstream_sha256
    (output_directory / "SHA256SUMS").write_text(
        "".join(f"{digest}  {filename}\n" for filename, digest in sorted(checksum_entries.items())),
        encoding="utf-8",
    )
    print(
        f"Finalized {len(archives)} Rust {plan['rust_version']} archives for "
        f"{repository} release {release_tag}",
        file=sys.stderr,
    )
    return release_manifest


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    plan_parser = commands.add_parser("plan", help="verify a signed Rust release and plan archives")
    plan_parser.add_argument("--version", required=True)
    plan_parser.add_argument("--output", required=True, type=Path)
    plan_parser.add_argument("--manifest-dir", required=True, type=Path)
    plan_parser.add_argument("--repository", required=True)

    matrix_parser = commands.add_parser("matrix", help="print the GitHub Actions group matrix")
    matrix_parser.add_argument("--plan", required=True, type=Path)

    repack_parser = commands.add_parser("repack", help="redistribute one planned archive group")
    repack_parser.add_argument("--plan", required=True, type=Path)
    repack_parser.add_argument("--group", required=True)
    repack_parser.add_argument("--output-dir", required=True, type=Path)

    finalize_parser = commands.add_parser("finalize", help="assemble release manifests and checksums")
    finalize_parser.add_argument("--plan", required=True, type=Path)
    finalize_parser.add_argument("--fragments-dir", required=True, type=Path)
    finalize_parser.add_argument("--output-dir", required=True, type=Path)
    finalize_parser.add_argument("--repository", required=True)
    finalize_parser.add_argument("--release-tag", required=True)
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = argument_parser().parse_args(argv)
    try:
        if arguments.command == "plan":
            create_plan(
                arguments.version,
                arguments.output,
                arguments.manifest_dir,
                arguments.repository,
            )
        elif arguments.command == "matrix":
            print(json.dumps(matrix(arguments.plan), separators=(",", ":")))
        elif arguments.command == "repack":
            repack(arguments.plan, arguments.group, arguments.output_dir)
        elif arguments.command == "finalize":
            finalize(
                arguments.plan,
                arguments.fragments_dir,
                arguments.output_dir,
                arguments.repository,
                arguments.release_tag,
            )
    except (OSError, RedistError, UnicodeError) as error:
        print(f"rust-redist: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
