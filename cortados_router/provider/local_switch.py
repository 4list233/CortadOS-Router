"""The local-models switch, seen and flipped from the provider: GET /v1/cortados/local and POST
/v1/cortados/local/switch (owner token, server.py). Each configured local node (local_lane.nodes) is asked through its
own local gate (local_gate.py, GET / POST local_gate.SWITCH_PATH) with the node's gate token, so the provider never
writes a node's switch file itself: the gate on the node does, through local_resources.set_local_switch.

What reaches a client is metadata the gate's answer is checked against, field by field (STATUS_FIELDS): never the
gate's raw text, the node's address, its token or a file path. A node that does not answer is reported as unreachable
(asleep, offline or the gate is down), with the exception type only. Stdlib only.
"""
from __future__ import annotations

import http.client
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from cortados_router.provider import local_lane

logger = logging.getLogger("cortados.provider.local_switch")

VIEW_PATH = "/v1/cortados/local"
SWITCH_PATH = "/v1/cortados/local/switch"
# One bound for a whole gate call, end to end (connect, headers and body share one monotonic deadline:
# local_gate.deadline_call), so a gate trickling bytes cannot stretch it. The gate's status reads pmset (its own 2 s
# cap) and Ollama's /api/ps (2 s end to end), so a healthy node answers in well under 6 s; an asleep node fails at the
# connect timeout (the node's connect_timeout_s, never more than this bound).
GATE_TIMEOUT_S = 6.0
GATE_MAX_BYTES = 65536
# POST SWITCH_PATH's body is {"node": "<id>", "on": true|false}: 1 KiB is ample (a larger one is refused unread), and
# it must arrive whole within SWITCH_BODY_DEADLINE_S, end to end (server._control_body).
SWITCH_MAX_BODY = 1024
SWITCH_BODY_DEADLINE_S = 5.0
POWER = {"ac", "battery", "unknown"}
OLLAMA = {"up", "unreachable", "unreadable"}       # the backend's reachability (the key predates vllm-mlx)
# The PC node's owner state (node_policy.WindowsIdlePolicy.status, #145); the Pro's gate sends none.
ACTIVITY = {"away", "present", "idle", "active", "fullscreen", "unknown"}
BACKENDS = {"ollama", "vllm-mlx", "strata"}
REASON_MAX = 200
MODEL_MAX = 200
MODELS_MAX = 32
# #187: a node that did not answer (503: asleep, offline, gate down) is not asked again on every poll. On 2026-12-02
# the Air's provider logged `node pc unreachable: TimeoutError` 3,607 times in three hours: every pulse pane (then
# every 30 s), dashboard tab (30 s) and route-options read asked the PC's gate afresh, each a GATE_TIMEOUT_S wait on
# a request thread (docs/POSTMORTEM-AIR-OVERLOAD-2026-12-02.md §3). After a failed probe the view answers from memory
# for NODE_BACKOFF_S, doubling per consecutive failure to NODE_BACKOFF_MAX_S, and says so in the row. 30 s: the
# dashboard's own cadence, so one failure costs at most one probe per dashboard tick however many pollers there are.
# 120 s: a node that wakes is shown within two minutes (the owner's "prompt" recovery) while a node that stays down
# costs one 6 s timeout per two minutes instead of twenty a minute. A gate that answered (502, 409) is cheap and its
# fix should show at once: no backoff. POST (the owner acting) always asks; success clears the hold.
NODE_BACKOFF_S = 30.0
NODE_BACKOFF_MAX_S = 120.0


class SwitchError(Exception):
    """A switch call that did not happen: `status` is the provider's HTTP answer, the message is for the client."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


class NodeBackoff:
    """Per node (id and address: a reconfigured node is asked again) the time of its last failed probe, how many
    failed in a row, the message to repeat, and until when the node is not asked. Thread-safe; in memory (a provider
    restart asks every node once more)."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, wall: Callable[[], float] = time.time):
        self._clock, self._wall = clock, wall
        self._lock = threading.Lock()
        self._nodes: dict[tuple[str, str], dict[str, Any]] = {}

    @staticmethod
    def _key(node: dict[str, Any]) -> tuple[str, str]:
        return (str(node.get("node")), str(node.get("base_url")))

    def held(self, node: dict[str, Any]) -> dict[str, Any] | None:
        """The row fields of a node not to be asked now ({error, backoff}), or None: ask it. When the hold has run
        out, this caller probes and the others asking meanwhile are held for the probe's own bound (GATE_TIMEOUT_S), so
        one wake-up does not become a burst of probes."""
        now = self._clock()
        with self._lock:
            e = self._nodes.get(self._key(node))
            if e is None:
                return None
            if now >= e["until"]:
                e["until"] = now + GATE_TIMEOUT_S
                return None
            left, ago = e["until"] - now, now - e["failed_mono"]
            n = e["failures"]
            return {"error": f"{e['error']}; not asked again for {left:.0f} s ({n} failed probe{'s' if n != 1 else ''} "
                             f"in a row, last {ago:.0f} s ago)",
                    "backoff": {"failures": n, "retry_in_s": round(left, 1), "last_failed_at": e["failed_at"]}}

    def failed(self, node: dict[str, Any], error: str) -> dict[str, Any]:
        """Record a probe that got no answer; returns the row's `backoff` field for the wait now starting."""
        now = self._clock()
        with self._lock:
            e = self._nodes.setdefault(self._key(node), {"failures": 0})
            e["failures"] += 1
            wait = min(NODE_BACKOFF_S * 2 ** (e["failures"] - 1), NODE_BACKOFF_MAX_S)
            e.update(until=now + wait, failed_mono=now, failed_at=round(self._wall(), 3), error=error)
            return {"failures": e["failures"], "retry_in_s": wait, "last_failed_at": e["failed_at"]}

    def ok(self, node: dict[str, Any]) -> int:
        """The node answered: forget it. Returns how many probes had failed in a row before (0: none)."""
        with self._lock:
            e = self._nodes.pop(self._key(node), None)
        return e["failures"] if e else 0


