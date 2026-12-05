"""Local model lanes: an Ollama node on the owner's machines (the Pro, #75), served as `sub/<local model id or alias>`
pins and, when its config opts in, as an auto-route target after S1 has chosen a band.

Owner of four rules:
  config        the nodes and the models they offer live in the local-resources config (CORTADOS_LOCAL_RESOURCES_CONFIG,
                the same file local_resources.py samples; schema in docs/LOCAL-RESOURCES.md), under each node's `ollama`
                block. Addresses are config or env only, never tables or code: the real file is git-ignored.
  auto_route    off (absent or false) by default: the node is pin-only. On, it must be an object naming ONE of the node's
                models and the S1 bands it may take (`{"model": "<alias or tag>", "bands": ["R0"]}`); there is no default
                band, because which work runs on a local model is the owner's call. Only AUTO_ROUTE_BANDS may be named:
                R3 is where core.resolve's hard rules put outward and blast-radius-3 work (Opus-class floor) and R4 is
                escalation only, so a local model never takes either. `true` and anything malformed are refused
                (LocalConfigError): a switch that silently did nothing, or did more than it says, would mislead.
                routing.auto_local applies it; S1 and core.resolve never see a local lane. Superseded by index_route for any
                model with a published proxy index; kept working for configs that set it (it is checked first).
  index_route   on by default (`"index_route": false` turns it off per node): a node model with a proxy index in the
                generated scores (tables/local-models.json → index_proxies, built into model-scores.generated.json →
                local_models) is offered wherever its index clears S1's required index (routing.auto_local). A variant
                with thinking on is sent thinking enabled with a budget that fits max_tokens (think_budget); one with
                thinking off is sent thinking disabled. `max_inflight` (default 1) is how many relayed turns make the
                node busy: a busy node is not offered by index_route. A node whose gate runs a governor (an MLX
                backend, docs/LOCAL-RESOURCES.md "MLX backend") also reports its own admission limit and in-flight
                count (gate_busy); a full gate is busy too, and max_inflight is then only the provider's ceiling.
                Its report also carries the most tokens one request may hold there, alone and beside what runs now
                (gate_fit): a request the node's memory could never hold, or cannot hold now, is routed elsewhere.
  availability  a lane is available when its node answers GET /api/tags within a short timeout and lists the model.
                On the Pro the gate (local_gate.py) answers that probe with a 503 while on battery or with the manual
                switch off, so one probe covers AC power, the switch and gate health. A pin to an unavailable node fails
                with a clear 503 and nothing falls back to another model (the person chose this one); an auto-route to
                one is simply not taken, and the conversation keeps the route S1 chose.

  sensitive     off (absent) by default. On, an object naming ONE of the node's models for sensitive requests
                (`{"model": "<alias or tag>", "keywords_file"|"keywords_file_env": ..., "refusal_fallback": bool}`):
                requests flagged `x-cortados-local: sensitive|prefer`, matching the owner's keyword list, or refused by a
                cloud model on their first turn may run there in any band, but only with no effect outside the
                machine (routing.sensitive_local; docs/LOCAL-RESOURCES.md "Sensitive requests"). The keyword list is
                a file on the provider host, never in this repository; `keywords` reads and matches it.

Ollama implements the Anthropic Messages API at POST /v1/messages, so a turn is relayed as-is (stateless: the client
sends the whole conversation every turn) with `model` rewritten to the node's tag and, unless the model entry says
`"thinking": "passthrough"`, thinking turned off when the client did not ask for it (#108, THINKING_MODES). An
AUTOMATIC local turn (serve's auto_routed, complete's boundary) also passes the effect boundary (effect_boundary.py):
its tools are cut to the profile of its bind reason (sensitive: no shell; cost: Bash, inspected) before the node
sees them, and a reply proposing an outward tool call or a file write outside the project folder is never relayed.
An explicit `sub/` pin is relayed as the client sent it. Stdlib only.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import threading
import time
import urllib.parse
from typing import Any, Callable

from cortados_router import local_governor
from cortados_router.compat import getenv
from cortados_router.provider import effect_boundary
from cortados_router.safe_text import safe_error_body, safe_error_text

CONFIG_ENV = "CORTADOS_LOCAL_RESOURCES_CONFIG"
LANE_PREFIX = "local-"
# Bounded waits. Probe: /api/tags answers in milliseconds on an awake node, so a short wait tells "asleep" quickly.
# Connect: the same. Read: the wait for each response chunk; a 16 GB model's first load can take a minute before the
# first byte, so it is generous, but bounded so a hung node never holds a client forever.
PROBE_TIMEOUT_S = 2.0
CONNECT_TIMEOUT_S = 3.0
READ_TIMEOUT_S = 300.0


class LocalConfigError(ValueError):
    """The local-resources config is unreadable or its `ollama` block is malformed. `node` names the node when known:
    the full message (which may hold a file path) is for the provider log; a client is told only the node."""

    def __init__(self, message: str, node: str | None = None):
        super().__init__(message)
        self.node = node


class LocalUnavailable(RuntimeError):
    """The node did not answer, or does not list the model."""


def _config_path(path: str | None) -> str | None:
    return path if path is not None else (getenv(CONFIG_ENV) or None)


def nodes(path: str | None = None) -> list[dict[str, Any]]:
    """Every node with an `ollama` block, validated: [{node, label, base_url, models: [{id, alias, name,
    context_length}], timeouts…}]. No config file means no local lanes (an empty list), not an error."""
    p = _config_path(path)
    if not p:
        return []
    try:
        with open(p, encoding="utf-8") as f:
            config = json.load(f)
    except (OSError, ValueError) as exc:
        raise LocalConfigError(f"local-resources config {CONFIG_ENV} unreadable: {exc}") from exc
    out, seen = [], {}
    for node in config.get("nodes") or []:
        block = node.get("ollama")
        if block is None:
            continue
        nid = str(node.get("id") or "").strip()
        if not nid or not isinstance(block, dict):
            raise LocalConfigError("an `ollama` block needs a node `id` and must be an object")
        env_name = block.get("base_url_env")
        base = (os.environ.get(env_name) if env_name else None) or block.get("base_url") or ""
        base = base.strip().rstrip("/")
        u = urllib.parse.urlparse(base)
        if u.scheme not in ("http", "https") or not u.hostname:
            where = f"${env_name}" if env_name else "base_url"
            raise LocalConfigError(f"node {nid}: no usable Ollama base URL (set {where} to http://<host>:11434)", nid)
        token = None
        tf_env = block.get("token_file_env")
        token_file = (os.environ.get(tf_env) if tf_env else None) or block.get("token_file")
        if tf_env and not token_file:
            raise LocalConfigError(f"node {nid}: ${tf_env} is not set (the path of the local gate's token file)", nid)
        if token_file:
            from cortados_router.local_gate import GateConfigError, read_token   # same file rules as the gate
            try:
                token = read_token(token_file)
            except GateConfigError as exc:
                raise LocalConfigError(f"node {nid}: {exc}", nid) from exc
        models = []
        for m in block.get("models") or []:
            mid = str(m.get("id") or "").strip()
            if not mid:
                raise LocalConfigError(f"node {nid}: every model needs an `id` (the Ollama tag)", nid)
            entry = {"id": mid, "alias": (str(m["alias"]).strip() or None) if m.get("alias") else None,
                     "name": m.get("name") or mid, "context_length": _context_length(m, nid, mid),
                     "thinking": _thinking_mode(m, nid, mid), "efforts": _efforts(m, nid, mid),
                     "vision": _vision(m, nid, mid)}
            for pin in {mid.casefold(), (entry["alias"] or mid).casefold()}:
                if pin in seen:
                    raise LocalConfigError(f"pin name {pin!r} is offered twice (nodes {seen[pin]} and {nid})", nid)
                seen[pin] = nid
            models.append(entry)
        timeouts = {}
        for key, default in (("probe_timeout_s", PROBE_TIMEOUT_S), ("connect_timeout_s", CONNECT_TIMEOUT_S),
                             ("read_timeout_s", READ_TIMEOUT_S)):
            try:
                timeouts[key] = float(block.get(key, default))
            except (TypeError, ValueError):
                timeouts[key] = -1.0
            if not timeouts[key] > 0:            # 0 would make the socket non-blocking; negative raises mid-turn
                raise LocalConfigError(f"node {nid}: {key} must be a positive number of seconds", nid)
        index_route = block.get("index_route", True)
        if not isinstance(index_route, bool):
            raise LocalConfigError(f"node {nid}: index_route must be true or false, got {index_route!r}", nid)
        max_inflight = block.get("max_inflight", MAX_INFLIGHT_DEFAULT)
        if isinstance(max_inflight, bool) or not isinstance(max_inflight, int) or max_inflight < 1:
            raise LocalConfigError(f"node {nid}: max_inflight must be a positive integer, got {max_inflight!r}", nid)
        out.append({"node": nid, "lane": LANE_PREFIX + nid, "label": block.get("label") or nid.capitalize(),
                    "base_url": base, "models": models, "token": token,
                    "auto_route": _auto_route(block.get("auto_route", False), models, nid),
                    "index_route": index_route, "max_inflight": max_inflight,
                    "sensitive": _sensitive(block.get("sensitive"), models, nid),
                    **timeouts})
    return out


# The S1 bands a local model may be auto-routed in. Not R3 (core.resolve floors outward and blast-radius-3 work there,
# Opus-class) and not R4 (escalation only): those hard rules must hold whatever a node's config says.
AUTO_ROUTE_BANDS = ("R0", "R1", "R2")


def _auto_route(value: Any, models: list[dict[str, Any]], nid: str) -> dict[str, Any] | None:
    """A node's validated auto_route: None (off) or {"model": <one of its model entries>, "bands": [...]}."""
    if value is False or value is None:
        return None
    if not isinstance(value, dict):
        raise LocalConfigError(f"node {nid}: auto_route must be false or an object "
                               '{"model": "<alias or tag>", "bands": [...]} naming the model and the S1 bands it may '
                               f"take (got {value!r}; there is no default band)", nid)
    unknown = set(value) - {"model", "bands", "_comment"}
    if unknown:
        raise LocalConfigError(f"node {nid}: auto_route has unknown keys {sorted(unknown)}", nid)
    name = str(value.get("model") or "").strip().casefold()
    entry = next((m for m in models if name and name in (m["id"].casefold(), (m["alias"] or "").casefold())), None)
    if entry is None:
        raise LocalConfigError(f"node {nid}: auto_route.model must name one of this node's models (alias or tag)", nid)
    bands = value.get("bands")
    if not isinstance(bands, list) or not bands or not all(isinstance(b, str) for b in bands):
        raise LocalConfigError(f"node {nid}: auto_route.bands must be a non-empty list of S1 bands from "
                               f"{', '.join(AUTO_ROUTE_BANDS)} (there is no default)", nid)
    bad = [b for b in bands if b not in AUTO_ROUTE_BANDS]
    if bad:
        raise LocalConfigError(f"node {nid}: auto_route.bands {bad} not allowed: a local model may take only "
                               f"{', '.join(AUTO_ROUTE_BANDS)} (R3 carries outward and blast-radius-3 work, R4 is "
                               "escalation only)", nid)
    return {"model": entry, "bands": list(dict.fromkeys(bands))}


