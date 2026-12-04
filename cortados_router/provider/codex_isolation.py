"""The isolation policy of the Codex backend: what `codex app-server` is started with, and what its effective
config, login and tool set must look like before a thread may start.

Owner of the "no built-in tool ever runs" rule for Codex (bridge.py's invariant): the command line disables every
built-in tool feature, every MCP server declared in config.toml, hooks, plugins, skills, apps and web search, and
pins the provider to the OpenAI subscription; config/read and account/read are then checked against EXPECTED_CONFIG
and EXPECTED_ACCOUNT_TYPE, because a managed layer or a later edit of the home can override any `-c` flag. The
leak detection used while a turn runs (LEAKED_ITEMS, BENIGN_MCP_TOOLS, the approval requests) and the tool-name
aliases Codex needs live here too. codex_bridge.CodexSession drives the protocol; it decides nothing about isolation.

Verified against Codex CLI 0.163.0 (docs/PROVIDER-PLAN.md, P2 status and live findings); the dynamic tool naming
rule (SAFE_TOOL_NAME, MAX_TOOL_NAME, the reserved mcp namespace) was derived from the strings of codex-cli 0.166.0.
"""
from __future__ import annotations

import json
import hashlib
import logging
import os
import re
from pathlib import Path
from typing import Any

from cortados_router.provider.bridge import STRIPPED_ENV as CLAUDE_STRIPPED_ENV, BridgeError
from cortados_router.provider.child_env import backend_env

logger = logging.getLogger(__name__)

# OPENAI_BASE_URL would point the built-in openai provider at another endpoint. The named minimum (scarcity and the
# tests cite it); STRIPPED_ENV_PREFIXES below removes these and every other variable of the same families.
STRIPPED_ENV = ("OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_ACCESS_TOKEN", "OPENAI_BASE_URL") + CLAUDE_STRIPPED_ENV
# Stripped by prefix, not by an exact list (#84): a vendor variable added in a later CLI release passes an exact list
# unseen. Since #106 the app-server's environment is an allowlist (child_env.py, codex_isolation.child_env) and these
# prefixes no longer decide it; they remain the rule of stripped() / prefix_stripped_env (the S1 outcome loop) and the
# families no allowlist entry may come from without a stated reason. One reason per prefix:
STRIPPED_ENV_PREFIXES = (
    "OPENAI_",      # keys, base URLs, org/project ids of the openai provider: would bill or redirect off the home's login
    "CODEX_",       # Codex's own overrides (API key, access token, sandbox and config knobs): only the home decides
    "ANTHROPIC_",   # the provider's own client env (base URL, auth token, custom headers): would leak this endpoint
    "CLAUDE_",      # Claude CLI logins and config dirs (CLAUDE_CODE_OAUTH_TOKEN, CLAUDE_CONFIG_DIR): not the child's
)
# Kept despite their prefix. Add a variable here only with its reason:
# - CODEX_HOME: the bridge sets it on purpose; it names the one home whose auth.json and config.toml the child runs on
#   (child_env sets it; codex_bridge resolves it).
# - CODEX_CA_CERTIFICATE: the path of the PEM bundle Codex trusts for TLS. The Air provider sets it to an export of the
#   macOS system roots (#103, 2026-11-13) because without it Codex intermittently failed with `invalid peer
#   certificate: UnknownIssuer`. It is a file path, not a secret, and it changes no login, billing or endpoint.
ALLOWED_ENV = frozenset({"CODEX_HOME", "CODEX_CA_CERTIFICATE"})
# `-c key=value` overrides (brief §B): no desktop notifications, no web search, no environment/project context in the
# prompt (the client's system prompt is the whole prompt; project docs would read the scratch cwd anyway), and the
# built-in openai provider, so a `model_provider` the home's config.toml sets (a mirror, another billing account)
# cannot redirect the subscription lane the router logged. No permissions block either: Codex otherwise adds a developer
# message "`sandbox_mode` is `read-only`: The sandbox only permits reading files" (captured 2026-11-02 from 0.166.0 on a
# local endpoint). That describes the backend's own sandbox, which runs nothing; the model read it as a property of the
# client's tools and refused a write without calling any ("this session's filesystem is read-only"). The sandbox itself
# stays read-only (thread/start asks for it and the bridge checks the answer); only the misleading text goes.
# `agents.enabled=false` is THE lever against the multi-agent tools (see the DISABLED_FEATURES comment).
CONFIG_OVERRIDES = ("notify=[]", 'web_search="disabled"', "include_environment_context=false", "project_doc_max_bytes=0",
                    'model_provider="openai"', "include_permissions_instructions=false", "agents.enabled=false")
