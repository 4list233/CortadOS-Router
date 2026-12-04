"""Narrow one-off rules (#76, docs/CONNECTOR-BROKER.md 5.6).

After the owner approves the same call shape `suggest_after` times (3) the broker SUGGESTS a rule; only the owner's
`rule_accept` on `owner.sock` makes one. A rule lets an identical shape run without asking, bounded: exact server and
tool, every manifest-declared target field present with the identical canonical value, class `write` or `outward`
(never `destructive`, `spend` or an unknown tool), tier `owner-unattended`, run not tainted, `uses_left > 0`
(`max_uses`, 10), not past `max_age_s` (24 h). Everything is in memory only: a restart forgets every rule, suggestion
and count (D-B23). An outward rule-allowed call still needs the band floor (policy.py checks it before `use`).

OD-1 is open; this module implements its written defaults: approvals count across tasks within one boot; "identical"
means the declared target fields only; 3 / 10 / 24 h, owner-tunable within the bounds below.

Audit: `rule_suggested`, `rule_accepted`, `rule_used`, `rule_removed`, `rule_expired`, each durable before the state
change it records takes effect; `call_hash` on them is the SHA-256 of the canonical target values, never the values.
"""
import json
import threading
from collections import namedtuple

from cortados_router import connectors
from cortados_router.broker import audit, manifest as broker_manifest

RulesConfig = namedtuple("RulesConfig", "suggest_after max_uses max_age_s")
DEFAULTS = RulesConfig(3, 10, 86400)
_BOUNDS = {"suggest_after": (2, 100), "max_uses": (1, 100), "max_age_s": (1, 7 * 86400)}
RULE_TIER = "owner-unattended"
RULE_CLASSES = ("write", "outward")      # 5.6: never destructive, spend or an unknown tool
Shape = namedtuple("Shape", "server tool target key")   # target: {field: value}; key: canonical, hashable


class RuleError(Exception):
    """A fixed reason (docs/CONNECTOR-BROKER.md 12)."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def validate_config(value) -> RulesConfig:
    """The broker config's `rules` object; absent -> the defaults; anything else outside the bounds refuses."""
    if value is None:
        return DEFAULTS
    if type(value) is not dict or set(value) - set(_BOUNDS):
        raise RuleError("config_invalid:rules")
    out = DEFAULTS._asdict()
    for key, item in value.items():
        low, high = _BOUNDS[key]
        if type(item) is not int or not low <= item <= high:
            raise RuleError("config_invalid:rules")
        out[key] = item
    return RulesConfig(**out)


def _targets(manifest_value):
    """(server, tool) -> declared target fields, for tools that declare any."""
    out = {}
    for server in broker_manifest.validate_manifest(manifest_value)["servers"]:
        for tool in server["tools"]:
            if tool.get("targets"):
                out[(server["name"], tool["name"])] = tuple(tool["targets"])
    return out


class Rule:
    __slots__ = ("rule_id", "shape", "target_hash", "uses_left", "deadline", "accepted_at")

    def __init__(self, rule_id, shape, target_hash, uses_left, deadline, accepted_at):
        self.rule_id, self.shape, self.target_hash = rule_id, shape, target_hash
        self.uses_left, self.deadline, self.accepted_at = uses_left, deadline, accepted_at

    def __repr__(self):
        return "<Rule %s uses_left=%d>" % (self.rule_id, self.uses_left)