def auto_routes(path: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any], list[str]]]:
    """(node, model, bands) for every node whose auto_route is on, in config order."""
    return [(n, n["auto_route"]["model"], n["auto_route"]["bands"]) for n in nodes(path) if n.get("auto_route")]


_SENSITIVE_KEYS = {"model", "keywords_file", "keywords_file_env", "refusal_fallback", "_comment"}


def _sensitive(value: Any, models: list[dict[str, Any]], nid: str) -> dict[str, Any] | None:
    """A node's validated `sensitive` section: None (absent: the feature is off on this node) or {"model": <one of its
    model entries>, "keywords_file": <path or None>, "keywords_file_env": <env name or None>, "refusal_fallback": bool}.
    Malformed is refused (LocalConfigError), as for auto_route: a switch that silently did nothing would mislead. The
    keyword FILE is not read here (routing reads it per request through `keyword_match`), so a missing list never
    takes the node's pins down with it."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise LocalConfigError(f"node {nid}: sensitive must be an object "
                               '{"model": "<alias or tag>", "keywords_file": ..., "refusal_fallback": true} (or absent)',
                               nid)
    unknown = set(value) - _SENSITIVE_KEYS
    if unknown:
        raise LocalConfigError(f"node {nid}: sensitive has unknown keys {sorted(unknown)}", nid)
    name = str(value.get("model") or "").strip().casefold()
    entry = next((m for m in models if name and name in (m["id"].casefold(), (m["alias"] or "").casefold())), None)
    if entry is None:
        raise LocalConfigError(f"node {nid}: sensitive.model must name one of this node's models (alias or tag)", nid)
    out: dict[str, Any] = {"model": entry, "keywords_file": None, "keywords_file_env": None, "refusal_fallback": False}
    for key in ("keywords_file", "keywords_file_env"):
        v = value.get(key)
        if v is not None and (not isinstance(v, str) or not v.strip()):
            raise LocalConfigError(f"node {nid}: sensitive.{key} must be a non-empty string", nid)
        out[key] = v.strip() if v else None
    fb = value.get("refusal_fallback", False)
    if not isinstance(fb, bool):
        raise LocalConfigError(f"node {nid}: sensitive.refusal_fallback must be true or false", nid)
    out["refusal_fallback"] = fb
    return out


def sensitive_routes(path: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]]:
    """(node, model, sensitive section) for every node whose `sensitive` section is on, in config order."""
    return [(n, n["sensitive"]["model"], n["sensitive"]) for n in nodes(path) if n.get("sensitive")]


class KeywordListError(RuntimeError):
    """The node's keyword list is configured but cannot be read. The message names the file or variable, never a term."""


# path -> ((mtime_ns, size), compiled pattern or None). The list is re-read when the file changes, so the owner edits it
# on the provider host without a restart. Guarded: the provider serves requests on many threads.
_keyword_cache: dict[str, tuple[tuple[int, int], Any]] = {}
_keyword_lock = threading.Lock()


def keyword_file(section: dict[str, Any]) -> str | None:
    """The keyword list's path: $keywords_file_env when that names a set variable, else keywords_file, else None (the
    keyword trigger is off). KeywordListError when keywords_file_env names a variable that is not set and there is no
    keywords_file to use instead: a list the owner configured must not silently match nothing."""
    env_name = section.get("keywords_file_env")
    path = (os.environ.get(env_name) if env_name else None) or section.get("keywords_file")
    if env_name and not path:
        raise KeywordListError(f"sensitive.keywords_file_env names ${env_name}, which is not set")
    return os.path.expanduser(path) if path else None


def compile_keywords(lines: list[str]):
    """One pattern for a keyword list (one term or phrase per line; blank lines and `#` comments skipped), matched
    case-insensitively (casefold) as whole words or phrases: a term never matches inside a longer word, and the words
    of a phrase may be separated by any whitespace. None for an empty list."""
    terms = []
    for line in lines:
        t = line.strip()
        if not t or t.startswith("#"):
            continue
        words = t.casefold().split()
        terms.append(r"\s+".join(re.escape(w) for w in words))
    if not terms:
        return None
    # Longest first, so a phrase is preferred over a word it starts with (only a yes/no is reported either way).
    terms.sort(key=len, reverse=True)
    return re.compile(r"(?<!\w)(?:" + "|".join(terms) + r")(?!\w)")


def keywords(section: dict[str, Any]):
    """The compiled keyword pattern of a `sensitive` section (cached by file mtime and size), or None when no list is
    configured or it is empty. KeywordListError when a configured list cannot be read."""
    path = keyword_file(section)
    if not path:
        return None
    try:
        st = os.stat(path)
        stamp = (st.st_mtime_ns, st.st_size)
        with _keyword_lock:
            hit = _keyword_cache.get(path)
            if hit and hit[0] == stamp:
                return hit[1]
        with open(path, encoding="utf-8") as f:
            pattern = compile_keywords(f.read().splitlines())
    except (OSError, UnicodeDecodeError) as exc:
        raise KeywordListError(f"sensitive keyword list {path} unreadable: {type(exc).__name__}") from None
    with _keyword_lock:
        _keyword_cache[path] = (stamp, pattern)
    return pattern


def keyword_match(section: dict[str, Any], text: str) -> bool:
    """Whether `text` contains a term of the section's keyword list. Only the yes/no leaves this function: callers
    must never log which term matched (there is no way to ask)."""
    pattern = keywords(section)
    return bool(pattern and text and pattern.search(text.casefold()))


def complete(body: dict[str, Any], node: dict[str, Any], model: dict[str, Any], *,
             boundary: bool = False, bind_reason: str | None = None, hook: bool = False,
             conversation: str | None = None, run_id: str | None = None) -> tuple[list, str, dict]:
    """One whole (non-streaming) answer from the node for `body`, as (blocks, stop_reason, usage) in the shape the
    bridges return: text and tool_use blocks only (thinking is dropped, as the CLI lanes never send it). Used where
    the answer must be written by the server itself: the refusal fallback (server.py), whose stream has already
    started. LocalUnavailable on any failure (no answer, an HTTP error, an unreadable or non-message answer, or a
    message holding no usable answer: at least one non-blank text block or a valid tool call, _answered); the
    node's own error text is never repeated, only its status or the gate's fixed policy reason.

    `boundary` (an automatic move: the refusal fallback): the effect boundary applies, under the profile of
    `bind_reason` (effect_boundary.BIND_PROFILES; unknown: the strictest). The node sees only the profile's tools, and
    an answer proposing a blocked call (Boundary.blocked_reply, read on the node's raw content) is LocalUnavailable
    too, so the caller keeps what it had and nothing outward reaches the client. `hook`: the client runs the boundary
    hook (effect_boundary.HOOK_HEADER; without it a sensitive turn is read-only); every tool call returned gets a
    minted id recorded under `conversation` and its owning run `run_id` (effect_boundary.Boundary.mark), which the
    client's hook checks."""
    fence = (effect_boundary.Boundary.for_turn(bind_reason, body, hook=hook, conversation=conversation,
                                              run_id=run_id)
             if boundary else None)
    if fence:
        body, dropped = fence.tools_for_node(body)
        effect_boundary.log_dropped(dropped)
    out = _node_body(body, model, automatic=boundary)        # the model's thinking (variant or off-unless-asked), as the relay sends it
    out["stream"] = False
    data = json.dumps(out).encode()
    conn = _connection(node["base_url"], node["connect_timeout_s"])
    try:
        try:
            conn.connect()
            conn.sock.settimeout(node["read_timeout_s"])
            conn.request("POST", _prefix(node["base_url"]) + "/v1/messages", body=data,
                         headers={"content-type": "application/json", "anthropic-version": "2023-06-01",
                                  **_auth(node)})
            resp = conn.getresponse()
            if resp.status != 200:
                raw = _bounded_read(resp)
                policy = _policy_refusal(raw) if resp.status == 503 else None
                if resp.status == 401:
                    raise LocalUnavailable(GATE_REFUSED.format(node=node["node"]))
                busy_answer = _gate_busy_answer(raw) if resp.status == 529 else None
                if busy_answer is not None:
                    _note_gate(node, busy_answer.get(GATE_KEY))
                    raise LocalUnavailable(f"node {node['node']} busy ({_busy_why(node)})")
                big = _gate_too_large_answer(raw) if resp.status == 413 else None
                if big is not None:
                    _note_gate(node, big.get(GATE_KEY))
                    raise LocalUnavailable(f"node {node['node']}: request too large for its memory budget")
                if resp.status == 400 and _gate_unsupported_answer(raw) is not None:
                    raise LocalUnavailable(f"node {node['node']}: its text-only model cannot read this request's "
                                           "content (an image or document)")
                raise LocalUnavailable(f"node {node['node']}: {policy}" if policy else
                                       f"node {node['node']} answered /v1/messages with HTTP {resp.status}")
            msg = json.loads(resp.read())
        except (OSError, http.client.HTTPException, ValueError) as exc:
            raise LocalUnavailable(f"node {node['node']} gave no usable answer ({type(exc).__name__})") from None
    finally:
        conn.close()
    if not isinstance(msg, dict) or msg.get("type") != "message" or not isinstance(msg.get("content"), list):
        raise LocalUnavailable(f"node {node['node']} answered something that is not a message")
    hit = fence.blocked_reply(msg["content"]) if fence else None
    if hit:
        effect_boundary.log_blocked(*hit, where="refusal fallback")
        raise LocalUnavailable(f"node {node['node']}: the local model proposed an action with an outward effect "
                               f"(rule {hit[0]})")
    declared = {t.get("name") for t in body.get("tools") or [] if isinstance(t, dict)}
    blocks = []
    for b in msg["content"]:
        if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str):
            blocks.append({"type": "text", "text": b["text"]})
        elif (isinstance(b, dict) and b.get("type") == "tool_use" and isinstance(b.get("id"), str) and b["id"]
              and isinstance(b.get("name"), str) and b["name"] in declared and isinstance(b.get("input"), dict)):
            # A valid tool call only: a tool the client declared, with an object input. Anything else is dropped.
            blocks.append({"type": "tool_use", "id": b["id"], "name": b["name"], "input": b["input"]})
    if not _answered(blocks):
        # Thinking only, blank text, an empty content list or only malformed tool calls (e.g. stop "max_tokens"
        # after thinking): not an answer. The caller keeps what it had (the refusal fallback: the original refusal).
        raise LocalUnavailable(f"node {node['node']} gave no usable answer (no text or valid tool call)")
    if fence:
        fence.mark_blocks(blocks)
    usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
    return blocks, str(msg.get("stop_reason") or "end_turn"), usage


