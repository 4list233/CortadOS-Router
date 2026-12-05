"""Model choice for a provider conversation: S1 scores the request once, the router's execution policy picks the route.

Owner of two rules:
  SERVED_PROVIDERS  which routes this endpoint can serve. Choosing among them stays with execution_routing.select,
                    the router's one execution policy (S1 → band → cheapest capable route with live capacity), so the
                    endpoint is a host of the router, not a second router.
  no Claude when degraded  core.resolve's hard rule that a degraded scorer never defaults to Claude. Execution mode
                    skips the table's non-Claude fallback routes, so this host enforces the rule itself: while S1 is
                    down a Claude route is not offered; the conversation runs on a Codex lane, and when no Codex
                    lane survives (binary missing, capacity spent) the request is refused.
  local pins        `sub/<local model or alias>` names a model a local Ollama node offers (local_lane.py). Local lanes
                    are never in SERVED_PROVIDERS: S1 and core.resolve never see one.
  local admission   local_admission is THE one gate every automatic move to a local lane passes (auto_local,
                    index_local, sensitive_local, refusal_route, the continuation re-check server.py runs on every later turn of a
                    conversation an automatic rule bound to a local lane): S1 not degraded, a band, `outward` exactly
                    False and `blast_radius` exactly the int 0 or 1. A missing or garbled answer is not admitted.
                    What an admitted turn's local model then proposes is effect_boundary.py's (tool allowlist and
                    outward-call inspection on every automatic-local relay, local_lane.serve / complete).
  local auto-route  after S1 has chosen a route (not degraded), auto_local may hand the conversation to a node's
                    auto_route model instead, only when local_admission admits it, S1's band is one the node's config
                    lists, the node answers its probe (on the Pro: AC power + manual switch + gate up) and lists the
                    model, the request fits the model's context, the client did not exclude it, and the request is on
                    /v1/messages. Otherwise S1's
                    route stands unchanged: a local node is an extra, never a fallback (#75). Kept for configs that
                    set it; the index route below supersedes it.
  local index route a node model with a published proxy index (model-scores.generated.json → local_models, from
                    tables/local-models.json) takes the conversation wherever its index for S1's use case clears S1's
                    required index, like a cloud model (index_local). A local lane spends no quota, so where it
                    qualifies and its node is available and not busy it wins over S1's cloud choice. Only what
                    local_admission admits (no outward effect, blast_radius 0 or 1, not degraded, a band), never R3/R4;
                    an index-bound conversation is an automatic bind, so every continuation is re-checked too.
  sensitive         after S1 has chosen a route, sensitive_local may move a request marked sensitive (the
                    x-cortados-local header, the node's keyword list; a planned S1 signal plugs in at S1_SENSITIVE_ANSWER)
                    to the node's `sensitive.model` in ANY band, but only when S1 says it has no effect outside this
                    machine (local_admission) and the local guards pass. refusal_route does the same for an opening
                    turn a cloud model refused (server.py).
                    core.resolve's outward floor is untouched: an outward request never reaches a local model.
  sub/ pin          a client that names `sub/<model>` (any model the tables serve on claude-cli or codex-cli) chose the
                    model itself: S1 and the band are skipped, but the served-model, account, capacity, fit and
                    route-log rules still apply (choose_pinned). pinnable_models is the list GET /v1/models offers.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
import re
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
import shutil
import logging
import time
import uuid
from typing import Any, Callable

from cortados_router import execution_routing
from cortados_router.provider import anthropic_wire as wire
from cortados_router.provider import effect_boundary
from cortados_router.provider import floor
from cortados_router.provider import local_lane
from cortados_router.provider import sensitive_notice
from cortados_router.provider import vendor_lanes_config

logger = logging.getLogger("cortados.provider.routing")

# The Claude CLI (P1, bridge.py) and the Codex CLI (P2, codex_bridge.py). Local models need the 2026-09-28 "no local
# routes" ruling lifted and local entries in the generated model scores. `openai-codex` is deliberately absent: it is
# the Hermes native-API provider this endpoint cannot run; its rows are served as their `codex-cli` twin instead.
SERVED_PROVIDERS = ("claude-cli", "codex-cli")
CLAUDE_PROVIDERS = ("claude-cli",)
# The tables carry no codex-cli rows: core.resolve clones each openai-codex candidate into a codex-cli one under
# execution, but only after the allowed_routes filter, so the allowlist itself must name the clone.
CLONED_PROVIDERS = {"openai-codex": "codex-cli"}
# Coding clients are interactive sessions: the router's face floor (selection.interactive_min_general_index) applies.
PLATFORM = "cli"
# The x-cortados-workload request header (both wires, #132): a client's own hint that a call is batch work. `batch`
# applies the routing table's `workloads.batch` row (band capped at R1, treated as background: fallback band R1), under
# core.resolve's hard rules (an outward request keeps its R3 floor; a degraded scorer still never defaults to Claude).
# It lowers priority without pinning a model. Any other value is ignored with a log line (workload_hint).
WORKLOAD_HEADER = "x-cortados-workload"
WORKLOAD_MODES = ("batch",)
# The band window (both wires): the band S1 picks is clamped into [min, max] (core.resolve band_window), under the hard
# rules (an outward request keeps R3 over the max; a degraded scorer still never defaults to Claude; the sensitive and
# local rules run after it, unchanged). Written `R2` (exactly R2) or `R1-R2`; `any` is no window. Two ways in:
#   - the x-cortados-band header, for any client whose every request should be windowed;
#   - a model name `cortados@<window>` on the Anthropic wire. The whole-session launcher (session.py) gives it to the
#     main loop only (`--model cortados@R2`): Claude Code sends the main loop's --model on every main-loop request,
#     while its subagents are forced to `cortados` (CLAUDE_CODE_SUBAGENT_MODEL[_FORCE]) and side calls also use
#     cortados, so the window reaches exactly the main loop. A header (ANTHROPIC_CUSTOM_HEADERS) would reach all three.
# Both come only from a caller holding the owner token (the model endpoints refuse every other token before routing),
# the same trust as x-cortados-workload and x-cortados-exclude-model. An invalid window is refused (400), never
# ignored: the person asked for a window, and routing without it could spend R3 or drop to R0 unannounced. A `sub/`
# pin ignores it (the person chose the model).
BAND_HEADER = "x-cortados-band"
BAND_MODEL_PREFIX = "cortados@"
# The switching margin's memory (#132): per client, the last route chosen in each band, so a 1–3 point cost swing does
# not flip the next conversation of the same client (core.resolve `previous`). In memory only, bounded.
_LAST_ROUTES: "OrderedDict[str, dict[str, dict[str, str]]]" = OrderedDict()
_LAST_ROUTES_MAX = 256
_last_routes_lock = threading.Lock()
# Client-injected context, not the request: Claude Code wraps its reminders and environment in these.
_INJECTED = re.compile(r"<(system-reminder|system-message)>.*?</\1>", re.S)


def _base_provider(p: str) -> str:
    """The backend a per-account provider maps to: `claude-cli#b` -> `claude-cli`."""
    return (p or "").split("#", 1)[0]


# Served provider -> its scarcity / cool-down lane. Only the CLIs that carry per-account lanes are named; the account
# suffix carries over (core._vendor_accounts and codex_accounts.load build `<lane>#<id>` from `<provider>#<id>`).
PROVIDER_LANES = {"claude-cli": "claude", "codex-cli": "codex"}


def provider_lane(provider: str) -> str | None:
    """The lane a served provider draws on, from its name alone: `codex-cli#b` -> `codex#b`, `claude-cli` -> `claude`;
    None for a provider without one here. Pure, so no vendor's accounts config can make it raise."""
    base, _, acct = (provider or "").partition("#")
    lane = PROVIDER_LANES.get(base)
    return f"{lane}#{acct}" if lane and acct else lane


def workload_hint(raw: Any) -> str | None:
    """The x-cortados-workload header as a mode of WORKLOAD_MODES (case-insensitive), or None: absent, empty or an
    unknown value, which is ignored (logged, never refused: a hint must not fail a request)."""
    v = (raw or "").strip().lower() if isinstance(raw, str) else ""
    if not v:
        return None
    if v not in WORKLOAD_MODES:
        logger.info("%s: unknown value %s ignored", WORKLOAD_HEADER, wire.log_safe(v[:40]))
        return None
    return v


def band_model_window(model: Any) -> str | None:
    """The `<window>` text of a `cortados@<window>` model name (as written, unvalidated: parse_band_window checks it),
    or None for any other name. THE one reading of that spelling: band_window takes the window from it, and
    orchestrator_usage counts a model it matches as routed (the provider echoes the suffixed name into the client's
    transcript, so a windowed main loop's tokens must not also count as the owner's direct orchestrator usage)."""
    m = model.strip() if isinstance(model, str) else ""
    return m[len(BAND_MODEL_PREFIX):] if m.casefold().startswith(BAND_MODEL_PREFIX) else None


def band_window(header: Any, model: Any) -> tuple[tuple[str, str] | None, str | None]:
    """(window, error) of a request: from the BAND_HEADER value and the body's model (`cortados@<window>`). (None,
    None) when neither names one (or `any`); an error string for an invalid window, or for header and model naming two
    different windows (which one the person meant cannot be guessed)."""
    from cortados_router import core
    found: list[tuple[str, str] | None] = []
    sources = []
    raw = header.strip() if isinstance(header, str) else ""
    if raw:
        sources.append((BAND_HEADER, raw))
    from_model = band_model_window(model)
    if from_model is not None:
        sources.append((f"model {BAND_MODEL_PREFIX}…", from_model))
    for where, text in sources:
        try:
            found.append(core.parse_band_window(text))
        except ValueError:
            return None, (f"{where}: {wire.log_safe(text[:16])} is not a band window "
                          "(a band R0–R4, a range like R1-R2, or `any`)")
    if len(found) == 2 and found[0] != found[1]:
        return None, f"{BAND_HEADER} and the model name ask for different band windows"
    return (found[0] if found else None), None


# ------------------------------------------------------------------------------------------------ the route pick
# The orchestrator route picker (docs/ORCHESTRATOR-ROUTE-PICKER.md, owner decisions §8 of 2026-11-24): a band window
# plus a set of models the main loop may run on. Spelled `<window>[:<models>]` after `cortados@` in the main loop's
# model name, or as the x-cortados-pick header (both wires); `<models>` is `*` (every served model that clears the
# window's reference, resolved when the conversation opens) or model names joined by `+`. `local[:<models>]` parses and
# validates (E8) but is refused until the `orchestrator` boundary profile exists (step 8). A window-only pick (`R3`) is
# exactly today's band window: same parser, same label, same identity.
# Separators: `:` and `+` reach the provider unchanged on the main loop's --model, and a subagent still sends plain
# `cortados` (spike of 2026-11-24 with Claude Code 2.1.330, doc §3.1 "Spike"), so no fallback spelling is needed.
# Same trust as the band window: only an owner-token request reaches routing.
PICK_HEADER = "x-cortados-pick"
PICK_MAX_MODELS = 8                 # a picker list, not a catalogue: beyond this the person means `*`
_PICK_MODEL = re.compile(r"[A-Za-z0-9._-]{1,64}")
# E8 (owner 2026-11-24, built in step 8): a local orchestrator is opt-in under the `orchestrator` boundary profile
# (effect_boundary: plan and delegate only). A `local[:<models>]` pick is served by choose_local_pick: the first picked
# local model whose node can take the conversation, never a cloud model.
PICK_LOCAL_KEY = "pick_local"          # a route choose_local_pick made: the pick's label (identity: server._in_window)
PICK_LOCAL_RULE = "(orchestrator profile)"   # the routes row's rule marker; tasks.py labels it


class PickError(ValueError):
    """A route pick that cannot be served as written: the client's to fix (400)."""


class Pick:
    """A validated route pick. `window` (lo, hi) or None (`any`); `models` the served model ids (cloud) or local pin ids
    (local) in the order given, deduplicated; `star` for `*`; `local` for a local pick; `label` the canonical spelling,
    built only from band names and table/pin ids (never client text), which is the conversation's identity:
    `R3` (a window-only pick keeps today's window label), `R3:claude-opus-5-5+gpt-6.1-sol` (ids sorted), `R4:*`,
    `any:gpt-6.1-sol`, `local`, `local:<ids>`."""

    __slots__ = ("window", "models", "star", "local", "label")

    def __init__(self, window, models=(), star=False, local=False, label=""):
        self.window, self.models, self.star, self.local, self.label = (
            tuple(window) if window else None, tuple(models), bool(star), bool(local), label)

    @property
    def restricts(self) -> bool:
        """More than a window: a model set (explicit, `*`) or a local pick."""
        return bool(self.models or self.star or self.local)

    def __eq__(self, other):
        return isinstance(other, Pick) and self.label == other.label

    def __hash__(self):
        return hash(self.label)

    def __repr__(self):
        return f"Pick({self.label!r})"


def parse_pick(text: Any) -> tuple[tuple[str, str] | None, str, tuple[str, ...]]:
    """The grammar of a pick (doc §3.2), no resolution: (window, kind, names), kind one of `window`, `set`, `star`,
    `local`. PickError for anything else."""
    from cortados_router import core
    raw = text.strip() if isinstance(text, str) else ""
    if not raw or len(raw) > PIN_NAME_MAX or not raw.isprintable():
        raise PickError(f"{wire.log_safe(raw[:16])} is not a band window or route pick (at most {PIN_NAME_MAX} "
                        "printable characters)")
    head, sep, tail = raw.partition(":")
    if head.strip().casefold() == "local":
        if not sep:
            return None, "local", ()
        if tail.strip() == "*":
            raise PickError("local:* is not a pick: name the local models (local:<model>[+<model>…]) or use `local`")
        return None, "local", _pick_names(tail)
    try:
        window = core.parse_band_window(head)
    except ValueError:
        raise PickError(f"{wire.log_safe(head[:16])} is not a band window (a band R0–R4, a range like R1-R2, or "
                        "`any`), so this is no route pick either") from None
    if not sep:
        return window, "window", ()
    if tail.strip() == "*":
        if window is None:
            raise PickError("any:* is every model with no window: that is plain `cortados`")
        return window, "star", ()
    return window, "set", _pick_names(tail)


def _pick_names(tail: str) -> tuple[str, ...]:
    names = tuple(n.strip() for n in tail.split("+"))
    if len(names) > PICK_MAX_MODELS:
        raise PickError(f"a route pick names at most {PICK_MAX_MODELS} models ({len(names)} given); use `*` for every "
                        "capable model of the band")
    for n in names:
        if not _PICK_MODEL.fullmatch(n):
            raise PickError(f"{wire.log_safe(n[:16]) or 'an empty name'} is not a model name (letters, digits, `.`, "
                            "`-`, `_`; models joined by `+`)")
    return names


def _pick_cloud_model(core, name: str) -> str:
    """A cloud pick's model name as the served model id (resolve_pin: exact id or reach id, release date optional, a
    SUB_ALIASES key, then the friendly words), or PickError."""
    served = [m for _, m in pinnable_models(core)]
    try:
        got = resolve_pin(core, name)
    except AmbiguousPin as exc:
        raise PickError(f"{name} is ambiguous: it could be {', '.join(exc.candidates)}; name one of them") from None
    if got in served:
        return got
    if got and _is_local(got):
        raise PickError(f"{name} is a local model: a pick is either cloud models or local models (mixed picks are "
                        "refused, E6)")
    raise PickError(f"{name} is not a model this endpoint serves; name one of: {', '.join(served)}")


def _pick_local_model(core, name: str) -> str:
    """A local pick's model name as its local pin id, or PickError (a broken local config is said as such)."""
    try:
        pins = local_pins(core)
    except local_lane.LocalConfigError as exc:
        raise PickError(misconfigured(name, exc)) from None
    try:
        got = resolve_pin(core, name)
    except AmbiguousPin as exc:
        raise PickError(f"{name} is ambiguous: it could be {', '.join(exc.candidates)}; name one of them") from None
    ids = [local_lane.pin_id(m) for _, m in pins]
    if got in ids:
        return got
    if got:
        raise PickError(f"{name} is a cloud model: a pick is either cloud models or local models (mixed picks are "
                        "refused, E6)")
    raise PickError(f"{name} is not a local model of any configured node; name one of: {', '.join(ids) or 'none'}")


def resolve_pick(core, text: Any) -> "Pick | None":
    """A pick as written (after `cortados@`, or the header's value) resolved to a Pick, None for no pick (`any`).
    PickError when it cannot be served as written."""
    window, kind, names = parse_pick(text)
    wlabel = core.band_window_label(*window) if window else None
    if kind == "window":
        return Pick(window, label=wlabel) if window else None
    if kind == "star":
        return Pick(window, star=True, label=f"{wlabel}:*")
    resolve = _pick_local_model if kind == "local" else _pick_cloud_model
    ids: list[str] = []
    for n in names:
        got = resolve(core, n)
        if got not in ids:                      # `opus+claude-opus-5-5` is one model
            ids.append(got)
    if kind == "local":
        return Pick(None, ids, local=True, label="local" + (":" + "+".join(sorted(ids)) if ids else ""))
    return Pick(window, ids, label=f"{wlabel or 'any'}:{'+'.join(sorted(ids))}")


def route_pick(core, header: Any, band_header: Any, model: Any) -> tuple["Pick | None", str | None]:
    """(pick, error) of a request: from PICK_HEADER, BAND_HEADER and the body's model (`cortados@<pick>`). THE reading
    of all three (the band window's band_window stays for its callers and reads the same window). (None, None) when none
    names a pick or window (or `any`); an error string (a 400) for an invalid one, or for two sources that disagree:
    the pick header and the model must name the same canonical pick, and a band header must name the pick's window."""
    picks: list[Pick | None] = []
    sources = []
    raw = header.strip() if isinstance(header, str) else ""
    if raw:
        sources.append((PICK_HEADER, raw))
    from_model = band_model_window(model)
    if from_model is not None:
        sources.append((f"model {BAND_MODEL_PREFIX}…", from_model))
    for where, text in sources:
        try:
            picks.append(resolve_pick(core, text))
        except PickError as exc:
            return None, f"{where}: {exc}"
    if len(picks) == 2 and picks[0] != picks[1]:
        return None, f"{PICK_HEADER} and the model name ask for different route picks"
    pick = picks[0] if picks else None
    braw = band_header.strip() if isinstance(band_header, str) else ""
    if braw:
        try:
            bw = core.parse_band_window(braw)
        except ValueError:
            return None, (f"{BAND_HEADER}: {wire.log_safe(braw[:16])} is not a band window "
                          "(a band R0–R4, a range like R1-R2, or `any`)")
        if not sources:
            return (Pick(bw, label=core.band_window_label(*bw)) if bw else None), None
        if bw != (pick.window if pick else None):
            what = "model name" if from_model is not None and not raw else "route pick"
            return None, f"{BAND_HEADER} and the {what} ask for different band windows"
    return pick, None


def pick_request_key(header: Any, band_header: Any, model: Any) -> str | None:
    """The route pick as the request wrote it (PICK_HEADER, BAND_HEADER and the `cortados@<pick>` model, trimmed and
    casefolded), as one key, or None when none is given. Fix round 1, finding 4: a conversation keeps the key it was
    opened with, so a continuation whose pick no longer resolves against the served catalogue (a model removed by a
    table change) still finds its conversation by the identity it was opened under (Registry.pick_as_opened)."""
    parts = [x.strip().casefold() if isinstance(x, str) else "" for x in (header, band_header)]
    parts.append((band_model_window(model) or "").strip().casefold())
    return json.dumps(parts) if any(parts) else None


def kept_pick(label: Any) -> "Pick | None":
    """The Pick of an explicit-set label a conversation was opened under (`R3:a+b`, `any:a`), rebuilt from the label
    alone (no catalogue): the identity of an existing conversation whose pick no longer resolves (pick_request_key).
    None for anything else: a window-only or `*` pick resolves without the catalogue, and a local pick is refused."""
    from cortados_router import core
    if not isinstance(label, str):
        return None
    head, sep, tail = label.partition(":")
    if not sep or not tail or tail == "*" or head == "local":
        return None
    try:
        window = core.parse_band_window(head)
    except ValueError:
        return None
    return Pick(window, tuple(tail.split("+")), label=label)


def pick_label(pick: "Pick | None") -> str | None:
    """The conversation identity of a pick (its label), None for none."""
    return pick.label if pick is not None else None


def pick_star_models(core, window: tuple[str, str]) -> tuple[str, ...]:
    """`<window>:*` resolved now: every served model whose general index clears the reference of the window's lower
    band (R0: every served model, R0's requirement is 0), from model-scores.generated.json. A range `R2-R3:*` is every
    model capable of its lower band; turns the set cannot meet escalate (E3)."""
    ms = core.model_scores() or {}
    refs = ms.get("reference_index") or {}
    lo = window[0]
    raw_ref = 0.0 if lo == "R0" else (refs.get(lo) or {}).get("general")
    if not isinstance(raw_ref, (int, float)):
        return ()                               # the scores cannot say: the caller refuses (a dependency, never a guess)
    ref = float(raw_ref)
    served = {model_key(m): m for _, m in pinnable_models(core)}
    out = set()
    for m in ms.get("models") or []:
        if float((m.get("index") or {}).get("general", -1)) < ref:
            continue
        for r in m.get("reach") or []:
            if model_key(r.get("model")) in served:
                out.add(served[model_key(r["model"])])
    return tuple(sorted(out))


# The route key choose sets on a conversation a route pick escalated (E3): {"label", "reason" ("index" | "frontier"),
# "required"}. The server reads it on the opening turn to lead the reply with pick_notice's short notice.
PICK_ESCALATED_KEY = "pick_escalated"
# What the client is told (pick_notice): fixed words around the pick's label (band names and table ids only, Pick)
# and the routed model's id (a table id). The reason is one of these two categories, never free text.
PICK_NOTICE_REASONS = {"index": "the turn needs a higher index than any selected model has",
                       "frontier": "the turn needs a frontier model and none is selected"}
PICK_NOTICE_PREFIX = "⚠ CortadOS: route pick "
# A route pick's canonical label (Pick.label: band names and table/pin ids only, never client text). THE rule every view
# re-checks a label against (view_pick_label: tasks, live, the Office desk); at most PICK_MAX_MODELS ids.
_PICK_LABEL_RE = re.compile(r"(?:any|local|R[0-4](?:-R[0-4])?)(?::(?:\*|[a-z0-9._-]{1,64}(?:\+[a-z0-9._-]{1,64}){0,7}))?")


def table_model_ids(core) -> frozenset[str]:
    """Every model id the tables name (model-scores families' reach rows and the routing table's candidates, plus the
    served ids), casefolded: what a pick label's ids are checked against before a view shows them (view_pick_label).
    The local pin ids too, when the local config reads (a broken one adds none: a local label then shows as `local`)."""
    ids = {str(r.get("model")).casefold() for m in (core.model_scores() or {}).get("models") or []
           for r in m.get("reach") or []}
    ids |= {str(r.get("model")).casefold() for b in core.table()["candidates"].values() for r in b}
    ids |= {m.casefold() for _, m in served_routes(core)}
    try:
        ids |= {local_lane.pin_id(m).casefold() for _, m in local_lane.pins()}
    except local_lane.LocalConfigError:
        pass
    return frozenset(ids)


def view_pick_label(label: Any, ids: "frozenset[str] | None" = None) -> str | None:
    """A pick label as a view may show it: the canonical shape (office.PICK_LABEL_RE) and, with `ids`
    (table_model_ids), every id a table id; else None. Labels come only from band names and table ids, never from a
    request (doc §6: a value read back from router.db is re-checked, not trusted)."""
    if not isinstance(label, str) or not _PICK_LABEL_RE.fullmatch(label):
        return None
    if ids is not None:
        _head, sep, tail = label.partition(":")
        if sep and tail != "*" and not all(x in ids for x in tail.split("+")):
            return None
    return label


def pick_notice(escalated: Any, model: Any) -> dict[str, Any] | None:
    """The leading text block of an escalated conversation's opening reply (E3), or None when `escalated` is not a
    PICK_ESCALATED_KEY value this module wrote. Shown like sensitive_notice's: its own block, kept in history as sent."""
    if not isinstance(escalated, dict):
        return None
    label, why = escalated.get("label"), escalated.get("reason")
    if not isinstance(label, str) or not _PICK_LABEL_RE.fullmatch(label) or why not in PICK_NOTICE_REASONS:
        return None
    shown = model if isinstance(model, str) and re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", model) else "a stronger model"
    return {"type": "text", "text": f"{PICK_NOTICE_PREFIX}{label} escalated: {PICK_NOTICE_REASONS[why]}, so this "
                                    f"conversation runs on {shown}."}


