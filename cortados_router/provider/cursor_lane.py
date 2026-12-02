"""Stateless Cursor adapter. No PATH lookup, API credentials, or vendor tool execution."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil

from .child_env import backend_env
from .vendor_sandbox import LaneError, LaneOutput, SandboxSpec, _path, error_fields as _error_fields, refusal_text
from cortados_router import agy_isolation as iso


def _read(path):
    try:
        return iso._read(path, "cursor file")
    except iso.SettingsRefused:
        raise LaneError("settings-refused") from None

MAX_PROMPT_BYTES = 600_000  # Contract: leave room for env below macOS's 1 MiB ARG_MAX.


class CursorAdapter:
    lane = "cursor"
    provider = "cursor-cli"
    max_prompt_bytes = MAX_PROMPT_BYTES

    def __init__(self, binary: str | None, home: str | None = None, inventory_path=None):
        self.configured = binary
        self.binary = os.path.realpath(binary) if binary and os.path.isabs(binary) else None
        self.home = Path(home or os.path.expanduser("~"))
        self.inventory_path = Path(inventory_path) if inventory_path else (
            Path(__file__).resolve().parents[2] / "tables/inventory/cursor.txt")
        self.settings_keys = ()

    def preflight(self, workdir=None):
        # `workdir` (#175 finding 3): the driver calls preflight again on each run's fresh directory, through the
        # sandbox runner's before_start hook; cursor-agent loads no dotenv, so the directory changes nothing here.
        try:
            _path(self.configured)
            _path(self.binary)
            _path(os.path.dirname(self.binary))
        except (ValueError, TypeError, OSError):
            raise LaneError("binary-missing") from None
        if (not self.configured or not os.path.isabs(self.configured)
                or not self.binary or not os.path.isfile(self.binary)
                or not os.access(self.binary, os.X_OK)):
            raise LaneError("binary-missing")
        self.env()
        cursor = self.home / ".cursor"
        try:
            mcp = cursor / "mcp.json"
            exists, text = _read(mcp)
            if exists:
                data = json.loads(text)
                if not isinstance(data, dict) or data.get("mcpServers") or data.get("servers"):
                    raise LaneError("settings-refused")
                # Unknown configuration cannot establish that there are no servers.
                if (set(data) - {"mcpServers", "servers"}
                        or any(not isinstance(value, dict) for value in data.values())):
                    raise LaneError("settings-refused")
            config = cursor / "cli-config.json"
            exists, text = _read(config)
            if exists:
                data = json.loads(text)
                if not isinstance(data, dict):
                    raise LaneError("settings-refused")
                self.settings_keys = tuple(sorted(data))  # names only, never values
        except (OSError, ValueError):
            raise LaneError("settings-refused") from None

    def env(self):
        state = Path(os.environ.get("CORTADOS_HOME", str(self.home / ".cortados")))
        values = {}
        try:
            file = state / "env"
            exists, text = _read(file)
            if exists:
                for line in text.splitlines():
                    if "=" in line and not line.lstrip().startswith("#"):
                        key, value = line.strip().split("=", 1)
                        values[key] = value.strip().strip('"')
        except (OSError, UnicodeError, LaneError):
            raise LaneError("forbidden-env") from None
        if {"CURSOR_API_KEY", "CURSOR_API_ENDPOINT"} & values.keys():
            raise LaneError("forbidden-env")
        return backend_env("cursor", extra={"HOME": str(self.home)},
                           environ={**os.environ, **values})

    def sandbox_spec(self):
        if not self.binary:
            raise LaneError("binary-missing")
        h = str(self.home)
        return SandboxSpec(
            binary=self.binary,
            exec_subpaths=(os.path.dirname(self.binary),),
            exec_literals=("/usr/bin/env", "/bin/bash", "/bin/realpath",
                           "/usr/bin/dirname", "/usr/bin/basename", "/usr/bin/security"),
            read_literals=tuple(h + s for s in ("/.local", "/.local/bin", "/.local/share"))
            + ((self.configured,) if self.configured else ()),
            read_subpaths=tuple(h + s for s in ("/.cursor", "/.local/share/cursor-agent",
                                               "/Library/Keychains", "/Library/Caches")),
            write_subpaths=(h + "/.cursor", h + "/Library/Caches"), loopback=False)

    def models(self):
        try:
            _, text = _read(self.inventory_path)
            return frozenset(line.split(" - ", 1)[0].strip()
                             for line in text.splitlines()
                             if " - " in line and not line.lstrip().startswith("#"))
        except (OSError, UnicodeError):
            raise LaneError("settings-refused") from None

    def argv(self, prompt, model, timeout_s):
        if model not in self.models():
            raise LaneError("model-unavailable")
        if len(prompt.encode("utf-8")) > self.max_prompt_bytes:
            raise LaneError("too-large")
        if not self.binary:
            raise LaneError("binary-missing")
        # Always fixed non-option first byte, even for adversarial leading-dash prompts.
        return [self.binary, "-p", "--output-format", "json", "--mode", "ask", "--trust",
                "--sandbox", "disabled", "--model", model, "\nHarness conversation:\n" + prompt]

    def refusal_patterns(self):
        # Only the keychain wording was observed; all other login patterns provisional.
        return ((re.compile(r"login keychain is locked", re.I), "not-signed-in"),
                (re.compile(r"\bnot logged in\b|Please log in|Authentication required|"
                            r"run [`'\" ]*agent login", re.I), "not-signed-in"))

    def parse_output(self, stdout, stderr, exit_code):
        # Never classify from the model's answer (R2 finding 1): login wording from stderr or a non-JSON stdout only;
        # rate-limit / model wording only on a failed turn, from stderr or the result's own error fields.
        evidence = refusal_text(stdout, stderr)
        for pattern, kind in self.refusal_patterns():
            if pattern.search(evidence):
                raise LaneError(kind)
        try:
            data = json.loads(stdout)
        except (ValueError, TypeError):
            data = None
        failed = bool(exit_code) or not isinstance(data, dict) or bool(
            data.get("is_error") or data.get("subtype") != "success")
        if failed and (exit_code or isinstance(data, dict)):
            fields = _error_fields(data, ("subtype", "error", "status")) if isinstance(data, dict) else ""
            reason = (stderr if exit_code else "") + "\n" + fields
            # Provisional classifiers, constrained to conventional refusal wording.
            if re.search(r"rate[ -]limit|quota (?:exceeded|exhausted)|too many requests", reason, re.I):
                raise LaneError("rate-limited")
            if re.search(r"model[^\n]{0,120}(?:not available|unknown)|unknown model", reason, re.I):
                raise LaneError("model-unavailable")
        if exit_code:
            raise LaneError("vendor-error")
        if not isinstance(data, dict):
            raise LaneError("bad-output")
        if data.get("is_error") or data.get("subtype") != "success":
            raise LaneError("vendor-error")
        if (data.get("type") != "result" or data.get("is_error") is not False
                or not isinstance(data.get("result"), str)):
            raise LaneError("bad-output")
        usage = data.get("usage", {})
        if not isinstance(usage, dict):
            raise LaneError("bad-output")
        tokens = {}
        for src, dest in (("inputTokens", "input_tokens"), ("outputTokens", "output_tokens")):
            value = usage.get(src, 0)
            if type(value) is not int or value < 0:
                raise LaneError("bad-output")
            tokens[dest] = value
        ref = data.get("session_id")
        if ref is not None and not isinstance(ref, str):
            raise LaneError("bad-output")
        return LaneOutput(data["result"], tokens, ref)

    def cleanup(self, workdir, output):
        # Hash derivation unproven: never infer chat ownership from timestamps or diffs.
        notes = ["cursor chat kept"]
        if (not isinstance(workdir, str) or not os.path.isabs(workdir)
                or os.path.normpath(workdir) != workdir):
            return notes
        slug = workdir.lstrip("/").replace("/", "-")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", slug):
            return notes
        parent = self.home / ".cursor" / "projects"
        target = parent / slug
        try:
            # Reject symlinks at every mutable home-relative parent, not just the leaf.
            if any(p.is_symlink() for p in (self.home, self.home / ".cursor", parent, target)):
                return notes + ["cursor project kept"]
            if target.is_dir() and target.parent == parent:
                shutil.rmtree(target)
        except OSError:
            notes.append("cursor project cleanup failed")
        return notes
