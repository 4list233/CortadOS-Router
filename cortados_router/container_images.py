"""Canonical, pure container pin validation and hashing (stage 1)."""
import hashlib
import json
from pathlib import Path
import re

TABLE_PATH = Path(__file__).resolve().parents[1] / "tables/container-images.json"
LABEL = "cortados.pins"
ERROR = "invalid_container_images"


def _keys(value, keys):
    if type(value) is not dict or set(value) != set(keys):
        raise ValueError(ERROR)


def _text(value, pattern):
    if type(value) is not str or not re.fullmatch(pattern, value):
        raise ValueError(ERROR)


def _validate(table):
    _keys(table, ("version", "images"))
    if type(table["version"]) is not int or table["version"] != 1:
        raise ValueError(ERROR)
    _keys(table["images"], ("cortados-task",))
    entry = table["images"]["cortados-task"]
    _keys(entry, ("base", "claude", "node", "packages", "user"))
    _keys(entry["base"], ("image", "digest"))
    if entry["base"]["image"] != "debian:12-slim":
        raise ValueError(ERROR)
    _text(entry["base"]["digest"], r"(sha256:[0-9a-f]{64}|pending-first-build)")
    _keys(entry["claude"], ("version", "apt_version", "apt_url", "fingerprint"))
    _text(entry["claude"]["version"], r"[0-9]+\.[0-9]+\.[0-9]+")
    _text(entry["claude"]["apt_version"], re.escape(entry["claude"]["version"]) + r"-[0-9]+")
    if entry["claude"]["apt_url"] != "https://downloads.claude.ai/claude-code/apt/latest":
        raise ValueError(ERROR)
    _text(entry["claude"]["fingerprint"], r"[A-F0-9]{40}")
    _keys(entry["node"], ("version", "sha256"))
    _text(entry["node"]["version"], r"22\.[0-9]+\.[0-9]+")
    _keys(entry["node"]["sha256"], ("arm64", "amd64"))
    for checksum in entry["node"]["sha256"].values():
        _text(checksum, r"[a-f0-9]{64}")
    _keys(entry["packages"], ("python3", "git", "ripgrep", "ca-certificates",
                              "curl", "gnupg", "xz-utils", "util-linux", "coreutils"))
    for version in entry["packages"].values():
        _text(version, r"[0-9][A-Za-z0-9.+:~_-]*")
    _keys(entry["user"], ("name", "uid"))
    if entry["user"]["name"] != "cortados" or type(entry["user"]["uid"]) is not int or entry["user"]["uid"] != 1000:
        raise ValueError(ERROR)


def load_table(path=None) -> dict:
    """Return a validated table; all malformed/unreadable inputs have one error."""
    try:
        def unique(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(ERROR)
                result[key] = value
            return result
        table = json.loads(Path(TABLE_PATH if path is None else path).read_text(),
                           object_pairs_hook=unique)
        _validate(table)
        return table
    except (OSError, ValueError, TypeError, UnicodeError, RecursionError):
        raise ValueError(ERROR) from None


def pins_hash(entry: dict) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True, separators=(",", ":"),
                                    ensure_ascii=True).encode("utf-8")).hexdigest()


def expected_label(image: str, path=None) -> str:
    table = load_table(path)
    if image not in table["images"]:
        raise ValueError("image_missing: " + image)
    return pins_hash(table["images"][image])