DEFAULT_CONTEXT = 32768


def _context_length(m: dict[str, Any], nid: str, mid: str) -> int:
    """A model's configured context in tokens: the input-fit gate. Absent means DEFAULT_CONTEXT; anything else must be
    a positive integer ("64k", 0, true are refused, not guessed at: a wrong value lets oversized turns through)."""
    if "context_length" not in m or m["context_length"] is None:
        return DEFAULT_CONTEXT
    v = m["context_length"]
    try:
        if isinstance(v, bool) or isinstance(v, float) and not v.is_integer():
            raise ValueError
        n = int(v)
    except (TypeError, ValueError):
        raise LocalConfigError(f"node {nid}: model {mid}: context_length must be a positive integer of tokens, "
                               f"got {v!r}", nid) from None
    if n <= 0:
        raise LocalConfigError(f"node {nid}: model {mid}: context_length must be positive, got {v!r}", nid)
    return n


# A model entry's `thinking` (#108). Ollama's /v1/messages lets a thinking model (Qwen3.x) think whenever the request
# has no `thinking` field, and the thinking counts against max_tokens: a max_tokens=20 reflex request came back with
# only a thinking block and stop_reason max_tokens. Anthropic's default is the opposite (no field, no thinking), so
#   off-unless-asked  (default) a request without `thinking` is sent with {"type": "disabled"}, which Ollama honours
#                     (observed on 0.40.16: text only, end_turn); a client's own `thinking` is passed through.
#   passthrough       the request is relayed as the client sent it: for a model or node that rejects the field.
# #183: Qwen4 needs low reasoning for reliable tool calls at longer context (owner measurement).
# No thinking field + output_config.effort low selects that level on Ollama >=0.40.21.
THINKING_MODES = ("off-unless-asked", "passthrough", "low-unless-asked")
THINKING_DEFAULT = "off-unless-asked"


def _thinking_mode(m: dict[str, Any], nid: str, mid: str) -> str:
    """A model's validated `thinking` mode; absent means THINKING_DEFAULT, anything else unknown is refused."""
    v = m.get("thinking")
    if v is None:
        return THINKING_DEFAULT
    if v == "low-unless-asked" and (not isinstance(m.get("efforts"), list) or "low" not in m["efforts"]):
        raise LocalConfigError(f"node {nid}: model {mid}: low-unless-asked requires efforts containing low", nid)
    if v not in THINKING_MODES:
        raise LocalConfigError(f"node {nid}: model {mid}: thinking must be one of {', '.join(THINKING_MODES)}, "
                               f"got {v!r}", nid)
    return v


# A model entry's `efforts` (#122): the reasoning-effort levels the node accepts in `output_config.effort`. Claude Code
# sends `output_config: {"effort": "high"}` with `thinking: {"type": "adaptive"}`; Ollama's /v1/messages turns the
# effort into the chat request's think level whenever `thinking` is neither enabled nor disabled (rewriting `xhigh` to
# `high` first), and the level reaches the model's chat template as its reasoning effort. A template that does not
# accept the level fails the whole turn with HTTP 500 (observed 2026-11-15: a template accepting only xhigh, medium and
# low refused `high`). So the client's effort reaches the node only as a level the model entry declares:
#   absent (default)  `output_config.effort` is dropped (an `output_config` left empty is dropped too): the template
#                     keeps its own default, and no client value can fail the turn.
#   a list            the client's level, when declared, is sent as is; otherwise the highest declared level BELOW it
#                     (never more effort than the client asked: a local node's time is the scarce resource), or the
#                     lowest declared level when none is below it. An unknown client value is dropped.
# Declare the levels as the node's API passes them on, not as the template names them: through Ollama, `xhigh` arrives
# as `high`, so a template accepting xhigh/medium/low is declared ["medium", "low"] (`high` maps to `medium`). The MLX
# backend's chat_template_kwargs allowlist (local_backend.ALLOWED_TEMPLATE_KWARGS: enable_thinking only) is unchanged:
# an effort never becomes a template kwarg.
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


def _efforts(m: dict[str, Any], nid: str, mid: str) -> list[str] | None:
    """A model's validated `efforts` (EFFORT_LEVELS, in that order, no duplicates); None when absent."""
    v = m.get("efforts")
    if v is None:
        return None
    if (not isinstance(v, list) or not v or any(not isinstance(e, str) or e not in EFFORT_LEVELS for e in v)
            or len(set(v)) != len(v)):
        raise LocalConfigError(f"node {nid}: model {mid}: efforts must be a non-empty list of distinct levels from "
                               f"{', '.join(EFFORT_LEVELS)}, got {v!r}", nid)
    return [e for e in EFFORT_LEVELS if e in v]


# A local model's declared image capability (#125), on the PROVIDER host's node config: `"vision": true` or
# {"max_images": N, "image_tokens": N}. It changes only how the local lane sizes a turn (input_tokens, request_tokens):
# an image's base64 is not text the model reads, so it is left out of the estimate and each image counted as
# `image_tokens` (the node's per-image ceiling, its gate report's vision.image_tokens_max). Whether a turn's images are
# taken is the node gate's decision alone (local_governor.image_policy); absent: a text-only model, sized as before.
VISION_DEFAULTS = {"max_images": 5, "image_tokens": 1024}


def _vision(m: dict[str, Any], nid: str, mid: str) -> dict[str, int] | None:
    v = m.get("vision")
    if v is None or v is False:
        return None
    if v is True:
        return dict(VISION_DEFAULTS)
    if not isinstance(v, dict) or set(v) - set(VISION_DEFAULTS) or any(
            isinstance(x, bool) or not isinstance(x, int) or x <= 0 for x in v.values()):
        raise LocalConfigError(f"node {nid}: model {mid}: vision must be true or an object of positive integers "
                               f"({', '.join(VISION_DEFAULTS)})", nid)
    return {**VISION_DEFAULTS, **v}


def image_data(body: dict[str, Any]) -> tuple[int, int]:
    """(images, characters of their inline base64 data) anywhere in the request's messages, tool results included."""
    n = chars = 0
    stack: list = [m.get("content") for m in body.get("messages") or [] if isinstance(m, dict)]
    while stack:
        v = stack.pop()
        if isinstance(v, list):
            stack.extend(v)
        elif isinstance(v, dict):
            if v.get("type") == "image":
                n += 1
                src = v.get("source")
                data = src.get("data") if isinstance(src, dict) else None
                chars += len(data) if isinstance(data, str) else 0
            elif v.get("type") == "tool_result":
                stack.append(v.get("content"))
    return n, chars


def input_tokens(body: dict[str, Any], model: dict[str, Any]) -> int:
    """The input estimate the local lane's fit checks use (routing._node_why, _choose_local, the index route and every
    turn of a local conversation): routing.request_fit's chars / 4, except that for a model declaring `vision` the
    images' base64 is left out and each image counts as its `image_tokens` (a 1 MB screenshot is ~330k characters of
    base64 but at most 1,024 tokens to the model)."""
    raw = len(json.dumps(body))
    vision = model.get("vision")
    if not vision:
        return raw // 4
    n, chars = image_data(body)
    return max(0, raw - chars) // 4 + n * vision["image_tokens"]


def node_effort(asked: Any, efforts: list[str] | None) -> str | None:
    """The effort level a node is sent for the client's `asked` (the comment above EFFORT_LEVELS), or None: dropped."""
    if not efforts or not isinstance(asked, str):
        return None
    level = asked.strip().lower()
    if level not in EFFORT_LEVELS:
        return None
    if level in efforts:
        return level
    below = [e for e in efforts if EFFORT_LEVELS.index(e) < EFFORT_LEVELS.index(level)]
    return below[-1] if below else efforts[0]