BACKOFF = NodeBackoff()


def _answered(node: dict[str, Any], backoff: NodeBackoff) -> None:
    """The node answered a probe or a switch: clear its record, and say so once when it had been failing."""
    before = backoff.ok(node)
    if before:
        logger.info("local switch: node %s reachable again after %d failed probe%s", node["node"], before,
                    "s" if before != 1 else "")


def _text(v: Any, cap: int) -> str | None:
    return v if isinstance(v, str) and 0 < len(v) <= cap and v.isprintable() else None


def _clean(data: Any) -> dict[str, Any]:
    """The gate's status answer, field by field: only known fields with the expected types and bounded printable text.
    Anything else is dropped (shown as unknown), never passed on as raw text."""
    d = data if isinstance(data, dict) else {}
    models = d.get("models_loaded")
    if isinstance(models, list):
        models = [m for m in (_text(x, MODEL_MAX) for x in models[:MODELS_MAX]) if m]
    else:
        models = None
    return {"switch": d.get("switch") if d.get("switch") in ("on", "off") else "unknown",
            "allowed": d.get("allowed") if isinstance(d.get("allowed"), bool) else None,
            "reason": _text(d.get("reason"), REASON_MAX),
            "power": d.get("power") if d.get("power") in POWER else "unknown",
            "training": d.get("training") if isinstance(d.get("training"), bool) else None,
            "ollama": d.get("ollama") if d.get("ollama") in OLLAMA else "unknown",
            "models_loaded": models,
            "backend": d.get("backend") if d.get("backend") in BACKENDS else "unknown",
            "capacity": _capacity(d.get("capacity")),
            # only a node with a node_policy (windows-idle) sends it (the PC); a missing or unknown word is left out
            **({"activity": d["activity"]} if d.get("activity") in ACTIVITY else {})}


def _capacity(c: Any) -> dict[str, Any] | None:
    """The gate's admission report (local_gate.GateServer.capacity), field by field: the limit (None: no governor) and
    in-flight count as small integers, the owner/pressure state as known words, the reason as bounded text, and the
    byte budget (reserved bytes, the budget in force and its free bytes, the token room alone and now) as non-negative
    integers (None: no governor)."""
    if not isinstance(c, dict):
        return None
    def count(v, top=10000):
        return v if isinstance(v, int) and not isinstance(v, bool) and 0 <= v <= top else None
    return {"limit": count(c.get("limit")), "inflight": count(c.get("inflight")),
            "owner": c.get("owner") if c.get("owner") in ("active", "idle") else None,
            "pressure": c.get("pressure") if c.get("pressure") in ("normal", "warn", "critical", "unknown") else None,
            "reason": _text(c.get("reason"), REASON_MAX),
            **{k: count(c.get(k), 2 ** 53) for k in ("reserved_bytes", "budget_bytes", "free_bytes", "fit_tokens",
                                                       "free_tokens")}}


