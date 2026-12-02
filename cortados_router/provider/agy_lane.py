"""Stateless Antigravity adapter (built against agy 1.5.20; the versions the isolation accepts are
agy_isolation.SUPPORTED_VERSIONS). No model process is started here; preflight's prepare() runs `agy --version` only.

The driver runs preflight() up front (no workdir: the dotenv guard covers the system temp dir and its parents) and
again as preflight(workdir=<the turn's actual fresh directory>) through the sandbox runner's `before_start` hook,
right before launch (vendor_lane._complete, vendor_sandbox.run; #175 finding 3).
cleanup_argv must be executed through the same sandbox runner, never an unsandboxed subprocess.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from pathlib import Path

from cortados_router import agy_isolation as iso
from cortados_router.provider.vendor_sandbox import (LaneError, SandboxSpec, RunResult, LaneOutput, _path,
                                                     error_fields as _error_fields, refusal_text)


def _json_object(stdout):
    """stdout parsed as exactly one JSON value; a dict, or None."""
    try:
        data = json.loads(stdout)
    except (ValueError, TypeError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


class AgyAdapter:
    lane = "antigravity"
    provider = "agy-cli"
    max_prompt_bytes = 180_000

    def __init__(self, binary, home=None, inventory_path=None, cortados_home=None):
        self.binary = binary
        self.home = Path(home or Path.home()).absolute()
        self.cortados_home = Path(cortados_home or os.environ.get("CORTADOS_HOME", self.home / ".cortados"))
        self.inventory_path = Path(inventory_path or Path(__file__).resolve().parents[2] /
                                   "tables/inventory/agy.txt")
        self._multiple_turns = False

    def _env_file(self):
        p = self.cortados_home / "env"
        try:
            exists, text = iso._read(p, "vendor env")
            if not exists:
                return {}
            names = iso.dotenv_names(text)
            bad = [n for n in names if iso.forbidden(n.upper())]
            if bad:
                raise LaneError("forbidden-env")
            # Only harmless allowlisted values are inherited from the process, not this shared vendor file.
            return {}
        except (OSError, ValueError, iso.SettingsRefused):
            raise LaneError("settings-refused") from None

    def preflight(self, workdir=None):
        try:
            environ = dict(os.environ, HOME=str(self.home))
            self.sandbox_spec()
            iso.prepare(self.binary, environ, self._env_file(),
                        workdir=workdir or os.path.realpath(tempfile.gettempdir()))
            p = self.home / iso.CONFIG_RELPATH
            exists, text = iso._read(p, "agy config")
            if exists:
                data = json.loads(text)
                iso._check_schema(data, iso.CONFIG_SCHEMA, "agy config")
                plugins = data.get("plugins", {})
                swarm = plugins.get("swarm", {})
                if swarm.get("enabled") is True:
                    raise LaneError("settings-refused", "agy swarm is on")
        except iso.UnsupportedVersion:
            # the version gate (agy_isolation.SUPPORTED_VERSIONS, 2026-12-02): fixed words, the version stays out of
            # the lane error
            raise LaneError("settings-refused", "agy version not supported") from None
        except iso.AgyLaneError as exc:
            kind = exc.kind if exc.kind in ("binary-missing", "forbidden-env", "exec-failed") else "settings-refused"
            raise LaneError(kind) from None
        except (OSError, ValueError, iso.SettingsRefused):
            raise LaneError("settings-refused") from None

    def sandbox_spec(self):
        h = self.home
        try:
            _path(self.binary)
            binary = iso.resolve_binary(self.binary)
            _path(binary)
            _path(os.path.realpath(binary))
        except (iso.AgyLaneError, ValueError, OSError, TypeError):
            raise LaneError("binary-missing") from None
        for root in (h / ".gemini", h / "Library/Caches"):
            if Path(os.path.realpath(binary)).is_relative_to(Path(os.path.realpath(root))):
                raise LaneError("settings-refused", "agy binary directory would be writable")
        return SandboxSpec(binary=binary, exec_literals=("/usr/bin/security", "/bin/sh"),
            read_literals=(str(h / ".local"), str(h / ".local/bin")),
            read_subpaths=tuple(str(h / p) for p in (".gemini", "Library/Keychains", "Library/Caches")),
            write_subpaths=tuple(str(h / p) for p in (".gemini", "Library/Caches")), loopback=True)

    def env(self):
        self._env_file()
        return iso.child_env(dict(os.environ, HOME=str(self.home)))

    def argv(self, prompt, model, timeout_s, json_schema=None):
        if len(prompt.encode("utf-8")) > self.max_prompt_bytes:
            raise LaneError("too-large")
        if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", model):
            raise LaneError("model-unavailable")
        if model.startswith("gemini-pro-orchestrator"):
            raise LaneError("model-unavailable")
        # Go-style string flag: equals binds even a leading '-' to the print value.
        args = [self.sandbox_spec().binary, "--print=" + prompt, "--output-format", "json",
                "--model", model, "--mode", "plan", "--print-timeout", f"{max(1, int(timeout_s))}s"]
        if json_schema is not None:
            args += ["--json-schema", json.dumps(json_schema, separators=(",", ":"))]
        return args

    def refusal_patterns(self):
        return tuple((re.compile(re.escape(s), re.I), "not-signed-in") for s in (
            "Authentication required", "Please visit the URL to log in", "Please sign in"))

    def parse_output(self, stdout, stderr, exit_code):
        self._multiple_turns = False
        # Never classify from the model's answer (R2 finding 1): the sign-in banner from stderr or a non-JSON stdout
        # (which stream agy prints it on is not recorded); quota wording only on a failed turn, from stderr or the
        # result's own `status` / `error` fields, never `response`.
        evidence = refusal_text(stdout, stderr)
        for pattern, kind in self.refusal_patterns():
            if pattern.search(evidence):
                raise LaneError(kind)
        data = _json_object(stdout)
        if exit_code or isinstance(data, dict) and data.get("status") != "SUCCESS":
            fields = _error_fields(data, ("status", "error")) if isinstance(data, dict) else ""
            # Provisional vendor wording.
            if re.search(r"quota|rate.?limit|too many requests", (stderr if exit_code else "") + "\n" + fields, re.I):
                raise LaneError("rate-limited")
            raise LaneError("vendor-error")
        if not isinstance(data, dict) or not isinstance(data.get("response"), str):
            raise LaneError("bad-output")
        usage = data.get("usage", {})
        if not isinstance(usage, dict):
            raise LaneError("bad-output")
        usage = {k: usage.get(k, 0) for k in ("input_tokens", "output_tokens")}
        if any(type(v) is not int or v < 0 for v in usage.values()):
            raise LaneError("bad-output")
        ref = data.get("conversation_id")
        if ref is not None and not isinstance(ref, str):
            raise LaneError("bad-output")
        turns = data.get("num_turns", 1)
        if type(turns) is not int or turns < 1:
            raise LaneError("bad-output")
        self._multiple_turns = turns > 1
        return LaneOutput(data["response"], usage, ref)

    def cleanup_argv(self, output, stdout=None):
        """The saved conversation's clean command, or None. The id comes from the parsed output, or (a turn whose
        output was refused after agy answered, R2 finding 8) ONLY from a top-level `conversation_id` of stdout parsed
        as one JSON object: never from model text, never a search over the raw output."""
        if output is not None:
            ref = output.vendor_ref
        else:
            data = _json_object(stdout) if isinstance(stdout, str) else None
            ref = data.get("conversation_id") if isinstance(data, dict) else None
        if not isinstance(ref, str) or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", ref):
            return None
        return [self.sandbox_spec().binary, "conversations", "clean", "--yes", ref]

    def cleanup(self, workdir, output):
        # No filesystem deletion: owner conversations can coexist. Driver owns sandboxed cleanup execution.
        notes = ["agy conversation kept"]
        if self._multiple_turns:
            notes.append("agy multiple turns")
        return notes

    def models(self):
        try:
            _, text = iso._read(self.inventory_path, "agy inventory")
        except (OSError, ValueError, iso.SettingsRefused):
            raise LaneError("settings-refused") from None
        ids = set()
        for line in text.splitlines():
            parts = line.strip().split()
            if not parts or parts[0].startswith("#"):
                continue
            model = parts[0]
            if re.fullmatch(r"[a-z0-9][a-z0-9._-]*", model) and not model.startswith("gemini-pro-orchestrator"):
                ids.add(model)
        return frozenset(ids)
