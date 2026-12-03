"""Closed broker manifest v2; v1 policy projection never adds authority."""
import json
import os
import re
from urllib.parse import urlsplit
from cortados_router import connectors

_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z")
_SECRET = re.compile(r"[a-z0-9][a-z0-9-]{0,63}/[a-z0-9][a-z0-9-]{0,63}\Z")     # 8.1: <profile>/<name>
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
KINDS = ("email", "slack", "google-drive", "calendar", "notes", "issue-tracker", "other")
CONFIRM_KINDS = ("email", "slack", "google-drive")      # the owner is asked before any of these acts (5.5)
# These env names can redirect the interpreter, loader or process credentials.
_RESERVED_ENV = {"PATH", "HOME", "LANG", "TMPDIR", "PYTHONPATH", "PYTHONHOME",
                 "NODE_OPTIONS", "LD_PRELOAD", "DYLD_INSERT_LIBRARIES"}
# GitHub is read through the owner's existing gh login only (7.3): no server is given a GitHub credential.
_GITHUB_ENV = re.compile(r"(?:GH|GITHUB)_", re.I)


class ManifestError(ValueError):
    """Fixed manifest refusal (no supplied strings in diagnostics)."""


def _fields(value, required, optional=()):
    if type(value) is not dict or required - value.keys() or value.keys() - required - set(optional):
        raise ManifestError("manifest_invalid")


def _name(value):
    if type(value) is not str or not _NAME.fullmatch(value):
        raise ManifestError("manifest_invalid")


def secret_name(reference):
    """Return the name only; literal values and path escapes are never accepted."""
    if type(reference) is not str or not reference.startswith("@secret:"):
        raise ManifestError("secret_reference_invalid")
    name = reference[8:]
    if not _SECRET.match(name) or name.startswith("github/"):       # 8.2: there is no github profile
        raise ManifestError("secret_reference_invalid")
    return name


def validate_url(url, *, allow_loopback_http=False):
    """Reject URL credentials, fragments, queries and non-TLS remote endpoints."""
    try:
        parsed = urlsplit(url) if type(url) is str else None
        valid = (parsed is not None and bool(parsed.hostname) and
                 (parsed.scheme == "https" or
                  (allow_loopback_http and parsed.scheme == "http" and
                   parsed.hostname in ("127.0.0.1", "::1"))) and
                 not parsed.username and not parsed.password and
                 not parsed.fragment and not parsed.query and
                 not any(c.isspace() or ord(c) < 32 for c in url))
        if parsed is not None:
            parsed.port
        if not valid:
            raise ManifestError("upstream_url_invalid")
        return parsed
    except (ValueError, TypeError):
        raise ManifestError("upstream_url_invalid") from None


def validate_manifest(value):
    """Validate and return a detached v2 object. No secret lookup or I/O."""
    _fields(value, {"version", "servers"})
    if type(value["version"]) is not int or value["version"] != 2 or type(value["servers"]) is not list:
        raise ManifestError("manifest_invalid")
    seen = set()
    for server in value["servers"]:
        _fields(server, {"name", "adapter", "kind", "tools"}, {
            "confirm", "content", "unattended_start", "url", "command", "args", "env", "files"})
        _name(server["name"])
        if server["name"] in seen:
            raise ManifestError("manifest_invalid")
        seen.add(server["name"])
        adapter = server["adapter"]
        if type(adapter) is not str or adapter not in ("mcp_http", "mcp_stdio", "github"):
            raise ManifestError("manifest_invalid")
        if type(server["kind"]) is not str or server["kind"] not in KINDS:
            raise ManifestError("manifest_invalid")
        if server["kind"] in CONFIRM_KINDS and server.get("confirm") != "always":
            raise ManifestError("confirm_required:" + server["name"])
        if server.get("confirm", "always") != "always":
            raise ManifestError("manifest_invalid")
        if "content" in server and server["content"] not in ("external", "owner"):
            raise ManifestError("manifest_invalid")
        if "unattended_start" in server and type(server["unattended_start"]) is not bool:
            raise ManifestError("manifest_invalid")
        if adapter == "mcp_http":
            if "url" not in server or any(k in server for k in ("command","args","env","files")):
                raise ManifestError("manifest_invalid")
            validate_url(server["url"])
        elif adapter == "mcp_stdio":
            if ("url" in server or type(server.get("command")) is not str
                    or not os.path.isabs(server["command"])):
                raise ManifestError("manifest_invalid")
            args = server.get("args", [])
            if type(args) is not list or any(type(a) is not str or "\x00" in a or
                    "@secret:" in a for a in args):
                raise ManifestError("manifest_invalid")
            for field in ("env", "files"):
                values = server.get(field, {})
                if type(values) is not dict:
                    raise ManifestError("manifest_invalid")
                for name, ref in values.items():
                    if field == "env":
                        if (type(name) is not str or not _ENV.fullmatch(name) or
                                name in _RESERVED_ENV or name.startswith(("LD_", "DYLD_")) or
                                _GITHUB_ENV.match(name)):
                            raise ManifestError("manifest_invalid")
                    else:
                        _name(name)  # leaf files only, never paths or cwd escapes
                        if name in (".", ".."):
                            raise ManifestError("manifest_invalid")
                    secret_name(ref)
        elif any(k in server for k in ("url","command","args","env","files")):
            raise ManifestError("manifest_invalid")
        if type(server["tools"]) is not list:
            raise ManifestError("manifest_invalid")
        tools = set()
        for tool in server["tools"]:
            _fields(tool, {"name", "class"}, {"risk", "targets"})
            _name(tool["name"])
            if tool["name"] in tools or tool["class"] not in ("read","write","outward"):
                raise ManifestError("manifest_invalid")
            tools.add(tool["name"])
            if "risk" in tool and (tool["class"] != "outward" or tool["risk"] not in ("destructive","spend")):
                raise ManifestError("manifest_invalid")
            if "targets" in tool:       # 5.6: the arguments that say where a write or outward call lands
                fields = tool["targets"]
                if tool["class"] == "read" or type(fields) is not list:
                    raise ManifestError("manifest_invalid")
                for field in fields:
                    _name(field)
                if len(set(fields)) != len(fields):
                    raise ManifestError("manifest_invalid")
    # Strict JSON round-trip also rules out extension objects and NaN.
    try:
        return json.loads(json.dumps(value, allow_nan=False))
    except (ValueError, TypeError, RecursionError):
        raise ManifestError("manifest_invalid") from None


def project_v1(value):
    """Project only the existing policy core's supported fields and classes."""
    value = validate_manifest(value)
    servers = []
    for server in value["servers"]:
        entry = {"name": server["name"],
                 "kind": "mcp_stdio" if server["adapter"] == "github" else server["adapter"],
                 "tools": [{"name": t["name"], "class": t["class"]} for t in server["tools"]]}
        if "url" in server:
            entry["url"] = server["url"]
        servers.append(entry)
    try:
        return connectors.validate_manifest({"version": 1, "servers": servers})
    except connectors.ManifestError:
        raise ManifestError("manifest_projection_invalid") from None