def _gate_call(node: dict[str, Any], method: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """One request to the node's gate switch endpoint; the cleaned status, or SwitchError with a client-safe message."""
    nid = node["node"]
    if not node.get("token"):
        # Without a gate there is no switch endpoint; an unauthenticated request to a bare Ollama would be a 404 at best.
        raise SwitchError(409, f"local node {nid} has no local gate configured on the provider (token_file / "
                               "token_file_env in its ollama block); its switch can only be flipped on the node")
    conn = local_lane._connection(node["base_url"], node["connect_timeout_s"])
    raw = json.dumps(body).encode() if body is not None else None
    # The gate's own constant (local_lane imports it too) and its end-to-end deadline reader.
    from cortados_router.local_gate import SWITCH_PATH as gate_path, deadline_call

    def unreachable(exc: BaseException) -> None:
        logger.info("local switch: node %s unreachable: %s", nid, type(exc).__name__)
        raise SwitchError(503, f"local node {nid} unreachable ({type(exc).__name__}): it may be asleep or "
                               "offline, or its local gate is not running") from None

    try:
        try:
            status, data = deadline_call(conn, GATE_TIMEOUT_S, method, local_lane._prefix(node["base_url"]) + gate_path,
                                         body=raw, headers={"content-type": "application/json", **local_lane._auth(node)},
                                         max_bytes=GATE_MAX_BYTES, connect_s=node["connect_timeout_s"],
                                         on_connect_error=unreachable)
        except (OSError, http.client.HTTPException) as exc:
            logger.info("local switch: node %s gate did not answer: %s", nid, type(exc).__name__)
            raise SwitchError(503, f"the local gate on node {nid} accepted the connection but did not answer within "
                                   f"{GATE_TIMEOUT_S:g}s ({type(exc).__name__})") from None
    finally:
        conn.close()
    if status == 401:
        raise SwitchError(502, f"the local gate on node {nid} refused the provider's token (401): the provider's "
                               "token file does not match the gate's")
    if status == 404:
        raise SwitchError(502, f"the local gate on node {nid} has no switch endpoint (404): it runs an older "
                               "local_gate.py; restart the gate's LaunchAgent on the node with the new code")
    if status != 200:
        logger.warning("local switch: node %s gate answered HTTP %s", nid, status)
        raise SwitchError(502, f"the local gate on node {nid} answered HTTP {status}")
    try:
        parsed = json.loads(data)
    except ValueError:
        raise SwitchError(502, f"the local gate on node {nid} sent an unreadable answer") from None
    return _clean(parsed)


def _auto(node: dict[str, Any]) -> dict[str, Any] | None:
    a = node.get("auto_route")
    return {"model": local_lane.pin_id(a["model"]), "bands": list(a["bands"])} if a else None


def node_status(node: dict[str, Any], call: Callable = _gate_call, backoff: NodeBackoff | None = None) -> dict[str, Any]:
    """One node's row of the view: label, reachable, the gate's status fields and the node's auto_route setting. A node
    that gave no answer (503) is not asked again before its backoff runs out (#187): the row then repeats the last
    probe's error, says how long the hold is, and carries `backoff` {failures, retry_in_s, last_failed_at}."""
    backoff = BACKOFF if backoff is None else backoff
    row = {"node": node["node"], "label": node["label"], "auto_route": _auto(node),
           "models": [local_lane.pin_id(m) for m in node["models"]]}
    held = backoff.held(node)
    if held is not None:
        return {**row, "reachable": False, **held, **_clean(None)}
    try:
        st = call(node, "GET")
    except SwitchError as exc:
        out = {**row, "reachable": False, "error": str(exc), **_clean(None)}
        if exc.status == 503:
            out["backoff"] = backoff.failed(node, str(exc))
        return out
    _answered(node, backoff)
    return {**row, "reachable": True, "error": None, **st}


def view(config_path: str | None = None, call: Callable = _gate_call) -> dict[str, Any]:
    """GET /v1/cortados/local: every configured local node, asked in parallel (each bounded by GATE_TIMEOUT_S), through
    the process-wide BACKOFF: a node that did not answer is reported from memory until its hold runs out (#187).
    local_lane.LocalConfigError propagates: the server answers it like /v1/models does, without file paths."""
    nodes = local_lane.nodes(config_path)
    if not nodes:
        return {"nodes": [], "note": "no local node is configured on the provider (CORTADOS_LOCAL_RESOURCES_CONFIG)"}
    with ThreadPoolExecutor(max_workers=min(4, len(nodes))) as ex:
        rows = list(ex.map(lambda n: node_status(n, call, BACKOFF), nodes))
    return {"nodes": rows}


def switch(node_id: Any, on: Any, config_path: str | None = None, call: Callable = _gate_call,
           backoff: NodeBackoff | None = None) -> dict[str, Any]:
    """POST /v1/cortados/local/switch {"node", "on"}: set the node's switch through its gate and return its new row.
    SwitchError(400) for a malformed body, (404) for a node that is not configured, else the gate call's errors. The
    owner's POST always asks the node, backoff or not; its answer clears the hold, no answer (503) extends it."""
    backoff = BACKOFF if backoff is None else backoff
    if not isinstance(node_id, str) or not node_id.strip():
        raise SwitchError(400, 'body must be {"node": "<node id>", "on": true|false} (node missing)')
    if not isinstance(on, bool):
        raise SwitchError(400, 'body must be {"node": "<node id>", "on": true|false} ("on" must be true or false)')
    nodes = local_lane.nodes(config_path)
    node = next((n for n in nodes if n["node"].casefold() == node_id.strip().casefold()), None)
    if node is None:
        known = ", ".join(n["node"] for n in nodes) or "none"
        raise SwitchError(404, f"unknown local node {node_id.strip()[:40]!r} (configured: {known})")
    try:
        st = call(node, "POST", {"on": on})
    except SwitchError as exc:
        if exc.status == 503:
            backoff.failed(node, str(exc))
        raise
    _answered(node, backoff)
    logger.info("local switch: node %s set %s", node["node"], "on" if on else "off")
    return {"node": node["node"], "label": node["label"], "auto_route": _auto(node),
            "models": [local_lane.pin_id(m) for m in node["models"]], "reachable": True, "error": None, **st}