def _with_effort(out: dict[str, Any], efforts: list[str] | None) -> None:
    """Rewrite `out`'s output_config.effort in place to what the node accepts (node_effort), or drop it."""
    oc = out.get("output_config")
    if not isinstance(oc, dict) or "effort" not in oc:
        return
    oc = dict(oc)
    level = node_effort(oc.pop("effort"), efforts)
    if level is not None:
        oc["effort"] = level
    if oc:
        out["output_config"] = oc
    else:
        out.pop("output_config", None)


# Thinking variants (index_route, tables/local-models.json → index_proxies). Reason for the threshold (#108): Qwen3.8 27B
# with thinking on spent all of max_tokens=20 thinking and wrote no answer, and the thinking counts against max_tokens.
# Anthropic's extended thinking needs budget_tokens >= 1024 and < max_tokens, and the answer needs room after it; the
# think variant's index comes from published reasoning runs with large budgets, which a 1k budget would not reproduce.
# So the think variant is offered only from 4096 max_tokens, with half for thinking (>= 2048) and half for the answer
# (>= 2048). Below it the request goes to the non-thinking variant or the cloud route, never to the think variant.
THINK_MIN_MAX_TOKENS = 4096
VARIANT_THINKING = ("off", "on")


def think_budget(max_tokens: Any) -> int | None:
    """The thinking budget a think-variant turn is sent with: half of max_tokens, or None when max_tokens (absent, not
    an integer, or below THINK_MIN_MAX_TOKENS) leaves no room for thinking and an answer."""
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < THINK_MIN_MAX_TOKENS:
        return None
    return max_tokens // 2


# The gate's capacity report (local_gate.GATE_KEY): read from every probe and every busy (529) answer. Kept per node
# for GATE_REPORT_TTL_S: the governor samples every few seconds and slots free as turns end, so an older report says
# nothing about now. A full gate makes the node busy for routing (gate_busy); a turn it refuses gets the gate's busy
# answer (serve, complete).
GATE_KEY = "cortados_gate"
GATE_BUSY = "local gate: busy"
GATE_TOO_LARGE = "local gate: too large for this node's memory"   # local_gate.TOO_LARGE_MESSAGE: never retried
# local_gate.UNSUPPORTED_MESSAGE: the node's model is text-only and the turn carries an image, a document or another
# non-text block. Never retried (400, x-should-retry: false); handled as GATE_TOO_LARGE is.
GATE_UNSUPPORTED = "local gate: content this node's model cannot read"
# serve's outcome for a turn the gate refused for good when the caller asked to route it elsewhere (reroute=True):
# nothing was sent to the client, so the server can open the conversation on another route. TOO_LARGE: more memory
# than the node's whole budget; UNSUPPORTED: content its text-only model cannot read.
TOO_LARGE = "too_large"
UNSUPPORTED = "unsupported"
# NODE_ERROR (#122): the node answered an HTTP 5xx (not the gate's 529 busy answer, which keeps its retry) before any
# byte reached the client, on the opening turn of a conversation a COST-profile rule bound here (node_error_reroutes).
# The request may leave the machine, so the server routes it elsewhere as it does for an unavailable node.
NODE_ERROR = "node_error"
REROUTE = (TOO_LARGE, UNSUPPORTED, NODE_ERROR)
# The route key (routing._stamp_sensitivity) saying every sensitivity detector cleared the request, so NODE_ERROR may hand
# it to a cloud lane. Set True only by routing.choose, from the request itself (routing.request_sensitivity), never
# inferred from the bind reason's name; absent or anything but True: not cleared, never re-routed that way (fail closed).
CLOUD_REROUTE_OK = "cloud_reroute_ok"


def node_error_reroutes(reroute: bool, auto_routed: bool, bind_reason: Any, cloud_ok: Any = False) -> bool:
    """Whether a node's pre-byte 5xx hands the turn back for re-routing (NODE_ERROR) instead of answering it: only an
    opening turn the server may re-route (`reroute`), moved here automatically, that BOTH
      - every sensitivity detector cleared (`cloud_ok` is exactly True: the route's routing.CLOUD_REROUTE_OK, decided
        from the request itself by routing.request_sensitivity; absent, False or anything else is not cleared), and
      - a rule whose effect-boundary profile is COST bound (auto_route, index, prefer: local because it is cheaper).
    Sensitivity is never inferred from the bind reason's name alone (#122 round 2: a keyword-sensitive request carrying
    `prefer` was bound `prefer`). A sensitive request, a SENSITIVE-profile bind (the sensitive flag, a keyword, a cloud
    refusal, or an unknown reason: effect_boundary.profile_for fails closed) or any doubt never leaves the machine this
    way (#109): its error is answered as before. A pin is the person's choice and is never moved."""
    return bool(reroute and auto_routed and cloud_ok is True
                and effect_boundary.profile_for(bind_reason) == effect_boundary.COST)
GATE_REPORT_TTL_S = 10.0
BUSY_RETRY_AFTER_S = 5                     # when a 529 from the gate carries no usable Retry-After
_gate_reports: dict[str, tuple[float, dict[str, Any]]] = {}
# node id -> the backend its gate last reported (local_backend.BACKENDS), kept past GATE_REPORT_TTL_S: a gate serves one
# backend for its whole life, so the last word stays true until the next report says otherwise. Read by the Office
# view only (node_backend), never by routing or admission.
_node_backends: dict[str, str] = {}
NODE_BACKENDS = ("ollama", "vllm-mlx", "strata")    # local_backend.BACKENDS (a test keeps the two equal)


def _note_gate(node: dict[str, Any], report: Any) -> None:
    """Keep the gate's capacity report for the node when it has the expected shape (ints and short words only)."""
    if not isinstance(report, dict):
        return
    limit, inflight = report.get("limit"), report.get("inflight")
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        return
    if isinstance(inflight, bool) or not isinstance(inflight, int) or inflight < 0:
        return
    words = {k: report.get(k) for k in ("backend", "owner", "pressure", "reason")}
    words = {k: v for k, v in words.items() if isinstance(v, str) and 0 < len(v) <= 120 and v.isprintable()}
    # The byte budget (a governed gate): reserved/free bytes and the token room, each a non-negative integer or dropped.
    room = {k: report.get(k) for k in ("reserved_bytes", "free_bytes", "fit_tokens", "free_tokens")}
    room = {k: v for k, v in room.items() if isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 2 ** 53}
    with _inflight_lock:
        _gate_reports[node["node"]] = (time.monotonic(), {"limit": limit, "inflight": inflight, **words, **room})
        if words.get("backend") in NODE_BACKENDS:
            _node_backends[node["node"]] = words["backend"]


def node_backend(node_id: str | None) -> str | None:
    """The backend (`ollama` | `vllm-mlx`) node `node_id`'s gate last reported, or None when it never said."""
    with _inflight_lock:
        return _node_backends.get(node_id) if node_id else None


def gate_report(node: dict[str, Any]) -> dict[str, Any] | None:
    """The node gate's latest capacity report, when fresher than GATE_REPORT_TTL_S."""
    with _inflight_lock:
        got = _gate_reports.get(node["node"])
    if got is None or time.monotonic() - got[0] > GATE_REPORT_TTL_S:
        return None
    return dict(got[1])


def gate_busy(node: dict[str, Any]) -> str | None:
    """Why the node's gate is full ("2 of 2 running at the gate: owner active"), or None: no fresh report, no limit
    (no governor), or a slot free. Routing reads it after its probe, so the report is seconds old at most."""
    r = gate_report(node)
    if not r or r.get("limit") is None or r["inflight"] < r["limit"]:
        return None
    return f"{r['inflight']} of {r['limit']} running at the gate: {r.get('reason') or 'governor'}"


def _busy_why(node: dict[str, Any]) -> str:
    """Why the gate just refused a turn as busy: the count (gate_busy), else the gate's own reason (its memory budget:
    "memory budget: 5.7 GiB free, request needs 9.6 GiB"), else "gate full"."""
    return gate_busy(node) or (gate_report(node) or {}).get("reason") or "gate full"


# Characters per token for the routing estimate below: prose and code run ~3.5-4.3 bytes per token on Qwen's tokenizer.
# An ESTIMATE for skipping a node that is plainly full, not the gate's admission: the gate admits on the backend's
# count (plus the bytes it leaves out) or a hard byte bound (local_governor.input_tokens), so a turn this estimate
# lets through may still be refused there, and that refusal is handled (busy: 529 / routed elsewhere; too large:
# rerouted or a terminal 413).
ESTIMATE_CHARS_PER_TOKEN = 3.5