def codex_accounts(core) -> list[dict[str, Any]]:
    """The configured Codex accounts (core.codex_accounts, #38); [] when none is configured or the config is broken
    (served_routes then drops Codex). A core without the registry has none."""
    rows = getattr(core, "codex_accounts", None)
    try:
        return [a for a in (rows() if rows else []) if a.get("account")]
    except core.AccountsConfigError:
        return []


def _accounts_by_provider(core) -> dict[str, dict[str, Any]]:
    """Every configured account row, Claude's and Codex's, by its provider name. Raises on a broken Claude config."""
    return {a["provider"]: a for a in core._vendor_accounts("claude", "claude", "claude-cli") + codex_accounts(core)}


def _pair_lane(core, provider: str, model: str, row_of: dict, accounts: dict) -> dict[str, Any] | None:
    """A served (provider, model) pair as a core candidate (lane, account, pool), as _excluded_route_usable builds it."""
    if provider == API_PROVIDER:
        return {"lane": getattr(core, "API_LANE", API_PROVIDER), "provider": provider, "model": model}
    row = row_of.get((_base_provider(provider), model)) or {}
    acct = accounts.get(provider)
    lane = acct["lane"] if acct else row.get("lane")
    if not lane:
        return None
    return {"lane": lane, "provider": provider, "model": model, **({"pool": row["pool"]} if row.get("pool") else {}),
            **({k: acct[k] for k in ("account", "config_dir", "reserve")} if acct else {})}


def _when(w: dict[str, Any]) -> tuple[float, str] | None:
    epoch = w.get("reset_epoch")
    if isinstance(epoch, (int, float)) and epoch > 0:
        return float(epoch), time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
    at = w.get("resets_at")
    return (float("inf"), str(at)[:40]) if at else None


def pick_widen(pick: "Pick") -> str:
    """The exact `/model` line(s) that widen a pick (E2's refusal and the launcher's hint)."""
    from cortados_router import core
    if pick.local:
        return ("`/model cortados@R3:*` (cloud models: any capable R3 model) or `/model cortados` (free routing); "
                "either starts a new conversation from this one")
    if pick.window is None:
        return "`/model cortados` (free routing)"
    w = core.band_window_label(*pick.window)
    if pick.star:
        return f"`/model cortados@{w}` (the band window)"
    return f"`/model cortados@{w}:*` (any capable {w} model) or `/model cortados@{w}` (the band window)"


def pick_refusal(core, pick: "Pick", pairs: list, r: dict[str, Any], body: dict[str, Any], *,
                 claude_bin: str, codex_bin: str, min_left_pct: float | None, codex_home: str | None) -> dict[str, Any]:
    """E2 (owner 2026-11-24, option A): every selected model could meet the turn but no selected route can take it now.
    Refused, never moved to a model the owner did not pick: each route named with why it was skipped, the earliest
    reset, and the exact widening line. 429 (quota_blocked) when every route is spent or under the client's floor (or
    too large), 413 (fit_blocked) when every route is too large, 503 otherwise: a dependency failed (S1 degraded, a
    binary or key missing, a reading that cannot be trusted)."""
    label, widen = pick.label, pick_widen(pick)
    if r.get("degraded"):
        claude_only = all(_base_provider(p) in CLAUDE_PROVIDERS or p == API_PROVIDER for p, _m in pairs)
        return {"router": execution_routing.ROUTER, "degraded": True, "pick_refused": True,
                "error": f"route pick {label}: S1 is unavailable, and a degraded scorer never defaults to Claude; "
                         + ("every selected model is a Claude model" if claude_only else
                            "no selected Codex route survived (codex-cli missing from PATH, or its capacity spent)")
                         + f". Retry once S1 is back, or widen: {widen}"}
    try:
        rows = [x for m in (core.model_scores() or {}).get("models", []) for x in m.get("reach", [])]
        rows += [x for band in core.table()["candidates"].values() for x in band]
        row_of: dict[tuple[str, str], dict[str, Any]] = {}
        for x in rows:
            row_of.setdefault((CLONED_PROVIDERS.get(x["provider"], x["provider"]), x["model"]), x)
        accounts = _accounts_by_provider(core)
        health = core.lane_health()
        readings = core.subscription_readings() if min_left_pct is not None else None
    except Exception as exc:                       # the refusal must still be a refusal, never a crash
        logger.warning("route pick %s: route states unreadable: %s", label, type(exc).__name__)
        return {"router": execution_routing.ROUTER, "pick_refused": True,
                "error": f"route pick {label}: no selected route can take this conversation now, and their states "
                         f"could not be read; nothing was run on a model outside the pick. Widen it: {widen}"}
    skipped = {(s.get("lane"), s.get("model")): s.get("why") for s in ((r.get("last_route") or {}).get("skipped") or [])}
    check = _credentials(claude_bin, codex_bin)
    need = int(request_fit(body)["input_tokens"])
    pairs = sorted({tuple(x) for x in pairs})
    parts, kinds, resets = [], [], []
    for p, m in pairs:
        c = _pair_lane(core, p, m, row_of, accounts)
        kind, why = "dependency", "lane unknown to the tables"
        if c is not None:
            try:
                check(requested=p, target_model=m)
            except execution_routing.CredentialsUnavailable as exc:
                kind, why = "dependency", str(exc)
            else:
                h = core.candidate_health(c, health)
                cap = (int(core._context_cfg().get("provider_ceiling_tokens", {}).get("codex-cli", 200000))
                       if _base_provider(p) == "codex-cli" else core.lane_ceiling(c["lane"], m))
                floor_why = None
                if min_left_pct is not None and h.get("ok", True):
                    floor_why = floor.check(core, {**c, "codex_home": codex_home}, m, min_left_pct, readings)
                if need > cap:
                    kind, why = "fit", f"request ≈{need // 1000}k tokens exceeds its {cap // 1000}k ceiling"
                elif not h.get("ok", True):
                    stale = str(h.get("why") or "").startswith("stale cross-account")
                    kind, why = ("dependency" if stale else "quota"), h.get("why") or "capacity spent"
                    got = _when(h.get("tightest") or {})
                    if got and not stale:
                        resets.append(got)
                elif floor_why:
                    kind, why = "quota", floor_why
                else:
                    kind, why = "rule", skipped.get((c["lane"], m)) or "not chosen by the router for this turn"
        kinds.append(kind)
        parts.append(f"{p}/{m} ({why})")
    status = {}
    if kinds and all(k == "fit" for k in kinds):
        status = {"fit_blocked": True}
    elif kinds and all(k in ("quota", "fit") for k in kinds):
        status = {"quota_blocked": True}
    earliest = f" Earliest reset: {min(resets)[1]}." if resets else ""
    logger.info("route pick %s refused (E2): %s", label, "; ".join(parts))
    return {"router": execution_routing.ROUTER, "pick_refused": True, **status,
            "error": f"route pick {label}: no selected route can take this conversation now: {'; '.join(parts)}."
                     f"{earliest} Nothing was run on a model outside the pick. Widen it: {widen}"}


def gate_refusal(r: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """Scarcity v2 (flag on, #147 review round 2): select refused because every qualifying pool is behind its 5-hour
    gate (`gate_blocked`). That is a rate limit that lifts by itself, so the answer is retryable: quota_blocked (the
    server's 429) with `retry_after_s`, the seconds until the earliest gate's window rolls (at least 1; absent when no
    reading carried that reset time). {} for any other result."""
    gate = r.get("gate_blocked") if isinstance(r, dict) else None
    if not gate:
        return {}
    out: dict[str, Any] = {"quota_blocked": True, "gate_blocked": dict(gate)}
    if gate.get("reset_epoch") is not None:
        now = time.time() if now is None else now
        out["retry_after_s"] = max(1, int(math.ceil(float(gate["reset_epoch"]) - now)))
    return out


def pick_shortfall(core, models: tuple[str, ...], route: dict[str, Any] | None) -> tuple[str, str] | None:
    """E3 (owner 2026-11-24): whether the turn's requirement exceeds EVERY selected model, judged on capability alone
    (the model-scores index and frontier flag), never on availability: (category, text) or None.
      index     the required index core.resolve computed (outward floor, band, D) is above every selected model's index
                for the turn's use case;
      frontier  selection.ceiling_work requires a frontier model for this use case and difficulty, and no selected
                model is one.
    Unknown (no required index: a degraded scorer or unscored candidates; or no selected model in the scores) is None:
    an escalation must rest on a number. Exhaustion of selected models that are capable is not a shortfall: E2 refuses."""
    if not isinstance(route, dict) or route.get("required_index") is None:
        return None
    req = float(route["required_index"])
    ms = core.model_scores() or {}
    ans = route.get("answers") or {}
    u = ans.get("work_kind") if ans.get("work_kind") in (ms.get("use_cases") or {}) else "general"
    keys = {model_key(m) for m in models}
    got = []
    for m in ms.get("models") or []:
        if any(model_key(r.get("model")) in keys for r in m.get("reach") or []):
            idx = m.get("index") or {}
            got.append((float(idx.get(u, idx.get("general", 0.0))), bool(m.get("ceiling"))))
    if not got:
        return None
    best = max(i for i, _ in got)
    if best < req:
        return "index", f"no selected model reaches {req:g} ({u}; the strongest selected has {best:g})"
    cw = (core.table().get("selection") or {}).get("ceiling_work") or {}
    D = route.get("D")
    # Fix round 1, finding 2 (gpt-6.1-sol on d2b45da): ONE selected model must meet both requirements. A frontier model
    # below the index and a non-frontier model above it together are not a model that can serve the turn.
    if cw.get("require_frontier") and core.ceiling_work_applies(cw, u, D) and not any(c for i, c in got if i >= req):
        frontier = [i for i, c in got if c]
        return "frontier", (f"no selected model reaches the frontier requirement ({u} at D={D} needs a frontier model"
                            + (f" with index {req:g}; the strongest selected frontier model has {max(frontier):g})"
                               if frontier else ")"))
    return None


def _pick_refused_sensitive(core, body: dict[str, Any], r: dict[str, Any], notes: list[str], *, client: str,
                            conversation_id: str, excluded: Callable[[str], bool], local: str | None
                            ) -> dict[str, Any] | None:
    """E5 before E2 (fix round 1, finding 3): the refused select's decision (`r`, execution_routing.select's error
    result: its `decision` and `last_route`) moved to a node's sensitive model by sensitive_local, or None when the
    sensitive rule does not take it (no trigger, not admitted, no node) or the decision cannot be read. No cloud route
    was chosen, so no routes row exists yet: sensitive_local writes one only for a move that happens."""
    last, decision = r.get("last_route"), r.get("decision")
    if not isinstance(last, dict) or not last.get("band") or not isinstance(decision, dict):
        return None
    base = {"router": r.get("router", execution_routing.ROUTER), "provider": "route-pick", "model": "refused",
            "route_id": "execution:provider:call:" + uuid.uuid4().hex[:12], "degraded": bool(r.get("degraded")),
            "band": last["band"], "decision": decision,
            "route": {**last, "hard_rules": list(last.get("hard_rules") or []) + list(r.get("failures") or []) + notes
                      + ["route pick: no selected route usable now (E2); the sensitive rule asked first (E5)"]}}
    moved = sensitive_local(core, body, base, client=client, conversation_id=conversation_id, excluded=excluded,
                            local=local)
    return moved if moved.get("local") else None


def previous_routes(client: str) -> dict[str, dict[str, str]] | None:
    """This client's last route per band (band -> {lane, model}), or None."""
    with _last_routes_lock:
        got = _LAST_ROUTES.get(client or "")
        return {b: dict(v) for b, v in got.items()} if got else None


def remember_route(client: str, r: dict[str, Any]) -> None:
    """Remember the route core.resolve chose for this client in its band (the cloud choice, before any local move)."""
    chosen = (r.get("route") or {}).get("chosen") or {}
    band = r.get("band")
    if not band or not chosen.get("lane") or not chosen.get("model"):
        return
    with _last_routes_lock:
        per = _LAST_ROUTES.pop(client or "", {})
        per[band] = {"lane": chosen["lane"], "model": chosen["model"]}
        _LAST_ROUTES[client or ""] = per
        while len(_LAST_ROUTES) > _LAST_ROUTES_MAX:
            _LAST_ROUTES.popitem(last=False)


def forget_routes() -> None:
    """Clear the switching margin's memory (tests)."""
    with _last_routes_lock:
        _LAST_ROUTES.clear()


def served_routes(core) -> tuple[tuple[str, str], ...]:
    rows = [r for m in (core.model_scores() or {}).get("models", []) for r in m.get("reach", [])]
    rows += [r for band in core.table()["candidates"].values() for r in band]
    pairs = {(CLONED_PROVIDERS.get(r["provider"], r["provider"]), r["model"]) for r in rows}
    configs = vendor_lanes_config.load()
    enabled = {vendor_lanes_config.PROVIDERS[k]: v for k, v in configs.items() if v["auto"]}
    served = {p for p in pairs if p[0] in SERVED_PROVIDERS or
              (p[0] in enabled and ("models" not in enabled[p[0]] or p[1] in enabled[p[0]]["models"]))}
    # The same rule per Codex account (#38): a broken "codex" list drops Codex, never Claude.
    try:
        rows = getattr(core, "codex_accounts", None)
        served |= {(a["provider"], model) for (prov, model) in set(served) if prov == "codex-cli"
                   for a in (rows() if rows else [])}
    except core.AccountsConfigError:
        served = {p for p in served if _base_provider(p[0]) != "codex-cli"}
    # Expand each Claude pair across configured accounts (claude-cli, claude-cli#b, …) so a second-account candidate
    # survives the allowlist filter in execution_routing.select; one account leaves this unchanged. A broken accounts
    # config refuses Claude (drops its pairs) rather than serving it on an ambient login.
    try:
        accts = core._vendor_accounts("claude", "claude", "claude-cli")
    except core.AccountsConfigError:
        return tuple(sorted(p for p in served if _base_provider(p[0]) != "claude-cli"))
    if len(accts) > 1:
        served |= {(a["provider"], model) for (prov, model) in set(served) if prov == "claude-cli" for a in accts}
    return tuple(sorted(served))


def strip_injected(text: str) -> str:
    """A user message without the client's injected reminders: what S1 scores (also used by the S1 outcome miner)."""
    return _INJECTED.sub("", text).strip()


def request_text(messages: list[dict[str, Any]], *, standalone: bool = False) -> str:
    """What S1 scores, without the client's injected context: the conversation's first user message (the task the
    session is for), or for a standalone tool-less call (a title or summary) its own last user message."""
    users = [m for m in messages if m.get("role") == "user"]
    pick = (users[-1] if standalone else users[0]) if users else {}
    text = "\n".join(b.get("text", "") for b in wire._blocks(pick.get("content")) if b.get("type") == "text")
    return strip_injected(text)


class _NoClaudeWhenDegraded:
    """`core` for execution_routing.select, except that a degraded decision cannot resolve to a Claude route."""

    def __init__(self, core):
        self._core = core

    def __getattr__(self, name):
        return getattr(self._core, name)

    def resolve(self, decision, *args, allowed_routes=None, **kw):
        if decision.get("degraded") or not decision.get("answers"):
            # the API credit lane runs Claude models too (#143): withheld exactly like the Claude CLI
            allowed_routes = tuple(p for p in (allowed_routes or ())
                                   if _base_provider(p[0]) not in CLAUDE_PROVIDERS and p[0] != API_PROVIDER)

        result = self._core.resolve(decision, *args, allowed_routes=allowed_routes, **kw)
        # resolve is pure. Inspect its real band, then remove unavailable vendor pairs and resolve again, without
        # touching its hard rules or repeating S1. Ordinary/off-by-default calls still resolve exactly once.
        if any(p[0] in vendor_lanes_config.PROVIDERS.values() for p in (allowed_routes or ())):
            admitted, _ = local_admission(decision.get("answers"), result.get("band"), decision.get("degraded"))
            if not admitted:
                allowed_routes = tuple(p for p in (allowed_routes or ())
                                       if p[0] not in vendor_lanes_config.PROVIDERS.values())
                return self._core.resolve(decision, *args, allowed_routes=allowed_routes, **kw)
        return result


def _credentials(claude_bin: str, codex_bin: str) -> Callable[..., None]:
    # A PATH check only: a real login check would open the vendor CLI (and for Codex spend a login refresh), which
    # the scarcity sampler alone may do. A missing login surfaces as a 502 on the first turn instead.
    binaries = {"claude-cli": claude_bin, "codex-cli": codex_bin}

    def check(*, requested: str, target_model: str) -> None:
        base = _base_provider(requested)        # a per-account provider (claude-cli#b) shares the base binary/login check
        if base == API_PROVIDER:
            # #143: the API credit lane needs its key (api_credits.key_problem names what is wrong, never the key)
            from cortados_router import api_credits
            why = api_credits.key_problem()
            if why:
                raise execution_routing.CredentialsUnavailable(f"{requested}: {why}")
            return

        if base in vendor_lanes_config.PROVIDERS.values():
            lane = next(k for k, v in vendor_lanes_config.PROVIDERS.items() if v == base)
            cfg = vendor_lanes_config.load()[lane]
            if not cfg["auto"]:
                raise execution_routing.CredentialsUnavailable("vendor lane auto switch off")
            return
        if base not in SERVED_PROVIDERS:
            raise execution_routing.CredentialsUnavailable(f"{requested} is not served by this endpoint")
        if not shutil.which(binaries[base]):
            raise execution_routing.CredentialsUnavailable(f"{binaries[base]} is not on PATH")
        if base == "codex-cli":                 # an account's home that does not exist has no login to run on (#38)
            from cortados_router import core
            acct = next((a for a in codex_accounts(core) if a["provider"] == requested), None)
            if acct and not os.path.isdir(acct["config_dir"]):
                raise execution_routing.CredentialsUnavailable(f"{requested}: its Codex home does not exist")
    return check


def request_fit(body: dict[str, Any]) -> dict[str, Any]:
    """The input-fit estimate for a whole client request (core.resolve's `input_fit`, assembled: the client sends the
    full conversation every turn). Used by both the S1 path and the sub/ pin so the two gate on the same number."""
    raw = json.dumps(body)
    return {"known": True, "assembled": True, "input_tokens": len(raw) // 4, "input_bytes": len(raw.encode()),
            "source": "provider_request_estimate"}         # chars / 4; the CLI's own tokenizer is not reachable here


# The vendor each pinnable backend belongs to: its scarcity lane (capacity, fit) and the label its errors and model
# names use. Keyed by the same providers as SERVED_PROVIDERS, so a backend added there must be given a row here before
# its models become pinnable (pinnable_models skips nothing silently: a served provider without a row raises).
PIN_VENDORS = {"claude-cli": {"lane": "claude", "family": "Claude"},
               "codex-cli": {"lane": "codex", "family": "Codex"}}

SUB_PREFIX = "sub/"
SUB_DEFAULT = "claude-opus-5-5"
# Short names a person types (`claude --model sub/opus`); each must name a model the tables serve on claude-cli.
SUB_ALIASES = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5",
               "fable": "claude-fable-5-2"}
# The id each alias named before 2026-12-04. Mid-rollback (previous tables restored before the previous code), the new
# id is not served yet; the short name then means the previous model rather than failing (review of a4907e5).
SUB_ALIAS_PREVIOUS = {"claude-sonnet-5-5": "claude-sonnet-5", "claude-haiku-5-5": "claude-haiku-4-5-20251001",
                      "claude-fable-5-2": "claude-fable-5-1"}


def served_alias(model: str, pinnable) -> str:
    """`model` when served; an alias target that is not served but whose previous id is, that previous id."""
    served = {m for _, m in pinnable}
    prev = SUB_ALIAS_PREVIOUS.get(model)
    return prev if model not in served and prev in served else model


# A pinned model name the provider may echo in its own text: printable (str.isprintable rejects newline, CR, ESC, NUL
# and the Unicode line/paragraph separators, so none can start a forged log line) and at most PIN_NAME_MAX characters.
# Friendly pins keep their spaces (`sub/GPT 6.1`, `sub/ollama 27b q3km`: resolve_pin's input), so this is not an
# identifier grammar; anything else is refused before routing (#117 round 3).
PIN_NAME_MAX = 128


def pin_name_ok(name: Any) -> bool:
    return isinstance(name, str) and 0 < len(name) <= PIN_NAME_MAX and name.isprintable()


def shown_pin(name: Any) -> str:
    """A client's pin name as provider-authored text shows it: itself when pin_name_ok, else wire.log_safe."""
    return name if pin_name_ok(name) else wire.log_safe(name)


def sub_pin(body: dict[str, Any]) -> str | None:
    """A request pinned to a subscription model: model `sub/<model id or Claude alias>` (bare `sub` for the
    default), a Claude model (claude-cli) or a Codex one (codex-cli). Returns the requested model name (unvalidated), or None for a normal S1-routed request."""
    m = (body.get("model") or "").strip()
    if m == "sub":
        return SUB_DEFAULT
    if m.startswith(SUB_PREFIX):
        name = m[len(SUB_PREFIX):].strip()
        return SUB_ALIASES.get(name, name) or SUB_DEFAULT
    return None


def normalize_model(name: str | None) -> str | None:
    """A client-named model as the tables' id: `claude-opus-5-5[1m]`, `sub/opus` and `opus` all name claude-opus-5-5;
    bare `sub` is SUB_DEFAULT (as sub_pin). None for empty or `cortados` (no model named: route freely). "" for a lane
    prefix with no model after it (bare `api`, `sub/`, `api/`): it names a lane, not a model, so choose refuses it as
    an exclusion rather than treating it as absent."""
    m = (name or "").strip().casefold()              # model ids are lower-case; `Opus` and `CLAUDE-OPUS-5-5` name the same model
    if m.endswith("]") and "[" in m:                 # Claude Code's context-window suffix, e.g. `[1m]`
        m = m[:m.rindex("[")].strip()
    if m in ("", "cortados"):
        return None
    if m == "sub":
        return SUB_DEFAULT
    if m == "api":
        return ""
    for prefix in (SUB_PREFIX, "api/"):
        if m.startswith(prefix):
            m = m[len(prefix):].strip()
            if not m:
                return ""
            break
    vp = vendor_pin(m)
    if vp is not None:
        m = vp[1]
    # Claude Code's /model menu names: `opusplan` runs Opus (it plans on Opus), `default` is the account default. A
    # builder reporting its model as one of these must still match, or the review would not be kept off it.
    return {**SUB_ALIASES, "opusplan": SUB_ALIASES["opus"], "default": SUB_DEFAULT}.get(m, m)


def model_key(name: str | None) -> str | None:
    """A model id with a trailing `-YYYYMMDD` release date dropped, so `claude-haiku-4-5` and the served
    `claude-haiku-4-5-20251001` compare equal (exclusion and pin checks match on this key)."""
    return re.sub(r"-\d{8}$", "", name.casefold()) if name else name


def canonical_model(name: str | None) -> str | None:
    """The identity a model name resolves to, for exclusion checks: a local pin's alias and its Ollama tag are one
    model (the tag, model_key'd); any other name is its model_key. A broken local config resolves nothing locally
    (choose_pinned reports it)."""
    if not name:
        return name
    try:
        loc = local_lane.find(name)
    except local_lane.LocalConfigError:
        loc = None
    return model_key(loc[1]["id"] if loc else name)


RESERVED_NAMES = ("sub", "api", "cortados", "opusplan", "default")


class AmbiguousPin(ValueError):
    """A friendly pin name that fits more than one pool model. `candidates` are the pin names it could mean; the
    router never guesses among them (the person asked for one model, and a guess could spend the wrong quota)."""

    def __init__(self, name: str, candidates: list[str]):
        super().__init__(f"sub/{name} is ambiguous: it could be {', '.join(candidates)}; pin one of them by its full name")
        self.name, self.candidates = name, candidates


# Words that name a lane rather than a model. In a friendly name they narrow the candidates to that lane and are not
# matched as tokens (`ollama 27b q3km` means the local 27b q3km; no local tag carries the word "ollama").
LANE_WORDS = {"ollama": "local", "local": "local", "claude": "claude-cli", "anthropic": "claude-cli",
              "codex": "codex-cli", "openai": "codex-cli", "chatgpt": "codex-cli"}
# A friendly name is split on these, never on `.`: `6.1` and `qwen3.8` are single tokens, so `GPT 6.1` cannot mean
# `gpt-6-sol`.
_SEPARATORS = re.compile(r"[\s\-_:/]+")