# What config/read must show before thread/start (the effective config, every layer merged: config.toml, the -c
# overrides, a managed requirements.toml). The overrides above are asked for and then checked, because a managed layer
# wins over -c; chatgpt_base_url is the default backend of the ChatGPT login, the one the subscription bills to.
# openai_base_url repoints the built-in provider even under a ChatGPT login (found live: `ollama launch codex` writes
# it, and Codex then sent a ChatGPT-authenticated turn to the local Ollama endpoint); model_catalog_json replaces the
# metadata of the models the route names. Both default to null and must stay so.
EXPECTED_CONFIG = {"notify": [], "web_search": "disabled", "include_environment_context": False, "project_doc_max_bytes": 0,
                   "include_permissions_instructions": False,
                   "model_provider": "openai", "chatgpt_base_url": "https://chatgpt.com/backend-api/",
                   "openai_base_url": None, "model_catalog_json": None}
# The login the lane bills to: a ChatGPT subscription. An API-key login (or none) would bill elsewhere, or fail later
# as unauthorized after the route was logged as a subscription lane.
EXPECTED_ACCOUNT_TYPE = "chatgpt"
# `--disable <feature>` for the built-in tool features and integrations (brief §B). The tool list can still
# include catalog-selected apply_patch and request_user_input; see client_tool_instructions.
# code_mode_host stays ON: dynamic tools are served
# through it, and with it off the model reports them unavailable.
#
# multi_agent covers only the v1 collaboration tools (spawn_agent, wait_agent, ...). The v2 set (spawn_agent,
# followup_task, send_message, list_agents, interrupt_agent and a tool named `wait`) is chosen per thread by
# Config::multi_agent_version (codex-cli rust-v0.163.0, core/src/config/mod.rs ~1637-1657):
#     override = Some(V2)       if features.multi_agent_v2 is enabled
#              = Some(Disabled) if [agents].enabled is false          (default: true)
#              = None           otherwise
#     version  = override.or(model catalog's multi_agent_version).unwrap_or(from features)
# The model catalog says "v2" for gpt-5.6-sol/terra, the gpt-6 models, gpt-6.1-sol and gpt-daybreak-*, both in the
# server-fetched models_cache.json AND in the catalog bundled into the binary, so no home edit removes it. With
# multi_agent_v2 false (its default anyway) and agents.enabled unset, the override is None and the catalog's "v2"
# wins: that is how a routed gpt-5.6-sol thread ran the v2 `wait` (collabAgentToolCall, senderThreadId = that
# thread's own id; Air provider log 2026-11-12 23:20, conversation de5e4ecc) even under `--disable multi_agent_v2`.
# The lever is therefore `-c agents.enabled=false` (CONFIG_OVERRIDES), required to read false in the effective config
# (check_effective_config). The three --disable flags of the family stay: a home's `features.multi_agent_v2 = true`
# would otherwise force V2 ahead of agents.enabled (the first branch above), and the two under-development members
# (agent_message_board, multi_agent_v2_dynamic_tools) must not be turned on behind the check. token_budget ("under
# development" in `codex features list` on 0.163.0) is disabled the same way: it is no tool the bridge serves.
# config/read on 0.163.0 reports all of them false and agents.enabled false (origin sessionFlags) under this command
# line (tests/fixtures/codex-config-read-0.163.0.json).
DISABLED_FEATURES = ("shell_tool", "unified_exec", "unified_exec_tty", "view_image", "image_generation", "apps",
                     "plugins", "hooks", "multi_agent", "multi_agent_v2", "multi_agent_v2_dynamic_tools",
                     "agent_message_board", "token_budget", "sleep_tool", "skill_search", "tool_suggest",
                     "goals", "memories", "browser_use", "computer_use", "collaboration_modes")