def request_tokens(body: dict[str, Any], model: dict[str, Any]) -> int:
    """The context a turn will hold on the node, ESTIMATED (body characters / ESTIMATE_CHARS_PER_TOKEN + max_tokens,
    the backend default when absent; local_governor.request_tokens), capped at the model's context_length."""
    cfg = {**local_governor.DEFAULTS, "context_tokens": int(model.get("context_length") or DEFAULT_CONTEXT)}
    size = len(json.dumps(body))
    vision = model.get("vision")
    n, chars = image_data(body) if vision else (0, 0)
    estimate = -(-max(0, size - chars) // ESTIMATE_CHARS_PER_TOKEN) + n * (vision or {}).get("image_tokens", 0)
    return local_governor.request_tokens(cfg, int(estimate), body.get("max_tokens"))


def gate_fit(node: dict[str, Any], tokens: int) -> tuple[str, str] | None:
    """Whether a turn holding `tokens` of context fits the node's memory by its gate's latest report: None (fits, or
    no fresh report / no byte budget), ("too_large", why) when it could not fit even alone, or ("busy", why) when it
    does not fit beside what runs now. Routing reads it after its probe; either way the turn is routed elsewhere."""
    r = gate_report(node)
    if not r:
        return None
    fit, free = r.get("fit_tokens"), r.get("free_tokens")
    if fit is not None and tokens > fit:
        return "too_large", (f"request ≈{tokens // 1000}k tokens (input + max_tokens) is more than its memory budget "
                             f"holds ({fit // 1000}k at most)")
    if free is not None and tokens > free and (r.get("limit") is None or r["inflight"] < r["limit"]):
        return "busy", (f"memory: ≈{free // 1000}k tokens free beside {r['inflight']} running, request ≈"
                        f"{tokens // 1000}k")
    return None


def _gate_answer(raw: bytes | None, prefix: str) -> dict[str, Any] | None:
    """The gate's own refusal (an error whose message starts with `prefix`), parsed, or None."""
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return data if isinstance(message, str) and message.startswith(prefix) else None


def _gate_busy_answer(raw: bytes | None) -> dict[str, Any] | None:
    """The gate's over-limit answer (a 529 whose message starts with GATE_BUSY), parsed, or None."""
    return _gate_answer(raw, GATE_BUSY)


def _gate_too_large_answer(raw: bytes | None) -> dict[str, Any] | None:
    """The gate's never-fits answer (a 413 whose message starts with GATE_TOO_LARGE), parsed, or None."""
    return _gate_answer(raw, GATE_TOO_LARGE)


def _gate_unsupported_answer(raw: bytes | None) -> dict[str, Any] | None:
    """The gate's text-only refusal (a 400 whose message starts with GATE_UNSUPPORTED), parsed, or None."""
    return _gate_answer(raw, GATE_UNSUPPORTED)


def _retry_after(resp) -> int:
    try:
        v = int(resp.getheader("retry-after") or "")
    except ValueError:
        return BUSY_RETRY_AFTER_S
    return v if 0 < v <= 300 else BUSY_RETRY_AFTER_S


# Busy (index_route). Reason: Ollama runs one request per loaded model at a time unless OLLAMA_NUM_PARALLEL says
# otherwise (a 27B at long context on the 48 GB Pro runs one), so a second turn queues behind the first for minutes
# while a cloud lane would answer now. Counted per node in this process: every relayed turn, pinned or routed.
MAX_INFLIGHT_DEFAULT = 1
_inflight: dict[str, int] = {}
_inflight_lock = threading.Lock()


def inflight(node: dict[str, Any]) -> int:
    """How many turns this process is relaying to the node right now."""
    with _inflight_lock:
        return _inflight.get(node["node"], 0)


def busy(node: dict[str, Any]) -> bool:
    """The node already relays its max_inflight turns: index_route does not add one more."""
    return inflight(node) >= int(node.get("max_inflight") or MAX_INFLIGHT_DEFAULT)


def client_asked_thinking(body: dict[str, Any]) -> bool:
    """The client asked for extended thinking: a `thinking` object whose type is anything but "disabled"."""
    t = body.get("thinking")
    return isinstance(t, dict) and t.get("type") != "disabled"


def _node_body(body: dict[str, Any], model: dict[str, Any], automatic: bool = False) -> dict[str, Any]:
    """The request as the node gets it: `model` rewritten to the node's tag and, under off-unless-asked, thinking
    turned off when the client did not ask for it (a missing field, or one of another shape). An index-routed think
    variant (`variant_thinking` "on") the client did not ask to think is sent thinking enabled with think_budget, or
    disabled when this turn's max_tokens leaves no room for it; a client's own `thinking` passes through, except on a
    sensitive route that found no variant for it (routing.choose_variant: thinking asked with max_tokens below
    THINK_MIN_MAX_TOKENS), whose model carries `thinking_forced_off` and is sent thinking disabled. On every turn, pins
    included, `output_config.effort` is held to the model's `efforts` (node_effort; dropped when none is declared,
    #122)."""
    out = dict(body)
    out["model"] = model["id"]
    _with_effort(out, model.get("efforts"))
    if model.get("thinking_forced_off"):
        out["thinking"] = {"type": "disabled"}
        return out
    if model.get("thinking") == "low-unless-asked" and not model.get("variant_thinking"):
        # An automatic turn's thinking and effort were meant for a cloud model: low, unless thinking is disabled.
        # A pin keeps the client's thinking and supported effort, and gets low only when it named neither.
        if automatic and client_asked_thinking(body):
            out.pop("thinking")                  # Ollama reads "enabled" as high whatever the effort
        if automatic and "thinking" not in out:
            oc = out.get("output_config")
            out["output_config"] = {**(oc if isinstance(oc, dict) else {}), "effort": "low"}
        elif "thinking" not in body:
            oc = out.get("output_config")
            oc = dict(oc) if isinstance(oc, dict) else {}
            oc.setdefault("effort", "low")
            out["output_config"] = oc
        return out
    if client_asked_thinking(body):
        return out
    if model.get("variant_thinking") == "on":
        budget = think_budget(body.get("max_tokens"))
        out["thinking"] = {"type": "enabled", "budget_tokens": budget} if budget else {"type": "disabled"}
    elif model.get("variant_thinking") == "off" or model.get("thinking", THINKING_DEFAULT) == "off-unless-asked":
        out["thinking"] = {"type": "disabled"}
    return out


def _answered(blocks: list) -> bool:
    """The reply holds an answer: a non-blank text block or a tool_use (a thinking block alone is not one)."""
    return any(isinstance(b, dict) and (b.get("type") == "tool_use" or
                                        b.get("type") == "text" and str(b.get("text") or "").strip())
               for b in blocks)


def thinking_starved(node: dict[str, Any], model: dict[str, Any], max_tokens: Any) -> str:
    """The client's message when an auto-routed turn spent its whole max_tokens without writing an answer (#108)."""
    return (f"cortados: this request was auto-routed by S1 to {model['id']} on {node['node']}, which used the whole "
            f"max_tokens ({max_tokens}) without writing an answer (thinking only); retry with a larger max_tokens, or "
            f"send x-cortados-exclude-model: {pin_id(model)} to keep S1's route")


def pin_id(model: dict[str, Any]) -> str:
    """The name a client pins: the alias when there is one, else the Ollama tag."""
    return model["alias"] or model["id"]


def pins(path: str | None = None) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """(node, model) for every local pin, in config order."""
    return [(n, m) for n in nodes(path) for m in n["models"]]


def find(name: str | None, path: str | None = None) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """The (node, model) a `sub/` name pins, by alias or tag (case-insensitive), or None when it is not local."""
    key = (name or "").strip().casefold()
    if not key:
        return None
    for n, m in pins(path):
        if key in (m["id"].casefold(), (m["alias"] or "").casefold()):
            return n, m
    return None


def normal_tag(name: str) -> str:
    """An Ollama model name with its tag made explicit: Ollama treats `name` and `name:latest` as the same model, and
    `ollama list` / GET /api/tags always print the tag. Only the part after the last `/` is looked at, so a registry
    host's port (`host:5000/model`) is not mistaken for a tag."""
    n = (name or "").strip()
    return n if not n or ":" in n.rsplit("/", 1)[-1] else n + ":latest"


def lists(tags: set[str], model_id: str) -> bool:
    """Whether a node's /api/tags names (probe) include `model_id`, with `name` and `name:latest` the same model: the
    ONE place the provider decides a node offers a model (a config id without its tag used to be refused with "does not
    list", a 503, while Ollama would have served it)."""
    want = normal_tag(model_id)
    return bool(want) and any(normal_tag(t) == want for t in tags)


def _connection(base_url: str, timeout: float) -> http.client.HTTPConnection:
    u = urllib.parse.urlparse(base_url)
    cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    return cls(u.hostname, u.port, timeout=timeout)


def _prefix(base_url: str) -> str:
    return urllib.parse.urlparse(base_url).path.rstrip("/")


PRO_LOCAL_REFUSALS = {"local gate: local switch off", "local gate: local disabled: on battery",
                      "local gate: local disabled: unknown power source",
                      "local gate: local disabled: power check failed",
                      # the PC node's serving policy (node_policy.REFUSALS; a test keeps the two in step, #145)
                      "local gate: local disabled: owner active", "local gate: local disabled: owner activity unknown",
                      "local gate: local disabled: full-screen app running",
                      "local gate: local disabled: GPU busy with another program",
                      "local gate: local disabled: GPU state unknown", "local gate: local disabled: memory load high",
                      "local gate: local disabled: memory state unknown",
                      "local gate: local disabled: switch unreadable"}

GATE_REFUSED = ("local gate on node {node} refused the provider token (401): the provider's token file does not "
                "match the gate's")


def _policy_refusal(raw: bytes | None) -> str | None:
    """The gate's fixed policy reason (PRO_LOCAL_REFUSALS) in a 503 body, or None. Only those fixed strings are ever
    repeated to a client, never arbitrary upstream text (the same rule as probe)."""
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        return None
    error = data.get("error") if isinstance(data, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    return message if isinstance(message, str) and message in PRO_LOCAL_REFUSALS else None


def _auth(node: dict[str, Any]) -> dict[str, str]:
    """The gate's credential (local_gate.py), when the node is behind one. Never logged."""
    return {"authorization": f"Bearer {node['token']}"} if node.get("token") else {}


def probe(node: dict[str, Any]) -> set[str]:
    """The tags the node lists (GET /api/tags) within its probe timeout. LocalUnavailable when it does not answer."""
    conn = _connection(node["base_url"], node["probe_timeout_s"])
    try:
        conn.request("GET", _prefix(node["base_url"]) + "/api/tags", headers=_auth(node))
        resp = conn.getresponse()
        # Error bodies are deliberately capped at 64 KiB, but a valid Ollama
        # catalog can contain many models and gets its own larger documented cap.
        raw = _catalog_read(resp) if resp.status == 200 else _bounded_read(resp)
        if raw is None:
            raise ValueError("truncated or stalled probe response")
        if resp.status == 503:
            # Preserve only our fixed policy reasons, not arbitrary upstream text.
            data = json.loads(raw)
            error = data.get("error") if isinstance(data, dict) else None
            message = error.get("message") if isinstance(error, dict) else None
            if isinstance(message, str) and message in PRO_LOCAL_REFUSALS:
                raise LocalUnavailable(f"node {node['node']}: {message}")
        if resp.status == 401:
            raise LocalUnavailable(GATE_REFUSED.format(node=node["node"]))
        if resp.status != 200:
            raise LocalUnavailable(f"node {node['node']} answered /api/tags with HTTP {resp.status}")
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("/api/tags answered JSON that is not an object")
        _note_gate(node, data.get(GATE_KEY))
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise LocalUnavailable(f"node {node['node']} did not answer /api/tags within {node['probe_timeout_s']:g}s "
                               f"(asleep, offline or busy?): {type(exc).__name__}: {exc}") from exc
    finally:
        conn.close()
    return {str(m.get("name") or m.get("model") or "") for m in (data.get("models") or []) if isinstance(m, dict)}


ERROR_BODY_MAX = 65536      # an error body is a short JSON message; more is not read, so a stall cannot pin a thread
CATALOG_MAX = 4 * 1024 * 1024  # successful /api/tags JSON; bounded so a peer cannot pin memory with an unbounded catalog


def _read_capped(resp, cap: int) -> bytes | None:
    """At most cap bytes of a response, or None when it is truncated (IncompleteRead), stalls past
    the read timeout, or the connection drops. read(amt) returns a short read at EOF rather than raising, so the
    length the response declared is checked: fewer bytes than min(declared, cap) is a truncated body."""
    declared = resp.length                      # None for a chunked or close-delimited body
    want = cap if declared is None else min(declared, cap)
    try:
        data = resp.read(want)
    except (OSError, http.client.HTTPException):
        return None
    if declared is not None and len(data) < want:
        return None
    return data


def _bounded_read(resp) -> bytes | None:
    """Read an error response with the 64 KiB cap."""
    return _read_capped(resp, ERROR_BODY_MAX)


def _catalog_read(resp) -> bytes | None:
    """Read a successful /api/tags catalog with its separate 4 MiB cap."""
    return _read_capped(resp, CATALOG_MAX)


def _send_json(handler, code: int, data: dict[str, Any], headers: dict[str, str] | None = None) -> bool:
    """Write one JSON response. True when every byte was handed to the client's socket, False when the client's
    connection failed on the way (BrokenPipeError, ConnectionResetError, any OSError): a caller that recorded state
    before this write must treat False as an undelivered answer (#117 review round 7)."""
    raw = json.dumps(data).encode()
    try:
        handler.send_response(code)
        handler.send_header("content-type", "application/json")
        handler.send_header("content-length", str(len(raw)))
        for k, v in (headers or {}).items():
            handler.send_header(k, v)
        handler.end_headers()
        handler.wfile.write(raw)                         # unbuffered (socket sendall): a failed send raises here
    except OSError:
        return False
    return True


def _refused(handler, code: int, kind: str, reason: str) -> None:
    """Log and record a refusal this relay answers itself, through the server's one refusal helper
    (Handler._note_refusal: a fixed reason only, never the node's text; recorded only for an authenticated run). A
    handler without it (a unit test's stand-in) records nothing; the answer to the client is the same either way."""
    note = getattr(handler, "_note_refusal", None)
    if note is not None:
        note(code, kind, reason=reason)


def _send_busy(handler, retry_after: int, data: dict[str, Any]) -> None:
    """The client's answer when the node's gate is full: 529 overloaded_error (Anthropic's "busy, retry", the server's
    BUSY_STATUS) with Retry-After, which Claude Code and the Anthropic SDK honour."""
    raw = json.dumps(data).encode()
    try:
        handler.send_response(529)
        handler.send_header("content-type", "application/json")
        handler.send_header("retry-after", str(retry_after))
        handler.send_header("content-length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
    except OSError:
        pass


def _send_terminal(handler, code: int, data: dict[str, Any]) -> None:
    """A refusal no retry can change: `x-should-retry: false` tells Claude Code and the Anthropic SDK not to retry."""
    raw = json.dumps(data).encode()
    try:
        handler.send_response(code)
        handler.send_header("content-type", "application/json")
        handler.send_header("x-should-retry", "false")
        handler.send_header("content-length", str(len(raw)))
        handler.end_headers()
        handler.wfile.write(raw)
    except OSError:
        pass


def _error(kind: str, message: str) -> dict[str, Any]:
    return {"type": "error", "error": {"type": kind, "message": safe_error_text(message)}}


def _rename(event_line: bytes, name: str) -> bytes:
    """A `data:` line whose message_start names `name` as its model; any other line is returned byte-for-byte."""
    if b"message_start" not in event_line:
        return event_line
    try:
        ev = json.loads(event_line[5:].strip())
        if ev.get("type") == "message_start" and isinstance(ev.get("message"), dict):
            ev["message"]["model"] = name
            return b"data: " + json.dumps(ev).encode() + (b"\n" if event_line.endswith(b"\n") else b"")
    except ValueError:
        pass
    return event_line


def _fold(reply: list, ev: dict[str, Any]) -> None:
    """Rebuild the streamed answer's content blocks (text and tool_use ids are all a reply fingerprint reads)."""
    t = ev.get("type")
    if t == "content_block_start" and isinstance(ev.get("content_block"), dict):
        reply.append(dict(ev["content_block"]))
    elif t == "content_block_delta" and reply and isinstance(ev.get("delta"), dict):
        d = ev["delta"]
        if d.get("type") == "text_delta" and reply[-1].get("type") == "text":
            reply[-1]["text"] = reply[-1].get("text", "") + str(d.get("text", ""))


def auto_routed_unavailable(node: dict[str, Any], model: dict[str, Any], reason: str) -> str:
    """The client's message when the node of an S1 auto-routed (not pinned) conversation is unavailable mid-conversation.
    Reason: the person never pinned this model, so a "sub/<alias>" message would blame a choice they did not make. The
    conversation stays bound to the node (re-routing it mid-conversation is an owner decision not taken); a new
    conversation is routed again, and excluding the model keeps S1's lane even while the node is up."""
    return (f"cortados: this conversation was auto-routed by S1 to {model['id']} on {node['node']}; the node is "
            f"{reason}; start a new conversation (it is routed again) or send x-cortados-exclude-model: {pin_id(model)}")


def _judge_event(ev: dict[str, Any], call: "effect_boundary.StreamedCall | None",
                 fence: "effect_boundary.Boundary | None" = None):
    """One streamed event under the effect boundary `fence` (None: the strictest, effect_boundary.Boundary(None,
    None)). Returns a new StreamedCall when a tool-call block starts (and is
    not already blocked by its name), "closed" when the open call's block ended and its call is allowed, a
    (rule id, tool name) when the call is blocked, else None."""
    fence = fence or effect_boundary.Boundary(None, None)
    t = ev.get("type")
    if call is None:
        block = ev.get("content_block")
        if t == "content_block_start" and isinstance(block, dict) and \
                block.get("type") not in effect_boundary.PLAIN_BLOCKS:
            name = block.get("name")
            rule = fence.name_rule(name)
            if rule:
                return rule, name if isinstance(name, str) else "<unnamed>"
            return effect_boundary.StreamedCall(ev.get("index"), block)
        return None
    if t == "content_block_start":
        # A block started inside the open call (Anthropic and Ollama stream blocks one after another): it would be held
        # and released with the call unjudged, so the reply is blocked instead (fail closed).
        block = ev.get("content_block") if isinstance(ev.get("content_block"), dict) else {}
        return "interleaved-block", block.get("name") if isinstance(block.get("name"), str) else "<unnamed>"
    if ev.get("index") != call.index:
        return None
    if t == "content_block_delta" and isinstance(ev.get("delta"), dict) and \
            ev["delta"].get("type") == "input_json_delta":
        call.fragments.append(str(ev["delta"].get("partial_json") or ""))
    elif t == "content_block_stop":
        rule = fence.blocked_call(call.name, call.complete_input())
        return (rule, call.name) if rule else "closed"
    return None


def _blocked(handler, hit: tuple[str, str], *, stream_started: bool = False, profile: Any = None) -> str:
    """Answer a reply the effect boundary blocked (serve's "blocked" outcome): logged as rule and tool name only;
    a terminal 400 when nothing was written yet, else an `error` event ending the stream. `profile`: the turn's
    (effect_boundary.blocked_message words a local orchestrator's refusal as such)."""
    effect_boundary.log_blocked(*hit, where="local relay")
    _refused(handler, 400, "invalid_request_error", "the local model proposed an action with an outward effect")
    err = _error("invalid_request_error", effect_boundary.blocked_message(profile))
    if not stream_started:
        _send_json(handler, 400, err, headers={"x-should-retry": "false"})
        return "blocked"
    try:
        handler.wfile.write(b"event: error\ndata: " + json.dumps(err).encode() + b"\n\n")
        handler.wfile.flush()
    except OSError:
        pass
    return "blocked"


def serve(handler, body: dict[str, Any], node: dict[str, Any], model: dict[str, Any], *,
          echo_model: str, reply: list | None = None, auto_routed: bool = False,
          bind_reason: str | None = None, hook: bool = False, conversation: str | None = None,
          reroute: bool = False, commit: Callable[[list], None] | None = None, cloud_ok: bool = False,
          run_id: str | None = None) -> str:
    """_serve, counted in the node's in-flight turns (busy) until the turn is over for the node. The count is given back
    BEFORE the bytes that complete the answer reach the client (#182): after them, a client that opens its next
    conversation at once raced this thread and found the node busy with a turn already over (a local route pick
    refused, the index route taken elsewhere). Released once, here at the latest."""
    with _inflight_lock:
        _inflight[node["node"]] = _inflight.get(node["node"], 0) + 1
    released = False

    def release() -> None:
        nonlocal released
        if released:
            return
        released = True
        with _inflight_lock:
            left = _inflight.get(node["node"], 1) - 1
            if left > 0:
                _inflight[node["node"]] = left
            else:
                _inflight.pop(node["node"], None)
    try:
        return _serve(handler, body, node, model, echo_model=echo_model, reply=reply, auto_routed=auto_routed,
                      bind_reason=bind_reason, hook=hook, conversation=conversation, reroute=reroute,
                      commit=commit, cloud_ok=cloud_ok, release=release, run_id=run_id)
    finally:
        release()


def _serve(handler, body: dict[str, Any], node: dict[str, Any], model: dict[str, Any], *,
           echo_model: str, reply: list | None = None, auto_routed: bool = False,
           bind_reason: str | None = None, hook: bool = False, conversation: str | None = None,
           reroute: bool = False, commit: Callable[[list], None] | None = None, cloud_ok: bool = False,
           release: Callable[[], None], run_id: str | None = None) -> str:
    """Relay one turn to the node's /v1/messages and the answer back to the client. Returns the outcome: "completed"
    (a whole message or a parsed message_stop), "rejected" (the node answered an HTTP error, relayed as-is),
    "unreachable" (503 sent), or "incomplete" (the stream broke). The response names `echo_model` (what the client
    asked for), as every other lane does; content, tool_use blocks and stop reasons pass through untouched. `reply`,
    when given, receives the answer's content blocks (text and tool_use, rebuilt from the stream) so the server can
    fingerprint the reply and continue the conversation by its history, as for every other pin. `auto_routed`: the
    conversation was moved here by S1's auto-route (routing.auto_local), not pinned; an unavailable node (unreachable,
    dropping requests, refusing the token, or the gate's fixed policy refusal: battery, switch off) is then worded by
    auto_routed_unavailable instead of naming a `sub/` pin the person never made. `commit`, when given, is called with
    the whole reply once, BEFORE the bytes that complete the answer reach the client (the non-streaming body, or the
    SSE event carrying message_stop): the server records the conversation's history there, so a client that
    continues the instant it has the answer always finds it (#117 review round 5). It is called only on a turn that
    returns "completed" unless a later client write or flush fails (any OSError, never swallowed after a commit); the
    server then undoes it (the outcome is "incomplete"). The reply it receives is the one relayed: a blocked turn never
    commits, and tool-call ids are the provider-minted ones the client sees.
    An error body from the node is relayed with its message escaped and capped (safe_error_body); a successful
    answer's bytes are never altered beyond the model name and the boundary's minted tool-call ids.

    An auto-routed turn (every automatic move: auto_route, sensitive flag / prefer / keyword, a refusal bind, an index
    bind) also passes the effect boundary (effect_boundary.py) under the profile of `bind_reason` (the route's
    `bind_reason`: which automatic rule bound the conversation; unknown or missing: the strictest profile): the node is
    offered only the profile's tools, and a reply proposing a blocked tool call (a tool off the profile, an outward
    Bash command, a file write outside the project folder or onto a protected path) is never relayed. Outcome
    "blocked": a non-streaming turn is answered with a terminal 400 (`x-should-retry: false`,
    effect_boundary.BLOCKED_MESSAGE); a streaming turn holds every tool-call block until it is complete and judged (and
    holds message_start until the first content that may be shown), so a block found before anything was written is
    the same 400, and one found after text was written ends the stream with an `error` event (invalid_request_error,
    the same message): no tool_use, no message_delta, no message_stop. A pin is relayed untouched.

    The client-side hook (effect_boundary "client-side boundary hook"): `hook` says the client runs it (HOOK_HEADER;
    without it a sensitive turn is read-only). Every tool-call block the boundary lets through reaches the client with
    an id minted by the provider and recorded under `conversation` and its owning run `run_id` (Boundary.mark), never
    the node's own id: the client's hook asks about that id before the tool runs.

    The gate's never-fits refusal (GATE_TOO_LARGE: the turn needs more memory than the node's whole budget) is not
    retryable. With `reroute` (the opening turn of a conversation a rule moved here) nothing is sent and TOO_LARGE is
    returned, so the server opens the conversation on another route; otherwise the client gets a terminal 413
    (x-should-retry: false) saying so, never a 529 it would retry forever. The gate's text-only refusal
    (GATE_UNSUPPORTED: an image or document for a text-only model) is handled the same way: UNSUPPORTED with
    `reroute`, otherwise a terminal 400. Any other HTTP 5xx from the node (a chat-template error is a 500) returns
    NODE_ERROR unanswered when node_error_reroutes allows it (`reroute`, auto-routed, `cloud_ok`: every sensitivity
    detector cleared the request, and a COST-profile `bind_reason`), so
    the server routes the opening turn elsewhere; otherwise it is relayed as before. Only an answer whose status line
    came back before anything was written moves: a stream that breaks after its first byte stays "incomplete".

    `release` gives the node's in-flight count back (serve): called once the node has nothing more to do for this turn
    (it sent message_stop, or it answered or was given up on and is disconnected: `over`) and before the write that
    ends the answer, whatever that answer is (#182)."""
    reply = [] if reply is None else reply
    # Every automatic move, and every turn of a local route pick (the orchestrator profiles, E8): effect_boundary.fenced.
    fence = (effect_boundary.Boundary.for_turn(bind_reason, body, hook=hook, conversation=conversation,
                                              run_id=run_id)
             if effect_boundary.fenced(auto_routed, bind_reason) else None)
    boundary = fence is not None
    if fence:
        body, dropped = fence.tools_for_node(body)
        effect_boundary.log_dropped(dropped)
    data = json.dumps(_node_body(body, model, automatic=auto_routed)).encode()
    # Safety net (#108): an auto-routed turn the client did not ask to think on, which still ended on max_tokens with
    # no text or tool_use, is answered with an error naming the cause instead of a silent empty answer. Not retried:
    # thinking was already asked off (or the model is set to passthrough), so the same request would fail the same
    # way. A pinned model (the person's choice) and a client that asked for thinking get the reply as the node sent it.
    guard = auto_routed and (not client_asked_thinking(body) or bool(model.get("thinking_forced_off")))
    conn = _connection(node["base_url"], node["connect_timeout_s"])
    resp = None

    def over() -> None:
        """The relay reads nothing more of this turn: disconnect from the node, then give its count back. In that
        order, because a node the relay gave up on (a stall, a blocked call) runs the turn until its client is gone.
        The response is closed too: http.client hands it the socket of a `connection: close` answer, which conn.close()
        then leaves open."""
        if resp is not None:
            resp.close()
        conn.close()
        release()

    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException) as exc:
            over()
            _refused(handler, 503, "overloaded_error", "the local node is unreachable")
            _send_json(handler, 503, _error("overloaded_error", auto_routed_unavailable(
                       node, model, f"unreachable ({type(exc).__name__}: {exc}); it may be asleep or busy")
                       if auto_routed else
                       f"cortados: local node {node['node']} unreachable for sub/{pin_id(model)} "
                       f"({type(exc).__name__}: {exc}); it may be asleep or busy. No other model was tried."))
            return "unreachable"
        try:
            conn.sock.settimeout(node["read_timeout_s"])        # connect bounded short, each read bounded long
            conn.request("POST", _prefix(node["base_url"]) + "/v1/messages", body=data,
                         headers={"content-type": "application/json", "anthropic-version": "2023-06-01",
                                  **_auth(node)})
            resp = conn.getresponse()
        except (OSError, http.client.HTTPException) as exc:
            over()
            # Connected, so the node is awake: it (or its gate) refused or dropped the request.
            _refused(handler, 503, "overloaded_error", "the local node refused or dropped the request")
            _send_json(handler, 503, _error("overloaded_error", auto_routed_unavailable(
                       node, model, f"refusing or dropping requests ({type(exc).__name__}: {exc})")
                       if auto_routed else
                       f"cortados: local node {node['node']} accepted the connection for sub/{pin_id(model)}, then "
                       f"refused or dropped the request ({type(exc).__name__}: {exc}). No other model was tried."))
            return "unreachable"
        if resp.status == 401:                                   # the gate's refusal is the provider's problem,
            _bounded_read(resp)                                  # not the client's: a 503 that says so
            over()
            _refused(handler, 503, "overloaded_error", "the local gate refused the provider's token")
            _send_json(handler, 503, _error("overloaded_error", auto_routed_unavailable(
                       node, model, "refusing the provider's token (401: the provider's token file does not match the "
                       "gate's)") if auto_routed else
                       "cortados: " + GATE_REFUSED.format(node=node["node"]) + "; no other model was tried"))
            return "unreachable"
        if resp.status != 200:
            raw = _bounded_read(resp)
            over()
            busy_answer = _gate_busy_answer(raw) if resp.status == 529 else None
            if busy_answer is not None:                          # the gate's admission limit: retryable, nothing ran
                _note_gate(node, busy_answer.get(GATE_KEY))
                why = _busy_why(node)
                _refused(handler, 529, "overloaded_error", "the local node is busy (gate admission limit)")
                _send_busy(handler, _retry_after(resp), _error("overloaded_error",
                           f"cortados: this conversation was auto-routed by S1 to {model['id']} on {node['node']}; the "
                           f"node is busy ({why}); retry shortly (a new conversation is routed elsewhere while it is "
                           f"busy), or send x-cortados-exclude-model: {pin_id(model)}" if auto_routed else
                           f"cortados: local node {node['node']} is busy for sub/{pin_id(model)} ({why}); retry "
                           "shortly. No other model was tried."))
                return "rejected"
            if 500 <= resp.status < 600 and node_error_reroutes(reroute, auto_routed, bind_reason, cloud_ok):
                # Nothing was written to the client yet: the server opens the conversation on another route (#122). The
                # node's text is not logged (it may quote the request); the status is.
                return NODE_ERROR
            big = _gate_too_large_answer(raw) if resp.status == 413 else None
            if big is not None:                                  # never fits this node: retrying cannot help
                _note_gate(node, big.get(GATE_KEY))
                if reroute:
                    return TOO_LARGE                             # the server routes the conversation elsewhere
                _refused(handler, 413, "request_too_large", "the request is too large for the local node's memory")
                fit = (gate_report(node) or {}).get("fit_tokens")
                room = f" (at most ≈{fit // 1000}k tokens of input + max_tokens fit there)" if fit is not None else ""
                _send_terminal(handler, 413, _error("request_too_large",
                               f"cortados: this conversation was auto-routed by S1 to {model['id']} on {node['node']}, "
                               f"and this turn is too large for the node's memory budget{room}; start a new "
                               "conversation (it is routed again), compact this one, or send x-cortados-exclude-model: "
                               f"{pin_id(model)}" if auto_routed else
                               f"cortados: local node {node['node']} cannot hold this request for sub/{pin_id(model)}: "
                               f"too large for its memory budget{room}. Compact the conversation, lower max_tokens or "
                               "pin a cloud model. No other model was tried."))
                return "rejected"
            if resp.status == 400 and _gate_unsupported_answer(raw) is not None:
                # The node's model is text-only and the turn carries an image or document: retrying cannot help.
                if reroute:
                    return UNSUPPORTED                           # the server routes the conversation elsewhere
                _refused(handler, 400, "invalid_request_error", "the local node's model cannot read this content")
                _send_terminal(handler, 400, _error("invalid_request_error",
                               f"cortados: this conversation was auto-routed by S1 to {model['id']} on {node['node']}, "
                               "a text-only model, and this turn carries an image or document it cannot read; start a "
                               f"new conversation (it is routed again) or send x-cortados-exclude-model: {pin_id(model)}"
                               if auto_routed else
                               f"cortados: local node {node['node']} serves a text-only model for sub/{pin_id(model)} "
                               "and this turn carries an image or document it cannot read. Pin a model that reads "
                               "images, or send text only. No other model was tried."))
                return "rejected"
            policy = _policy_refusal(raw) if auto_routed and resp.status == 503 else None
            if policy:                                           # the gate's fixed reason: battery, switch off, ...
                _refused(handler, 503, "overloaded_error", "the local gate refused local models")
                _send_json(handler, 503, _error("overloaded_error", auto_routed_unavailable(
                           node, model, f"refusing local models ({policy})")))
                return "rejected"
            if raw is None:                                      # truncated or stalled error body: say so, bounded
                _refused(handler, 502, "api_error", "the local node's error body was truncated or stalled")
                _send_json(handler, 502, _error("api_error", f"cortados: local node {node['node']} answered HTTP "
                                                f"{resp.status} and its error body was truncated or stalled"))
                return "incomplete"
            # A JSON error object is relayed with its message escaped and capped, every other field kept as sent;
            # anything else becomes a cortados error quoting its start (through _error, so escaped as well).
            safe = safe_error_body(raw)
            raw = safe if safe is not None else json.dumps(_error(
                "api_error", f"cortados: local node {node['node']} answered HTTP {resp.status}: "
                f"{raw[:300].decode('utf-8', 'replace')}")).encode()
            code = resp.status if 400 <= resp.status < 600 else 502
            _refused(handler, code, "api_error", "the local node answered an HTTP error")
            try:
                handler.send_response(code)
                handler.send_header("content-type", "application/json")
                handler.send_header("content-length", str(len(raw)))
                handler.end_headers()
                handler.wfile.write(raw)
            except OSError:
                pass
            return "rejected"
        if not body.get("stream"):
            try:
                try:
                    raw = resp.read()
                finally:
                    over()
                msg = json.loads(raw)
            except (OSError, http.client.HTTPException, ValueError) as exc:
                # A read timeout lands here too (the node stalled past read_timeout_s on a non-streaming answer).
                _refused(handler, 502, "api_error", "the local node's answer was unreadable or timed out")
                _send_json(handler, 502, _error("api_error", f"cortados: local node {node['node']} sent an "
                                                f"unreadable response ({type(exc).__name__})"))
                return "incomplete"
            if (guard and isinstance(msg, dict) and msg.get("type") == "message"
                    and msg.get("stop_reason") == "max_tokens" and not _answered(msg.get("content") or [])):
                _refused(handler, 502, "api_error", "the local model used the whole max_tokens without an answer")
                _send_json(handler, 502, _error("api_error", thinking_starved(node, model, body.get("max_tokens"))))
                return "incomplete"
            hit = fence.blocked_reply(msg.get("content")) if fence and isinstance(msg, dict) else None
            if hit:
                return _blocked(handler, hit, profile=fence.profile)
            if fence and isinstance(msg, dict):
                fence.mark_blocks(msg.get("content"))
            if isinstance(msg, dict) and msg.get("type") == "message":
                msg["model"] = echo_model
            if isinstance(msg, dict) and isinstance(msg.get("content"), list):
                reply.extend(b for b in msg["content"] if isinstance(b, dict))
            complete = isinstance(msg, dict) and msg.get("type") == "message"
            if complete and commit is not None:
                commit(reply)                                    # recorded before the client can continue from it
            if not _send_json(handler, 200, msg):
                return "incomplete"                              # the client left: the server undoes the commit
            return "completed" if complete else "incomplete"
        started = committed = done = starved = False

        def write(chunks: list) -> bool:
            """Send the stream's headers (once) and `chunks`; False when the client has left. Chunks written once
            message_stop was seen (`done`) are the ones that complete the answer: `commit` runs first (#117)."""
            nonlocal started, committed
            if done:
                release()                                # before message_stop's event reaches the client (#182)
            if chunks and done and not committed and commit is not None:
                commit(reply)                            # before message_stop's event reaches the client
                committed = True
            try:
                if not started:
                    handler.send_response(200)
                    handler.send_header("content-type", "text/event-stream")
                    handler.send_header("cache-control", "no-cache")
                    handler.send_header("connection", "close")
                    handler.end_headers()
                    handler.close_connection = True
                    started = True
                if chunks:
                    handler.wfile.write(b"".join(chunks))
                    handler.wfile.flush()
            except OSError:
                return False
            return True

        if not boundary and not write([]):              # a pin streams as before: headers first
            return "incomplete"
        pending: list = []                               # one SSE event's lines, written when its blank line arrives
        # The effect boundary (auto-routed turns only): `held` keeps events back while a tool-call block is open
        # (`call`) and, before anything was written, while only message_start / ping have arrived.
        held: list = []
        call: effect_boundary.StreamedCall | None = None
        call_closed = False
        blocked: tuple[str, str] | None = None
        ev_type = None
        try:
            while True:
                line = resp.readline()
                if not line:
                    break
                if line.startswith(b"data:"):
                    line = _rename(line, echo_model)
                    try:
                        ev = json.loads(line[5:].strip())
                    except ValueError:
                        ev = None
                    if isinstance(ev, dict):
                        if (guard and ev.get("type") == "message_delta" and isinstance(ev.get("delta"), dict)
                                and ev["delta"].get("stop_reason") == "max_tokens" and not _answered(reply)):
                            starved = True                   # this event and the rest are replaced by an error
                            break
                        if boundary:
                            blocked = _judge_event(ev, call, fence)
                            if isinstance(blocked, effect_boundary.StreamedCall):
                                call, blocked = blocked, None
                                # the call reaches the client under a minted, recorded id (the client hook's key),
                                # folded into the reply too: the client sends that id back with its tool result
                                ev["content_block"]["id"] = fence.mark(call.name)
                                line = b"data: " + json.dumps(ev).encode() + b"\n"
                            elif blocked == "closed":
                                call_closed, blocked = True, None
                        _fold(reply, ev)
                        done = done or ev.get("type") == "message_stop"
                        ev_type = ev.get("type")
                        if blocked:
                            break                            # nothing of this event or after it is written
                pending.append(line)
                if line in (b"\n", b"\r\n"):
                    if not boundary:
                        if not write(pending):
                            return "incomplete"              # the client left
                    else:
                        held.extend(pending)
                        if call is not None and call_closed:
                            call, call_closed = None, False  # judged and allowed: release it with what it held
                        if call is None and (started or ev_type not in ("message_start", "ping")):
                            if not write(held):
                                return "incomplete"
                            held = []
                    pending = []
            if pending and not starved and not blocked:
                if not boundary:
                    if not write(pending):
                        return "incomplete"
                else:
                    held.extend(pending)
        except (OSError, http.client.HTTPException):
            pass                                                 # the node stalled past read_timeout_s or dropped
        over()                                                   # nothing more is read; the writes below end the answer
        if blocked:
            return _blocked(handler, blocked, stream_started=started, profile=getattr(fence, "profile", None))
        if boundary:
            if call is not None:                                 # a tool-call block the node never closed: not sent
                done = False
            elif held and not write(held):
                return "incomplete"
        if starved:
            _refused(handler, 502, "api_error", "the local model used the whole max_tokens without an answer")
            ev = _error("api_error", thinking_starved(node, model, body.get("max_tokens")))
            write([b"event: error\ndata: " + json.dumps(ev).encode() + b"\n\n"])
            return "incomplete"
        if not done:                                             # say so in the stream, not by a silent truncation
            _refused(handler, 502, "api_error", "the local node stopped mid-answer (stalled or dropped)")
            ev = _error("api_error", f"cortados: local node {node['node']} stopped mid-answer (stalled past "
                        f"{node['read_timeout_s']:g}s or dropped the connection)")
            write([b"event: error\ndata: " + json.dumps(ev).encode() + b"\n\n"])
        if not write([]):                                        # every write() flushes: a failed one is reported
            return "incomplete"                                  # the end of the answer never reached the client
        return "completed" if done else "incomplete"
    finally:
        over()
