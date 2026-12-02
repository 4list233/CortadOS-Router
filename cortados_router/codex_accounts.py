"""The configured Codex accounts (#38, docs/CODEX-ACCOUNTS.md): the one reader of the "codex" list in tables/accounts.json.

    {"codex": [{"id": "a", "codex_home": "~/.cortados-codex/a"}, {"id": "b", "codex_home": "~/.cortados-codex/b"}]}

Each account is one dedicated CODEX_HOME with its own ChatGPT login. The router's candidates (core.codex_accounts), the
usage sampler (scarcity.codex_lanes) and the backend (server.Registry) all take the home from here, so an account is
metered on the login it executes on. Only paths are read: never auth.json, config.toml or any other file of a home.

No file, no "codex" key or an empty list means one account, the provider's own Codex home, exactly as before #38.
Anything else that is not a valid list raises: the callers refuse Codex rather than run it on an ambient login.
Stdlib only, and no import of core or scarcity: both load this module (scarcity also by file path).
"""
from __future__ import annotations

import json
import os
import re
from typing import Any

LANE, PROVIDER = "codex", "codex-cli"
# The id becomes a lane key (codex#b), a provider name (codex-cli#b) and a unit-cost key; it is shown in views and logs,
# so it may not be an email address or carry the '#' the keys are split on.
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,23}")


class CodexAccountsError(ValueError):
    """tables/accounts.json is unreadable, or its "codex" list is not valid."""


def user_home() -> str:
    """The user's own Codex home, whose settings must not reach a routed thread."""
    return os.path.realpath(os.path.expanduser("~/.codex"))


def load() -> list[dict[str, Any]]:
    """One row per account, in core._vendor_accounts' shape: {lane, provider, account, reserve, config_dir}. The first
    keeps the bare lane and provider; the others get `#<id>`. `config_dir` is the account's canonical CODEX_HOME."""
    from cortados_router.paths import tables_dir
    default = [{"lane": LANE, "provider": PROVIDER, "account": None, "reserve": False, "config_dir": None}]
    path = tables_dir() / "accounts.json"
    if not path.exists():
        return default
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as exc:
        raise CodexAccountsError(f"{path} is present but unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise CodexAccountsError(f"{path}: root must be a JSON object, got {type(data).__name__}")
    if "codex" not in data:
        return default
    raw = data["codex"]
    if not isinstance(raw, list):
        raise CodexAccountsError(f"{path}: 'codex' must be a list of accounts, got {type(raw).__name__}")
    out: list[dict[str, Any]] = []
    for i, a in enumerate(raw):
        where = f"{path}: 'codex' account {i + 1}"
        if not isinstance(a, dict):
            raise CodexAccountsError(f"{where} must be an object")
        aid, home, reserve = a.get("id"), a.get("codex_home"), a.get("reserve", False)
        if not (isinstance(aid, str) and _ID.fullmatch(aid)):
            raise CodexAccountsError(f"{where} needs an id of 1 to 24 letters, digits, '-' or '_'")
        if not isinstance(reserve, bool):
            raise CodexAccountsError(f"{where}: reserve must be true or false")
        home = os.path.expanduser(home) if isinstance(home, str) else ""
        if not os.path.isabs(home):
            raise CodexAccountsError(f"{where} needs an absolute codex_home")
        home = os.path.realpath(home)
        if home == user_home():
            raise CodexAccountsError(f"{where}: codex_home must be a dedicated directory, not the user's own ~/.codex")
        out.append({"lane": LANE if i == 0 else f"{LANE}#{aid}", "provider": PROVIDER if i == 0 else f"{PROVIDER}#{aid}",
                    "account": aid, "reserve": reserve, "config_dir": home})
    if len({a["account"] for a in out}) != len(out):
        raise CodexAccountsError(f"{path}: 'codex' account ids must be unique (they key both routing and quota)")
    if len({a["config_dir"] for a in out}) != len(out):
        raise CodexAccountsError(f"{path}: 'codex' accounts must not share a codex_home (one login would count as two)")
    return out or default


def configured(rows: list[dict[str, Any]]) -> bool:
    """Whether `rows` (load()) names accounts, rather than the single default login."""
    return any(r.get("account") for r in rows)