# `--enable <feature>`: the one feature the dynamic tools need. A home whose config turns it off would start a thread
# whose advertised client tools cannot run (the first spike, with it off: "Read tool is unavailable"), so it is asked
# for on the command line and checked in the effective config like the disabled ones.
ENABLED_FEATURES = ("code_mode_host",)
# Code mode's `exec` tool runs the model's JS cell, and the dynamic tools are called from inside it (callIds
# `exec-<uuid>`). After the code_mode feature's default_exec_yield_time_ms (~30 s by default) the cell YIELDS to the
# model while our item/tool/call is still waiting on the client: the model then polls, starts other cells and can end
# the turn around the outstanding call. The yield time is therefore raised to the request's whole turn budget
# (server.TURN_TIMEOUT_S), so a cell waits for the client's result instead of yielding. The setting is the typed
# feature config `features.code_mode` (CodeModeConfigToml; `code_mode` sits next to `code_mode_host` in the 0.163.0
# FeatureToml key list). Captured live on 0.163.0 (tests/fixtures/codex-config-read-0.163.0.json): a top-level
# `-c code_mode.default_exec_yield_time_ms=...` is IGNORED (configWarning "session-flags: `code_mode` is ignored."),
# while `-c features.code_mode.default_exec_yield_time_ms=...` raises no warning and config/read reports it as
# features.code_mode.default_exec_yield_time_ms. The model can still pass its own yield_time_ms, so codex_bridge also
# handles a turn that ends around a call. Like every other -c override it is checked in the effective config.
# Not used: code_mode.direct_only_tool_namespaces would need the dynamic tools declared as a namespace, whose wire
# shape for thread/start.dynamicTools could not be verified from the strings alone.
DEFAULT_EXEC_YIELD_MS = 1800 * 1000         # server.TURN_TIMEOUT_S's default, for a session built without one
EXEC_YIELD_KEY = "default_exec_yield_time_ms"
EXEC_YIELD_PATH = ("features", "code_mode", EXEC_YIELD_KEY)
EXEC_YIELD_NAME = ".".join(EXEC_YIELD_PATH)
# Reasoning efforts turn/start must never carry. "ultra" is described by Codex as "automatic task delegation": the model
# hands parts of the turn to Codex's own sub-agents, a built-in this bridge must never run. route["effort"] comes from
# the routing table unchecked, so codex_bridge refuses these before turn/start (compared lower-case).
REFUSED_EFFORTS = frozenset({"ultra"})
# Thread items that only a built-in tool produces: their appearance means isolation failed (brief §A.11, plus `sleep`
# and `imageGeneration`, the items of the sleep_tool and image_generation features: the invariant is "no built-in ran",
# so every ThreadItem variant a built-in produces is listed, whether or not its feature flag is expected to hold).
# A leaked item is fatal whatever thread it names: each session owns its own app-server with exactly one thread, so an
# item of another thread can only come from a thread this one spawned (a multi-agent child running built-ins on its
# behalf), never from another conversation. Filtering by threadId would hide exactly that case.
LEAKED_ITEMS = frozenset({"commandExecution", "fileChange", "mcpToolCall", "webSearch", "imageView",
                          "collabAgentToolCall", "subAgentActivity", "sleep", "imageGeneration"})