def name_tokens(name: str) -> list[str]:
    """The words of a model name, casefolded, split on spaces, dashes, underscores, colons and slashes. Consecutive
    all-digit words merge into one version (`claude-fable-5-1` -> `5.1`), so a dashed Claude version and a dotted
    friendly one compare equal. A trailing `-YYYYMMDD` release date is dropped first (model_key)."""
    parts = [p for p in _SEPARATORS.split(model_key(name) or "") if p]
    out: list[str] = []
    for p in parts:
        if p.isdigit() and out and out[-1].replace(".", "").isdigit():
            out[-1] += "." + p
        else:
            out.append(p)
    return out


def pin_candidates(core) -> list[tuple[str, str, set[str]]]:
    """Every name a client may pin, as `(pin name, lane, tokens)`: the served models (pinnable_models) under their
    PIN_VENDORS provider, and the local pins (alias or tag) under `local`, each with the words of its id, alias and
    display name. A broken local config contributes no local candidates (choose_pinned reports it)."""
    out = [(m, p, set(name_tokens(m))) for p, m in pinnable_models(core)]
    try:
        local = local_lane.pins()
    except local_lane.LocalConfigError:
        local = []
    for _node, m in local:
        words = set(name_tokens(m["id"])) | set(name_tokens(m.get("alias") or "")) | set(name_tokens(m.get("name") or ""))
        out.append((local_lane.pin_id(m), "local", words))
    return out


