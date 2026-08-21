#!/usr/bin/env python3
"""Manage draft GitHub releases without exposing or buffering release assets."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, BinaryIO, Iterable, Sequence


MAX_ATTEMPTS = 7
MAX_BACKOFF_SECONDS = 96.0
API_VERSION = "2022-11-28"
REPOSITORY_RE = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
STABLE_VERSION_RE = re.compile(
    r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z"
)
STATUS_RE = re.compile(r"\bHTTP(?:/\d(?:\.\d)?)?\s*[:( ]\s*(\d{3})\b", re.I)
RETRY_AFTER_RE = re.compile(
    r"\bretry[- ]after\s*[:= ]\s*(\d+)\b|"
    r"\b(?:retry again in|wait)\s+(\d+)\s+seconds?\b",
    re.I,
)
TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)\b")


class ReleaseError(Exception):
    """Raised when a GitHub release cannot be managed safely."""


def redact(value: str) -> str:
    for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(variable)
        if token:
            value = value.replace(token, "[REDACTED]")
    return TOKEN_RE.sub("[REDACTED]", value)


def decode_output(value: bytes | str | None) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value or ""


class GitHubApiError(ReleaseError):
    def __init__(self, endpoint: str, stderr: str, returncode: int) -> None:
        self.endpoint = endpoint
        self.stderr = redact(stderr.strip())
        self.returncode = returncode
        match = STATUS_RE.search(self.stderr)
        self.status = int(match.group(1)) if match else None
        retry_match = RETRY_AFTER_RE.search(self.stderr)
        self.retry_after = (
            float(next(value for value in retry_match.groups() if value))
            if retry_match
            else None
        )
        super().__init__(
            f"GitHub API request {endpoint!r} failed: "
            f"{self.stderr or f'gh exited with status {returncode}'}"
        )

    @property
    def retryable(self) -> bool:
        if self.status in (408, 409, 425, 429, 500, 502, 503, 504):
            return True
        message = self.stderr.lower()
        if self.status == 403 and any(
            phrase in message
            for phrase in (
                "rate limit",
                "secondary rate",
                "abuse detection",
                "submitted too quickly",
                "please wait",
            )
        ):
            return True
        return self.status is None and any(
            phrase in message
            for phrase in (
                "connection refused",
                "connection reset",
                "connection timed out",
                "deadline exceeded",
                "eof",
                "temporary failure",
                "temporarily unavailable",
                "timeout",
                "tls handshake",
            )
        )


def run_gh_api(
    endpoint: str,
    arguments: Sequence[str] = (),
    *,
    output: BinaryIO | None = None,
) -> str:
    command = [
        "gh",
        "api",
        endpoint,
        "--header",
        f"X-GitHub-Api-Version: {API_VERSION}",
        *arguments,
    ]
    try:
        result = subprocess.run(
            command,
            stdout=subprocess.PIPE if output is None else output,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise ReleaseError(f"cannot run the GitHub CLI: {redact(str(error))}") from error

    if result.returncode:
        raise GitHubApiError(endpoint, decode_output(result.stderr), result.returncode)
    return "" if output is not None else decode_output(result.stdout)


def retry_delay(attempt: int, error: GitHubApiError) -> float:
    exponential = min(MAX_BACKOFF_SECONDS, 4.0 * (2**attempt))
    if error.retry_after is not None:
        return max(exponential, error.retry_after)
    return exponential + random.uniform(0.0, min(2.0, exponential / 4.0))


def wait_before_retry(action: str, attempt: int, error: GitHubApiError) -> None:
    delay = retry_delay(attempt, error)
    print(
        redact(
            f"{action} failed on attempt {attempt + 1}/{MAX_ATTEMPTS}; "
            f"retrying in {delay:.1f}s: {error}"
        ),
        file=sys.stderr,
    )
    time.sleep(delay)


def request_json(
    endpoint: str,
    arguments: Sequence[str] = (),
    *,
    retry: bool = True,
) -> Any:
    for attempt in range(MAX_ATTEMPTS):
        try:
            output = run_gh_api(endpoint, arguments)
            if not output.strip():
                return None
            try:
                return json.loads(output)
            except json.JSONDecodeError as error:
                raise ReleaseError(
                    f"GitHub API request {endpoint!r} returned invalid JSON: {error}"
                ) from error
        except GitHubApiError as error:
            if not retry or not error.retryable or attempt + 1 == MAX_ATTEMPTS:
                raise
            wait_before_retry(f"GitHub API request {endpoint!r}", attempt, error)
    raise AssertionError("unreachable")


def require_object(value: Any, description: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ReleaseError(f"{description} must be a JSON object")
    return value


def positive_identifier(value: Any, description: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ReleaseError(f"{description} must be a positive integer")
    return value


def paginated_objects(endpoint: str, description: str) -> list[dict[str, Any]]:
    pages = request_json(endpoint, ("--paginate", "--slurp"))
    if not isinstance(pages, list):
        raise ReleaseError(f"GitHub {description} response must be a JSON array")

    objects: list[dict[str, Any]] = []
    for page in pages:
        if not isinstance(page, list):
            raise ReleaseError(f"each GitHub {description} page must be a JSON array")
        for value in page:
            objects.append(require_object(value, f"GitHub {description} entry"))
    return objects


def all_releases(repository: str) -> list[dict[str, Any]]:
    return paginated_objects(
        f"repos/{repository}/releases?per_page=100", "release listing"
    )


def release_assets(repository: str, release_id: int) -> list[dict[str, Any]]:
    assets = paginated_objects(
        f"repos/{repository}/releases/{release_id}/assets?per_page=100",
        "release asset listing",
    )
    unique_assets: list[dict[str, Any]] = []
    assets_by_id: dict[int, dict[str, Any]] = {}
    asset_names: set[str] = set()
    for asset in assets:
        name = asset.get("name")
        if not isinstance(name, str):
            raise ReleaseError("GitHub release asset does not have a string name")
        asset_id = positive_identifier(asset.get("id"), "GitHub release asset ID")
        previous = assets_by_id.get(asset_id)
        if previous is not None:
            if previous["name"] != name:
                raise ReleaseError(
                    f"GitHub release asset ID {asset_id} has multiple names: "
                    f"{previous['name']!r} and {name!r}"
                )
            continue
        if name in asset_names:
            raise ReleaseError(f"GitHub release contains multiple assets named {name!r}")
        assets_by_id[asset_id] = asset
        asset_names.add(name)
        unique_assets.append(asset)
    return unique_assets


def get_release(repository: str, release_id: int) -> dict[str, Any]:
    release = require_object(
        request_json(f"repos/{repository}/releases/{release_id}"),
        "GitHub release",
    )
    actual_id = positive_identifier(release.get("id"), "GitHub release ID")
    if actual_id != release_id:
        raise ReleaseError(
            f"requested release {release_id}, but GitHub returned release {actual_id}"
        )
    return release


def require_draft(repository: str, release_id: int) -> dict[str, Any]:
    release = get_release(repository, release_id)
    if release.get("draft") is not True:
        raise ReleaseError(f"release {release_id} is already published")
    return release


def existing_release(repository: str, tag: str) -> dict[str, Any] | None:
    matches = [release for release in all_releases(repository) if release.get("tag_name") == tag]
    published = [release for release in matches if release.get("draft") is not True]
    if published:
        raise ReleaseError(f"release tag {tag!r} is already published")
    if len(matches) > 1:
        raise ReleaseError(f"release tag {tag!r} has multiple draft releases")
    return matches[0] if matches else None


def create_release(repository: str, tag: str, target: str) -> int:
    endpoint = f"repos/{repository}/releases"
    for attempt in range(MAX_ATTEMPTS):
        previous = existing_release(repository, tag)
        if previous is not None:
            return positive_identifier(previous.get("id"), "GitHub draft release ID")

        try:
            created = require_object(
                request_json(
                    endpoint,
                    (
                        "--method",
                        "POST",
                        "--raw-field",
                        f"tag_name={tag}",
                        "--raw-field",
                        f"target_commitish={target}",
                        "--raw-field",
                        f"name=Rust {tag}",
                        "--field",
                        "draft=true",
                        "--field",
                        "prerelease=false",
                    ),
                    retry=False,
                ),
                "created GitHub release",
            )
        except GitHubApiError as error:
            if (
                not (error.retryable or error.status == 422)
                or attempt + 1 == MAX_ATTEMPTS
            ):
                raise
            wait_before_retry(f"create release {tag!r}", attempt, error)
            continue

        if created.get("tag_name") != tag:
            raise ReleaseError("GitHub created a release with an unexpected tag")
        if created.get("draft") is not True:
            raise ReleaseError("GitHub created a published release instead of a draft")
        return positive_identifier(created.get("id"), "created GitHub release ID")
    raise AssertionError("unreachable")


def asset_content_type(name: str) -> str:
    if name.endswith(".zst"):
        return "application/zstd"
    if name.endswith(".jsonl"):
        return "application/x-ndjson"
    if name.endswith(".json"):
        return "application/json"
    if name.endswith(".toml"):
        return "application/toml"
    if name == "SHA256SUMS" or name.endswith((".sha256", ".asc", ".txt")):
        return "text/plain; charset=utf-8"
    return "application/octet-stream"


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def matching_uploaded_asset(asset: dict[str, Any], path: Path) -> bool:
    if asset.get("state", "uploaded") != "uploaded":
        return False
    if asset.get("size") != path.stat().st_size:
        return False
    digest = asset.get("digest")
    if not isinstance(digest, str) or not digest.startswith("sha256:"):
        return False
    return digest.lower() == f"sha256:{file_sha256(path)}"


def delete_asset(repository: str, asset_id: int) -> None:
    endpoint = f"repos/{repository}/releases/assets/{asset_id}"
    for attempt in range(MAX_ATTEMPTS):
        try:
            run_gh_api(endpoint, ("--method", "DELETE", "--silent"))
            return
        except GitHubApiError as error:
            if error.status == 404:
                return
            if not error.retryable or attempt + 1 == MAX_ATTEMPTS:
                raise
            wait_before_retry(f"delete GitHub release asset {asset_id}", attempt, error)


def index_assets(assets: Iterable[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    indexed: dict[str, dict[str, Any]] = {}
    for asset in assets:
        name = asset["name"]
        if name in indexed:
            raise ReleaseError(f"GitHub release contains multiple assets named {name!r}")
        indexed[name] = asset
    return indexed


def remove_stale_asset(
    repository: str,
    path: Path,
    existing: dict[str, dict[str, Any]],
) -> bool:
    asset = existing.get(path.name)
    if asset is None:
        return False
    if matching_uploaded_asset(asset, path):
        print(f"reusing existing GitHub release asset {path.name!r}", file=sys.stderr)
        return True

    asset_id = positive_identifier(asset.get("id"), "stale GitHub release asset ID")
    print(f"replacing stale GitHub release asset {path.name!r}", file=sys.stderr)
    delete_asset(repository, asset_id)
    existing.pop(path.name, None)
    return False


def upload_asset(
    repository: str,
    release_id: int,
    path: Path,
    existing: dict[str, dict[str, Any]],
) -> None:
    if remove_stale_asset(repository, path, existing):
        return

    endpoint = (
        f"https://uploads.github.com/repos/{repository}/releases/{release_id}/assets"
    )
    arguments = (
        "--method",
        "POST",
        "--header",
        f"Content-Type: {asset_content_type(path.name)}",
        "--input",
        str(path),
        "--raw-field",
        f"name={path.name}",
    )

    for attempt in range(MAX_ATTEMPTS):
        try:
            uploaded = require_object(
                request_json(endpoint, arguments, retry=False),
                f"uploaded GitHub release asset {path.name!r}",
            )
        except GitHubApiError as error:
            if (
                not (error.retryable or error.status == 422)
                or attempt + 1 == MAX_ATTEMPTS
            ):
                raise

            wait_before_retry(f"upload GitHub release asset {path.name!r}", attempt, error)
            if error.status not in (403, 429):
                refreshed = index_assets(release_assets(repository, release_id))
                existing.clear()
                existing.update(refreshed)
                if remove_stale_asset(repository, path, existing):
                    return
            continue

        if uploaded.get("name") != path.name:
            raise ReleaseError(f"GitHub uploaded {path.name!r} under a different name")
        if uploaded.get("size") != path.stat().st_size:
            raise ReleaseError(f"GitHub uploaded {path.name!r} with an unexpected size")
        if uploaded.get("state", "uploaded") != "uploaded":
            raise ReleaseError(f"GitHub left {path.name!r} in an incomplete upload state")
        positive_identifier(uploaded.get("id"), "uploaded GitHub release asset ID")
        existing[path.name] = uploaded
        print(f"uploaded GitHub release asset {path.name!r}", file=sys.stderr)
        return


def upload_assets(repository: str, release_id: int, filenames: Sequence[str]) -> None:
    paths = [Path(filename) for filename in filenames]
    names: set[str] = set()
    for path in paths:
        if not path.is_file():
            raise ReleaseError(f"release asset {str(path)!r} is not a regular file")
        if path.name in names:
            raise ReleaseError(f"release asset name {path.name!r} was supplied twice")
        if any(ord(character) < 32 or ord(character) == 127 for character in path.name):
            raise ReleaseError(f"release asset name {path.name!r} contains a control character")
        names.add(path.name)

    require_draft(repository, release_id)
    existing = index_assets(release_assets(repository, release_id))
    for path in paths:
        upload_asset(repository, release_id, path, existing)


def asset_by_name(
    repository: str, release_id: int, name: str
) -> dict[str, Any]:
    matching = [
        asset for asset in release_assets(repository, release_id) if asset["name"] == name
    ]
    if not matching:
        raise ReleaseError(f"GitHub release {release_id} has no asset named {name!r}")
    if len(matching) != 1:
        raise ReleaseError(
            f"GitHub release {release_id} has multiple assets named {name!r}"
        )
    return matching[0]


def download_asset(
    repository: str, release_id: int, name: str, destination: Path
) -> None:
    asset = asset_by_name(repository, release_id, name)
    asset_id = positive_identifier(asset.get("id"), "downloaded GitHub release asset ID")
    endpoint = f"repos/{repository}/releases/assets/{asset_id}"
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            for attempt in range(MAX_ATTEMPTS):
                temporary.seek(0)
                temporary.truncate()
                try:
                    run_gh_api(
                        endpoint,
                        ("--header", "Accept: application/octet-stream"),
                        output=temporary,
                    )
                except GitHubApiError as error:
                    if not error.retryable or attempt + 1 == MAX_ATTEMPTS:
                        raise
                    wait_before_retry(
                        f"download GitHub release asset {name!r}", attempt, error
                    )
                    continue
                break
            temporary.flush()
            os.fsync(temporary.fileno())
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def write_json(destination: Path, value: Any) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            prefix=f".{destination.name}.",
            suffix=".tmp",
            dir=destination.parent,
            delete=False,
        ) as temporary:
            temporary_name = temporary.name
            json.dump(value, temporary, indent=2, sort_keys=True)
            temporary.write("\n")
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def list_assets(repository: str, release_id: int, destination: Path) -> None:
    assets = release_assets(repository, release_id)
    assets.sort(key=lambda asset: (asset["name"], asset["id"]))
    write_json(destination, assets)


def delete_assets(repository: str, release_id: int, names: Sequence[str]) -> None:
    require_draft(repository, release_id)
    assets = index_assets(release_assets(repository, release_id))
    for name in dict.fromkeys(names):
        asset = assets.get(name)
        if asset is None:
            print(f"GitHub release asset {name!r} is already absent", file=sys.stderr)
            continue
        delete_asset(repository, positive_identifier(asset.get("id"), "release asset ID"))
        print(f"deleted GitHub release asset {name!r}", file=sys.stderr)


def publish_release(repository: str, release_id: int) -> None:
    endpoint = f"repos/{repository}/releases/{release_id}"
    release = get_release(repository, release_id)
    if release.get("draft") is not True:
        print(f"GitHub release {release_id} is already published", file=sys.stderr)
        return

    tag = release.get("tag_name")
    if not isinstance(tag, str) or STABLE_VERSION_RE.fullmatch(tag) is None:
        raise ReleaseError(
            f"draft release {release_id} does not have a stable X.Y.Z tag: {tag!r}"
        )
    current_version = tuple(int(part) for part in tag.split("."))
    newer_published_release = False
    for published_release in all_releases(repository):
        published_tag = published_release.get("tag_name")
        if (
            published_release.get("draft") is not False
            or published_release.get("prerelease") is True
            or not isinstance(published_tag, str)
            or STABLE_VERSION_RE.fullmatch(published_tag) is None
        ):
            continue
        published_version = tuple(int(part) for part in published_tag.split("."))
        if published_version > current_version:
            newer_published_release = True
            break
    make_latest = "false" if newer_published_release else "true"

    for attempt in range(MAX_ATTEMPTS):
        try:
            published = require_object(
                request_json(
                    endpoint,
                    (
                        "--method",
                        "PATCH",
                        "--field",
                        "draft=false",
                        "--raw-field",
                        f"make_latest={make_latest}",
                    ),
                    retry=False,
                ),
                "published GitHub release",
            )
        except GitHubApiError as error:
            if not error.retryable or attempt + 1 == MAX_ATTEMPTS:
                raise
            wait_before_retry(f"publish GitHub release {release_id}", attempt, error)
            release = get_release(repository, release_id)
            if release.get("draft") is False:
                return
            continue

        if positive_identifier(published.get("id"), "published release ID") != release_id:
            raise ReleaseError("GitHub published a different release")
        if published.get("draft") is not False:
            raise ReleaseError("GitHub release remained a draft after publication")
        return


def repository_argument(value: str) -> str:
    if not REPOSITORY_RE.fullmatch(value):
        raise argparse.ArgumentTypeError("repository must be OWNER/REPOSITORY")
    return value


def release_id_argument(value: str) -> int:
    try:
        release_id = int(value)
    except ValueError as error:
        raise argparse.ArgumentTypeError("release ID must be a positive integer") from error
    if release_id <= 0:
        raise argparse.ArgumentTypeError("release ID must be a positive integer")
    return release_id


def argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)

    create = subparsers.add_parser("create", help="create or reuse a draft release")
    create.add_argument("--repository", required=True, type=repository_argument)
    create.add_argument("--tag", required=True)
    create.add_argument("--target", required=True)

    def release_parser(name: str, help_text: str) -> argparse.ArgumentParser:
        command = subparsers.add_parser(name, help=help_text)
        command.add_argument("--repository", required=True, type=repository_argument)
        command.add_argument("--release-id", required=True, type=release_id_argument)
        return command

    upload = release_parser("upload", "upload files directly to a draft release")
    upload.add_argument("files", nargs="+", metavar="FILE")

    download = release_parser("download", "download a release asset by name")
    download.add_argument("--name", required=True)
    download.add_argument("--output", required=True, type=Path)

    listing = release_parser("list", "write all release assets as sorted JSON")
    listing.add_argument("--output", required=True, type=Path)

    delete = release_parser("delete", "delete named assets from a draft release")
    delete.add_argument("names", nargs="+", metavar="NAME")

    release_parser("publish", "publish an already-validated draft release")
    return parser


def main(arguments: Sequence[str] | None = None) -> int:
    parsed = argument_parser().parse_args(arguments)
    try:
        if parsed.command == "create":
            if not parsed.tag or not parsed.target:
                raise ReleaseError("release tag and target commit must not be empty")
            release_id = create_release(parsed.repository, parsed.tag, parsed.target)
            print(release_id)
        elif parsed.command == "upload":
            upload_assets(parsed.repository, parsed.release_id, parsed.files)
        elif parsed.command == "download":
            download_asset(
                parsed.repository, parsed.release_id, parsed.name, parsed.output
            )
        elif parsed.command == "list":
            list_assets(parsed.repository, parsed.release_id, parsed.output)
        elif parsed.command == "delete":
            delete_assets(parsed.repository, parsed.release_id, parsed.names)
        elif parsed.command == "publish":
            publish_release(parsed.repository, parsed.release_id)
    except (ReleaseError, OSError) as error:
        print(redact(f"error: {error}"), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