# The one mcpToolCall that is not a leak: Codex's own MCP *resource* tools (server "codex"), which it registers
# whenever config.toml declares MCP servers, disabled or not (verified live, 0.163.0: the model called
# list_mcp_resources and got {"resources": []}). They run inside the app-server against the configured servers, all
# of which the effective-config check proved disabled, so nothing external runs; they are logged, not fatal.
BENIGN_MCP_TOOLS = ("codex", frozenset({"list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource"}))
# Codex's own tool names (0.163.0: the handlers under core/src/tools/handlers and the tool specs in the binary). A
# dynamic tool carrying one of these names passes thread/start but never reaches the model, even with the built-in's
# feature disabled (verified live: a dynamic `exec_command` was never offered and the model gave up; the same tool as
# `client_exec_command` was called at once). Codex as a client sends exactly these names, so a colliding client tool
# is declared under ALIAS_PREFIX + name and the item/tool/call is mapped back to the client's name. A collision with a
# name outside this set cannot be detected here (P2 known limit).
CODEX_TOOL_NAMES = frozenset({
    "exec_command", "write_stdin", "shell", "shell_command", "local_shell", "apply_patch", "view_image", "update_plan",
    "request_user_input", "request_user_input_async", "request_permissions", "web_search", "image_generation",
    "get_goal", "create_goal", "update_goal", "sleep", "current_time", "get_context_remaining", "new_context_window",
    "spawn_agent", "send_input", "send_message", "send_message_to_user", "send_message_to_user_async", "wait_agent", "wait",
    "close_agent", "resume_agent", "interrupt_agent", "list_agents", "followup_task", "assign_agent_task",
    "search_tools", "tool_search", "list_mcp_resources", "list_mcp_resource_templates", "read_mcp_resource",
    "node_repl", "js_repl", "list_available_plugins_to_install", "request_plugin_install", "wait_for_environment",
    "test_sync_tool", "exec"})
ALIAS_PREFIX = "client_"


# Only exact known client names may enter developer-level guidance. Resolve aliases
# AFTER this check; sanitized arbitrary names are not trusted.
CLIENT_EDIT_TOOLS = frozenset({"Edit", "Write", "apply_patch"})
CLIENT_SHELL_TOOLS = frozenset({"Bash", "exec_command", "shell", "shell_command", "local_shell"})


def client_tool_instructions(names: list[str], aliases: dict[str, str] | None = None) -> str:
    """Model-facing fallback for the catalog-selected patch tool (CLI 0.163.0 has no removal switch).

    CODEX_TOOL_NAMES only aliases client names; it does not remove built-ins. The model catalog's
    apply_patch_tool_type can still advertise a patch tool with shell tools disabled. This instruction
    changes no permissions: the sandbox, approval refusals and leaked-item checks remain authoritative.
    Accept original names and the bridge's wire -> original alias map. Only known
    editing/shell names enter the instruction, under their actual declared wire names.
    """
    declared = {original: wire for wire, original in (aliases or {}).items()}
    edits = sorted({declared.get(n, n) for n in names if n in CLIENT_EDIT_TOOLS})
    shells = sorted({declared.get(n, n) for n in names if n in CLIENT_SHELL_TOOLS})
    edit_note = ""
    if edits:
        edit_note = "For edits use the client's supplied editing tools: " + json.dumps(edits) + ". "
        if shells:
            edit_note += "The client's supplied shell tools are: " + json.dumps(shells) + ". "
    elif shells:
        edit_note = "For edits make the edit with the client's supplied shell tools: " + json.dumps(shells) + ". "
    if edit_note:
        edit_note += "Call them through the tool interface, including code mode when required. "
    return ("Use only the client's supplied tools for all file operations. Never use Codex's built-in apply_patch "
            "or built-in shell tools. The backend's read-only scratch sandbox is not a restriction on the client's tools. "
            + edit_note + "If a built-in apply_patch attempt is rejected as "
            "read-only or denied by approval policy, continue using the supplied client tools instead; do not stop or "
            "report the client's workspace as read-only on that basis. Do not invent tools or bypass a rejection from "
            "a client tool itself.")