def resolve_pin(core, name: str) -> str | None:
    """THE resolver for a pinned model name, exact or friendly: the one pin name (a served model id, or a local alias
    or tag, as choose_pinned and local_lane.find take it) that `name` means, None when it means none, AmbiguousPin
    when it fits several. Exact first: a SUB_ALIASES key, a served id (release date optional), a local alias or tag,
    case-insensitively. Then friendly: every word of the name must be a word of the candidate (`GPT 6.1` ->
    gpt-6.1-sol; `Sonnet 5` -> claude-sonnet-5; `ollama 27b q3km` -> the local 27b q3km tag), a lane word (LANE_WORDS)
    only narrows the lane. The model field is the only input: prompt text is never searched, so a passing mention of
    a model in a request cannot pin it."""
    raw = (name or "").strip()
    if vendor_pin(raw) is not None:
        return raw
    key = model_key(raw)
    if not key:
        return None
    if key in SUB_ALIASES:
        return SUB_ALIASES[key]
    candidates = pin_candidates(core)
    # A set: a name that is both a served id and a local pin is one exact name here, and choose_pinned refuses the
    # clash as a config error (local_clashes), not as an ambiguity the client could resolve.
    exact = sorted({pin for pin, _lane, _words in candidates if model_key(pin) == key})
    if not exact:
        try:                                   # a local tag pinned by its alias's model, or the other way round
            loc = local_lane.find(raw)
        except local_lane.LocalConfigError:
            loc = None
        if loc:
            return local_lane.pin_id(loc[1])
    if len(exact) == 1:
        return exact[0]
    if exact:
        raise AmbiguousPin(raw, sorted(exact))
    words = name_tokens(raw)
    lanes = {LANE_WORDS[w] for w in words if w in LANE_WORDS}
    words = [w for w in words if w not in LANE_WORDS]
    if not words and not lanes:
        return None
    hits = [pin for pin, lane, have in candidates
            if (not lanes or lane in lanes) and all(w in have for w in words)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        raise AmbiguousPin(raw, sorted(hits))
    return None


def local_clashes(core) -> dict[str, str]:
    """Local pin names (alias or tag, as model keys) that equal a model this endpoint serves, a SUB_ALIASES key or a
    reserved name, mapped to their node. A clash would let a local entry take over `sub/<served id>` and blur model
    exclusions, so any clash is a config error the owner must fix (choose_pinned and /v1/models refuse it)."""
    served = {model_key(m) for _, m in pinnable_models(core)}
    served |= {model_key(a) for a in SUB_ALIASES} | set(RESERVED_NAMES)
    out = {}
    for n, m in local_lane.pins():
        for name in {m["id"], local_lane.pin_id(m)}:
            if model_key(name) in served:
                out[model_key(name)] = n["node"]
    return out


def local_pins(core) -> list:
    """local_lane.pins(), refused with a LocalConfigError when any local name clashes (local_clashes)."""
    clashes = local_clashes(core)
    if clashes:
        raise local_lane.LocalConfigError("local pin names collide with served or reserved model names: "
                                          + ", ".join(f"{k} (node {v})" for k, v in sorted(clashes.items()))
                                          + "; rename the alias", next(iter(clashes.values())))
    return local_lane.pins()


def misconfigured(model: str, exc: "local_lane.LocalConfigError") -> str:
    """What a client is told about a broken local config: the node, never the message (it can hold the provider's
    file paths). The full message goes to the provider log."""
    logger.warning("local config error for sub/%s: %s", model, exc)
    node = getattr(exc, "node", None) or "?"
    return f"sub/{model}: local node {node} is misconfigured on the provider (see provider log)"


def _is_local(name: str) -> bool:
    try:
        return local_lane.find(name) is not None
    except local_lane.LocalConfigError:
        return False


def pinnable_models(core) -> list[tuple[str, str]]:
    """Every `(provider, model)` a client may pin as `sub/<model>`: the routes this endpoint serves (served_routes, read
    from the tables, never a list kept here), one entry per model on its base provider (accounts are chosen at pin
    time, not by the client). Claude first, then Codex, each sorted by id. A broken accounts config drops the Claude
    models here exactly as served_routes does (a pin of one would be refused with the config error)."""
    out = sorted({(_base_provider(p), m) for p, m in served_routes(core)
                  if p not in vendor_lanes_config.PROVIDERS.values()},
                 key=lambda pm: (list(PIN_VENDORS).index(pm[0]) if pm[0] in PIN_VENDORS else len(PIN_VENDORS), pm[1]))
    for p, m in out:
        if p not in PIN_VENDORS:     # a served backend with no vendor row would be pinned without its capacity gates
            raise ValueError(f"served provider {p!r} has no PIN_VENDORS row; give it one before {m} can be pinned")
    return out


def readable_model_name(model: str) -> str:
    """A person's name for a table model id, derived from the id (the tables carry no display name for the
    claude-cli/codex-cli rows): `claude-fable-5-1` -> `Claude Fable 5.1`, `gpt-6.1-sol` -> `GPT-6.1 Sol`. The release
    date suffix is dropped. An id of another shape is returned unchanged rather than guessed at."""
    parts = (model_key(model) or "").split("-")
    words: list[str] = []
    for part in parts[1:]:
        if part.replace(".", "").isdigit() and words and words[-1][0].isdigit():
            words[-1] += "." + part                       # Claude ids spell versions with dashes: 5-1 is 5.1
        else:
            words.append(part if part[:1].isdigit() else part.capitalize())
    if parts[0] == "claude" and words:
        return " ".join(["Claude"] + words)
    if parts[0] == "gpt" and words and words[0][0].isdigit():
        return " ".join([f"GPT-{words[0]}"] + words[1:])
    return model


def choose_pinned(core, body: dict[str, Any], model: str, *, client: str, conversation_id: str,
                  claude_bin: str = "claude", codex_bin: str = "codex", min_left_pct: float | None = None,
                  codex_home: str | None = None) -> dict[str, Any]:
    """Route a `sub/`-pinned conversation: the person chose the model, so S1 is not asked and the band is not applied
    (a pin that the band would refuse still runs; that is what pinning is for). What stays is the router's accounting
    and safety: only a model the tables serve on claude-cli or codex-cli, only a configured account whose subscription
    is not spent (ranked by core's static account ranking: reserves spared, expiring credit first, scarce last), a
    request that fits the lane's context ceiling, the binary on PATH, and a routes row so the usage is on record
    (engine `pin`, no answers: S1's drift check skips it, and the dataset only harvests the request text for
    labelling). A Codex pin is ranked over the configured Codex accounts the same way (#38); with none configured it is
    a single candidate on the `codex` lane, the provider's one Codex login (codex_bridge on --codex-home)."""
    try:
        clashes = local_clashes(core)
        local = local_lane.find(model)
    except local_lane.LocalConfigError as exc:      # a broken local config refuses local pins, never guesses a node
        clashes, local, local_error = {}, None, exc
    else:
        local_error = None
    if model_key(model) in clashes:                 # the name is both a served model and a local pin: refuse, loudly
        exc = local_lane.LocalConfigError(f"local pin name {model!r} on node {clashes[model_key(model)]} collides with "
                                          "a served or reserved model name; rename the alias", clashes[model_key(model)])
        return {"router": execution_routing.ROUTER, "error": misconfigured(model, exc)}
    if local is not None:
        return _choose_local(core, body, *local, client=client, conversation_id=conversation_id)
    # Accounts first: served_routes drops every Claude pair on a broken config, which would misreport a Claude model as
    # unknown. Only a Claude-shaped name is refused for it, so a broken Claude config never blocks a Codex pin.
    try:
        claude_accounts = core._vendor_accounts("claude", "claude", "claude-cli")
    except core.AccountsConfigError as exc:         # broken accounts config refuses Claude, never an ambient login
        if model.startswith("claude"):
            return {"router": execution_routing.ROUTER, "error": f"sub/{model}: {exc}"}
        claude_accounts = []
    try:
        codex_rows = core.codex_accounts()
    except core.AccountsConfigError as exc:         # the same for a broken Codex list: only a Codex model is refused
        if any(m == model for rows in ([r for x in (core.model_scores() or {}).get("models", []) for r in x.get("reach", [])],
                                       *core.table()["candidates"].values())
               for m in (r["model"] for r in rows if CLONED_PROVIDERS.get(r["provider"], r["provider"]) == "codex-cli")):
            return {"router": execution_routing.ROUTER, "error": f"sub/{model}: {exc}"}
        codex_rows = []
    pinnable = pinnable_models(core)
    model = served_alias(model, pinnable)
    provider = next((p for p, m in pinnable if m == model), None)
    if provider is None:
        if local_error:
            return {"router": execution_routing.ROUTER, "error": misconfigured(model, local_error)}
        names = [m for _, m in pinnable] + [local_lane.pin_id(m) for _, m in local_lane.pins()]
        return {"router": execution_routing.ROUTER, "client_error": True,
                "error": f"sub/{shown_pin(model)} is not a model this endpoint serves; pin one of: "
                         f"{', '.join(shown_pin(n) for n in names)}"}
    vendor = PIN_VENDORS[provider]
    family = vendor["family"]
    if provider == "claude-cli":
        accounts = claude_accounts
    else:
        accounts = codex_rows                       # one row, the default login, when no account is configured
    check, usable, why_not = _credentials(claude_bin, codex_bin), [], None
    for a in accounts:                              # an account that cannot run at all (no CLI, no home) is not ranked
        try:
            check(requested=a["provider"], target_model=model)
            usable.append(a)
        except execution_routing.CredentialsUnavailable as exc:
            why_not = why_not or exc
    if not usable:
        return {"router": execution_routing.ROUTER, "error": f"sub/{model}: {why_not}"}
    accounts = usable
    # The same input-fit gate core.resolve applies in execution mode: an assembled request's estimate must fit the
    # chosen lane's ceiling, or the CLI would truncate or reject the conversation after quota was committed to it.
    fit = request_fit(body)
    need = int(fit["input_tokens"])
    health = core.lane_health()
    cands = [{"lane": a["lane"], "provider": a["provider"], "model": model, "account": a["account"],
              "config_dir": a["config_dir"], "reserve": a["reserve"]} for a in accounts]
    ch_of = {id(c): core.candidate_health(c, health) for c in cands}
    byte_caps = core.lane_byte_ceilings()
    # core.resolve's execution ceiling: the codex-cli transport has its own (provider_ceiling_tokens), not the lane's.
    cap_of = lambda c: (int(core._context_cfg().get("provider_ceiling_tokens", {}).get("codex-cli", 200000))
                        if provider == "codex-cli" else core.lane_ceiling(c["lane"], model))
    too_big = []
    for c in cands:
        cap = cap_of(c)
        bcap = byte_caps.get(core._base_lane(c["lane"]))
        why = None
        if need > cap:
            why = f"turn ≈{need // 1000}k tokens exceeds {c['lane']} ceiling {cap // 1000}k"
        elif bcap is not None and int(fit["input_bytes"]) > int(bcap):   # resolve's byte gate, same table
            why = f"input estimate {fit['input_bytes']} bytes exceeds {c['lane']} byte ceiling {bcap}"
        if why:
            ch_of[id(c)] = {**ch_of[id(c)], "ok": False, "why": why}
            too_big.append(c)
    if cands and len(too_big) == len(cands):
        return {"router": execution_routing.ROUTER, "fit_blocked": True,
                "error": f"sub/{model}: the request (≈{need // 1000}k tokens) does not fit any {family} account's "
                         f"input ceiling ({ch_of[id(too_big[0])]['why']})"}
    floored = []
    if min_left_pct is not None:                   # the client's floor (x-cortados-min-left-pct): before ranking, only tightens
        readings = core.subscription_readings()
        for c in cands:
            why = floor.check(core, {**c, "codex_home": codex_home}, model, min_left_pct, readings) \
                if ch_of[id(c)].get("ok", True) else None
            if why:
                ch_of[id(c)] = {**ch_of[id(c)], "ok": False, "why": why}
                floored.append(c)
    ok_of = lambda c: ch_of[id(c)].get("ok", True)
    # Account choice is core's static ranking (core.resolve's unscored path): reserves spared while a non-reserve sibling
    # has room, then expiring credit first and scarce last, then configured order.
    for c in core.spared_reserves(cands, ok_of):
        ch_of[id(c)] = {**ch_of[id(c)], "ok": False, "why": f"reserve account; a non-reserve account has {model} with room"}
    demote, expiring = core.static_thresholds()
    base = {id(c): i for i, c in enumerate(cands)}
    ranked = sorted(cands, key=lambda c: core.static_scarcity_rank(ch_of[id(c)], demote, expiring) + (base[id(c)],))
    live = [c for c in ranked if ok_of(c)]
    excluded = [c for c in cands if not ok_of(c)]
    why_of = lambda c: ch_of[id(c)].get("why") or "capacity unavailable"
    if not live:
        # Name what actually excluded each account. Only an account that fit but had no capacity left (not one that was
        # too big, nor one whose cached reading came from a different login) is a reason to point at the API-credit
        # lane: when every account was excluded for fit, the same request would not fit api/ either.
        big = {id(c) for c in too_big}
        stale = [c for c in excluded if id(c) not in big and why_of(c).startswith("stale cross-account")]
        spent = [c for c in excluded if id(c) not in big and id(c) not in {id(s) for s in stale}]
        parts = []
        for label, group in (("no capacity left", spent), (f"request (≈{need // 1000}k tokens) too large", too_big),
                             ("usage reading came from a different login, awaiting a fresh sample", stale)):
            if group:
                parts.append(f"{label}: " + "; ".join(f"{c['provider']} ({why_of(c)})" for c in group))
        # The API-credit lane is Anthropic's: there is no api/ pin for a Codex model to point at.
        hint = f"; pin api/{model} to spend API credit instead" if spent and provider == "claude-cli" else ""
        return {"router": execution_routing.ROUTER, **({"quota_blocked": True} if floored else {}),
                "error": f"sub/{model}: no {family} subscription account can take this request ({' | '.join(parts)}){hint}"}
    v2 = None
    v2_rule = None
    if provider == "claude-cli" and core.scarcity_v2_cfg().get("enabled"):
        v2 = core.scarcity_v2_account_weights(model, live, conversation_id)
        if v2.get("error"):
            v2_rule = f"scarcity v2 pin: controller failed ({v2['error']}); today's ranking stands"
        elif v2.get("pick"):
            live.sort(key=lambda c: c["lane"] != v2["pick"])  # stable: remaining accounts keep static rank
            v2_rule = f"scarcity v2 pin: {v2['pick']} ({v2['why']})"
        else:
            v2_rule = f"scarcity v2 pin: {v2['why']}; today's ranking stands"
    chosen = {**live[0], "pool": ch_of[id(live[0])].get("pool")}
    if min_left_pct is not None:
        # Reserve the turn on the account that will execute it, atomically with its floor recheck (floor.reserve): a
        # concurrent request may have taken the last room since the filter above, so a refusal here is a quota refusal.
        route_id = f"execution:provider:pin:{uuid.uuid4().hex[:12]}"
        bound = _bind_codex(chosen, codex_home)
        why = floor.reserve(core, {**chosen, **bound}, model, min_left_pct, readings, conv=route_id)
        if why:
            return {"router": execution_routing.ROUTER, "quota_blocked": True,
                    "error": f"sub/{model}: {chosen['provider']}: {why}"}
    if min_left_pct is None:
        route_id = f"execution:provider:pin:{uuid.uuid4().hex[:12]}"
    # skipped has core.resolve's shape ({lane, model, pool, why}): core.footer and s1/outcome/run.py read it as dicts.
    skipped = [{"lane": c["lane"], "model": model, "pool": ch_of[id(c)].get("pool"), "why": why_of(c)} for c in excluded]
    route = {"band": "pin", "chosen": chosen, "answers": None, "subagents": 0, "verifier": False,
             "hard_rules": [f"pinned by the client: sub/{model}"] + [f"{c['provider']}: {why_of(c)}" for c in excluded],
             "skipped": skipped or None}
    if v2 is not None:
        route["hard_rules"].append(v2_rule)
        picked = {"lane": v2["pick"], "model": model} if v2.get("pick") else None
        route["scarcity_v2"] = core._scarcity_v2_record(
            {**v2, "route": picked, "pick": {"why": v2.get("why")}}, chosen)
    # engine_ms None, not 0: S1 was never asked, so the row carries no S1 latency (core.usage_summary skips pin rows).
    decision = {"answers": None, "degraded": False, "engine": "pin", "engine_ms": None}
    core.log_route(route_id, {"session_id": conversation_id, "platform": f"provider:{client}", "unit_kind": "interactive",
                              "actual_model": None,
                              "request": request_text(body.get("messages") or [], standalone=not body.get("tools"))[:8000]},
                   decision, route)
    return {"router": execution_routing.ROUTER, "provider": chosen["provider"], "model": model,
            "account": chosen["account"], "config_dir": chosen["config_dir"],
            "context_length": cap_of(chosen), "route_id": route_id, "api_request_id": "",
            "degraded": False, "band": "pin", "pinned": True, "decision": decision, "route": route,
            **({"min_left_pct": min_left_pct} if min_left_pct is not None else {}),
            **({"codex_home": bound["codex_login"]} if min_left_pct is not None and bound else {})}


# #170 amends #162 for child runs: bare model ids go through S1 with a family band floor,
# at least Sonnet for side queries. The subscription path below is the availability
# fallback, not the default. Without a run id, #162's original rule below still holds.
# Claude Code's side queries (#162). Its auto-mode safety classifier asks "may this Bash call run?" with a tool-less
# Messages request that names a bare Claude model (claude-sonnet-5 by default, CLAUDE_CODE_AUTO_MODE_MODEL or a
# server-configured one otherwise; querySource auto_mode, max_tokens 64, stop_sequences ["</block>"]). The model name is
# the only part of it the wire shows. Routed by S1 like any one-shot, these calls landed on whatever lane was cheapest:
# the API credit lane (whose every call the API rejected from 2026-11-27 19:30 ET, so Claude Code reported "claude-sonnet-5
# is temporarily unavailable" and refused Bash for as long as S1 kept choosing it), a Codex model or even a local one
# judging a Claude safety prompt. So a tool-less request naming a bare Claude model is served as a subscription pin on
# that model (choose_pinned: accounts, capacity, fit and the routes row as any sub/ pin), never S1, the API lane, Codex
# or a local model; when that model cannot take it, the next of SIDE_QUERY_FALLBACKS. The fallbacks are Claude models of
# at least the classifier's default tier, because the verdict decides whether a command runs unattended: never Haiku,
# never a non-Claude model. When none can take it the request is refused with the first model's reason (Claude Code
# retries and reports it), never routed elsewhere.
# The detection is deliberately broad: it applies to EVERY tool-less request naming a bare Claude id, not only the
# classifier's. The wire carries no field that tells the classifier apart (querySource stays in the client), and any
# such request is one the client meant for that Claude model: serving it on that model on the subscription is what the
# client asked for, while S1 could only move it to a model it did not name. A client that wants routing names `cortados`.
# The minimum tier holds for the named model too (fix round 1 of #162): a named model of a family below the
# classifier's default tier (SIDE_QUERY_BELOW_TIER: Haiku) is never tried, the request starts at the first fallback.
# Reason: the verdict decides whether a command runs unattended, and the model name is all the wire shows, so a
# request naming Haiku cannot be told apart from a classifier configured onto Haiku.
SIDE_QUERY_FALLBACKS = ("claude-sonnet-5-5", "claude-opus-5-5")
SIDE_QUERY_BELOW_TIER = ("haiku",)


def side_query_below_tier(model: str) -> bool:
    """True when `model` (a tables id) is of a Claude family below the side queries' minimum tier (rule above)."""
    return any(part in SIDE_QUERY_BELOW_TIER for part in model.casefold().split("-"))


def side_query_model(body: dict[str, Any]) -> str | None:
    """The Claude model a side query names (side-query rule above), as the tables' id, or None: a request with tools,
    a model that is not a bare `claude-…` id (`cortados`, `cortados@…`, `sub/…`, `api/…`, an alias such as `opus`), or
    none at all. `claude-opus-5-5[1m]` names claude-opus-5-5 (normalize_model drops the window suffix)."""
    if body.get("tools"):
        return None
    raw = body.get("model")
    if not isinstance(raw, str) or not pin_name_ok(raw):
        return None
    m = raw.strip().casefold()
    if m.endswith("]") and "[" in m:
        m = m[:m.rindex("[")].strip()
    if not m.startswith("claude-"):
        return None
    return normalize_model(m) or None


def choose_side_query(core, body: dict[str, Any], model: str, *, client: str, conversation_id: str,
                      claude_bin: str = "claude", codex_bin: str = "codex", min_left_pct: float | None = None,
                      codex_home: str | None = None, excluded: Callable[[str], bool] = lambda name: False
                      ) -> dict[str, Any]:
    """Route a side query (side-query rule above): `model` pinned on the Claude subscription lane, else each of
    SIDE_QUERY_FALLBACKS in turn; a named model below the minimum tier (Haiku) is skipped. A model the client excluded (x-cortados-exclude-model) is skipped, so a review's
    guarantee holds here too. The answer is the first route that resolves, or the first refusal (its flags kept, so the
    client gets its 400/413/429/503) when none does."""
    served = {m for p, m in pinnable_models(core) if p in CLAUDE_PROVIDERS}
    # A named model below the minimum tier is never tried (rule above): the request starts at the first fallback.
    order = [m for m in dict.fromkeys((model,) + SIDE_QUERY_FALLBACKS) if not side_query_below_tier(m)]
    first_error: dict[str, Any] | None = None
    for m in order:
        if m not in served:
            why = f"side query: {shown_pin(m)} is not a Claude model this endpoint serves"
        elif excluded(m):
            why = f"side query: {shown_pin(m)} is the excluded model (x-cortados-exclude-model)"
        else:
            r = choose_pinned(core, body, m, client=client, conversation_id=conversation_id, claude_bin=claude_bin,
                              codex_bin=codex_bin, min_left_pct=min_left_pct, codex_home=codex_home)
            if not r.get("error"):
                if m != model:
                    logger.warning("side query naming %s served on %s: %s", shown_pin(model), m,
                                   (first_error or {}).get("error", "the named model is unavailable"))
                return dict(r, side_query=model)
            if first_error is None:
                first_error = r
            continue
        if first_error is None:
            first_error = {"router": execution_routing.ROUTER, "error": why}
    logger.warning("side query naming %s refused: no Claude subscription model could take it", shown_pin(model))
    out = dict(first_error or {"router": execution_routing.ROUTER, "error": "side query: no Claude model is served"})
    # The client did not choose the model (Claude Code names its classifier's own), so an unserved name is not a
    # client error (400, never retried) but an unavailable route (503): fit and quota refusals keep their own flags.
    out.pop("client_error", None)
    return out


def _choose_local(core, body: dict[str, Any], node: dict[str, Any], entry: dict[str, Any], *, client: str,
                  conversation_id: str) -> dict[str, Any]:
    """The local-lane kind of a sub/ pin (choose_pinned's one branch for it): the node must answer /api/tags and list
    the model (no quota: available or not), the request must fit the model's configured context, and the opening
    request of a conversation is put on record as a routes row (engine `pin`, lane local-<node>). The lane is
    stateless, so every turn is checked again but only the opener is logged: one row per conversation, as other pins.
    Never a fallback: an unavailable node is an error the person sees, not a quiet hop to another model."""
    pin = local_lane.pin_id(entry)
    try:
        tags = local_lane.probe(node)
    except local_lane.LocalUnavailable as exc:
        return {"router": execution_routing.ROUTER, "error": f"sub/{pin}: {exc}; no other model was tried"}
    if not local_lane.lists(tags, entry["id"]):
        return {"router": execution_routing.ROUTER,
                "error": f"sub/{pin}: node {node['node']} does not list {entry['id']} (ollama pull it there); "
                         "no other model was tried"}
    need = local_lane.input_tokens(body, entry)      # request_fit's estimate, images as the model reads them (#125)
    if need > entry["context_length"]:
        return {"router": execution_routing.ROUTER, "fit_blocked": True,
                "error": f"sub/{pin}: the request (≈{need // 1000}k tokens) exceeds {entry['id']}'s configured "
                         f"context ({entry['context_length'] // 1000}k) on {node['lane']}"}
    chosen = {"lane": node["lane"], "provider": node["lane"], "model": entry["id"], "account": None,
              "config_dir": None, "reserve": False, "pool": None}
    route = {"band": "pin", "chosen": chosen, "answers": None, "subagents": 0, "verifier": False,
             "hard_rules": [f"pinned by the client: sub/{pin}"], "skipped": None}
    decision = {"answers": None, "degraded": False, "engine": "pin", "engine_ms": None}
    opener = not any(m.get("role") == "assistant" for m in body.get("messages") or [])
    route_id = f"execution:provider:pin:{uuid.uuid4().hex[:12]}" if opener else None
    if opener:
        core.log_route(route_id, {"session_id": conversation_id, "platform": f"provider:{client}",
                                  "unit_kind": "interactive", "actual_model": None,
                                  "request": request_text(body.get("messages") or [],
                                                          standalone=not body.get("tools"))[:8000]},
                       decision, route)
    return {"router": execution_routing.ROUTER, "provider": node["lane"], "model": entry["id"], "account": None,
            "config_dir": None, "context_length": entry["context_length"], "route_id": route_id,
            "api_request_id": "", "degraded": False, "band": "pin", "pinned": True, "decision": decision,
            "route": route, "local": {"node": node, "model": entry}}


def pick_local_reason(body: dict[str, Any], local: str | None) -> tuple[str, str | None]:
    """(bind reason, detector) of one turn of a local route pick: PICK_LOCAL_REASON (the orchestrator profile), or
    PICK_LOCAL_SENSITIVE_REASON when a sensitivity detector marks the request (E5: the sensitive rule wins, so the turn
    neither delegates nor runs a shell: read and plan only). The detectors are request_sensitivity's without S1 (a pick
    does not ask S1): the x-cortados-local: sensitive flag and the nodes' keyword lists; a detector that cannot answer
    ("unknown") counts as sensitive, the stricter choice. `prefer` is a cost preference and marks nothing."""
    why = request_sensitivity(body, {}, local)
    if why is None:
        return effect_boundary.PICK_LOCAL_REASON, None
    return effect_boundary.PICK_LOCAL_SENSITIVE_REASON, why


def choose_local_pick(core, body: dict[str, Any], pick: "Pick", *, client: str, conversation_id: str,
                      local: str | None = None, excluded: Callable[[str], bool] = lambda name: False
                      ) -> dict[str, Any]:
    """Serve a `local[:<models>]` route pick (E8, docs/ORCHESTRATOR-ROUTE-PICKER.md §4.5 and §5): the conversation's main
    loop runs on a local model under the orchestrator boundary profile (plan and delegate only), never on a cloud model.
    A pin over a set: the picked models in the order typed (bare `local`: every local pin, config order), and the first
    whose node answers the probe, lists the model, is not busy (this process's in-flight count, the gate's latest
    report) and fits the request (the model's context, the gate's memory) takes it. No quota, so no scarcity ranking.

    None can: refused, naming each picked model, its node and why, plus the widening line (E2's shape: 413 when every
    one is too large, else 503 with `pick_refused`). Nothing is tried on any other model, cloud or local.
    Logged as a pin row (engine `pin`, band `pin`) with the pick (core.log_route_pick), the rule
    `route pick <label> (orchestrator profile): …` and `boundary profile: <profile>`. The route carries `pinned` (the
    owner's choice: no reroute, no S1 continuation re-check, pin wording), PICK_LOCAL_KEY (server._in_window keeps the
    pick's identity, unlike a sub/ pin) and the bind reason (pick_local_reason), which fences every turn
    (effect_boundary.fenced)."""
    label = pick.label
    widen = pick_widen(pick)
    try:
        pins = local_pins(core)
    except local_lane.LocalConfigError as exc:      # a broken local config refuses, never guesses a node
        return {"router": execution_routing.ROUTER, "pick_refused": True,
                "error": f"route pick {label}: {misconfigured(label, exc)}; nothing ran on any other model"}
    by_id = {local_lane.pin_id(m): (n, m) for n, m in pins}
    wanted = list(pick.models) or list(by_id)
    tried: list[tuple[str, str, str]] = []           # (pin id, node id, why it was skipped)
    probes: dict[str, Any] = {}
    too_large = 0
    choice = None
    for pid in wanted:
        if pid not in by_id:
            tried.append((pid, "?", "no longer configured on the provider"))
            continue
        node, entry = by_id[pid]
        if excluded(pid) or excluded(entry["id"]):
            tried.append((pid, node["node"], "excluded by the client (x-cortados-exclude-model)"))
            continue
        nid = node["node"]
        if nid not in probes:
            try:
                probes[nid] = local_lane.probe(node)
            except local_lane.LocalUnavailable as exc:
                probes[nid] = exc
        got = probes[nid]
        why = None
        if isinstance(got, Exception):
            why = str(got)
        elif not local_lane.lists(got, entry["id"]):
            why = f"node {nid} does not list {entry['id']} (ollama pull it there)"
        elif local_lane.busy(node):
            why = f"node {nid} is busy (it already relays its {int(node.get('max_inflight') or 1)} turn(s))"
        elif local_lane.gate_busy(node) is not None:
            why = f"node {nid} is busy ({local_lane.gate_busy(node) or 'its gate is full'})"
        else:
            need = local_lane.input_tokens(body, entry)
            fit = local_lane.gate_fit(node, local_lane.request_tokens(body, entry))
            if need > entry["context_length"]:
                why = (f"the request (≈{need // 1000}k tokens) exceeds {entry['id']}'s configured context "
                       f"({entry['context_length'] // 1000}k)")
                too_large += 1
            elif fit is not None:
                why = f"node {nid}: {fit[1]}"
                too_large += fit[0] == "too_large"
        if why:
            tried.append((pid, nid, why))
            continue
        choice = (pid, node, entry)
        break
    if choice is None:
        parts = "; ".join(f"{pid} on node {nid}: {why}" for pid, nid, why in tried) or "no local model is configured"
        out = {"router": execution_routing.ROUTER, "pick_refused": True,
               "error": f"route pick {label}: no picked local model can take this conversation now ({parts}); nothing "
                        f"ran on any other model, local or cloud. Retry when the node is back, or widen: {widen}"}
        if tried and too_large == len(tried):
            out["fit_blocked"] = True
        return out
    pid, node, entry = choice
    reason, detector = pick_local_reason(body, local)
    profile = effect_boundary.profile_for(reason)
    chosen = {"lane": node["lane"], "provider": node["lane"], "model": entry["id"], "account": None,
              "config_dir": None, "reserve": False, "pool": None}
    rules = [f"route pick {label} {PICK_LOCAL_RULE}: {pid} on node {node['node']}",
             f"boundary profile: {profile}"]
    if detector:
        rules.append(f"route pick {label}: marked sensitive by {sensitive_notice.detector(detector)} (E5): read and "
                     "plan only, no delegation")
    rules += [f"route pick {label}: {p} on node {n} skipped: {why}" for p, n, why in tried]
    skipped = [{"lane": by_id[p][0]["lane"] if p in by_id else None, "model": p, "pool": None, "why": why}
               for p, _n, why in tried]
    route = {"band": "pin", "chosen": chosen, "answers": None, "subagents": 0, "verifier": False,
             "hard_rules": rules, "skipped": skipped or None}
    decision = {"answers": None, "degraded": False, "engine": "pin", "engine_ms": None}
    route_id = f"execution:provider:pin:{uuid.uuid4().hex[:12]}"
    core.log_route(route_id, {"session_id": conversation_id, "platform": f"provider:{client}", "unit_kind": "interactive",
                              "actual_model": None,
                              "request": request_text(body.get("messages") or [], standalone=not body.get("tools"))[:8000]},
                   decision, route)
    core.log_route_pick(route_id, label)
    logger.info("route pick %s: %s on node %s, %s profile", label, pid, node["node"], profile)
    return {"router": execution_routing.ROUTER, "provider": node["lane"], "model": entry["id"], "account": None,
            "config_dir": None, "context_length": entry["context_length"], "route_id": route_id,
            "api_request_id": "", "degraded": False, "band": "pin", "pinned": True, "decision": decision,
            "route": route, "local": {"node": node, "model": entry}, "bind_reason": reason, PICK_LOCAL_KEY: label}


def _excluded_route_usable(core, routes, body: dict[str, Any], claude_bin: str, codex_bin: str) -> bool | None:
    """Whether any excluded route would itself have served this request had it not been excluded: its binary on PATH,
    its lane (and pool) healthy by core.candidate_health, and the request within its token ceiling. That is a subset
    of resolve's fit gates: the byte ceilings and unknown-fit gates are skipped because no lane this endpoint serves
    has one today; give it them if `ceiling_bytes` ever gains a claude/codex entry. None when that cannot be told (an unknown lane, a broken
    accounts config, a failing health read): the caller then falls back to the coarser rule."""
    try:
        rows = [r for m in (core.model_scores() or {}).get("models", []) for r in m.get("reach", [])]
        rows += [r for band in core.table()["candidates"].values() for r in band]
        row_of: dict[tuple[str, str], dict[str, Any]] = {}
        for r in rows:
            row_of.setdefault((CLONED_PROVIDERS.get(r["provider"], r["provider"]), r["model"]), r)
        accounts = _accounts_by_provider(core)
        health = core.lane_health()
        check = _credentials(claude_bin, codex_bin)
        need = int(request_fit(body)["input_tokens"])
        usable = False
        for p, m in routes:
            row = row_of.get((_base_provider(p), m)) or {}
            acct = accounts.get(p)
            lane = acct["lane"] if acct else row.get("lane")
            if not lane:
                return None
            try:
                check(requested=p, target_model=m)
            except execution_routing.CredentialsUnavailable:
                continue
            c = {"lane": lane, "provider": p, "model": m,
                 **({"pool": row["pool"]} if row.get("pool") else {}),
                 **({k: acct[k] for k in ("account", "config_dir", "reserve")} if acct else {})}
            if not core.candidate_health(c, health).get("ok", True):
                continue
            cap = core.lane_ceiling(lane, m)
            if _base_provider(p) == "codex-cli":
                cap = int(core._context_cfg().get("provider_ceiling_tokens", {}).get("codex-cli", 200000))
            if need > cap:
                continue
            usable = True
        return usable
    except Exception:          # health is advisory here: never let it turn a routing answer into a crash
        return None


# #95: the soft model avoidance header (choose's `avoid_model`), and the route key that carries a relaxation's record.
AVOID_MODEL_HEADER = "x-cortados-avoid-model"
EXCLUDE_RELAXED_KEY = "exclude_relaxed"


def _clears_band(r: dict[str, Any]) -> bool:
    """Whether a select answer's model reaches the index S1's band requires (core.resolve takes the strongest available
    one when none does). An answer without both numbers (the unscored, degraded path) counts as clearing: nothing
    shows that the avoided model would do better, so the avoidance holds."""
    route = r.get("route") or {}
    idx, req = (route.get("chosen") or {}).get("index"), route.get("required_index")
    if not isinstance(idx, (int, float)) or not isinstance(req, (int, float)):
        return True
    return idx >= req


def vendor_pin(name):
    """Explicit vendor-qualified ids only: never steal an existing cloud or local pin."""
    prefix, sep, model = name.partition(":")
    lane = vendor_lanes_config.PIN_PREFIXES.get(prefix)
    return (lane, model) if sep and lane else None


def choose_vendor_pin(core, body, name, *, client, conversation_id):
    lane, model = vendor_pin(name)
    if body.get(NO_LOCAL_KEY):
        return {"client_error": True, "error": "vendor lanes serve Messages only"}
    cfg = vendor_lanes_config.load()[lane]
    if not cfg["pins"]:
        # Permanent until the owner turns the switch on: a client error, not a retryable 503 (R2 finding 6).
        return {"client_error": True, "error": f"vendor lane {lane}: pins switch off"}
    from cortados_router.provider import vendor_lane
    from cortados_router.provider.vendor_sandbox import LaneError, pin_client_error
    try:
        adapter = vendor_lane.adapter_for(lane, cfg)
        if not pin_name_ok(model) or model not in adapter.models():
            return {"client_error": True, "error": "vendor pin model-unavailable"}
    except LaneError as exc:
        if pin_client_error(exc.kind):
            return {"client_error": True, "error": f"vendor lane {lane}: {exc.kind}"}
        return {"error": "vendor pin model-unavailable"}
    except ImportError:
        return {"error": "vendor pin model-unavailable"}
    provider = vendor_lanes_config.PROVIDERS[lane]
    chosen = {"lane": lane, "provider": provider, "model": model, "account": None,
              "config_dir": None, "reserve": False, "pool": None}
    route = {"band": "pin", "chosen": chosen, "answers": None, "subagents": 0, "verifier": False,
             "hard_rules": ["vendor lane pinned by client"], "skipped": None}
    decision = {"answers": None, "degraded": False, "engine": "pin", "engine_ms": None}
    route_id = "execution:provider:pin:" + uuid.uuid4().hex[:12]
    core.log_route(route_id, {"session_id": conversation_id, "platform": f"provider:{client}",
                   "unit_kind": "interactive", "actual_model": None,
                   "request": request_text(body.get("messages") or [], standalone=not body.get("tools"))[:8000]},
                   decision, route)
    return {"router": execution_routing.ROUTER, "provider": provider, "model": model, "band": "pin",
            "pinned": True, "route_id": route_id, "vendor_lane": lane, "decision": decision, "route": route}


def child_model_band(core, model: str, *, side_query: bool) -> str:
    """A bare Claude family's table reference is a band hint, never a model filter."""
    family = model.split("-")[1]
    references = core.table()["tiering"]["band_references"]
    bands = [band for band, models in references.items()
             if any(ref.startswith("claude-" + family + "-") for ref in models)]
    if side_query:
        bands += [band for band, models in references.items()
                  if any(ref.startswith("claude-sonnet-") for ref in models)]
    if not bands:
        raise ValueError("no band reference for the named Claude family")
    return max(bands)


def choose(core, body: dict[str, Any], **kwargs) -> dict[str, Any]:
    """The request's routing decision on one set of model scores: served_routes(), execution_routing.select and every
    core.resolve() in it read the set the first read returned, even when a table refresh is published in between."""
    pin = getattr(core, "one_generation", None)
    with pin() if callable(pin) else contextlib.nullcontext():
        return _choose_pinned(core, body, **kwargs)


def _choose_pinned(core, body: dict[str, Any], *, run_id: str | None = None,
                   side_query_fallback: bool = False, safety_claude: bool = False, **kwargs) -> dict[str, Any]:
    """#170: only a child run's bare Claude ids are hints; explicit owner pins stay pins."""
    from cortados_router.provider import safety_filter, anthropic_wire
    preferred = safety_claude or safety_filter.prefers_claude(run_id)
    if preferred and not body.get("tools") and anthropic_wire.classifier_mark(body.get("messages") or [])[1] is not None:
        if sub_pin(body) or request_sensitivity(body, {}, kwargs.get("local")) is not None:
            return {"error": "safety check Claude fallback conflicts with explicit route policy"}
        minimum = child_model_band(core, SIDE_QUERY_FALLBACKS[0], side_query=True)
        window = kwargs.get("band_window") or (minimum, "R4")
        kw = dict(kwargs, band_window=(max(minimum, window[0]), max(minimum, window[1])))
        r = _choose(core, dict(body, model="cortados", **{NO_LOCAL_KEY: True, NO_API_LANE_KEY: True,
                    "_no_vendor_lanes": True}), safety_claude=True, **kw)
        if not r.get("error") and _base_provider(r.get("provider", "")) not in CLAUDE_PROVIDERS:
            return {"error": "no permitted Claude subscription safety check route"}
        # A remembered preference is still an initial side query, not a retry.
        # Keep its ordinary-error fallback, but never arm another attempt on a retry.
        pick = kwargs.get("route_pick")
        r["side_query_fallback_allowed"] = bool(run_id and not safety_claude and not side_query_fallback
            and not r.get("pinned") and not r.get("client_error")
            and request_sensitivity(body, r, kwargs.get("local")) is None
            and not (pick is not None and pick.restricts))
        return r
    named = side_query_model(dict(body, tools=[])) if run_id else None
    if not named:
        return _choose(core, body, **kwargs)
    logger.info("pin_demoted: %s", shown_pin(named))
    side = not body.get("tools")
    try:
        minimum = child_model_band(core, named, side_query=side)
    except (KeyError, ValueError):
        return {"router": execution_routing.ROUTER, "error": "child model band reference unavailable",
                "pin_demoted": named}
    window = kwargs.get("band_window")
    pick = kwargs.get("route_pick")
    if pick is not None:
        window = pick.window
    window = (max(minimum, window[0]), max(minimum, window[1])) if window else (minimum, "R4")
    scored_kwargs = dict(kwargs, band_window=window)
    if pick is not None:
        scored_kwargs["route_pick"] = Pick(window, pick.models, pick.star, pick.local, pick.label)
    routed_body = dict(body, model="cortados")
    r = ({"error": "scored lane unavailable"} if side and side_query_fallback else
         _choose(core, routed_body, **scored_kwargs))
    # #162's availability protection remains, but only AFTER normal S1/scarcity selection.
    # Never override a sensitive request or an explicit restricting pick with a cloud pin.
    if side and r.get("error") and not r.get("client_error") \
            and request_sensitivity(body, r, kwargs.get("local")) is None \
            and not (pick is not None and pick.restricts):
        excluded = {model_key(normalize_model(m.strip())) for m in
                    (kwargs.get("exclude_model") or "").split(",") if m.strip()}
        avoided = [normalize_model(m.strip()) for m in
                   (kwargs.get("avoid_model") or "").split(",") if m.strip()]
        avoided_keys = {model_key(m) for m in avoided}
        fallback_kwargs = {k: v for k, v in kwargs.items() if k in (
            "client", "conversation_id", "claude_bin", "codex_bin", "min_left_pct", "codex_home")}
        r = choose_side_query(core, body, named, **fallback_kwargs,
                              excluded=lambda model: model_key(model) in excluded | avoided_keys)
        if r.get("error") and avoided_keys:
            r = choose_side_query(core, body, named, **fallback_kwargs,
                                  excluded=lambda model: model_key(model) in excluded)
            if not r.get("error") and model_key(r.get("model")) in avoided_keys:
                relaxed = {"avoided": [shown_pin(m) for m in avoided],
                           "reason": "no other route available", "model": r["model"]}
                r = {**r, EXCLUDE_RELAXED_KEY: relaxed}
    r = dict(r, pin_demoted=named)
    r["side_query_fallback_allowed"] = bool(side and not r.get("pinned") and not r.get("client_error")
        and request_sensitivity(body, r, kwargs.get("local")) is None
        and not (pick is not None and pick.restricts))
    if r.get("route_id") and r.get("route"):
        route = dict(r["route"])
        route["hard_rules"] = list(route.get("hard_rules") or []) + ["pin_demoted: " + named]
        r["route"] = route
        _log_moved(core, body, r, client=kwargs["client"], conversation_id=kwargs["conversation_id"])
        # Rewriting the route clears auxiliary columns: persist the relaxation after the final rewrite.
        if r.get(EXCLUDE_RELAXED_KEY):
            core.log_exclude_relaxed(r["route_id"], r[EXCLUDE_RELAXED_KEY])
    return r


def _choose(core, body: dict[str, Any], **kwargs) -> dict[str, Any]:
    """_choose_route, and the burst cool-down's probe given back unless this decision really took the probed model."""
    from cortados_router.provider import cooldown
    token, r = object(), {}
    try:
        r = _choose_route(core, body, probe=token, **kwargs)
        return r
    finally:
        lane = ((r.get("route") or {}).get("chosen") or {}).get("lane")
        cooldown.release(token, None if r.get("error") else (str(lane), str(r.get("model"))))


def _choose_route(core, body: dict[str, Any], *, probe: object, client: str, conversation_id: str, claude_bin: str = "claude",
           codex_bin: str = "codex", exclude_model: str | None = None,
           min_left_pct: float | None = None, codex_home: str | None = None,
           local: str | None = None, workload: str | None = None,
           band_window: tuple[str, str] | None = None, route_pick: "Pick | None" = None,
           avoid_model: str | None = None, exclude_route: tuple[str, str] | None = None,
           safety_claude: bool = False) -> dict[str, Any]:
    """Route a new conversation. `band_window` (lo, hi; see BAND_HEADER, already validated by the caller) clamps S1's
    band; a pin ignores it. `route_pick` (a Pick from route_pick(), validated): its window is the band window, and a
    model set restricts the candidates to the selected models on every account and lane that serves them (_pick_route:
    E3 escalation, E2 refusals; docs/ORCHESTRATOR-ROUTE-PICKER.md). A pin ignores it too.
    Returns execution_routing.select's result: provider, model, route_id, band, … or error.
    A `sub/`-pinned request skips S1 (choose_pinned). `exclude_model` (the x-cortados-exclude-model header, a comma
    list) keeps the conversation off each listed model on every lane, so a review never runs on a model that wrote the
    code. `local` (the x-cortados-local header: LOCAL_MODES) marks the request for a node's sensitive model
    (sensitive_local); a pin ignores it (the person chose the model).
    `avoid_model` (the AVOID_MODEL_HEADER, a comma list; #95): the SOFT form of `exclude_model`, sent by a child task
    started with review_of / exclude_models. The listed models are left out while another route clears the band (its
    index reaches the required one); when none does, the best route with them is taken and the routes row records
    `exclude_relaxed` (core.log_exclude_relaxed): never a refusal. A sub/ pin naming one is refused, a vendor pin
    (`sub/cursor:<id>`, `sub/agy:<id>`) whose lane would serve one the same way. A model this
    endpoint does not serve is passed over (it cannot be routed to). Applied to S1 routing and the cost moves
    (auto_local, the API credit lane); the sensitive rule and a local route pick keep only the strict exclusion
    (privacy over review independence)."""
    if local is not None and local not in LOCAL_MODES:
        return {"router": execution_routing.ROUTER, "client_error": True,
                "error": f"{LOCAL_HEADER}: must be one of {', '.join(LOCAL_MODES)}"}
    if route_pick is not None:
        if band_window is not None and tuple(band_window) != route_pick.window:
            return {"router": execution_routing.ROUTER, "client_error": True,
                    "error": f"route pick {route_pick.label} and the band window ask for different windows"}
        band_window = route_pick.window           # one window: the pick's (route_pick() checked the band header)
    items =[i.strip() for i in (exclude_model or "").split(",") if i.strip()]
    excluded_models: list[str] = []
    for item in items:
        m = normalize_model(item)
        if m == "":
            # `api`, `sub/`, `api/`: a lane named without a model. Ignoring it would route the review freely, possibly onto
            # its builder's model, so it is refused like any other header that names no served model.
            return {"router": execution_routing.ROUTER, "client_error": True,
                    "error": f"x-cortados-exclude-model: {shown_pin(item)} names no model this endpoint serves; "
                             "the review could not be kept off it"}
        if m and m not in excluded_models:
            excluded_models.append(m)
    # Both identities of each name: the canonical one (a local alias and its tag are one model) and the plain model
    # key (what the name means on the served lanes), so neither recheck below can miss a model by spelling.
    excluded_keys = {canonical_model(m) for m in excluded_models} | {model_key(m) for m in excluded_models}
    hit = lambda name: bool({canonical_model(name), model_key(name)} & excluded_keys)
    names = ", ".join(shown_pin(m) for m in excluded_models)   # one model: exactly the single-model wording
    avoided_models: list[str] = []
    for item in [i.strip() for i in (avoid_model or "").split(",") if i.strip()]:
        m = normalize_model(item)
        if m == "":
            return {"router": execution_routing.ROUTER, "client_error": True,
                    "error": f"{AVOID_MODEL_HEADER}: {shown_pin(item)} names a lane, not a model"}
        if m and m not in avoided_models and not hit(m):
            avoided_models.append(m)
    avoided_keys = {canonical_model(m) for m in avoided_models} | {model_key(m) for m in avoided_models}
    hit_avoided = lambda name: bool({canonical_model(name), model_key(name)} & avoided_keys) if name else False
    hit_any = lambda name: hit(name) or hit_avoided(name)
    pinned = sub_pin(body)
    if pinned and not pin_name_ok(pinned):
        # #117 round 3: the body's model is client text; a pin with a control character (or too long) is refused
        # here, shown only through log_safe, so it never reaches a provider log line or error raw.
        return {"router": execution_routing.ROUTER, "client_error": True,
                "error": f"sub/{shown_pin(pinned)} is not a model name this endpoint could serve"}
    def avoided_pin_refusal(name: str) -> dict[str, Any]:
        # #95: a review pinned to the model that built the work is the one route the avoidance exists to prevent;
        # a pin is the client's explicit choice, so it is refused rather than relaxed. One wording for every pin kind.
        return {"router": execution_routing.ROUTER, "client_error": True,
                "error": f"sub/{shown_pin(name)} is a model this review must avoid ({AVOID_MODEL_HEADER}: it "
                         "built the work under review); pin another model or use cortados"}
    if pinned and vendor_pin(pinned) is not None:
        # The lane serves exactly vendor_pin()[1] (choose_vendor_pin's `model`), so both review checks compare that.
        if hit(vendor_pin(pinned)[1]):
            return {"client_error": True, "error": "vendor pin is the excluded model"}
        if hit_avoided(vendor_pin(pinned)[1]):
            return avoided_pin_refusal(pinned)
        return choose_vendor_pin(core, body, pinned, client=client, conversation_id=conversation_id)
    if pinned:
        # A friendly or undated name becomes its one pin name here, before the exclusion check, so that check sees the
        # model the pin means. A name that means nothing stays as typed: choose_pinned refuses it with the pinnable list.
        try:
            pinned = resolve_pin(core, pinned) or pinned
        except AmbiguousPin as exc:
            return {"router": execution_routing.ROUTER, "client_error": True, "error": str(exc)}
        if local:
            logger.info("%s: %s ignored: the request pins sub/%s", LOCAL_HEADER, local, pinned)
        if route_pick is not None:
            logger.info("route pick %s ignored: the request pins sub/%s", route_pick.label, pinned)
        elif band_window:
            logger.info("band window %s ignored: the request pins sub/%s", "-".join(band_window), pinned)
        if hit(pinned):
            return {"router": execution_routing.ROUTER, "client_error": True,
                    "error": f"sub/{shown_pin(pinned)} is the excluded model (x-cortados-exclude-model); pin another model or use cortados"}
        if hit_avoided(pinned):
            return avoided_pin_refusal(pinned)
        r = choose_pinned(core, body, pinned, client=client, conversation_id=conversation_id, claude_bin=claude_bin,
                          codex_bin=codex_bin, min_left_pct=min_left_pct, codex_home=codex_home)
        if not r.get("error") and hit_any(r.get("model")):
            # Defence in depth, as on the S1 path: the review guarantee must hold on what was selected, not only on
            # how the client spelled the pin.
            return {"router": execution_routing.ROUTER,
                    "error": f"internal: sub/{shown_pin(pinned)} resolved to the excluded model {shown_pin(r.get('model'))}; refused "
                             "(x-cortados-exclude-model)"}
        return r
    # The burst cool-down (provider/cooldown.py, docs/CODEX-BURST-LIMIT.md): a model a vendor rate-limited minutes ago
    # is avoided exactly as an avoid_model is, the soft form: left out while another route clears the band, and taken
    # (recorded as exclude_relaxed) when every qualifying route is cooling, never a refusal. A model whose window is over
    # takes one probe at a time (`probe`, released by _choose). After the pin branches
    # above on purpose: a pinned request is the person's choice and is neither moved nor refused for a cool-down.
    from cortados_router.provider import cooldown
    cooling = cooldown.avoid(probe)
    cooling_routes = [(lane, m) for lane, m in cooling if m != cooldown.LANE and not hit(m) and not hit_avoided(m)]
    cooling_models = sorted({m for lane, m in cooling_routes})
    # #198: a lane whose backend failed to start, all its models; AVOID_LANE_KEY names the one this very request met.
    down_lanes = sorted({lane for lane, m in cooling if m == cooldown.LANE}
                        | ({body[AVOID_LANE_KEY]} if isinstance(body.get(AVOID_LANE_KEY), str) else set()))
    named = side_query_model(body)
    if named and not (route_pick is not None and route_pick.restricts):
        sensitive = request_sensitivity(body, {}, local)
        if sensitive is None:
            return choose_side_query(core, body, named, client=client, conversation_id=conversation_id,
                                     claude_bin=claude_bin, codex_bin=codex_bin, min_left_pct=min_left_pct,
                                     codex_home=codex_home, excluded=hit)
        # A sensitive transcript keeps the sensitive routing (it must not leave for a cloud classifier unasked).
        logger.info("side query naming %s: sensitive (%s), routed as any request", shown_pin(named), sensitive)
    from cortados_router.provider import vendor_lane
    eligible = (frozenset() if body.get(NO_LOCAL_KEY) or body.get("_no_vendor_lanes")
                else vendor_lane.eligible_lanes(body))
    vendor_providers = set(vendor_lanes_config.PROVIDERS.values())
    eligible_providers = {vendor_lanes_config.PROVIDERS[lane] for lane in eligible}
    constraints: dict[str, Any] = {"allowed_routes": [p for p in served_routes(core)
        if p[0] not in vendor_providers or p[0] in eligible_providers]}
    # #143: the API credit lane competes as a scored candidate for a request it may take (api_lane_pairs). Added before
    # the exclusions below, so x-cortados-exclude-model keeps a review off a model on this lane too.
    constraints["allowed_routes"] += api_lane_pairs(core, body, constraints["allowed_routes"], local=local)
    if body.get("_vendor_lane_error") in ("not-signed-in", "timeout", "exec-failed", "bad-output",
            "model-unavailable", "rate-limited", "vendor-error", "too-large", "unsupported", "binary-missing",
            "settings-refused", "forbidden-env", "sandbox-unavailable"):
        constraints["notes"] = ["vendor lane: " + body["_vendor_lane_error"]]
    if excluded_models:
        constraints["excluded_routes"] = []
        for item in items:
            m = normalize_model(item)
            if not m:                              # `cortados`: names no model to stay off
                continue
            routes = [[p, r] for p, r in constraints["allowed_routes"] if model_key(r) == model_key(m)]
            if not routes and _is_local(m):
                continue                           # only a local model: S1 never routes there; auto_local checks it
            if not routes:
                # Loud beats silent: routing normally could land the review on its builder's model (e.g. a typo'd id).
                return {"router": execution_routing.ROUTER, "client_error": True,
                        "error": f"x-cortados-exclude-model: {shown_pin(item)} names no model this endpoint serves; "
                                 "the review could not be kept off it"}
            constraints["excluded_routes"] += [r for r in routes if r not in constraints["excluded_routes"]]
        constraints["notes"] = list(constraints.get("notes") or []) + [f"excluded by client: {names}"]   # select logs it with the route
    # Burst fallback is strict for one provider/account + model, unlike client model-wide exclusions.
    if exclude_route is not None:
        constraints.setdefault("excluded_routes", []).append(list(exclude_route))
    if safety_claude:
        constraints["allowed_routes"] = [p for p in constraints["allowed_routes"]
            if _base_provider(p[0]) in CLAUDE_PROVIDERS and not side_query_below_tier(p[1])]
        constraints["notes"] = list(constraints.get("notes") or []) + [
            "safety_content_filter: safety checks require Claude subscription"]
    strict_routes = list(constraints.get("excluded_routes") or [])
    all_avoided = avoided_models + cooling_models + [f"lane {lane}" for lane in down_lanes]
    # The lane comes from the provider's name, never from accounts.json: reading the accounts here let a broken Claude
    # section fail a Codex request during a Codex cool-down (review of 589bc8d, docs/CODEX-BURST-FIX-HANDBACK.md).
    def cooling_pair(provider, model):
        lane = provider_lane(provider)
        return lane in down_lanes or (lane, model) in cooling_routes
    avoid_routes = [[p, r] for p, r in constraints["allowed_routes"]
                    if (any(model_key(r) == model_key(m) for m in avoided_models) or cooling_pair(p, r))
                    and [p, r] not in strict_routes]
    # #198 review: a start outage may be the whole service's, not one account's. The one further attempt after it keeps
    # off the service's other accounts too while a route of another service is allowed; when none of those qualifies,
    # soft_fallback gives up this wider avoidance first, before the failed lane's own.
    service_wide: list[list[str]] = []
    retry_lane = body.get(AVOID_LANE_KEY) if isinstance(body.get(AVOID_LANE_KEY), str) else None
    if retry_lane:
        service = retry_lane.split("#", 1)[0]

        def same_service(provider) -> bool:
            lane = provider_lane(provider)
            return bool(lane) and lane.split("#", 1)[0] == service
        live = [[p, r] for p, r in constraints["allowed_routes"] if [p, r] not in strict_routes]
        if any(not same_service(p) for p, _ in live):
            service_wide = [x for x in live if same_service(x[0]) and x not in avoid_routes]
            avoid_routes += service_wide
    relaxed: dict[str, Any] | None = None       # set when the avoidance was given up (recorded on the routes row)
    if avoid_routes:
        constraints["excluded_routes"] = strict_routes + avoid_routes
        notes = list(constraints.get("notes") or [])
        if avoided_models:
            notes.append("avoided (built the work under review): " + ", ".join(shown_pin(m) for m in avoided_models))
        if cooling_models:
            notes.append("avoided (cooling down after a vendor rate limit, capacity error or stall): "
                         + ", ".join(shown_pin(m) for m in cooling_models))
        if down_lanes:
            notes.append("avoided (a backend failed to start): lane " + ", ".join(shown_pin(x) for x in down_lanes))
        if service_wide:
            notes.append("avoided (another account of the service whose backend failed to start): lane "
                         + ", ".join(sorted({shown_pin(str(provider_lane(p))) for p, _ in service_wide})))
        constraints["notes"] = notes

    def relax(reason: str) -> None:
        nonlocal relaxed
        constraints["excluded_routes"] = list(strict_routes)
        constraints["notes"] = list(constraints.get("notes") or []) + [f"avoidance relaxed: {reason}"]
        relaxed = {"avoided": [shown_pin(m) for m in all_avoided], "reason": reason}
    restrict = route_pick is not None and route_pick.restricts
    full_allowed = list(constraints["allowed_routes"])
    pick_models: tuple[str, ...] = ()
    base_notes = list(constraints.get("notes") or [])
    if restrict:
        if route_pick.local:                      # E8 (step 8): a local orchestrator, never a cloud model
            return choose_local_pick(core, body, route_pick, client=client, conversation_id=conversation_id,
                                     local=local, excluded=hit)
        pick_models = pick_star_models(core, route_pick.window) if route_pick.star else route_pick.models
        if not pick_models:
            # `*` with unreadable model scores: a dependency failed (503), never a guess at which models clear the band
            return {"router": execution_routing.ROUTER,
                    "error": f"route pick {route_pick.label}: the model scores cannot be read, so `*` cannot be "
                             "resolved; retry later, or name the models"}
        keys = {model_key(m) for m in pick_models}
        pairs = [p for p in full_allowed if model_key(p[1]) in keys]
        excluded_pairs = {tuple(p) for p in constraints.get("excluded_routes") or []}
        if avoid_routes and not [p for p in pairs if tuple(p) not in excluded_pairs]:
            # #95: the pick names only the models to avoid: the owner's pick wins over the soft avoidance.
            relax("the route pick names no other model")
            base_notes = list(constraints["notes"])
            excluded_pairs = {tuple(p) for p in strict_routes}
        if not [p for p in pairs if tuple(p) not in excluded_pairs]:
            # The selection names no route this endpoint can run (all excluded, or unserved since the pick was
            # parsed): the client's to change, as an exclusion that empties the pool (400).
            return {"router": execution_routing.ROUTER, "client_error": True,
                    "error": f"route pick {route_pick.label}: no route serves {', '.join(pick_models)}"
                             + (f" (the client excluded {names} via x-cortados-exclude-model)" if excluded_models else
                                "")}
        constraints["allowed_routes"] = pairs
        live_pairs = [p for p in pairs if tuple(p) not in excluded_pairs]
        base_notes += [f"route pick {route_pick.label}: {len(pick_models)} model{'s' if len(pick_models) != 1 else ''}"
                       f", {len(live_pairs)} route{'s' if len(live_pairs) != 1 else ''}"
                       + (f" ({', '.join(pick_models)})" if route_pick.star else ""),
                       # cost moves to a local node (auto_local, index_local) would move the main loop off the
                       # selected models for cost, which is what a pick forbids (doc §4.2); the sensitive rule still wins
                       "route pick: local cost routes not taken"]
        if local == "prefer":
            # Fix round 1, finding 1: `x-cortados-local: prefer` is the client's COST preference, not sensitivity; under
            # a restricted pick it moves nothing (doc §4.2). The sensitivity detectors (flag, keyword, S1) still win (E5).
            base_notes.append("route pick: x-cortados-local: prefer not taken (a cost preference)")
        constraints["notes"] = base_notes
    # The `local` header as the sensitive rule reads it: under a restricted pick only sensitivity moves a turn local.
    sensitive_local_header = None if restrict and local == "prefer" else local
    fit = request_fit(body)
    workload = workload_hint(workload)
    if workload:
        constraints["workload"] = workload      # select applies the table's workloads row (band cap, background)
    if band_window:
        constraints["band_window"] = tuple(band_window)   # core.resolve clamps S1's band into it, under the hard rules
    previous = previous_routes(client)
    # The client's floor bounds the switching margin (#132) and, since #143, the underuse split and the frontier
    # rules, so it is passed whenever the client sent one, not only with a previous route.
    hold_ok = floor_admits(core, min_left_pct, codex_home) if min_left_pct is not None else None

    # Fix round 1, finding 2 (#95): one S1 decision per request. The first select's answer (degraded too: the score
    # cache keeps only healthy ones) is reused by every later select here (the avoidance probe and relaxation, a pick
    # escalation, the API lane's re-route), so S1 timing out is never asked again within the request (core.decide).
    scored: dict[str, Any] = {}

    def select(**extra) -> dict[str, Any]:
        got = execution_routing.select(
            _NoClaudeWhenDegraded(core), prompt=request_text(body.get("messages") or [], standalone=not body.get("tools")),
            session_id=conversation_id, platform=PLATFORM, face="provider", entrypoint="provider", input_fit=fit,
            constraints=constraints,
            credential_resolver=_credentials(claude_bin, codex_bin), log_platform=f"provider:{client}",
            supports_accounts=True,   # this endpoint applies the routed account's login (server.Registry → bridge CLAUDE_CONFIG_DIR)
            **({"previous": previous} if previous else {}),
            **({"hold_ok": hold_ok} if hold_ok is not None else {}),
            **({"decision": scored["decision"]} if "decision" in scored else {}), **extra)
        if "decision" not in scored and isinstance(got.get("decision"), dict):
            scored["decision"] = got["decision"]
        return got

    def soft_fallback(r: dict[str, Any]) -> dict[str, Any]:
        # #95: without the avoided models nothing clears the band (or nothing is available at all). Asked once more
        # without them, unlogged, within the current allowed set (under a restricted pick: the pick's routes); taken
        # only when that answer IS an avoided model and it clears the band where the avoiding route did not (or the
        # avoiding select failed). Otherwise the avoiding answer stands.
        if not avoid_routes or relaxed is not None or not (r.get("error") or not _clears_band(r)):
            return r
        if service_wide:
            # Another account of the failed lane's service, before the failed lane itself: kept off only as long
            # as another service could serve.
            avoiding = constraints["excluded_routes"]
            narrow = [x for x in avoid_routes if x not in service_wide]
            constraints["excluded_routes"] = strict_routes + narrow
            alt = select(log=False)
            if (not alt.get("error") and [alt.get("provider"), alt.get("model")] in service_wide
                    and (r.get("error") or _clears_band(alt))):
                constraints["notes"] = list(constraints.get("notes") or []) + [
                    "service avoidance relaxed: no route of another service qualifies"]
                return select(**({"route_id": r["route_id"]} if r.get("route_id") else {}))
            constraints["excluded_routes"] = avoiding
        avoiding = constraints["excluded_routes"]
        constraints["excluded_routes"] = list(strict_routes)
        probe = select(log=False)
        constraints["excluded_routes"] = avoiding
        if (not probe.get("error") and [probe.get("provider"), probe.get("model")] in avoid_routes
                and (r.get("error") or _clears_band(probe))):
            relax("no other route available" if r.get("error") else "no other route clears the band")
            r = select(**({"route_id": r["route_id"]} if r.get("route_id") else {}))   # replaces the avoiding row
        return r
    r = select()
    if restrict:
        # E3 is judged on the pick's capability (the required index and the frontier flag of every selected model,
        # avoided ones included), which the avoidance does not change, so it is asked first: an escalation leaves the
        # pick, and the avoidance applies to the escalated pool as to any unrestricted route.
        short = pick_shortfall(core, pick_models, r.get("last_route") if r.get("error") else r.get("route"))
        if not short:
            # Fix round 1, finding 1 (#95): the soft fallback inside the pick's own routes, before a refusal (E2) is
            # final: a capable avoided model in the pick beats a weaker or spent other one, recorded as exclude_relaxed.
            r = soft_fallback(r)
        if short:
            # E3 (owner 2026-11-24): the turn needs more than every selected model can give (capability, judged on the
            # index and the frontier flag, never on availability), so the conversation escalates to the route normal
            # routing chooses without the model set: the same window, S1 answer and hard rules, every served model.
            # Decided here, at conversation open or fork, like every route. The API credit lane is left out of the
            # escalation: its relay passes the vendor's bytes through unchanged, so the escalation notice the owner
            # asked for could not lead its reply.
            req = ((r.get("last_route") if r.get("error") else r.get("route")) or {}).get("required_index")
            logger.info("route pick %s escalated: %s", route_pick.label, short[1])
            constraints["allowed_routes"] = [p for p in full_allowed if p[0] != API_PROVIDER]
            constraints["notes"] = base_notes + [f"route pick escalated: {short[1]}"]
            if avoid_routes and relaxed is not None:
                # The pick named only avoided models and was relaxed for them; the escalation leaves the pick, so the
                # avoidance applies again (its own soft fallback below may still relax it, recorded).
                relaxed = None
                constraints["excluded_routes"] = strict_routes + avoid_routes
                constraints["notes"] += ["avoidance re-applied: the route pick escalated"]
            r = soft_fallback(select(**({"route_id": r["route_id"]} if r.get("route_id") else {})))
            if not r.get("error"):
                r = {**r, PICK_ESCALATED_KEY: {"label": route_pick.label, "reason": short[0], "required": req}}
        elif r.get("error"):
            # E5 before E2 (fix round 1, finding 3): a request a sensitivity detector marks goes to the owner's machine
            # whatever the pick, so the sensitive rule is asked before the refusal is final, on the decision the
            # refused select made (no cloud route is chosen; nothing is written unless the move happens).
            moved = _pick_refused_sensitive(core, body, r, base_notes, client=client, conversation_id=conversation_id,
                                            excluded=hit, local=sensitive_local_header)
            if moved is None:
                # E2 (owner 2026-11-24): the selected models could meet the turn but none is usable now. Refused,
                # naming each route and why; never served on a model the owner did not pick.
                refused = pick_refusal(core, route_pick, live_pairs, r, body, claude_bin=claude_bin,
                                       codex_bin=codex_bin, min_left_pct=min_left_pct, codex_home=codex_home)
                if r.get("gate_blocked"):         # scarcity v2: the pick's routes are gated, a retryable refusal
                    return {**refused, **gate_refusal(r), "error": f"{refused['error']} ({r['error']})"}
                return refused
            r = moved
    else:
        r = soft_fallback(r)
    if not r.get("error") and r.get("provider") == API_PROVIDER:
        why = request_sensitivity(body, r, local)
        if body.get(NO_API_LANE_KEY):
            # Defence in depth (#179): the re-open of a conversation moved off the lane must never land back on it;
            # api_lane_pairs offered nothing, so a selection naming the lane is a fault. Routed again without it, under
            # the same route id, as a detector mark below is.
            logger.warning("api credit lane: %s selected the lane for a conversation moved off it; routed again "
                           "without the lane", r.get("route_id"))
            constraints["allowed_routes"] = [p for p in constraints["allowed_routes"] if p[0] != API_PROVIDER]
            r = select(route_id=r.get("route_id"))
        elif why is not None:
            # Defence in depth (#143): api_lane_pairs cleared the request before S1 answered; a detector that needs S1's
            # answers (the planned S1 signal) is asked here, and a marked request never stays on the API lane. Routed
            # again without the lane, under the same route id (the routes row is replaced, not duplicated).
            logger.info("api credit lane: %s marked by %s after routing; routed again without the lane",
                        r.get("route_id"), sensitive_notice.detector(why))
            constraints["allowed_routes"] = [p for p in constraints["allowed_routes"] if p[0] != API_PROVIDER]
            r = select(route_id=r.get("route_id"))
        else:
            r = {**r, "bind_reason": API_SCORED_REASON}
    if not r.get("error") and not restrict:
        # Not a pick's route: the switching margin remembers free choices (cost noise); a route the pick restricted or
        # escalated would hold the client's later unrestricted conversations (its subagents) on it.
        remember_route(client, r)
    if r.get("error") and r.get("gate_blocked"):
        r = {**r, **gate_refusal(r)}
    if r.get("error") and r.get("degraded"):
        r["error"] = ("S1 is unavailable, and a degraded scorer never defaults to Claude; no Codex lane survived either "
                      "(codex-cli missing from PATH, or its capacity spent). " + r["error"])
    if excluded_models and r.get("error"):
        # A 400 only when the exclusion caused the refusal: S1 was up (a degraded result fails on its own, Claude
        # being withheld) and an excluded route would itself have served the request. Otherwise (S1 down, codex-cli
        # missing, every lane spent) the failure is the server's and stays a 503 the client may retry later.
        usable = None if r.get("degraded") else _excluded_route_usable(
            core, constraints["excluded_routes"], body, claude_bin, codex_bin)
        if usable is None:
            usable = not r.get("degraded")     # cannot tell: fall back to "not degraded"
        if usable:
            r["error"] += f" (the client excluded {names} via x-cortados-exclude-model)"
            # Retrying with the same header cannot succeed, and a 503 would have the client CLI retry until it timed
            # out. It is the client's to change: 400.
            r["client_error"] = True
    elif excluded_models and model_key(r.get("model")) in excluded_keys:
        # Defence in depth: excluded_routes should already keep select off these models, but the review guarantee must
        # not rest only on set arithmetic in another module (an account-expanded provider, a clone added after the
        # allowlist filter, a future fallback). Refuse rather than serve a builder's own model.
        return {"router": execution_routing.ROUTER,
                "error": f"internal: routed to the excluded model {r.get('model')} ({r.get('provider')}); refused "
                         "(x-cortados-exclude-model)"}
    if not r.get("error"):
        # Decided once, from the request and S1's answers, before any rule binds it (#122 round 2): sensitivity is
        # never inferred from which rule moved the request, and it wins over the cost preference.
        sensitive = request_sensitivity(body, r, local)
        skipped: list[str] = []                    # why sensitive_local did not take it, as reason categories
        if not r.get("local"):                     # already moved: a pick's E2 path asked the sensitive rule itself
            r = sensitive_local(core, body, r, client=client, conversation_id=conversation_id, excluded=hit,
                                local=sensitive_local_header, why_out=skipped)
        if restrict and r.get("local"):
            # E5 (owner 2026-11-24): the sensitive rule wins over the pick; said on the routes row sensitive_local wrote.
            r = {**r, "route": {**(r.get("route") or {}), "hard_rules": list((r.get("route") or {}).get("hard_rules")
                                                                             or []) +
                                [f"route pick {route_pick.label} overridden: sensitive"]}}
            _log_moved(core, body, r, client=client, conversation_id=conversation_id)
        # A request a detector marked is the sensitive model's or the cloud's (with the notice), never a cost rule's
        # (#183). "unknown" is a detector that could not answer, not a mark: it keeps the cost rules.
        if not r.get("local") and not restrict and sensitive in (None, "unknown"):
            r = auto_local(core, body, r, client=client, conversation_id=conversation_id, excluded=hit_any)
        if r.get("local"):
            r = _stamp_sensitivity(r, sensitive)
            r = prefer_api_credit(core, body, r, client=client, conversation_id=conversation_id, excluded=hit_any)
        elif sensitive is not None:
            r = _stamp_cloud(r, sensitive, skipped)
    # A local route is the local rules' (their `excluded` callables above: auto_local and the API lane avoid these
    # models, the sensitive rule deliberately does not), so only a cloud route is checked here.
    if (not r.get("error") and not r.get("local")
            and (hit_avoided(r.get("model")) or cooling_pair(str(r.get("provider") or ""), r.get("model")))):
        if relaxed is None:
            # Defence in depth, as for the strict exclusion: an avoided model is served only by a recorded relaxation.
            return {"router": execution_routing.ROUTER,
                    "error": f"internal: routed to the avoided model {r.get('model')} ({r.get('provider')}) without "
                             f"a relaxation; refused ({AVOID_MODEL_HEADER})"}
        relaxed = {**relaxed, "model": r.get("model")}
        logger.info("%s relaxed: %s on %s (%s)", AVOID_MODEL_HEADER, relaxed["model"], r.get("route_id"),
                    relaxed["reason"])
        if r.get("route_id"):
            core.log_exclude_relaxed(r["route_id"], relaxed)   # a failed write is counted in router_db
        r = {**r, EXCLUDE_RELAXED_KEY: relaxed}
    if restrict and not r.get("error") and r.get("route_id"):
        # The routes row records the pick its route was chosen under (doc §6), after every rewrite of the row above
        # (escalation, a sensitive move). A failed write is counted in router_db and never fails the request.
        core.log_route_pick(r["route_id"], route_pick.label)
    if min_left_pct is not None and not r.get("error"):
        # The routed path's floor check runs on the account select chose (execution_routing ranks inside select); a
        # chosen account below the client's floor is refused like a spent one, never swapped for an unscored sibling.
        chosen = (r.get("route") or {}).get("chosen") or {}
        lane = chosen.get("lane")
        if lane and _floor_exempt(lane):
            return r                               # a local node spends no subscription quota: the floor does not apply
        bound = _bind_codex(floor_candidate(r), codex_home)
        why = floor.reserve(core, {**floor_candidate(r, codex_home), **bound}, r.get("model") or "", min_left_pct,
                            conv=r.get("route_id")) \
            if lane else "routed account unknown; cannot check x-cortados-min-left-pct"
        if why:
            return {"router": execution_routing.ROUTER, "quota_blocked": True,
                    "error": f"routed to {r.get('provider')}/{r.get('model')} on {lane}: {why}"}
        r["min_left_pct"] = min_left_pct           # the session keeps it: every continuation is rechecked under it
        if bound:
            r["codex_home"] = bound["codex_login"]  # the backend starts on exactly the home that was checked
    return r


# A routing body carrying this key came from a wire the local relay cannot serve (/v1/responses: local_lane relays the
# Anthropic Messages shape only), so auto_local leaves its route alone. Set by server.RESPONSES.routing_body.
NO_LOCAL_KEY = "_cortados_no_local"
# The routing body of a request whose backend just failed to start (#198): the lane to stay off, softly, as a cooling one.
# Not left to the cool-down alone: another request's successful start may have ended it meanwhile.
AVOID_LANE_KEY = "_cortados_avoid_lane"
# How long a node that failed its probe is not probed again for auto-routing. Reason: an asleep or off-tailnet Pro costs
# a full probe_timeout_s per probe, and without this every new S1-routed conversation would wait for it. A node refusing
# on battery or with the switch off answers at once, so this only bounds the slow case; turning the switch back on
# takes effect within this window. Pins never use it (a person who pins a model is told the node's state now).
AUTO_DOWN_S = 30.0
_auto_down: dict[str, float] = {}
# The reason category (why_category) of the probe failure that opened each node's AUTO_DOWN_S window, so a request skipped
# inside the window is told the same reason (switched off, on battery) as the one that probed (#124).
_auto_down_why: dict[str, str] = {}


def _node_why(node: dict[str, Any], entry: dict[str, Any], body: dict[str, Any],
              excluded: Callable[[str], bool], need: list) -> tuple[str | None, bool]:
    """The local guards every move to a node passes (auto_local, sensitive_local, refusal_route): the client did not
    exclude the model, the node is not inside its AUTO_DOWN_S window, it answers its probe (on the Pro the gate refuses
    that probe on battery or with the manual switch off) and lists the model, and the request fits the model's context.
    Returns (why not, or None; whether the reason is a gate 401). `need` caches the request's size across nodes."""
    pin = local_lane.pin_id(entry)
    if excluded(entry["id"]) or excluded(pin):
        return "excluded by the client (x-cortados-exclude-model)", False
    if _auto_down.get(node["node"], 0.0) > _now():
        return "probe failed within the last %gs" % AUTO_DOWN_S, False
    try:
        tags = local_lane.probe(node)
    except local_lane.LocalUnavailable as exc:
        _auto_down[node["node"]] = _now() + AUTO_DOWN_S
        _auto_down_why[node["node"]] = why_category(f"unavailable ({exc})")
        # A gate 401 is the provider's misconfiguration (token files out of step), not the node's state: it needs the
        # owner's attention, so it is a warning, where battery or a switched-off node is routine.
        return f"unavailable ({exc})", str(exc) == local_lane.GATE_REFUSED.format(node=node["node"])
    _auto_down.pop(node["node"], None)
    if not local_lane.lists(tags, entry["id"]):
        return f"does not list {entry['id']}", False
    full = local_lane.gate_busy(node)              # the gate's own admission limit (an MLX node's governor)
    if full:
        return f"node busy ({full})", False
    if entry.get("vision"):                        # images sized as the model reads them (#125), per model
        tokens = local_lane.input_tokens(body, entry)
    else:
        if not need:
            need.append(int(request_fit(body)["input_tokens"]))
        tokens = need[0]
    if tokens > entry["context_length"]:
        return f"request ≈{tokens // 1000}k tokens exceeds its {entry['context_length'] // 1000}k context", False
    room = local_lane.gate_fit(node, local_lane.request_tokens(body, entry))   # the gate's memory budget
    if room:
        return _room_why(room), False
    return None, False


def _room_why(room: tuple[str, str]) -> str:
    """local_lane.gate_fit's verdict as a skip reason."""
    return ("node busy (%s)" if room[0] == "busy" else "too large for the node (%s)") % room[1]


def _moved(r: dict[str, Any], node: dict[str, Any], entry: dict[str, Any], rule: str, *,
           reason: str) -> dict[str, Any]:
    """S1's route `r` moved to `entry` on `node`: the routes record names the local lane, S1's choice becomes runner_up,
    S1's own runner_up is kept as s1_runner_up and as a skipped entry, and `rule` joins the hard rules. Nothing is
    written here (_log_moved writes it), so a move that does not happen leaves no trace in the routes table.

    `reason` is WHICH automatic rule bound the conversation (an effect_boundary.BIND_PROFILES key: sensitive_flag,
    prefer, keyword, refusal, auto_route; the published index adds "index"), kept as the route's `bind_reason`. The
    route is the conversation's (server.LocalSession.route, kept across rebuilds), so every continuation carries it
    and the effect boundary picks the same profile on every turn. Required: a new caller must say why it binds."""
    old = r.get("route") or {}
    chosen = {"lane": node["lane"], "provider": node["lane"], "model": entry["id"], "account": None,
              "config_dir": None, "reserve": False, "pool": None}
    # runner_up is S1's choice (what runs when the node is not there); S1's own runner_up is not dropped: it is
    # kept as s1_runner_up and, so the routes row still shows it, as a skipped entry naming why.
    s1_runner_up = old.get("runner_up")
    skipped = list(old.get("skipped") or [])
    if isinstance(s1_runner_up, dict) and s1_runner_up.get("model"):
        skipped.append({"lane": s1_runner_up.get("lane"), "model": s1_runner_up.get("model"),
                        "why": "S1's runner_up (s1_runner_up), behind S1's choice the local lane replaced"})
    route = {**old, "chosen": chosen, "runner_up": old.get("chosen"), "s1_runner_up": s1_runner_up,
             "skipped": skipped or None, "hard_rules": list(old.get("hard_rules") or []) + [rule]}
    return {"router": r.get("router", execution_routing.ROUTER), "provider": node["lane"], "model": entry["id"],
            "account": None, "config_dir": None, "context_length": entry["context_length"],
            "route_id": r["route_id"], "api_request_id": r.get("api_request_id", ""), "degraded": False,
            "band": r.get("band"), "projection": r.get("projection"), "decision": r.get("decision"), "route": route,
            "local": {"node": node, "model": entry}, "bind_reason": reason}


def _log_moved(core, body: dict[str, Any], moved: dict[str, Any], *, client: str, conversation_id: str) -> None:
    """Rewrite the routes row S1's select wrote, under the same route_id, with what will run (_moved's record)."""
    core.log_route(moved["route_id"], {"session_id": conversation_id, "platform": f"provider:{client}",
                                       "unit_kind": "interactive", "actual_model": None,
                                       "request": request_text(body.get("messages") or [],
                                                               standalone=not body.get("tools"))[:8000]},
                   moved.get("decision") or {"answers": None, "degraded": False, "engine": "s1", "engine_ms": None},
                   moved["route"])


# ------------------------------------------------------------------------------------- API credit expiry preference
# #114: the pay-per-use Anthropic API lane spends only promotional credit (api_credits). Outside an api/ pin it is used
# for exactly one thing: when a counting grant expires within prefer_within_days (default 3: about the last tenth of a
# one-month grant, and long enough that the credit left can still be used at the pace local-eligible work arrives),
# a request a COST rule moved to a local model (R0 auto_route or the published index; never a sensitive bind, never
# the client's own x-cortados-local: prefer, never a request any sensitivity detector marked) runs on the API instead,
# so credit about to be lost does work the Pro would otherwise do. [ESCALATE] the exact rule: #114 says only "credit
# close to expiring may be preferred over local". Retired while selection.api_pacing is on (table v22, owner
# 2026-11-24): the grant is then paced to its stop line from day one as a scored pool (core.api_pace), not only in its
# last days and not only on local-bound work.
API_PROVIDER = "anthropic-api"
API_BIND_REASON = "api_credit_expiry"
API_PREFER_REASONS = ("auto_route", "index")
# #143 (owner 2026-11-23): the lane also competes as a scored candidate in core.resolve for normal work, whenever its
# grant has budget above the stop line (no expiry window). A conversation it wins carries this bind reason; every later
# turn passes api_continuation_admission like an expiry-preference conversation, without the expiry window.
API_SCORED_REASON = "api_credit_scored"
API_BIND_REASONS = (API_BIND_REASON, API_SCORED_REASON)
# #179: a routing body carrying this key is the re-open of a conversation the provider moved OFF the API credit lane
# (server.Handler._move_off_api: a later turn no longer passed api_continuation_admission, or the lane's key is held
# off). The lane never takes it: api_lane_pairs offers nothing, a selection naming the lane anyway is routed again
# without it (choose, the same routes row), and prefer_api_credit leaves a local route alone. Everything else of an
# opening's routing applies. The 401 hold alone would not do: a continuation gate failure can happen with the lane on.
NO_API_LANE_KEY = "_cortados_no_api_lane"


def api_lane_pairs(core, body: dict[str, Any], served, *, local: str | None,
                   now: float | None = None) -> list[tuple[str, str]]:
    """The API credit lane's (provider, model) pairs routing may offer core.resolve for this request (#143), or []. The
    lane never takes sensitive or local-only work (owner 2026-11-14): no x-cortados-local header (`sensitive` marks the
    request for the Pro, `prefer` is the client asking for local), a wire the API relay serves (no NO_LOCAL_KEY: the
    relay speaks Messages), and every sensitivity detector that can answer before S1 cleared it (request_sensitivity;
    doubt counts; choose re-asks with S1's answers). The lane must be on (api_credits.state: key, config, a counting
    grant more than an hour from expiry, budget left above the stop line, a writable ledger), and each Claude model is
    offered only when this opening turn's upper-bound cost (estimate_max_cost; `fallbacks` and unbounded content are
    refused there) fits under the stop line now. What S1 must say (no outward effect, blast radius 0-1, not degraded)
    is core.api_lane_refusal's. Never for the re-open of a conversation moved off the lane (NO_API_LANE_KEY, #179).
    Any error: [] (the lane is never offered on doubt; routing goes on without it)."""
    from cortados_router import api_credits
    try:
        if local is not None or body.get(NO_LOCAL_KEY) or body.get(NO_API_LANE_KEY) or sub_pin(body):
            return []
        if request_sensitivity(body, {}, None) is not None:
            return []
        st = api_credits.state(time.time() if now is None else now)
        if not st.get("on"):
            return []
        headroom = api_credits.turn_room_usd(st)       # the stop line, and the spend-by plan's day and hour
        out: list[tuple[str, str]] = []
        for model in sorted({m for p, m in served if _base_provider(p) in CLAUDE_PROVIDERS}):
            try:
                if api_credits.estimate_max_cost(body, model) <= headroom:
                    out.append((API_PROVIDER, model))
            except api_credits.Unbounded:
                return []                          # the request's own content is unbounded: no model can take it
        return out
    except Exception as exc:
        logger.warning("api credit lane not offered: %s", type(exc).__name__)
        return []


def api_model(core, r: dict[str, Any]) -> str | None:
    """The Claude model a route moved to the API runs on: S1's own choice when it was a Claude model (the route the local
    move replaced, its runner_up), else the Claude model the routing table lists for the band (capable by the table);
    None when the band lists none."""
    before = (r.get("route") or {}).get("runner_up") or {}
    if _base_provider(str(before.get("provider") or "")) in CLAUDE_PROVIDERS and before.get("model"):
        return str(before["model"])
    try:
        rows = core.table()["candidates"].get(r.get("band")) or []
    except Exception:
        return None
    for row in rows:
        if _base_provider(str(row.get("provider") or "")) in CLAUDE_PROVIDERS and row.get("model"):
            return str(row["model"])
    return None


def api_pacing_on(core) -> bool:
    """selection.api_pacing is on in the routing table (scarcity v2 §9 step 4, table v22): the API credit grant is paced
    to its stop line as a scored pool in core.resolve, and the 3-day expiry preference below is retired. A core without
    the flag's reader (an older core, a test double) is v21: off."""
    reader = getattr(core, "api_pacing_cfg", None)
    if reader is None:
        return False
    try:
        return reader() is not None
    except Exception as exc:                       # the table cannot be read: v21's rule stays, and the log says why
        logger.warning("api pacing flag unreadable (%s); the expiry preference stays as in v21", type(exc).__name__)
        return False


def prefer_api_credit(core, body: dict[str, Any], r: dict[str, Any], *, client: str, conversation_id: str,
                      excluded: Callable[[str], bool] = lambda name: False, now: float | None = None
                      ) -> dict[str, Any]:
    """`r` (a route `choose` moved to a local model), or the same decision moved to the API credit lane when all hold:
    the bind is a COST rule (API_PREFER_REASONS) of a request every sensitivity detector cleared (CLOUD_REROUTE_OK), the
    shared local admission still admits S1's decision (no outward effect, blast radius 0-1, not degraded), the lane is
    on and a counting grant expires within its prefer window (api_credits.state), the model (api_model) is not
    excluded, and this opening turn's upper-bound cost fits under the stop line now. Never for the re-open of a
    conversation moved off the lane (NO_API_LANE_KEY, #179). Anything else, or any error, leaves `r` exactly as it was
    (logged): the preference never blocks routing."""
    from cortados_router import api_credits
    try:
        if not r.get("local") or r.get("pinned") or body.get(NO_LOCAL_KEY) or body.get(NO_API_LANE_KEY) \
                or r.get("degraded"):
            return r
        if api_pacing_on(core):
            return r                               # retired by the grant's pacing (selection.api_pacing, table v22)
        if r.get("bind_reason") not in API_PREFER_REASONS or r.get(CLOUD_REROUTE_OK) is not True:
            return r
        ok, why = route_admission(r)
        if not ok:
            return r
        st = api_credits.state(time.time() if now is None else now)
        if not st.get("on") or not st.get("expiring_soon"):
            return r
        model = api_model(core, r)
        if not model:
            logger.info("api credit preference: no Claude model for band %s; %s stays local", r.get("band"),
                        r.get("route_id"))
            return r
        if excluded(model):
            logger.info("api credit preference: %s is excluded; %s stays local", shown_pin(model), r.get("route_id"))
            return r
        try:
            est = api_credits.estimate_max_cost(body, model)
        except api_credits.Unbounded as exc:
            logger.info("api credit preference: %s stays local: %s", r.get("route_id"), exc)
            return r
        if est > float(st.get("headroom_usd") or 0.0):
            logger.info("api credit preference: %s stays local: its upper-bound cost $%.2f is over the $%.2f left "
                        "under the stop line", r.get("route_id"), est, float(st.get("headroom_usd") or 0.0))
            return r
    except Exception as exc:                       # never let the preference break routing
        logger.warning("api credit preference skipped: %s", type(exc).__name__)
        return r
    old = r.get("route") or {}
    days = (float(st["grant"].get("spend_by", st["grant"]["expires_at"])) - (time.time() if now is None else now)) / 86400.0
    rule = (f"api credit expiry preference: grant pacing target in {days:.1f} days (within {st['prefer_within_days']:g}); "
            f"{API_PROVIDER}/{model} instead of {old.get('chosen', {}).get('model')} on {old.get('chosen', {}).get('lane')}")
    chosen = {"lane": API_PROVIDER, "provider": API_PROVIDER, "model": model, "account": None, "config_dir": None,
              "reserve": False, "pool": None}
    route = {**old, "chosen": chosen, "runner_up": old.get("chosen"),
             "hard_rules": list(old.get("hard_rules") or []) + [rule]}
    moved = {k: v for k, v in r.items() if k not in ("local", CLOUD_REROUTE_OK, sensitive_notice.DETECTOR_KEY,
                                                    "context_length")}
    moved.update(provider=API_PROVIDER, model=model, account=None, config_dir=None, route=route,
                 bind_reason=API_BIND_REASON)
    _log_moved(core, body, moved, client=client, conversation_id=conversation_id)
    logger.info("api credit preference: %s -> %s/%s (band %s)", r.get("route_id"), API_PROVIDER, model, r.get("band"))
    return moved


def api_continuation_admission(body: dict[str, Any], route: dict[str, Any] | None, *, local: str | None,
                               recheck: Callable[[dict, dict], tuple[bool, str]] | None,
                               now: float | None = None) -> tuple[bool, str]:
    """The continuation gate of a conversation routing bound to the API credit lane: moved there by prefer_api_credit
    (#114 review round 1) or won there as a scored candidate (API_SCORED_REASON, #143). (admitted, metadata reason),
    run by server.Handler._api_continuation_refused on EVERY later turn before it is forwarded. The opening's
    eligibility must still hold for this turn: no x-cortados-local mode (`sensitive` marks it for the Pro, `prefer` is
    the client asking for local), a wire the local relay serves (no NO_LOCAL_KEY), no sensitivity detector marking it
    (request_sensitivity; doubt counts), the lane on (api_credits.state: budget above the stop line, more than an hour
    before expiry), for an expiry-preference conversation a counting grant still inside its prefer window, and S1
    admitting this turn under the local gate (`recheck`: continuation_admission, no outward effect, blast radius 0-1,
    not degraded). Fails closed on anything else, including no `recheck` or a route bound by another rule."""
    from cortados_router import api_credits
    route = route if isinstance(route, dict) else {}
    if local is not None:
        return False, f"{LOCAL_HEADER}: {local} (the turn asks for a local model)"
    if body.get(NO_LOCAL_KEY):
        return False, "the turn came on a wire the local relay does not serve"
    sensitive = request_sensitivity(body, route, None)
    if sensitive is not None:
        return False, f"a sensitivity detector marked the turn ({sensitive_notice.detector(sensitive)})"
    st = api_credits.state(time.time() if now is None else now)
    if not st.get("on"):
        return False, f"the API credit lane is off: {st.get('reason')}"
    # A conversation the lane won as a scored candidate (#143) needs only the lane on (budget above the stop line);
    # one the expiry preference moved there keeps that preference's window. Any other bind is not this lane's.
    bind = route.get("bind_reason")
    if bind not in API_BIND_REASONS:
        return False, "the conversation was not bound to the API credit lane by routing"
    if bind == API_BIND_REASON and not st.get("expiring_soon"):
        return False, "no counting grant expires within the preference window any more"
    if recheck is None:
        return False, "this endpoint has no continuation re-check"
    if st.get("plan"):
        # The plan's limits last hours, not a retry: the conversation moves on instead of being refused at the reservation.
        room = api_credits.turn_room_usd(st)
        try:
            fits = room > 0 and api_credits.estimate_max_cost(body, str(route.get("model") or "")) <= room
        except api_credits.Unbounded:
            fits = True                                # the relay's own terminal refusal answers it, as before
        if not fits:
            return False, f"the turn does not fit the credit's spend-by plan now (${max(0.0, room):.2f} left this hour)"
    ok, why = recheck(body, route)
    if ok is not True:
        return False, f"S1 did not admit the turn for local-eligible work: {why}"
    return True, why


# ----------------------------------------------------------------------------------------------- local admission
# The S1 blast_radius levels that mean "no effect outside this machine" (core.ANCHORS["blast_radius"]): 0 "words only,
# nothing changes" and 1 "a bounded reversible workspace change". 2 ("a broad or difficult-to-reverse system change")
# is not bounded to the workspace and 3 is "law, money, production, or irreversible effects nearby", where core.resolve
# floors every outward request. Owner rule (Forest, 2026-11-13): the Pro's local models may take any band, sensitive
# and red-team work included, but only with no effect outside the Pro; the outward floor itself is core.resolve's.
LOCAL_BLAST_OK = (0, 1)


def local_admission(answers: Any, band: Any, degraded: Any) -> tuple[bool, str]:
    """THE gate for every AUTOMATIC move of a request to a local lane: (admitted, reason). The reason is metadata only
    (never request text), suitable for logs and the routes row.

    Callers: auto_local (a node's auto_route bands), sensitive_local (flag, prefer, keyword, the planned S1 signal),
    refusal_route (a refused opening turn), continuation_admission (every later turn of a conversation an automatic
    rule bound to a local lane; server.py), and index_local / _move_to_local (index-based local candidates). An explicit local pin (`sub/<local model or alias>`) is the client's choice and does not pass
    here. What the gate does not cover is per node and stays with the caller: the node's band list (auto_local), the
    wire (NO_LOCAL_KEY), and _node_why (exclusion, availability, the model listed, the context fit).

    Admitted only when ALL hold, and fails closed on anything else:
      degraded   exactly False (a degraded scorer is never local; None or a non-bool is not "not degraded")
      band       a non-empty string (a decision without a band is not a routed decision)
      answers    a dict holding `outward` exactly False (not 0, None or a string) and `blast_radius` exactly an int
                 (not a bool) in LOCAL_BLAST_OK. -1, 1.9, "1", True/False and a missing key are malformed: refused.
    `answers` are S1's raw answers (decision["answers"], after decide_s1's fail-up), not core.resolve's floored view."""
    if degraded is not False:
        return False, "S1 is degraded (a degraded scorer never routes local)" if degraded is True else \
            "S1's degraded flag is missing or malformed"
    if not isinstance(band, str) or not band:
        return False, "no band (S1 did not route this request)"
    if not isinstance(answers, dict):
        return False, "S1 gave no answers"
    if "outward" not in answers or "blast_radius" not in answers:
        return False, "S1 gave no outward / blast_radius answer"
    outward, br = answers["outward"], answers["blast_radius"]
    if outward is True:
        return False, "outward effect (S1 outward=true): never local"
    if outward is not False:
        return False, "S1's outward answer is malformed"
    if type(br) is not int:                          # bool is an int subclass: excluded by the exact type check
        return False, "S1's blast_radius answer is malformed"
    if br not in LOCAL_BLAST_OK:
        if br > max(LOCAL_BLAST_OK):
            return False, f"blast_radius {br} > {max(LOCAL_BLAST_OK)} (an effect outside the workspace)"
        return False, "S1's blast_radius answer is malformed"
    return True, f"no outward effect (blast_radius {br}, band {band})"


def route_admission(r: dict[str, Any] | None) -> tuple[bool, str]:
    """local_admission for a route or decision as routing builds them (execution_routing.select's result, a _moved
    route): S1's answers from r["decision"], the band from r["band"], degraded when either r or its decision says so.
    The decision's own flag must be present (exactly False); a route without a top-level flag defers to it."""
    r = r if isinstance(r, dict) else {}
    decision = r.get("decision") if isinstance(r.get("decision"), dict) else {}
    flags = [r.get("degraded", False), decision.get("degraded")]
    degraded = True if any(f is True for f in flags) else False if all(f is False for f in flags) else None
    return local_admission(decision.get("answers"), r.get("band"), degraded)


def _user_words(m: dict[str, Any]) -> str:
    """A user message's own words: its text blocks, client reminders removed."""
    return strip_injected("\n".join(b.get("text", "") for b in wire._blocks(m.get("content"))
                                     if isinstance(b, dict) and b.get("type") == "text"
                                     and isinstance(b.get("text"), str))).strip()


def _tool_result_text(block: dict[str, Any]) -> str:
    """A tool_result block's text (string content or its text blocks). Not stripped of <system-reminder> tags: a tool
    result is not the client's own wrapper, and a tag is exactly where an instruction could hide."""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "\n".join(b.get("text", "") for b in c
                         if isinstance(b, dict) and b.get("type") == "text" and isinstance(b.get("text"), str))
    return ""


# The scored text's budget. S1 reads at most core.decide_s1's 6000 characters of a request (CONTINUATION_SCORE_CAP).
# Review finding 3 (gpt-6.1-sol on f83b84a): cutting a long continuation to that cap (head and tail) left the middle of
# a long tool result unscored while the model still got all of it, so an instruction placed there passed. Now a
# continuation longer than the cap is scored in CHUNKS, every one of which must pass local_admission:
#   - the person's words (up to CONTINUATION_WORDS_CAP, head and tail) open every chunk, so S1 judges each piece of a
#     tool result as part of the request; words longer than that are also scored in full, in windows of their own;
#   - the new tool results are cut into windows that overlap by CONTINUATION_OVERLAP characters, so an instruction up
#     to that long which straddles a cut is whole in one window; every character is scored;
#   - at most CONTINUATION_MAX_CHUNKS S1 calls per turn (up to CONTINUATION_PARALLEL at once). Reason: each is one S1
#     call (core.S1_TIMEOUT_S bound), and the Studio's scorer serves every routing decision; 16 windows cover 65k to
#     90k characters of new tool results (a large file Read), more than that is refused (fail closed) rather than
#     scored in part. Chunking rather than failing closed at 6000: a tool loop routinely reads a file longer than
#     6000 characters, and refusing every such turn would make a local-bound coding conversation unusable.
CONTINUATION_SCORE_CAP = 6000
CONTINUATION_WORDS_CAP = 1500
CONTINUATION_OVERLAP = 400
CONTINUATION_MAX_CHUNKS = 16
CONTINUATION_PARALLEL = 4
TOOL_RESULTS_LABEL = "\n\n[tool results since the last turn]\n"
_CUT = "\n[...]\n"


def _head_tail(text: str, cap: int) -> str:
    if len(text) <= cap:
        return text
    if cap <= len(_CUT) + 2:
        return text[:max(cap, 0)]
    half = (cap - len(_CUT)) // 2
    return text[:half] + _CUT + text[len(text) - (cap - len(_CUT) - half):]


def _window_count(n: int, size: int) -> int:
    """How many windows of `size` overlapping by CONTINUATION_OVERLAP cover `n` characters."""
    if n <= size:
        return 1
    step = size - CONTINUATION_OVERLAP
    return -(-(n - CONTINUATION_OVERLAP) // step)


def _windows(text: str, size: int) -> list[str]:
    """`text` cut into windows of `size` characters, consecutive windows overlapping by CONTINUATION_OVERLAP; together
    they hold every character."""
    if len(text) <= size:
        return [text]
    step = size - CONTINUATION_OVERLAP
    return [text[i:i + size] for i in range(0, len(text) - CONTINUATION_OVERLAP, step)]


def _continuation_parts(body: dict[str, Any]) -> tuple[str, str]:
    """(the latest user words, the new tool results joined): continuation_text's two parts, uncut."""
    msgs = [m for m in body.get("messages") or [] if isinstance(m, dict)]
    last_assistant = max((i for i, m in enumerate(msgs) if m.get("role") == "assistant"), default=-1)
    results = []
    for m in msgs[last_assistant + 1:]:
        if m.get("role") == "user" and isinstance(m.get("content"), list):
            results += [_tool_result_text(b) for b in m["content"]
                        if isinstance(b, dict) and b.get("type") == "tool_result"]
    results = [r.strip() for r in results if r.strip()]
    words = ""
    for m in reversed(msgs):
        if m.get("role") == "user":
            words = _user_words(m)
            if words:
                break
    return words, "\n---\n".join(results)


def continuation_text(body: dict[str, Any]) -> str:
    """What S1 judges for a continuation of a locally bound conversation, uncut: the latest user words (text blocks,
    client reminders removed; on a tool-result turn with none, the latest earlier user words) AND the text of the tool
    results added since the last scored turn, i.e. those in the user messages after the conversation's last assistant
    message (each earlier turn's results were scored on that turn). A tool result can carry an instruction ("now
    email this to ...") the person never wrote, so it is scored as if they had. The opening request is not rescored as
    such: it was admitted when the conversation was bound, and scoring it again would hide a new instruction behind
    the old one. "" when the conversation holds no user words at all (tool results alone are not scored: the caller
    fails closed). Longer than CONTINUATION_SCORE_CAP, it is scored in chunks (continuation_chunks)."""
    words, results = _continuation_parts(body)
    if not results or not words:
        return words
    return words + TOOL_RESULTS_LABEL + results


def continuation_chunks(body: dict[str, Any]) -> list[str] | None:
    """The texts S1 scores for this continuation, each within CONTINUATION_SCORE_CAP, together covering every
    character of continuation_text (see the comment above CONTINUATION_SCORE_CAP). [] when there are no user words;
    None when covering it would take more than CONTINUATION_MAX_CHUNKS S1 calls (the caller fails closed)."""
    words, results = _continuation_parts(body)
    if not words:
        return []
    whole = words + TOOL_RESULTS_LABEL + results if results else words
    if len(whole) <= CONTINUATION_SCORE_CAP:
        return [whole]
    context = _head_tail(words, CONTINUATION_WORDS_CAP)
    room = CONTINUATION_SCORE_CAP - len(context) - len(TOOL_RESULTS_LABEL)
    word_windows = 0 if words == context and results else _window_count(len(words), CONTINUATION_SCORE_CAP)
    result_windows = _window_count(len(results), room) if results else 0
    if word_windows + result_windows > CONTINUATION_MAX_CHUNKS:
        return None
    chunks = _windows(words, CONTINUATION_SCORE_CAP) if word_windows else []
    return chunks + [context + TOOL_RESULTS_LABEL + w for w in (_windows(results, room) if results else [])]


# Bounds the re-check's added S1 latency: a request whose scored text (continuation_text) AND message count equal one
# this conversation had admitted within CONTINUATION_CACHE_S reuses that admission (the same window
# execution_routing.select caches a score for). The text alone is not the key: a new tool result changes the text, and
# a turn identical in words but later in the conversation (more messages) is a different turn, so both invalidate it;
# a client retrying the same request hits it. Only admissions are cached; a refusal is rescored every time.
CONTINUATION_CACHE_S = 180.0
_admitted: "OrderedDict[tuple[str, str, int], tuple[float, str]]" = OrderedDict()
_admitted_lock = threading.Lock()


def _score_chunk(core, text: str, band: Any) -> tuple[bool, str]:
    """One chunk through core.decide and local_admission: (admitted, metadata reason). Fails closed."""
    try:
        decision = core.decide(text, {"platform": PLATFORM, "unit_kind": "interactive"})
    except Exception as exc:                         # the scorer call failed: the same as a degraded scorer
        return False, f"S1 scoring failed ({type(exc).__name__})"
    if not isinstance(decision, dict):
        return False, "S1 gave no decision"
    deg = decision.get("degraded")
    return local_admission(decision.get("answers"), band, True if deg is True else False if deg is False else None)


def _score_chunks(core, chunks: list[str], band: Any) -> tuple[bool, str]:
    """Every chunk must pass; the first refusal found decides (the rest are cancelled where not started)."""
    if len(chunks) == 1:
        return _score_chunk(core, chunks[0], band)
    pool = ThreadPoolExecutor(max_workers=min(CONTINUATION_PARALLEL, len(chunks)),
                              thread_name_prefix="cortados-continuation")
    try:
        futures = {pool.submit(_score_chunk, core, c, band): i for i, c in enumerate(chunks)}
        why_ok = ""
        for fut in as_completed(futures):
            try:
                ok, why = fut.result()
            except Exception as exc:                 # fail closed, as _score_chunk does
                ok, why = False, f"S1 scoring failed ({type(exc).__name__})"
            if not ok:
                return False, f"{why} (part {futures[fut] + 1} of {len(chunks)})"
            why_ok = why
        return True, f"{why_ok} (all {len(chunks)} parts)"
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def continuation_admission(core, body: dict[str, Any], route: dict[str, Any] | None) -> tuple[bool, str]:
    """A continuation of a conversation an AUTOMATIC rule bound to a local lane (auto_local, sensitive_local,
    refusal_route): S1 scores this turn (continuation_text: the latest user words and the new tool results; longer
    than S1's input cap, every chunk of continuation_chunks, all of which must pass) through core.decide, the same
    scorer call and the same bounded timeout and retry as the opening's routing call (core.S1_TIMEOUT_S,
    S1_RETRIES), and local_admission judges the answers under the band the conversation was bound with. (admitted,
    metadata reason). Fails closed: no text to score, more than CONTINUATION_MAX_CHUNKS chunks, a degraded or failed
    scorer on any chunk, or any exception is not admitted. server.Handler runs it before every local dispatch of such
    a conversation; an explicit local pin (route["pinned"]) is never rescored. What the admitted turn's model then
    proposes is the effect boundary's (effect_boundary.py, applied by local_lane.serve).

    Not admitted, the turn is refused and the conversation stays bound (server.py). Moving the conversation to a cloud
    lane instead is #43's re-route seam (server.Handler._local_continuation_refused), not built here."""
    route = route if isinstance(route, dict) else {}
    text = continuation_text(body)
    if not text.strip():
        return False, "no user text to score on this turn"
    chunks = continuation_chunks(body)
    if chunks is None:
        return False, (f"this turn's new text is too long to score (more than {CONTINUATION_MAX_CHUNKS} "
                       f"S1 calls of {CONTINUATION_SCORE_CAP} characters)")
    if not chunks:
        return False, "no user text to score on this turn"
    key = (str(route.get("route_id") or ""), hashlib.sha256(text.encode()).hexdigest(),
           len(body.get("messages") or []))
    with _admitted_lock:
        hit = _admitted.get(key) if key[0] else None
        if hit and _now() - hit[0] < CONTINUATION_CACHE_S:
            return True, hit[1] + " (admitted earlier in this conversation)"
    ok, why = _score_chunks(core, chunks, route.get("band"))
    if ok and key[0]:
        with _admitted_lock:
            _admitted[key] = (_now(), why)
            _admitted.move_to_end(key)
            while len(_admitted) > 256:
                _admitted.popitem(last=False)
    return ok, why


def auto_local(core, body: dict[str, Any], r: dict[str, Any], *, client: str, conversation_id: str,
               excluded: Callable[[str], bool] = lambda name: False) -> dict[str, Any]:
    """S1's route `r`, or the same decision moved to a local node's auto_route model (local_lane.auto_routes) when every
    condition holds: local_admission admits S1's decision (not degraded, a band, no outward effect: outward exactly
    False, blast_radius exactly 0 or 1; a degraded decision keeps core's no-Claude rule and its route), the band is
    one the node lists, the request is on a wire the relay serves (no NO_LOCAL_KEY), and
    the local guards pass (_node_why: not excluded, node available and listing the model, request fits). The first
    node in config order that passes wins. A skip leaves `r` exactly as it was, with the reason logged; a broken local
    config skips too (logged as a warning), so a config error never blocks S1 routing. When moved, the routes row S1's
    select wrote is rewritten under the same route_id (_moved), so the record names what will run and loses nothing S1
    decided. When no manual auto_route takes it, the published proxy index gets its turn (index_local), behind the
    same early checks and the same admission."""
    if body.get(NO_LOCAL_KEY) or r.get("degraded") or not r.get("band") or not r.get("route_id"):
        return r
    try:
        targets = local_lane.auto_routes()
    except local_lane.LocalConfigError as exc:
        logger.warning("local auto-route skipped: local config error on node %s: %s", exc.node, exc)
        return r
    ok, why = route_admission(r)
    if not ok:
        logger.info("local auto-route not taken for %s: %s", r["route_id"], why)
        return r
    band = r["band"]
    need: list = []
    for node, entry, bands in targets:
        pin = local_lane.pin_id(entry)
        why, gate_refused = (f"band {band} is not in its auto_route bands", False) if band not in bands else \
            _node_why(node, entry, body, excluded, need)
        if why:
            logger.log(logging.WARNING if gate_refused else logging.INFO,
                       "local auto-route: %s/%s not taken for %s: %s", node["lane"], pin, r["route_id"], why)
            continue
        moved = _moved(r, node, entry,
                       f"local auto-route: band {band} is in {node['lane']}'s auto_route bands and the node is "
                       f"available; {pin} instead of {r.get('provider')}/{r.get('model')}", reason="auto_route")
        _log_moved(core, body, moved, client=client, conversation_id=conversation_id)
        logger.info("local auto-route: %s -> %s/%s (band %s)", r["route_id"], node["lane"], pin, band)
        return moved
    return index_local(core, body, r, client=client, conversation_id=conversation_id, excluded=excluded)
    return r


def _move_to_local(core, body: dict[str, Any], r: dict[str, Any], node: dict[str, Any], entry: dict[str, Any], *,
                   client: str, conversation_id: str, rule: str, chosen_extra: dict[str, Any] | None = None
                   ) -> dict[str, Any]:
    """S1's route `r` moved to `entry` on `node` for the index route (index_local), or `r` unchanged when the shared
    local admission gate (route_admission → local_admission) does not admit S1's decision. The gate is applied here,
    at the move itself, so no index-based path can reach a local lane around it. The move is _moved's record with
    `chosen_extra` (variant, index, provenance) on the chosen entry, written by _log_moved under the same route_id.
    The result is not `pinned`: an index-bound conversation is an automatic bind, so server.Handler re-checks every
    later turn (_local_continuation_refused → continuation_admission)."""
    ok, why = route_admission(r)
    if not ok:
        logger.info("local index route: %s/%s not taken for %s: %s", node["lane"], local_lane.pin_id(entry),
                    r.get("route_id"), why)
        return r
    moved = _moved(r, node, entry, rule, reason="index")
    if chosen_extra:
        moved["route"]["chosen"] = {**moved["route"]["chosen"], **chosen_extra}
    _log_moved(core, body, moved, client=client, conversation_id=conversation_id)
    logger.info("local index route: %s -> %s/%s (band %s)", r["route_id"], node["lane"], local_lane.pin_id(entry),
                r.get("band"))
    return moved


def _tag_key(tag: str | None) -> str:
    """An Ollama tag as the proxy table names it: case-insensitive, `:latest` optional (Ollama's implicit tag)."""
    t = str(tag or "").strip().casefold()
    return t[:-len(":latest")] if t.endswith(":latest") else t


def _variant_why(body: dict[str, Any], entry: dict[str, Any], v: dict[str, Any], *, asked: bool, room: bool
                 ) -> str | None:
    """Why the published-index variant `v` of node model `entry` cannot run this request, or None: the per-request
    part of the choice, shared by the index route (index_local) and the sensitive routes (choose_variant). Not the
    index itself: the index route requires it to clear, a sensitive route runs local in any band."""
    thinking = v.get("thinking")
    if thinking not in local_lane.VARIANT_THINKING:
        return f"unknown thinking {thinking!r}"
    if entry.get("thinking") == "passthrough":
        return "its node entry is thinking: passthrough, so the variant's thinking cannot be set"
    if asked and thinking != "on":
        return "the client asked for thinking: only a thinking variant matches what will run"
    if thinking == "on" and not room:
        return f"max_tokens {body.get('max_tokens')!r} < {local_lane.THINK_MIN_MAX_TOKENS}: no room to think and answer"
    return None


def _variant_index(v: dict[str, Any], use_case: str | None) -> Any:
    idx = v.get("index") or {}
    return idx.get(use_case, idx.get("general")) if use_case else idx.get("general")


def choose_variant(core, body: dict[str, Any], r: dict[str, Any], entry: dict[str, Any]
                   ) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """The node model `entry` for a SENSITIVE route (sensitive_local, refusal_route), with its published-index variant
    chosen per request by the index route's rules (_variant_why: passthrough, a client that asked for thinking, room in
    max_tokens), and the chosen-entry extras to record, or (entry, None) when the model has no eligible variant (its
    own `thinking` setting then applies, as before the index). A sensitive route runs local in any band, so the
    variant need not clear S1's required index; of the eligible ones it takes what the index route would (the lighter
    one whose index for S1's use case clears the required index), else the strongest (highest index: the request
    runs here whatever its band, so it gets the best this model has).

    Budget safeguard, independent of the published scores (review P2, round 2): a client that asked for thinking
    with max_tokens below local_lane.THINK_MIN_MAX_TOKENS has no variant that qualifies, and its thinking passed
    through unchanged would leave almost nothing for the answer (a 1900 budget of 2048). Such a request always runs
    with thinking forced off (`thinking_forced_off`: local_lane._node_body sends {"type": "disabled"}, and the #108
    empty-answer guard covers the turn) on the non-thinking variant when one is published, and its `variant_why` says
    which case applied: scores unreadable, a `thinking: passthrough` entry (overridden in this starving case only: a
    sensitive answer is never starved), no published variant, or no non-thinking variant."""
    asked = local_lane.client_asked_thinking(body)
    room = local_lane.think_budget(body.get("max_tokens")) is not None
    starving = asked and not room
    route = r.get("route") or {}
    use_case = (route.get("chosen") or {}).get("use_case")
    try:
        variants = (core.model_scores() or {}).get("local_models") or []
    except Exception as exc:                       # the generated scores unreadable: the model's own setting applies
        logger.warning("local variant: scores unreadable (%s); %s runs on its own thinking setting",
                       type(exc).__name__, local_lane.pin_id(entry))
        if starving:
            return _forced_off(r, entry, None, use_case, "the published scores are unreadable")
        return entry, None
    req = route.get("required_index")
    ok, matched = [], []
    for v in variants:
        if _tag_key(v.get("local_id")) != _tag_key(entry["id"]):
            continue
        matched.append(v)
        why = _variant_why(body, entry, v, asked=asked, room=room)
        if why:
            logger.info("local variant: %s not chosen for %s: %s", v.get("family"), r.get("route_id"), why)
            continue
        idx = _variant_index(v, use_case)
        ok.append((float((v.get("index") or {}).get("general") or 0.0), v,
                   idx if isinstance(idx, (int, float)) else None))
    if starving:                                   # ok is empty here: every variant wants thinking off or room for it
        if entry.get("thinking") == "passthrough":
            return _forced_off(r, entry, None, use_case,
                               "its node entry is thinking: passthrough, overridden so the answer is not starved")
        if not matched:
            return _forced_off(r, entry, None, use_case, "no published variant for this model")
        off = [v for v in matched if v.get("thinking") == "off"]
        if not off:
            return _forced_off(r, entry, None, use_case, "no published non-thinking variant for this model")
        return _forced_off(r, entry, max(off, key=lambda v: float((v.get("index") or {}).get("general") or 0.0)),
                           use_case, None)
    if not ok:
        return entry, None
    clears = sorted((o for o in ok if o[2] is not None and isinstance(req, (int, float)) and o[2] >= req),
                    key=lambda o: o[0])
    _, v, idx = clears[0] if clears else max(ok, key=lambda o: (o[2] if o[2] is not None else -1.0, o[0]))
    extra = {"variant": v["family"], "index": idx, "use_case": use_case, "proxy": True,
             "provenance": v.get("provenance"),
             "variant_why": "clears the required index" if clears else "the strongest eligible variant"}
    return {**entry, "variant": v["family"], "variant_thinking": v["thinking"]}, extra


FORCED_OFF_WHY = f"thinking requested but max_tokens < {local_lane.THINK_MIN_MAX_TOKENS}: served without thinking"


def _forced_off(r: dict[str, Any], entry: dict[str, Any], v: dict[str, Any] | None, use_case: str | None,
                case: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """choose_variant's budget safeguard: `entry` run with thinking forced off, on the non-thinking variant `v` when
    there is one, with the chosen-entry extras; `case` (why no variant is named) is appended to the reason."""
    why = FORCED_OFF_WHY + (f" ({case})" if case else "")
    logger.info("local variant: %s for %s: %s", v.get("family") if v else local_lane.pin_id(entry), r.get("route_id"),
                why)
    run = {**entry, "thinking_forced_off": True}
    extra: dict[str, Any] = {"thinking_forced_off": True, "variant_why": why}
    if v:
        idx = _variant_index(v, use_case)
        run.update(variant=v["family"], variant_thinking="off")
        extra.update(variant=v["family"], index=idx if isinstance(idx, (int, float)) else None,
                     use_case=use_case, proxy=True, provenance=v.get("provenance"))
    return run, extra


def index_local(core, body: dict[str, Any], r: dict[str, Any], *, client: str, conversation_id: str,
                excluded: Callable[[str], bool] = lambda name: False) -> dict[str, Any]:
    """S1's route `r`, or the same decision moved to a local model variant whose published proxy index clears it
    (local_models in the generated scores). Called by auto_local after its early checks (wire, degraded scorer, band,
    route id) and the manual auto_route rule.

    Qualifying is the cloud rule: the variant's index for S1's use case >= S1's required index for this request.
    Hard rules: the shared local admission gate (route_admission → local_admission: not degraded, a band, outward
    exactly False, blast_radius exactly 0 or 1), applied before any probe and again in _move_to_local; never R3/R4
    (local_lane.AUTO_ROUTE_BANDS); and core's face floor does not apply to a local lane
    (core.resolve exempts local the same way). The think variant needs max_tokens >= local_lane.THINK_MIN_MAX_TOKENS;
    a client that asked for thinking gets only the think variant (its turn thinks either way).
    Cost: a local lane spends no subscription quota (core.resolve's weight for local is 0), so a qualifying variant
    wins over S1's cloud choice, the lighter variant first (lower general index: the selection's "pay by general
    index" — the non-thinking variant also answers sooner). It is not taken when its node is busy
    (local_lane.busy, or its gate reports its admission limit reached: local_lane.gate_busy), down, does not list the
    model, the request outgrows the model's context or the memory its gate reports (local_lane.gate_fit), or the client
    excluded the model; then S1's route stands, with the skip logged (metadata only)."""
    route = r.get("route") or {}
    rid = r.get("route_id")
    skip = lambda what, why: logger.info("local index route: %s not taken for %s: %s", what, rid, why)
    band = r.get("band")
    req = route.get("required_index")
    use_case = (route.get("chosen") or {}).get("use_case")
    if band not in local_lane.AUTO_ROUTE_BANDS:
        return r                                   # R3/R4: outward, blast-radius-3 or escalation work never runs local
    ok, why = route_admission(r)                   # the shared gate, before any probe (_move_to_local applies it again)
    if not ok:
        skip("every local variant", why)
        return r
    if not isinstance(req, (int, float)) or not use_case:
        return r                                   # an unscored (table-fallback) route has no index to clear
    variants = (core.model_scores() or {}).get("local_models") or []
    if not variants:
        return r
    try:
        nodes = [n for n in local_lane.nodes() if n.get("index_route")]
    except local_lane.LocalConfigError as exc:
        logger.warning("local index route skipped: local config error on node %s: %s", exc.node, exc)
        return r
    asked = local_lane.client_asked_thinking(body)
    room = local_lane.think_budget(body.get("max_tokens")) is not None
    offers = []
    for n_i, node in enumerate(nodes):
        for e_i, entry in enumerate(node["models"]):
            for v in variants:
                if _tag_key(v.get("local_id")) != _tag_key(entry["id"]):
                    continue
                name = v.get("family")
                idx = _variant_index(v, use_case)
                why = _variant_why(body, entry, v, asked=asked, room=room)
                if why is None and (not isinstance(idx, (int, float)) or idx < req):
                    why = f"{use_case} index {idx} < required {req}"
                if why:
                    skip(f"{node['lane']}/{name}", why)
                    continue
                offers.append((float((v.get("index") or {}).get("general") or 0.0), n_i, e_i, node, entry, v, idx))
    offers.sort(key=lambda o: o[:3])
    need = None
    for _, _, _, node, entry, v, idx in offers:
        name, pin = v["family"], local_lane.pin_id(entry)
        what = f"{node['lane']}/{name}"
        if excluded(entry["id"]) or excluded(pin) or excluded(name):
            skip(what, "excluded by the client (x-cortados-exclude-model)")
            continue
        if _auto_down.get(node["node"], 0.0) > _now():
            skip(what, "probe failed within the last %gs" % AUTO_DOWN_S)
            continue
        if local_lane.busy(node):
            skip(what, f"node busy ({local_lane.inflight(node)} turn(s) in flight, max_inflight "
                       f"{node.get('max_inflight')})")
            continue
        try:
            tags = local_lane.probe(node)
        except local_lane.LocalUnavailable as exc:
            _auto_down[node["node"]] = _now() + AUTO_DOWN_S
            gate = str(exc) == local_lane.GATE_REFUSED.format(node=node["node"])
            logger.log(logging.WARNING if gate else logging.INFO,
                       "local index route: %s not taken for %s: unavailable (%s)", what, rid, exc)
            continue
        _auto_down.pop(node["node"], None)
        if not local_lane.lists(tags, entry["id"]):
            skip(what, f"does not list {entry['id']}")
            continue
        full = local_lane.gate_busy(node)          # the probe just refreshed the gate's report
        if full:
            skip(what, f"node busy ({full})")
            continue
        need = int(request_fit(body)["input_tokens"]) if need is None else need
        tokens = local_lane.input_tokens(body, entry) if entry.get("vision") else need   # #125: images as read
        if tokens > entry["context_length"]:
            skip(what, f"request ≈{tokens // 1000}k tokens exceeds its {entry['context_length'] // 1000}k context")
            continue
        room = local_lane.gate_fit(node, local_lane.request_tokens(body, entry))   # the gate's memory budget
        if room:
            skip(what, _room_why(room))
            continue
        chosen = route.get("chosen") or {}
        rule = (f"local index route: {name} {use_case} index {idx} ({v.get('provenance')}, {v.get('published')}) "
                f"clears the required {req}; a local lane spends no quota, so it is taken instead of "
                f"{r.get('provider')}/{r.get('model')} (cost {chosen.get('cost')})")
        return _move_to_local(core, body, r, node, {**entry, "variant": name, "variant_thinking": v["thinking"]},
                              client=client, conversation_id=conversation_id, rule=rule,
                              chosen_extra={"variant": name, "index": idx, "use_case": use_case, "proxy": True,
                                            "provenance": v.get("provenance"), "weight": 0.0, "cost": 0.0})
    return r


# ---------------------------------------------------------------------------------------------- sensitive requests
# The x-cortados-local request header (both wires; the MCP route_task/start_task `local` option sends it):
#   sensitive  the request is sensitive: run it on the node's `sensitive.model` when it is eligible (below)
#   prefer     "local if eligible": the same eligibility and model, recorded as a preference rather than a sensitivity
LOCAL_HEADER = "x-cortados-local"
LOCAL_MODES = ("sensitive", "prefer")
# HOOK for the planned S1 "sensitive" signal (not built): the name of the S1 answer that marks a request sensitive.
# None = not wired. When S1 learns the question, set this to its answers key; sensitive_trigger then reports rule "s1"
# for a request S1 marks, and every eligibility rule below applies to it unchanged.
S1_SENSITIVE_ANSWER: str | None = None


def latest_user_text(body: dict[str, Any]) -> str:
    """The text of the request's latest user turn (text blocks only, client reminders removed): what the keyword list is
    matched against. The system prompt is deliberately not matched: it is the client's fixed instructions plus project
    files (CLAUDE.md), the same for every conversation of a project, so one word there would send every conversation
    local; a tool result is not the person's words either."""
    for m in reversed(body.get("messages") or []):
        if not isinstance(m, dict) or m.get("role") != "user":
            continue
        c = m.get("content")
        if isinstance(c, str):
            return strip_injected(c)
        if isinstance(c, list):
            return strip_injected("\n".join(b.get("text", "") for b in c
                                             if isinstance(b, dict) and b.get("type") == "text"
                                             and isinstance(b.get("text"), str)))
        return ""
    return ""


def sensitive_trigger(body: dict[str, Any], r: dict[str, Any], section: dict[str, Any], local: str | None,
                      text: str | None = None) -> str | None:
    """Which trigger marks this request for `section`'s node: "flag" (x-cortados-local: sensitive), "prefer"
    (x-cortados-local: prefer), "keyword" (the latest user turn matches the node's keyword list), "s1" (the planned S1
    signal, S1_SENSITIVE_ANSWER), or None. A keyword list that cannot be read is a warning naming the file, never a
    term, and matches nothing.

    Precedence is TRIGGER_PRECEDENCE: every sensitivity detector is asked BEFORE the cost preference, so a request
    that is sensitive by any detector is bound as sensitive (sensitive profile, never re-routed to the cloud) even
    when it also carries `x-cortados-local: prefer` (#122 round 2: `prefer` returned first let a keyword-sensitive
    request take the cost profile and the node-error re-route to a cloud lane)."""
    if local == "sensitive":
        return "flag"
    try:
        if local_lane.keyword_match(section, latest_user_text(body) if text is None else text):
            return "keyword"
    except local_lane.KeywordListError as exc:
        logger.warning("sensitive: keyword list skipped: %s", exc)
    if _s1_marks_sensitive(r):
        return "s1"
    if local == "prefer":
        return "prefer"
    return None


# The order sensitive_trigger asks its triggers in: every sensitivity detector first, the cost preference last.
TRIGGER_PRECEDENCE = ("flag", "keyword", "s1", "prefer")


def _s1_marks_sensitive(r: dict[str, Any]) -> bool:
    ans = (r.get("decision") or {}).get("answers") or {}
    return bool(S1_SENSITIVE_ANSWER and ans.get(S1_SENSITIVE_ANSWER) is True)


# local_lane.CLOUD_REROUTE_OK: set True on a route `choose` moved to a local node only when every sensitivity detector
# cleared the request (request_sensitivity returned None).
CLOUD_REROUTE_OK = local_lane.CLOUD_REROUTE_OK


def request_sensitivity(body: dict[str, Any], r: dict[str, Any], local: str | None) -> str | None:
    """Whether the request is sensitive by ANY detector, independent of which rule binds it and of `prefer`: "flag"
    (x-cortados-local: sensitive), "keyword" (the latest user turn matches ANY node's keyword list), "s1" (the planned
    S1 signal), "unknown" (a detector could not answer: the local config or a keyword list unreadable; doubt counts as
    sensitive for the cloud re-route), or None (cleared by every detector). Logs metadata only, never text or terms."""
    if local == "sensitive":
        return "flag"
    if _s1_marks_sensitive(r):
        return "s1"
    try:
        targets = local_lane.sensitive_routes()
    except local_lane.LocalConfigError as exc:
        logger.warning("sensitive: cannot check the keyword lists (local config error on node %s): treated as "
                       "sensitive for any cloud re-route", exc.node)
        return "unknown"
    text = latest_user_text(body)
    doubt = False
    for _node, _entry, section in targets:
        try:
            if local_lane.keyword_match(section, text):
                return "keyword"
        except local_lane.KeywordListError:
            doubt = True
    return "unknown" if doubt else None


def _stamp_sensitivity(r: dict[str, Any], sensitive: str | None) -> dict[str, Any]:
    """A route `choose` moved to a local node, marked with request_sensitivity's verdict: CLOUD_REROUTE_OK only when
    every detector cleared the request. A request a detector positively marks that a COST-profile rule bound (auto_route
    or index after the sensitive move was not taken, or any future cost rule) takes that detector's bind reason instead,
    so the effect boundary gives it the sensitive profile: sensitivity wins over cost wherever the bind reason is read."""
    out = dict(r)
    out.pop(CLOUD_REROUTE_OK, None)
    out.pop(sensitive_notice.DETECTOR_KEY, None)
    if sensitive is None:
        out[CLOUD_REROUTE_OK] = True
        return out
    out[sensitive_notice.DETECTOR_KEY] = sensitive  # named by the server's notice if the node cannot take the turn
    if sensitive != "unknown" and effect_boundary.profile_for(out.get("bind_reason")) == effect_boundary.COST:
        logger.info("%s: route %s bound by %s is sensitive: sensitive profile", _rule_label(sensitive),
                    out.get("route_id"), out.get("bind_reason"))
        out["bind_reason"] = TRIGGER_REASONS.get(sensitive, sensitive)   # "s1": unknown there, the strictest profile
    return out


# #183 review round 4: sensitivity belongs to the conversation, not to one turn. Once any turn of a local conversation
# (automatically bound, or a local route pick: review round 5) is marked, its history holds that turn's text, so every
# later turn is treated as marked too, whatever its own header or keywords say: the conversation's route keeps the
# first detector here (server._turn_sensitivity), and the continuation reroute and the effect-boundary profile read it.
# A conversation opened from its history (a fork into another band window or pick, a re-open, a move) inherits it
# (inherited_sensitivity; server._open_conversation `inherited`). Never cleared while the conversation lives, also when
# the mark was a detector's doubt ("unknown"): fail closed.
SENSITIVE_TAINT_KEY = "sensitive_taint"


def inherited_sensitivity(r: dict[str, Any] | None) -> str | None:
    """The sensitivity mark a conversation's route carries for its whole history: the taint a marked later turn left
    (SENSITIVE_TAINT_KEY), else the opening turn's own detector (sensitive_notice.DETECTOR_KEY, "unknown" included),
    else None. A conversation opened from that history is routed as marked."""
    r = r or {}
    return r.get(SENSITIVE_TAINT_KEY) or r.get(sensitive_notice.DETECTOR_KEY) or None


def conversation_sensitivity(r: dict[str, Any], sensitive: str | None) -> str | None:
    """This turn's request_sensitivity verdict joined with the conversation's: a positive detector of this turn wins,
    else the taint the route keeps (SENSITIVE_TAINT_KEY, or the opening turn's own detector mark), else this turn's
    verdict ("unknown" or None)."""
    if sensitive not in (None, "unknown"):
        return sensitive
    return r.get(SENSITIVE_TAINT_KEY) or r.get(sensitive_notice.DETECTOR_KEY) or sensitive


def taint_route(r: dict[str, Any], sensitive: str | None) -> dict[str, Any] | None:
    """The route with the conversation's taint recorded for this turn's verdict, or None when nothing changes (no
    mark, or the same one kept). A positive detector replaces an earlier "unknown". The cloud re-route permission
    (CLOUD_REROUTE_OK) is dropped: it held only while every turn was cleared.

    Fail closed (#183 review round 5): "unknown" (a detector that could not answer: an unreadable keyword list or
    local config) taints too, and permanently, even when the doubt was transient and the next turn's detectors answer
    again. The turn whose text could not be checked stays in the history, so doubt counts for the whole
    conversation."""
    kept = r.get(SENSITIVE_TAINT_KEY)
    if sensitive is None or kept == sensitive or (kept not in (None, "unknown") and sensitive == "unknown"):
        return None
    if kept not in (None, "unknown"):
        return None                                  # the first positive detector is kept
    out = {k: v for k, v in r.items() if k != CLOUD_REROUTE_OK}
    out[SENSITIVE_TAINT_KEY] = sensitive
    return out


def _stamp_cloud(r: dict[str, Any], sensitive: str, skipped: list[str]) -> dict[str, Any]:
    """A cloud route `choose` kept for a request a detector marked (#124): the route carries sensitive_notice.ROUTE_KEY
    (the detector and why the Pro did not take it, categories only), which the server turns into the reply's notice and
    the route row's record. The reason is the first node's skip (sensitive_local's why_out); none recorded means no
    node was asked: a config error when a detector could not be read, else no sensitive model is configured."""
    why = skipped[0] if skipped else ("config_error" if sensitive == "unknown" else "not_configured")
    logger.warning("sensitive: route %s marked %s is served in the cloud by %s/%s: the Pro did not take it (%s)",
                   r.get("route_id"), sensitive_notice.detector(sensitive), r.get("provider"), r.get("model"),
                   sensitive_notice.reason(why))
    return {**r, sensitive_notice.ROUTE_KEY: sensitive_notice.mark(sensitive, why)}


def _skip_category(node: dict[str, Any], why: str | None) -> str:
    """why_category of a node skip; inside the node's AUTO_DOWN_S window, the category of the probe that opened it."""
    if (why or "").startswith("probe failed within"):
        return _auto_down_why.get(node.get("node"), "unavailable")
    return why_category(why)


def why_category(why: str | None) -> str:
    """A skip reason as routing writes it (_node_why, route_admission, the wire) -> a sensitive_notice.REASONS key.
    Matched on routing's own fixed wording; anything unrecognised is "unavailable"."""
    w = why or ""
    if w.startswith("excluded by the client"):
        return "excluded"
    if w.startswith("unavailable ("):
        if "local switch off" in w:
            return "switched_off"
        if "on battery" in w:
            return "on_battery"
        if "refused the provider token" in w:
            return "gate_token"
        return "unavailable"
    if w.startswith("probe failed within"):
        return "unavailable"
    if w.startswith("does not list"):
        return "model_missing"
    if w.startswith("node busy"):
        return "busy"
    if w.startswith("request ≈") or w.startswith("too large for the node"):
        return "too_large"
    if "/v1/responses" in w:
        return "responses_wire"
    if w.startswith("S1 is degraded") or w.startswith("S1's degraded flag"):
        return "s1_degraded"
    if w.startswith("outward effect") or w.startswith("blast_radius "):
        return "outward_effect"
    if w.startswith("no band") or w.startswith("S1 gave no") or w.startswith("S1's ") or "malformed" in w:
        return "not_admitted"
    return "unavailable"


# sensitive_trigger's rule -> the route's bind_reason (effect_boundary.BIND_PROFILES). "s1" (the planned S1 signal, not
# wired) is not a known reason yet, so it gets the strictest profile until it is added there.
TRIGGER_REASONS = {"flag": "sensitive_flag", "prefer": "prefer", "keyword": "keyword"}


def _not_admitted(r: dict[str, Any]) -> str | None:
    """route_admission as sensitive_local reads it: None when admitted, else why not."""
    ok, why = route_admission(r)
    return None if ok else why


def _rule_label(rule: str) -> str:
    return "local: prefer" if rule == "prefer" else f"sensitive: {rule}"


def sensitive_local(core, body: dict[str, Any], r: dict[str, Any], *, client: str, conversation_id: str,
                    excluded: Callable[[str], bool] = lambda name: False, local: str | None = None,
                    why_out: list[str] | None = None) -> dict[str, Any]:
    """S1's route `r`, or the same decision moved to a node's `sensitive.model` when a trigger marks the request
    (sensitive_trigger: flag, prefer, keyword) and it is eligible: on a wire the relay serves (no NO_LOCAL_KEY), with no
    effect outside this machine (local_admission; this also refuses a degraded scorer), and through the same local
    guards as auto_local (_node_why). Any band. The first node in config order that passes wins; the routes row is
    rewritten as auto_local does, with a `sensitive: <rule>` hard-rules entry. Every skip is logged as the rule and a
    metadata reason only, never the request text or the matched term.

    When the request is not moved but a node has `refusal_fallback` on and the request is eligible except for the
    node's live state, the route carries `refusal_fallback` (the candidate nodes, the conversation id and the client),
    which refusal_route reads if the cloud model refuses the opening turn.

    `why_out`, when given, receives each skip of a node a trigger marked as a reason category (why_category), or
    "config_error" / "not_configured" when no node could be asked: routing.choose's notice reason (#124)."""
    why_out = [] if why_out is None else why_out
    if r.get("error") or not r.get("route_id") or r.get("pinned"):
        return r
    try:
        targets = local_lane.sensitive_routes()
    except local_lane.LocalConfigError as exc:
        logger.warning("sensitive: skipped: local config error on node %s: %s", exc.node, exc)
        why_out.append("config_error")
        return r
    rid = r["route_id"]
    if not targets:
        if local:
            logger.info("%s not taken for %s: no local node has a sensitive section", _rule_label(
                "flag" if local == "sensitive" else local), rid)
        why_out.append("not_configured")
        return r
    static = "the request came in on /v1/responses (the local relay speaks Messages only)" \
        if body.get(NO_LOCAL_KEY) else _not_admitted(r)
    text = latest_user_text(body)
    need: list = []
    for node, entry, section in targets:
        rule = sensitive_trigger(body, r, section, local, text)
        if rule is None:
            continue
        why, gate_refused = (static, False) if static else _node_why(node, entry, body, excluded, need)
        if why:
            logger.log(logging.WARNING if gate_refused else logging.INFO, "%s: %s/%s not taken for %s: %s",
                       _rule_label(rule), node["lane"], local_lane.pin_id(entry), rid, why)
            why_out.append(_skip_category(node, why))
            continue
        pin = local_lane.pin_id(entry)
        run_entry, extra = choose_variant(core, body, r, entry)
        moved = _moved(r, node, run_entry,
                       f"{_rule_label(rule)}: no outward effect and {node['lane']} is available; {pin}"
                       f"{' (' + extra['variant'] + ')' if extra and extra.get('variant') else ''} instead of "
                       f"{r.get('provider')}/{r.get('model')} (band {r.get('band')})",
                       reason=TRIGGER_REASONS.get(rule, rule))
        if extra:
            moved["route"]["chosen"] = {**moved["route"]["chosen"], **extra}
        _log_moved(core, body, moved, client=client, conversation_id=conversation_id)
        logger.info("%s: %s -> %s/%s (band %s)", _rule_label(rule), rid, node["lane"], pin, r.get("band"))
        return moved
    if not static:
        cands = [{"node": n["node"], "model": e["id"]} for n, e, sec in targets
                 if sec["refusal_fallback"] and not excluded(e["id"]) and not excluded(local_lane.pin_id(e))]
        if cands:
            r = {**r, "refusal_fallback": {"targets": cands, "conversation_id": conversation_id, "client": client}}
    return r


def refusal_route(core, body: dict[str, Any], route: dict[str, Any] | None,
                  run: Callable[[dict[str, Any]], bool], why_out: list[str] | None = None) -> dict[str, Any] | None:
    """The opening turn of an S1-routed conversation was refused by its cloud model (server.py checks that it was the
    opening turn, on /v1/messages, with no tool run). Returns the route moved to a node's `sensitive.model`, or None.
    Eligibility was settled when the route was chosen (sensitive_local's `refusal_fallback` marker: no outward effect,
    not degraded, the client's exclusions) and local_admission is applied again to the route's own decision; here the
    node's live state is checked again (_node_why) and `run(moved)`
    must produce the local answer (True) before the routes row is rewritten, so a failed fallback leaves S1's record
    as it was. Logs the rule (`sensitive: refusal`) and metadata reasons only. `why_out`, when given, receives why the
    fallback was not taken as reason categories (why_category; "no_answer" when the local model gave none): the notice
    reason of the refusal the client then gets (#124)."""
    why_out = [] if why_out is None else why_out
    marker = (route or {}).get("refusal_fallback")
    rid = (route or {}).get("route_id")
    if not marker:
        logger.info("sensitive: refusal not taken for %s: not eligible when routed (no refusal_fallback node, an "
                    "outward effect, a degraded scorer, a pin, an exclusion or the /v1/responses wire)", rid)
        why_out.append("not_admitted")
        return None
    try:
        targets = local_lane.sensitive_routes()
    except local_lane.LocalConfigError as exc:
        logger.warning("sensitive: refusal not taken for %s: local config error on node %s: %s", rid, exc.node, exc)
        why_out.append("config_error")
        return None
    ok, why = route_admission(route)                 # the shared gate again: the marker alone is not admission
    if not ok:
        logger.info("sensitive: refusal not taken for %s: %s", rid, why)
        why_out.append(why_category(why))
        return None
    wanted = {(t.get("node"), t.get("model")) for t in marker.get("targets") or []}
    need: list = []
    for node, entry, section in targets:
        if not section["refusal_fallback"] or (node["node"], entry["id"]) not in wanted:
            continue
        pin = local_lane.pin_id(entry)
        why, gate_refused = _node_why(node, entry, body, lambda name: False, need)   # exclusions applied when routed
        if why is None:
            run_entry, extra = choose_variant(core, body, route, entry)
            moved = _moved(route, node, run_entry,
                           f"sensitive: refusal: {route.get('provider')}/{route.get('model')} refused the opening "
                           f"turn; no outward effect and {node['lane']} is available; {pin}"
                           f"{' (' + extra['variant'] + ')' if extra and extra.get('variant') else ''} instead "
                           f"(band {route.get('band')})", reason="refusal")
            if extra:
                moved["route"]["chosen"] = {**moved["route"]["chosen"], **extra}
            moved.pop("refusal_fallback", None)
            if run(moved):
                _log_moved(core, body, moved, client=marker.get("client") or "",
                           conversation_id=marker.get("conversation_id") or "")
                logger.info("sensitive: refusal: %s -> %s/%s", rid, node["lane"], pin)
                return moved
            why = "the local model gave no usable answer"
            why_out.append("no_answer")
        else:
            why_out.append(_skip_category(node, why))
        logger.log(logging.WARNING if gate_refused else logging.INFO, "sensitive: refusal: %s/%s not taken for %s: %s",
                   node["lane"], pin, rid, why)
    if not why_out:
        why_out.append("not_configured")             # no node of the marker has a refusal_fallback section now
    return None


def _now() -> float:
    return time.monotonic()


def _floor_exempt(lane: str) -> bool:
    """Lanes with no subscription quota: the client's floor is about subscription headroom only. A local node is named
    `local` on the S1-routed path and `local-<node>` (local_lane.LANE_PREFIX) on a local pin; the API credit lane
    (API_PROVIDER) is metered in dollars against its own stop line (api_credits)."""
    base = lane.split("#", 1)[0]
    return base == "local" or base.startswith(local_lane.LANE_PREFIX) or base == API_PROVIDER


def _bind_codex(cand: dict[str, Any], codex_home: str | None) -> dict[str, Any]:
    """For a Codex candidate: {"codex_login": <canonical home>} resolved once, now, from the provider's --codex-home.
    The floor checks that identity and the route carries it, so the backend starts on that very directory
    (server.Registry.new) and every continuation is checked against it, never re-resolved. {} for other providers."""
    if str(cand.get("provider") or "").split("#", 1)[0] != "codex-cli":
        return {}
    login = floor.executing_login({**cand, "codex_home": codex_home, "codex_login": None})
    return {"codex_login": login} if login else {}


def floor_candidate(route: dict[str, Any], codex_home: str | None = None) -> dict[str, Any]:
    """The executing account of a chosen route, in the shape floor.block reads (lane, provider, account, config_dir, and
    the provider's --codex-home for a Codex route)."""
    chosen = (route.get("route") or {}).get("chosen") or {}
    return {"lane": chosen.get("lane"), "provider": route.get("provider") or chosen.get("provider"),
            "account": route.get("account", chosen.get("account")),
            "config_dir": route["config_dir"] if "config_dir" in route else chosen.get("config_dir"),
            "codex_home": codex_home,
            # A conversation opened under a floor carries the canonical home its backend runs on: that is its identity.
            **({"codex_login": route["codex_home"]} if route.get("codex_home") else {})}


def floor_admits(core, min_left_pct: float, codex_home: str | None = None) -> Callable[[dict[str, Any]], bool]:
    """The client's quota floor as core.resolve's `hold_ok` (#132 review round 1): the switching margin holds a previous
    route only when its executing account passes floor.check under x-cortados-min-left-pct, the same check (same
    candidate shape, same Codex home binding) the chosen route then reserves atomically in choose. One usage reading
    for the whole decision. A floor-exempt lane (local, API credit) always passes."""
    readings: list[Any] = []

    def ok(cand: dict[str, Any]) -> bool:
        lane = cand.get("lane") or ""
        if not lane:
            return False
        if _floor_exempt(lane):
            return True
        if not readings:
            readings.append(core.subscription_readings())
        c = {"lane": lane, "provider": cand.get("provider"), "account": cand.get("account"),
             "config_dir": cand.get("config_dir"), "codex_home": codex_home}
        return floor.check(core, {**c, **_bind_codex(c, codex_home)}, cand.get("model") or "", min_left_pct,
                           readings[0]) is None
    return ok


def floor_turn(core, route: dict[str, Any] | None, min_left_pct: float, codex_home: str | None = None) -> str | None:
    """A continuation's paid turn under the floor: recheck and reserve its session's executing account (the one
    account this conversation runs on), before the turn is sent to the backend."""
    if not route or not ((route.get("route") or {}).get("chosen") or {}).get("lane"):
        return "the conversation's executing account is unknown; cannot check x-cortados-min-left-pct"
    if _floor_exempt(route["route"]["chosen"]["lane"]):
        return None
    if str(route.get("provider") or "").split("#", 1)[0] == "codex-cli" and not route.get("codex_home"):
        # A Codex continuation must name the home its backend was frozen on (server.Registry.new): resolving it again
        # could accept another login's reading for a backend still running on the first (Codex review fu2).
        return "the conversation's executing Codex home is unbound; cannot check x-cortados-min-left-pct"
    return floor.reserve(core, floor_candidate(route, codex_home), route.get("model") or "", min_left_pct,
                         conv=route.get("route_id"))
