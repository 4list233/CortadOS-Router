"""Task tokens of the connector broker (#76, docs/CONNECTOR-BROKER.md 4.2, 6.1, 6.2).

A token is `cbt_` + 43 base64url characters (32 random bytes). The broker keeps only its SHA-256 (`token_id`) and the
mint record; the bearer value leaves this module once, as `mint`'s return value, after the `token_minted` record is
durable. Verification hashes the presented value, finds the record by digest and confirms it with
`hmac.compare_digest`; every refusal is one fixed reason with its HTTP status, never the value presented.

Write order (6.1): a mint is delivered only after `token_minted` is fsynced and checkpointed; a revocation stops the
token being accepted at once and is acknowledged only after `token_revoked` is durable; an expired token gets
`token_expired` then `token_revoked` before the refusal is answered. An audit failure propagates (`AuditError`): the
daemon closes every listener and restart revokes every token (6.2), so no failure leaves a usable token.

Life (4.2, 6.2): a monotonic deadline in this process capped by the mint's wall expiry (`audit.Deadline`): moving the
wall clock back never extends a token, moving it forward past the expiry ends it. Nothing here is persisted as
authority: a restart starts with no live token, and `AuditLog.token_status` answers `broker_restarted` for the old ones.
"""
import base64
import hashlib
import hmac
import math
import re
import secrets
import threading
from dataclasses import dataclass, field
from typing import Optional

from cortados_router.broker import audit, sockets

PREFIX = "cbt_"
_SHAPE = re.compile(r"cbt_[A-Za-z0-9_-]{43}\Z")
_TASK = re.compile(r"t[0-9]{14}-[0-9a-f]{8}\Z")
MAX_SERVERS = 64                # the audit record's scope bound
GRACE_S = 900                   # 4.2: the runner's settle time after the cap
MAX_LIFE_S = 6 * 3600 + GRACE_S  # the longest cap (a sub-orchestrator's 6 h) plus the grace
BOT_ORIGIN = "grokbot"          # child_tasks.BOT_ORIGIN; not imported: the broker imports nothing of the router (13)
MINT_TIER = "owner-unattended"  # 4.1: the only tier minted in stages 2-4 (bot refused, the others not wired)

_STATUS = {"token_unknown": 401, "token_expired": 401, "token_revoked": 401, "broker_restarted": 401,
           "listener_kind_mismatch": 403, "peer_ip_mismatch": 403}