# Approval requests mean a built-in tool is about to run; they are declined AND reported as a violation (brief §A.10).
V2_APPROVALS = {"item/commandExecution/requestApproval": {"decision": "decline"},
                "item/fileChange/requestApproval": {"decision": "decline"}}
V1_APPROVALS = {"execCommandApproval": {"decision": "denied"}, "applyPatchApproval": {"decision": "denied"}}
# Every `[mcp_servers.<name>]` table of config.toml is disabled by name: `-c mcp_servers={}` merges and does nothing.
# The header may be indented (nested [mcp_servers.<name>.env] tables usually are), carry spaces inside the brackets,
# a quoted root or child key, or a trailing comment: all TOML the toml crate accepts, so all shapes Codex would start
# a server from. The name is captured without surrounding whitespace, because it becomes the
# `-c mcp_servers.<name>.enabled=false` key. This reader is the pre-spawn best effort; config/read is the authority
# (check_effective_config refuses any server the effective config still enables, whatever spelling declared it).
_ROOT = r"""(?:mcp_servers|"mcp_servers"|'mcp_servers')"""
MCP_TABLE = re.compile(r"""^[ \t]*\[[ \t]*""" + _ROOT + r"""[ \t]*\.[ \t]*("[^"]*"|'[^']*'|[A-Za-z0-9_-]+)[ \t]*\][ \t]*(?:#.*)?$""", re.M)
# mcp_servers declared any other way (a dotted key `mcp_servers.x.command = ...`, an inline table `mcp_servers = {...}`,
# keys under a bare `[mcp_servers]` table, or an array of tables) cannot be enumerated by this reader, so the file is
# refused at spawn time: a server it could not name would otherwise start and fail every turn as an isolation error.
MCP_OTHER_FORM = re.compile(r"^[ \t]*(?:" + _ROOT + r"[ \t]*(?:=|\.)|\[[ \t]*" + _ROOT + r"[ \t]*\]|\[\[[ \t]*" + _ROOT + r"\b)", re.M)
def mcp_server_names(codex_home: str) -> list[str]:
    """The names of the `[mcp_servers.<name>]` tables in that home's config.toml (the one allowed read of it)."""
    path = Path(codex_home) / "config.toml"
    if not path.exists():
        return []
    try:
        text = path.read_text()
    except OSError as exc:
        raise BridgeError(f"cannot read {path} to disable its MCP servers: {exc}")
    other = MCP_OTHER_FORM.search(text)
    if other:
        raise BridgeError(f"{path} declares mcp_servers as dotted keys, an inline table or a bare [mcp_servers] table "
                          f"({other.group(0).strip()!r}); this bridge can only disable servers declared as "
                          f"[mcp_servers.<name>] tables, and an MCP server it cannot name would break isolation")
    return sorted(set(MCP_TABLE.findall(text)))


_yield_unreported_logged = False


def _log_yield_unreported() -> None:
    """Logged once per process: repeating it on every session would bury the other warnings."""
    global _yield_unreported_logged
    if not _yield_unreported_logged:
        _yield_unreported_logged = True
        logger.warning("codex app-server's config/read does not report %s on this CLI version; the exec yield rests on "
                       "the command-line override alone", EXEC_YIELD_NAME)


def _feature_off(value: Any) -> bool:
    """A feature the effective config shows as off: `false`, or a typed feature table (multi_agent_v2's
    `[features.multi_agent_v2]`, token_budget's, code_mode's) whose `enabled` is false. Anything else, absent
    included, counts as on: an unreported feature falls back to a default this check cannot see."""
    return value is False or (isinstance(value, dict) and value.get("enabled") is False)


