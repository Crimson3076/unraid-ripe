"""Conservative version comparison, including common homelab release tags.

Unknown schemes never get a guessed lexical order. LinuxServer's packaging
suffix is stripped because upstream release notes refer to the app version.
"""
from __future__ import annotations

import re
from functools import lru_cache
from packaging.version import InvalidVersion, Version

_PREFIX = re.compile(r"^(?:version[-_]|release[-_]|v(?=\d))", re.I)
# "n8n@1.2.3": a package name before the version.
_TAG_NAME = re.compile(r"^[A-Za-z][\w.-]*@(?=v?\d)")
# Image build suffixes after the version: -r0-ls237, -python3.13-alpine3.23, -bookworm-slim.
# Pre-release markers (-rc1, -beta.2) are deliberately not listed.
_LINUXSERVER = re.compile(r"(?:[-_](?:r\d+|ls\d+|linuxserver\d+|python\d+(?:\.\d+)*|alpine(?:\d+(?:\.\d+)*)?"
                          r"|debian\d*|ubuntu[\d.]*|bookworm|bullseye|buster|trixie|jammy|noble|focal|slim"
                          # hardware and packaging variants: 2.6.2-intel, 0.8.3-cpu, 0.33.0-aio.1, 0.2.1-unraid.1
                          r"|intel|cpu|gpu|cuda[\d.]*|rocm[\d.]*|nvidia|openvino|vaapi|amd64|arm64|full|lite|minimal"
                          r"|unraid(?:\.\d+)?|aio(?:\.\d+)?))+$", re.I)
# A trailing commit hash after a version or date: 2026.9.7-3e454637f (SearXNG).
_COMMIT = re.compile(r"[-+_.](?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}$", re.I)
_PACKAGING = re.compile(r"(?:ubu\d+|[-_]r\d+)$", re.I)
_DATE = re.compile(r"^(?:RELEASE[.-])?(\d{4})[-.](\d{2})[-.](\d{2})(?:[Tt](\d{2})[-:](\d{2})[-:](\d{2})[Zz]?)?$")


@lru_cache(maxsize=65536)
def normalize_version(value: str | None) -> str | None:
    if not value:
        return None
    text = _PREFIX.sub("", _TAG_NAME.sub("", value.strip()))
    text = _COMMIT.sub("", text)
    match = _LINUXSERVER.search(text)
    # A lone -rN is a real upstream post-release (1.0-r1 < 1.0-r2); strip it only beside other build markers.
    if match and not re.fullmatch(r"[-_]r\d+", match.group(), re.I):
        text = _PACKAGING.sub("", text[:match.start()])
    date = _DATE.fullmatch(text)
    if date:
        text = ".".join(str(int(part)) for part in date.groups() if part is not None)
    if not re.match(r"^\d", text):
        return None
    try:
        return str(Version(text))
    except InvalidVersion:
        return None


@lru_cache(maxsize=65536)
def parse_version(value: str | None) -> Version | None:
    """Cached: the dashboard compares the same version strings hundreds of thousands of times.
    Version objects are immutable, so sharing them is safe."""
    normalized = normalize_version(value)
    return Version(normalized) if normalized is not None else None


def compare_versions(a: str | None, b: str | None) -> int | None:
    """Return -1/0/1, or None when either version cannot be interpreted."""
    left, right = parse_version(a), parse_version(b)
    if left is None or right is None:
        return None
    return (left > right) - (left < right)


def version_parts(value: str | None) -> tuple[int, ...] | None:
    version = parse_version(value)
    return version.release if version else None


def semver_major_bump(installed: str | None, candidate: str | None) -> bool:
    old, new = version_parts(installed), version_parts(candidate)
    # Calendar release schemes (e.g. HA 2026.10.3) do not promise semver.
    if not old or not new or old[0] >= 1900 or new[0] >= 1900:
        return False
    return new[0] > old[0]