class TokenError(Exception):
    """A fixed reason (docs/CONNECTOR-BROKER.md 12) and, for a presented token, its HTTP status."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason
        self.status = _STATUS.get(reason)


def new_bearer() -> str:
    return PREFIX + base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")


def digest(bearer: str) -> str:
    return hashlib.sha256(bearer.encode("ascii")).hexdigest()


@dataclass(frozen=True)
class Token:
    """What a verified token says about its caller. Never holds the bearer value."""
    token_id: str
    task_id: str
    tier: str
    servers: frozenset
    listener: str
    peer_ip: Optional[str]
    expires_at: float = 0.0


@dataclass
class _Entry:
    token: Token
    deadline: object = field(repr=False)
    state: str = "live"         # live | revoking | revoked | expired


class Tokens:
    """The live tokens of this boot. `servers`: the manifest's names; `on_revoke(task_id, reason)`: called once a
    task's last token ended (upstreams closed, asks expired) after the record is durable."""

    def __init__(self, log, clock, *, servers, tailnet_enabled, broker_principal, on_revoke=None):
        self._log, self._clock = log, clock
        self._servers = frozenset(servers)
        self._tailnet = bool(tailnet_enabled)
        self._me = dict(broker_principal)
        self._on_revoke = on_revoke
        self._mu = threading.RLock()
        self._by_id = {}            # token_id -> _Entry

    # -- mint (mint.sock, cortadosrunner only: the socket checked the peer uid)
    def mint(self, request, principal) -> str:
        try:
            request = sockets.validate_request(request, "mint")
        except sockets.SocketError as exc:
            raise TokenError(str(exc)) from None
        if request["op"] != "mint":
            raise TokenError("request_invalid")
        task_id, tier, servers = request["task_id"], request["tier"], request["servers"]
        if tier == "bot" or request["origin"] == BOT_ORIGIN:
            raise TokenError("bot_no_connectors")
        if tier != MINT_TIER or not isinstance(task_id, str) or not _TASK.match(task_id):
            raise TokenError("request_invalid")
        if len(servers) > MAX_SERVERS:
            raise TokenError("request_invalid")
        for name in servers:
            if name not in self._servers:
                raise TokenError("unknown_server:" + audit.clean_name(name))
        listener, peer = request["listener"], request.get("peer_ip")
        if listener == "tailnet" and not self._tailnet:
            raise TokenError("tailnet_disabled")
        now = self._clock.wall()
        expires_at = request["expires_at"]
        if not (math.isfinite(expires_at) and now < expires_at <= now + MAX_LIFE_S):
            raise TokenError("request_invalid")
        with self._mu:
            if any(e.token.task_id == task_id and e.state == "live" and not e.deadline.expired()
                   for e in self._by_id.values()):
                raise TokenError("request_invalid")       # one live token per task (6.4)
            bearer = new_bearer()
            token_id = digest(bearer)
            token = Token(token_id, task_id, tier, frozenset(servers), listener, peer, float(expires_at))
            fields = dict(task_id=task_id, token_id=token_id, principal=principal, tier=tier,
                          scope=sorted(servers), expires_at=audit.utc(expires_at), listener=listener)
            if peer is not None:
                fields["peer_ip"] = peer
            self._log.append("token_minted", **fields)    # durable before it is usable or delivered
            self._by_id[token_id] = _Entry(token, audit.Deadline(self._clock, expires_at - now, expires_at))
        return bearer

    # -- verify (every HTTP request)
    def verify(self, bearer, listener, peer_ip) -> Token:
        if not isinstance(bearer, str) or not _SHAPE.match(bearer):
            raise TokenError("token_unknown")
        token_id = digest(bearer)
        with self._mu:
            entry = self._by_id.get(token_id)
            if entry is None or not hmac.compare_digest(entry.token.token_id, token_id):
                status = self._log.token_status(token_id)
                raise TokenError(status if status in ("broker_restarted", "token_revoked") else "token_unknown")
            if entry.state in ("revoking", "revoked"):
                raise TokenError("token_revoked")
            if entry.state == "expired":
                raise TokenError("token_expired")
            if entry.deadline.expired():
                self._expire(entry)
                raise TokenError("token_expired")
            token = entry.token
        if listener != token.listener:
            raise TokenError("listener_kind_mismatch")
        if token.listener == "tailnet" and (not isinstance(peer_ip, str) or peer_ip != token.peer_ip):
            raise TokenError("peer_ip_mismatch")
        return token

    def _expire(self, entry):
        """token_expired then token_revoked, durable before the refusal is answered (6.1)."""
        entry.state = "expired"         # never accepted again, whatever happens below
        t = entry.token
        base = dict(task_id=t.task_id, token_id=t.token_id, principal=self._me)
        self._log.append("token_expired", reason="expiry", **base)
        self._log.append("token_revoked", reason="expiry", **base)
        self._ended(t.task_id, "expiry")

    def _ended(self, task_id, reason):
        if self._on_revoke is not None and not any(
                e.token.task_id == task_id and e.state == "live" for e in self._by_id.values()):
            self._on_revoke(task_id, reason)

    # -- revoke (mint.sock: task end, cancel, cap; the owner)
    def revoke(self, task_id, reason, principal) -> int:
        with self._mu:
            entries = [e for e in self._by_id.values() if e.token.task_id == task_id and e.state == "live"]
            for e in entries:
                e.state = "revoking"        # refused from now on; acknowledged only after the record below
            for e in entries:
                self._log.append("token_revoked", task_id=task_id, token_id=e.token.token_id, principal=principal,
                                 reason=reason)
                e.state = "revoked"
            if entries:
                self._ended(task_id, reason)
            return len(entries)

    def expire_due(self) -> int:
        """The sweep: every live token past its deadline gets its records now, not at its next use."""
        with self._mu:
            due = [e for e in self._by_id.values() if e.state == "live" and e.deadline.expired()]
            for e in due:
                self._expire(e)
            return len(due)

    def live_count(self) -> int:
        with self._mu:
            return sum(1 for e in self._by_id.values() if e.state == "live" and not e.deadline.expired())

    def live_tasks(self):
        with self._mu:
            return {e.token.task_id for e in self._by_id.values() if e.state == "live"}

    def __repr__(self):
        return "<Tokens live=%d>" % self.live_count()