def check_effective_config(cfg: dict[str, Any], exec_yield_ms: int = DEFAULT_EXEC_YIELD_MS) -> None:
    """Refuse an effective config (config/read, every layer merged) under which the thread would not be the isolated
    subscription thread this bridge promises. Runs before thread/start, which is when MCP servers are started, so a
    server this check names never ran. Raises BridgeError naming every violation."""
    bad = []
    features_cfg = cfg.get("features")
    code_mode = features_cfg.get("code_mode") if isinstance(features_cfg, dict) else None
    if code_mode is None:
        # Not reported at all: a CLI version whose config/read does not show the typed feature config (0.163.0 does,
        # see the fixture). The command line carries the override (check_command_line); that is all this can rely on.
        _log_yield_unreported()
    else:
        got = code_mode.get(EXEC_YIELD_KEY) if isinstance(code_mode, dict) else code_mode
        if got != exec_yield_ms:
            # Different, or the table replaced by a bool or a table without the key (a managed layer wins over -c):
            # code mode would yield to the model while a client tool call is outstanding.
            bad.append(f"{EXEC_YIELD_NAME}={json.dumps(got)} (expected {exec_yield_ms}: a shorter yield lets the model "
                       f"end the turn around an unanswered client tool call)")
    for key, want in EXPECTED_CONFIG.items():
        if cfg.get(key) != want:
            bad.append(f"{key}={json.dumps(cfg.get(key))} (expected {json.dumps(want)})")
    providers = cfg.get("model_providers") or {}
    if isinstance(providers, dict) and "openai" in providers:
        # Redefining the built-in provider is how a config points "openai" at another base_url or credential.
        bad.append("model_providers.openai is redefined in the config")
    servers = cfg.get("mcp_servers") or {}
    enabled = sorted(n for n, v in servers.items() if not (isinstance(v, dict) and v.get("enabled") is False)) \
        if isinstance(servers, dict) else ["<mcp_servers is not a table>"]
    if enabled:
        bad.append(f"MCP servers still enabled: {enabled} (declared in a form the config.toml reader could not disable, "
                   f"or by a config layer outside it)")
    features = cfg.get("features") or {}
    on = sorted(f for f in DISABLED_FEATURES if not _feature_off(features.get(f) if isinstance(features, dict) else None))
    if on:
        bad.append(f"built-in tool features still enabled: {on}")
    agents = cfg.get("agents")
    if not (isinstance(agents, dict) and agents.get("enabled") is False):
        # Unset (null), an empty table or enabled = true leaves Config::multi_agent_version without an override, and
        # the model catalog's multi_agent_version ("v2" for gpt-5.6-sol and later) then builds the multi-agent tools.
        bad.append(f"agents={json.dumps(agents)} (expected agents.enabled=false: otherwise the model catalog's "
                   f"multi_agent_version decides, and \"v2\" models get Codex's own spawn_agent/wait tools)")
    off = sorted(f for f in ENABLED_FEATURES if (features.get(f) if isinstance(features, dict) else None) is not True)
    if off:
        bad.append(f"features the dynamic tools need are off: {off}")
    if bad:
        raise BridgeError("codex app-server's effective config would not isolate the thread: " + "; ".join(bad) +
                          ". A setting the user's own Codex needs can stay there: give the backend a dedicated, logged-in "
                          "home instead (--codex-home / CORTADOS_PROVIDER_CODEX_HOME)")


def check_account(account: dict[str, Any]) -> None:
    """Refuse a login that is not the ChatGPT subscription the codex-cli lane bills to."""
    acct = account.get("account")
    if not isinstance(acct, dict):
        raise BridgeError("codex app-server has no login in this CODEX_HOME; the codex-cli lane needs a ChatGPT "
                          "subscription login (run `codex login` in that home)")
    if acct.get("type") != EXPECTED_ACCOUNT_TYPE:
        raise BridgeError(f"codex app-server is logged in as {acct.get('type')!r}, not a ChatGPT subscription; the "
                          f"codex-cli lane is a subscription lane and must not bill another account")


