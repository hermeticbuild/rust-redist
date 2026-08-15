#!/usr/bin/env python3
"""Print the latest stable version published by rust-lang/rust."""

from __future__ import annotations

import json
import os
import re
import sys
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


LATEST_RUST_RELEASE = "https://api.github.com/repos/rust-lang/rust/releases/latest"
STABLE_VERSION = re.compile(r"(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\Z")


def latest_stable_version() -> str:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "hermeticbuild-rust-redist",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = Request(LATEST_RUST_RELEASE, headers=headers)
    with urlopen(request, timeout=30) as response:
        release = json.load(response)

    if not isinstance(release, dict):
        raise ValueError("rust-lang/rust latest release response is not a JSON object")
    version = release.get("tag_name")
    if not isinstance(version, str) or not STABLE_VERSION.fullmatch(version):
        raise ValueError("rust-lang/rust latest release tag is not a stable X.Y.Z version")
    if release.get("draft") or release.get("prerelease"):
        raise ValueError("rust-lang/rust latest release is not a published stable release")
    return version


def main() -> int:
    if len(sys.argv) != 1:
        print("usage: latest-rust-version.py", file=sys.stderr)
        return 2
    try:
        print(latest_stable_version())
    except (HTTPError, URLError, OSError, ValueError, json.JSONDecodeError) as error:
        message = str(error)
        for variable in ("GH_TOKEN", "GITHUB_TOKEN"):
            token = os.environ.get(variable)
            if token:
                message = message.replace(token, "[REDACTED]")
        print(f"cannot determine the latest stable Rust release: {message}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