class Rules:
    def __init__(self, log, clock, manifest_value, config: RulesConfig):
        if not isinstance(config, RulesConfig):
            raise RuleError("config_invalid:rules")
        self._log, self._clock, self._config = log, clock, config
        self._targets = _targets(manifest_value)
        self._mu = threading.RLock()
        self._counts = {}           # shape key -> approvals seen this boot
        self._suggested = {}        # rule_id -> (shape, target hash, approvals seen)
        self._rules = {}            # rule_id -> Rule

    @property
    def config(self):
        return self._config

    # -- shapes
    def shape(self, server, tool, args, cls):
        """The call's shape, or None when no rule can ever cover it (5.6)."""
        if cls not in RULE_CLASSES or type(args) is not dict:
            return None
        fields = self._targets.get((server, tool))
        if not fields or any(f not in args for f in fields):
            return None
        target = {f: args[f] for f in fields}
        try:
            key = (server, tool, json.dumps(target, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
                                            allow_nan=False))
            connectors.call_hash(server, tool, target)      # the same value rules as an exact-call approval
        except (TypeError, ValueError, RecursionError):
            return None
        return Shape(server, tool, target, key)

    @staticmethod
    def _hash(shape) -> str:
        return connectors.call_hash(shape.server, shape.tool, shape.target)

    @staticmethod
    def eligible(tier, tainted) -> bool:
        return tier == RULE_TIER and tainted is False

    # -- counting and suggestion (called after a durable `approval_granted`)
    def note_approval(self, shape, tier, tainted):
        if shape is None or not self.eligible(tier, tainted):
            return None
        with self._mu:
            seen = self._counts.get(shape.key, 0) + 1
            self._counts[shape.key] = seen
            busy = any(s.key == shape.key for s, _h, _n in self._suggested.values()) or any(
                r.shape.key == shape.key for r in self._rules.values())
            if seen < self._config.suggest_after or busy:
                return None
            rule_id = audit.new_id()
            target_hash = self._hash(shape)
            self._log.append("rule_suggested", rule_id=rule_id, server=shape.server, tool=shape.tool,
                             call_hash=target_hash)
            self._suggested[rule_id] = (shape, target_hash, seen)
            return rule_id

    def suggestions(self):
        with self._mu:
            return [{"rule_id": rid, "server": s.server, "tool": s.tool, "target": dict(s.target), "approvals_seen": n}
                    for rid, (s, _h, n) in self._suggested.items()]

    # -- owner ops (owner.sock, cortadosadmin only)
    def accept(self, rule_id, principal):
        with self._mu:
            found = self._suggested.get(rule_id) if isinstance(rule_id, str) else None
            if found is None:
                raise RuleError("rule_not_found")
            shape, target_hash, _seen = found
            if self._targets.get((shape.server, shape.tool)) is None:
                raise RuleError("rule_refused:targets")
            approved_at = audit.utc(self._clock.wall())
            self._log.append("rule_accepted", rule_id=rule_id, server=shape.server, tool=shape.tool,
                             call_hash=target_hash, principal=principal, approving_principal="cortadosadmin",
                             approved_at=approved_at)
            del self._suggested[rule_id]
            self._counts.pop(shape.key, None)
            self._rules[rule_id] = Rule(rule_id, shape, target_hash, self._config.max_uses,
                                        audit.Deadline(self._clock, self._config.max_age_s), approved_at)
            return rule_id

    def remove(self, rule_id, principal):
        with self._mu:
            rule = self._rules.get(rule_id) if isinstance(rule_id, str) else None
            if rule is None:
                raise RuleError("rule_not_found")
            self._log.append("rule_removed", rule_id=rule_id, server=rule.shape.server, tool=rule.shape.tool,
                             call_hash=rule.target_hash, principal=principal)
            del self._rules[rule_id]

    def list(self):
        with self._mu:
            self._sweep()
            return [{"rule_id": r.rule_id, "server": r.shape.server, "tool": r.shape.tool, "target": dict(r.shape.target),
                     "uses_left": r.uses_left, "accepted_at": r.accepted_at} for r in self._rules.values()]

    # -- matching (policy.py, under its decision lock)
    def _expire(self, rule):
        self._log.append("rule_expired", rule_id=rule.rule_id, server=rule.shape.server, tool=rule.shape.tool,
                         call_hash=rule.target_hash)
        self._rules.pop(rule.rule_id, None)

    def _sweep(self):
        for rule in tuple(self._rules.values()):
            if rule.uses_left <= 0 or rule.deadline.expired():
                self._expire(rule)

    def match(self, shape, tier, tainted):
        """The accepted rule covering this exact shape, or None. An exhausted or aged rule is expired here."""
        if shape is None or not self.eligible(tier, tainted):
            return None
        with self._mu:
            for rule in tuple(self._rules.values()):
                if rule.shape.key != shape.key:
                    continue
                if rule.uses_left <= 0 or rule.deadline.expired():
                    self._expire(rule)
                    continue
                return rule
            return None

    def use(self, rule, task_id, call_id):
        """`rule_used` is durable before the use counts; the caller dispatches only after this returns."""
        with self._mu:
            if self._rules.get(rule.rule_id) is not rule or rule.uses_left <= 0 or rule.deadline.expired():
                raise RuleError("rule_not_found")
            self._log.append("rule_used", rule_id=rule.rule_id, server=rule.shape.server, tool=rule.shape.tool,
                             call_hash=rule.target_hash, task_id=task_id, call_id=call_id)
            rule.uses_left -= 1