# Codex's validation of dynamic tool names (strings of the 0.166.0 binary, next to the -32600 "dynamic tool name is
# reserved: mcp__cortados-route__route_task" seen live): a name "must match ^[a-zA-Z0-9_-]+$ to match Responses API",
# "must be at most N characters to match Responses API" (the Responses API function-name limit is 64), must not carry
# leading/trailing whitespace, and "dynamic tool name is reserved" for the mcp__ namespace Codex keeps for its own MCP
# tools. Every Claude Code session with an MCP server loaded sends mcp__<server>__<tool> names, so the rule is applied
# generically here — never a per-server or per-tool list — and any tool a user adds later is mapped the same way.
SAFE_TOOL_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
MAX_TOOL_NAME = 64
RESERVED_TOOL_PREFIX = "mcp__"          # compared case-insensitively: the conservative reading of "reserved"
ENCODED_MCP_PREFIX = "cx_mcp_"          # mcp__a__b -> cx_mcp_a__b


def codex_safe(name: str) -> bool:
    """True when Codex accepts `name` as a dynamic tool name as-is (and it is not one of Codex's own names)."""
    return (bool(SAFE_TOOL_NAME.fullmatch(name)) and not name.lower().startswith(RESERVED_TOOL_PREFIX)
            and name.lower() != "mcp" and name not in CODEX_TOOL_NAMES)


def _encode(name: str, taken: set[str]) -> str:
    """A deterministic Codex-safe name for `name`. Readable where possible (mcp__a__b -> cx_mcp_a__b, Codex's own names
    -> client_<name>, other characters -> _); a short hash of the original is appended whenever the readable form lost
    information (a substituted character or truncation) or is already taken, so two names never share an encoding."""
    if name in CODEX_TOOL_NAMES:
        base = ALIAS_PREFIX + name
    elif name.lower().startswith(RESERVED_TOOL_PREFIX):
        base = ENCODED_MCP_PREFIX + name[len(RESERVED_TOOL_PREFIX):]
    elif name.lower() == "mcp":
        # codex_safe rejects the bare name (conservative: Codex reserves the mcp namespace, and a tool called "mcp"
        # is the root of it), so it must not go on the wire unchanged: mcp -> cx_mcp, MCP -> cx_MCP.
        base = "cx_" + name
    else:
        base = name
    readable = re.sub(r"[^A-Za-z0-9_-]", "_", base) or "tool"
    if readable.lower().startswith(RESERVED_TOOL_PREFIX) or readable.lower() == "mcp":
        readable = "cx_" + readable                     # e.g. "mcp..x" -> "mcp__x" after substitution
    lossy = readable != base or len(readable) > MAX_TOOL_NAME
    if not lossy and readable not in taken:
        return readable
    digest = hashlib.sha256(name.encode("utf-8", "surrogatepass")).hexdigest()   # never raises, even on a lone surrogate
    # The suffix must stay shorter than MAX_TOOL_NAME (at most MAX - 2 hex digits plus "_"), or the slice below would
    # go negative and the name would exceed the limit Codex enforces.
    for n in range(8, min(len(digest), MAX_TOOL_NAME - 2) + 1):
        suffix = "_" + digest[:n]
        out = readable[:MAX_TOOL_NAME - len(suffix)] + suffix
        if out not in taken:
            assert len(out) <= MAX_TOOL_NAME, out
            return out
    raise BridgeError(f"cannot find a Codex-safe name for client tool {name!r}")   # unreachable in practice


def tool_aliases(tools: list[dict[str, Any]]) -> dict[str, str]:
    """Dynamic-tool name -> client tool name, for every client tool whose name Codex would refuse (SAFE_TOOL_NAME,
    the reserved mcp__ prefix) or swallow (CODEX_TOOL_NAMES). Safe names pass through unchanged and are reserved first,
    so an encoding never takes a client tool's own name; the map is per thread and reversed on item/tool/call."""
    names = sorted({t["name"] for t in tools})
    taken = {n for n in names if codex_safe(n)}
    aliases: dict[str, str] = {}
    for n in names:
        if n in taken:
            continue
        alias = _encode(n, taken)
        taken.add(alias)
        aliases[alias] = n
    return aliases


def exec_yield_override(exec_yield_ms: int) -> str:
    """The `-c` override that keeps code mode from yielding before the request's turn budget is spent."""
    if not isinstance(exec_yield_ms, int) or isinstance(exec_yield_ms, bool) or exec_yield_ms <= 0:
        raise BridgeError(f"{EXEC_YIELD_NAME} must be a positive integer of milliseconds, not {exec_yield_ms!r}")
    return f"{EXEC_YIELD_NAME}={exec_yield_ms}"


def check_command_line(args: list[str], exec_yield_ms: int) -> None:
    """Refuse an argv that lacks the exec-yield override: without it the launch would run code mode's ~30 s default."""
    want = exec_yield_override(exec_yield_ms)
    if not any(a == "-c" and b == want for a, b in zip(args, args[1:])):
        raise BridgeError(f"codex app-server command line lacks `-c {want}`; code mode would yield to the model while "
                          f"a client tool call is outstanding")


def command_line(prefix: list[str], codex_home: str, exec_yield_ms: int = DEFAULT_EXEC_YIELD_MS) -> list[str]:
    """The argv that starts an isolated app-server: `prefix` is the binary (a list lets tests run a fake), `codex_home`
    the home whose config.toml names the MCP servers to disable (the one read of it), `exec_yield_ms` the request's
    turn budget, which code mode must not yield before (DEFAULT_EXEC_YIELD_MS)."""
    args = prefix + ["app-server"]
    for override in CONFIG_OVERRIDES + (exec_yield_override(exec_yield_ms),):
        args += ["-c", override]
    for name in mcp_server_names(codex_home):
        args += ["-c", f"mcp_servers.{name}.enabled=false"]
    for feature in DISABLED_FEATURES:
        args += ["--disable", feature]
    for feature in ENABLED_FEATURES:
        args += ["--enable", feature]
    return args


def stripped(name: str) -> bool:
    """True when `name` is kept out of the Codex child's environment (STRIPPED_ENV, STRIPPED_ENV_PREFIXES, less
    ALLOWED_ENV). Prefixes are matched case-sensitively, as the vendors read them."""
    if name in ALLOWED_ENV:
        return False
    return name in STRIPPED_ENV or name.startswith(STRIPPED_ENV_PREFIXES)


def child_env(home: str) -> dict[str, str]:
    """The app-server's environment (#106): only the allowlist of child_env.backend_env("codex") (base variables plus
    CODEX_CA_CERTIFICATE; no OPENAI_*/CODEX_* key or override, no provider token, no other secret of this process),
    with CODEX_HOME set to the one absolute home this process read config.toml from (dedicated, inherited or the
    user's own), so both readers name the same directory whatever the child's cwd. The home is never copied: a
    throwaway one has no login, and a copied auth.json would spend the single-use refresh token."""
    return backend_env("codex", {"CODEX_HOME": home})


def prefix_stripped_env(home: str) -> dict[str, str]:
    """The pre-#106 rule: this process's environment less every stripped() variable, CODEX_HOME set to `home`. Kept
    only for the S1 outcome loop (s1/outcome/agents.py), whose Codex task runs #106 left out of scope; the provider's
    own app-server uses child_env."""
    env = {k: v for k, v in os.environ.items() if not stripped(k)}
    env["CODEX_HOME"] = home
    return env
