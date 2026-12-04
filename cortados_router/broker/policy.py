"""The connector broker's call policy (#76, docs/CONNECTOR-BROKER.md 5.1-5.5, 6.1).

One place decides every `tools/call`, in this order, under one lock:

1. scope: the server must be one the token names (`server_out_of_scope`); a `bot` tier gets nothing (4.1:
   `bot_no_connectors`, the broker's second check behind the runner's);
2. `connectors.decide` on the manifest's v1 projection and the run's taint, with NO approvals: its `deny` is final;
3. needs the owner: `decide` said `ask` (outward, destructive, spend, unknown tool), or the server is `confirm: always`
   and the class is `write` or stronger (5.5: the owner is asked before any email, Slack or Google Drive action,
   whatever `decide` said; reads follow normal policy, the written default while that question is open);
4. an accepted narrow rule (rules.py) covering the exact shape, or a grant the owner gave for this exact call
   (`call_hash` of `[server, tool, args]`, same task, same class), consumed once; else a pending ask;
5. outward, destructive, spend and unknown tools also need the band floor (5.4): unset (the shipped value, OD-5) denies
   every such call after its approval, `band_floor_unset`, and consumes nothing.

Write order (6.1): `approval_requested` before an ask is published; `approval_granted` before a grant can be used;
`approval_consumed` (authority removed first) then `call_decision: allowed` before the caller may dispatch;
`call_decision` for every decision before it is returned. An audit failure propagates as `AuditError`: nothing is
dispatched and the daemon closes (server.py). Grants and asks live in memory only (6.2: replay restores no authority);
the pending ask's arguments are in a private 0600 file for the owner's display, never in an audit record.
"""
import errno
import json
import os
import stat
import threading
import time
from dataclasses import dataclass
from typing import Optional

from cortados_router import connectors
from cortados_router.broker import audit, manifest as broker_manifest, rules as broker_rules
from cortados_router.broker.ended import Ended

BANDS = ("R0", "R1", "R2", "R3")
OUTWARD = ("outward", "destructive", "spend", "unknown")    # 5.1: everything `decide` sees as outward
ASK_TTL_S = 15 * 60         # 5.2: pending asks and grants
MAX_PENDING = 20            # 5.2: per task
MAX_SHOWN = 64 * 1024       # 5.2: one ask as the owner sees it. More is no reviewable call and would fill `pending`.
BAND_MAX_AGE_S = 30 * 60    # 5.4: an older band is unknown
ASKS_DIR = "asks"
SHADOW = "band-shadow.jsonl"


class PolicyError(Exception):
    """A fixed reason (docs/CONNECTOR-BROKER.md 12); nothing of the request is repeated."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class Decision:
    decision: str               # allowed | ask | denied
    reason: str                 # a fixed code of audit's call vocabulary
    call_id: str
    call_hash: Optional[str]
    cls: str                    # read | write | outward | destructive | spend | unknown
    unknown_tool: bool = False
    confirm_always: bool = False
    ask_id: Optional[str] = None
    approval_id: Optional[str] = None
    rule_id: Optional[str] = None


class _Ask:
    __slots__ = ("ask_id", "task_id", "token_id", "tier", "server", "tool", "cls", "call_hash", "args", "tainted",
                 "unknown_tool", "confirm_always", "created_at", "deadline", "wall_cap", "seq")

    def __init__(self, **kw):
        for k, v in kw.items():
            setattr(self, k, v)

    def __repr__(self):
        return "<Ask %s>" % self.ask_id

    def public(self):
        return {"ask_id": self.ask_id, "task_id": self.task_id, "server": self.server, "tool": self.tool,
                "class": self.cls, "risk": self.cls if self.cls in ("destructive", "spend") else None,
                "call_hash": self.call_hash, "args": self.args, "tainted": self.tainted,
                "unknown_tool": self.unknown_tool, "confirm_always": self.confirm_always,
                "created_at": self.created_at}


class _Grant:
    __slots__ = ("ask", "approved_at", "deadline")

    def __init__(self, ask, approved_at, deadline):
        self.ask, self.approved_at, self.deadline = ask, approved_at, deadline


def classes(manifest_value):
    """(server, tool) -> five-class name; server -> (confirm_always, external content)."""
    tools, servers = {}, {}
    for server in manifest_value["servers"]:
        servers[server["name"]] = (server.get("confirm") == "always", server.get("content", "external") == "external")
        for tool in server["tools"]:
            tools[(server["name"], tool["name"])] = tool.get("risk", tool["class"])
    return tools, servers


def _private_dir(path):
    """The asks directory: created 0700 if absent; a symlink, another owner or a loose mode refuses."""
    try:
        os.mkdir(path, 0o700)
    except FileExistsError:
        pass
    st = os.lstat(path)
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or stat.S_IMODE(st.st_mode) != 0o700:
        raise PolicyError("config_invalid:state_dir")


def clear_ask_files(state_dir):
    """6.2: every private ask file goes at start (AuditLog.start's `clear_asks`): no ask survives a restart."""
    path = os.path.join(state_dir, ASKS_DIR)
    try:
        names = os.listdir(path)
    except FileNotFoundError:
        return
    for name in names:
        os.unlink(os.path.join(path, name))


class Policy:
    def __init__(self, manifest_value, log, clock, *, rules, band_floor=None, band_source=None, state_dir,
                 ask_ttl_s=ASK_TTL_S, max_pending=MAX_PENDING, ended=None):
        manifest_value = broker_manifest.validate_manifest(manifest_value)     # confirm_required:<server> etc.
        self._v1 = broker_manifest.project_v1(manifest_value)
        if band_floor is not None and (not isinstance(band_floor, str) or band_floor not in BANDS):
            raise PolicyError("config_invalid:outward_band_floor")
        if not isinstance(state_dir, str) or not os.path.isabs(state_dir):
            raise PolicyError("config_invalid:state_dir")
        self._tools, self._servers = classes(manifest_value)
        self._log, self._clock, self._rules = log, clock, rules
        self._floor, self._band_source = band_floor, band_source
        self._ttl, self._max_pending = ask_ttl_s, max_pending
        self._asks_dir = os.path.join(state_dir, ASKS_DIR)
        self._shadow = os.path.join(state_dir, SHADOW)
        _private_dir(self._asks_dir)
        self._mu = threading.RLock()
        self._changed = threading.Condition(self._mu)
        self._asks = {}             # ask_id -> _Ask
        self._grants = {}           # (task_id, call_hash) -> _Grant
        self._tainted = set()       # task ids (5.3: never cleared while the task can still call)
        self._ended = Ended() if ended is None else ended       # tasks whose token ended: never decided again

    @property
    def band_floor(self):
        return self._floor

    # -- taint (5.3)
    def note_result(self, task_id, server):
        """After a result from a server whose `content` is `external` (the default) the run is tainted for good."""
        if self._servers.get(server, (False, True))[1]:
            with self._mu:
                if task_id not in self._ended:
                    self._tainted.add(task_id)

    def tainted(self, task_id) -> bool:
        with self._mu:
            return task_id in self._tainted

    # -- the decision
    def decide_call(self, token, server, tool, args, call_id) -> Decision:
        with self._mu:
            self._sweep()
            return self._decide(token, server, tool, args, call_id)

    def _record(self, token, server, tool, call_hash, call_id, decision, reason, **extra):
        self._log.append("call_decision", task_id=token.task_id, token_id=token.token_id, server=server, tool=tool,
                         call_hash=call_hash, call_id=call_id, decision=decision, reason=reason,
                         peer_ip=token.peer_ip, **extra)

    def _decide(self, token, server, tool, args, call_id):
        cls = self._tools.get((server, tool), "unknown")
        confirm, _external = self._servers.get(server, (False, True))
        try:
            call_hash = connectors.call_hash(server, tool, args)
        except (ValueError, TypeError, RecursionError):
            call_hash = None
        base = dict(call_id=call_id, cls=cls, unknown_tool=cls == "unknown", confirm_always=confirm)

        def done(decision, reason, **extra):
            digest = call_hash or audit.record_hash({"invalid_call": call_id})
            self._record(token, server, tool, digest, call_id, decision, reason, **{
                k: v for k, v in extra.items() if k in ("approval_id", "rule_id", "approving_principal", "approved_at")})
            return Decision(decision=decision, reason=reason, call_hash=digest, **dict(base, **{
                k: v for k, v in extra.items() if k in ("ask_id", "approval_id", "rule_id")}))

        if token.task_id in self._ended:        # verified just before its token ended
            return done("denied", "token_revoked")
        if server not in token.servers:
            return done("denied", "server_out_of_scope")
        if token.tier == "bot":
            return done("denied", "bot_no_connectors")
        if call_hash is None:
            return done("denied", "invalid_call")
        tainted = token.task_id in self._tainted
        verdict, text = connectors.decide(token.tier, server, tool, args,
                                          connectors.RunState(manifest=self._v1, tainted=tainted), {})
        if verdict == "deny":
            return done("denied", audit.policy_reason(text))
        if verdict == "allow" and not (confirm and cls != "read"):
            return done("allowed", audit.policy_reason(text))
        if verdict not in ("allow", "ask"):
            return done("denied", "policy_refused")
        ask_reason = "confirm_always" if verdict == "allow" else audit.policy_reason(text)

        # an accepted narrow rule for this exact shape (5.6)
        rule = self._rules.match(self._rules.shape(server, tool, args, cls), token.tier, tainted)
        if rule is not None:
            refused = self._band(token.task_id) if cls in OUTWARD else None
            if refused:
                return done("denied", refused)
            try:
                self._rules.use(rule, token.task_id, call_id)
            except broker_rules.RuleError as exc:       # removed or expired since the match: nothing was used
                return done("denied", exc.reason)
            return done("allowed", "rule", rule_id=rule.rule_id)

        # a grant for this exact call: same task and token, same [server, tool, args], same class; consumed once (5.2)
        grant = self._grants.get((token.task_id, call_hash))
        if grant is not None:
            ask = grant.ask
            if (ask.task_id, ask.token_id, ask.server, ask.tool, ask.call_hash, ask.cls) != (
                    token.task_id, token.token_id, server, tool, call_hash, cls):
                return done("denied", "approval_mismatch")
            refused = self._band(token.task_id) if cls in OUTWARD else None
            if refused:
                return done("denied", refused)          # a failed check consumes nothing and dispatches nothing
            del self._grants[(token.task_id, call_hash)]     # authority removed before its record: lost, never restored
            by = dict(approving_principal="cortadosadmin", approved_at=grant.approved_at)
            self._log.append("approval_consumed", task_id=token.task_id, approval_id=ask.ask_id, call_hash=call_hash,
                             reason="consumed", server=server, tool=tool, call_id=call_id, token_id=token.token_id, **by)
            self._changed.notify_all()
            return done("allowed", "approval_matched", approval_id=ask.ask_id, **by)

        # the owner must approve: one pending ask per exact call
        for ask in self._asks.values():
            if (ask.task_id, ask.token_id, ask.call_hash) == (token.task_id, token.token_id, call_hash):
                return done("ask", ask_reason, ask_id=ask.ask_id)
        if sum(1 for a in self._asks.values() if a.task_id == token.task_id) >= self._max_pending:
            return done("denied", "too_many_pending")
        try:
            ask = self._new_ask(token, server, tool, args, cls, call_hash, tainted, confirm)
        except PolicyError as exc:
            return done("denied", exc.reason)
        except OSError:
            return done("denied", "policy_refused")     # the private ask file or the shadow line could not be written
        return done("ask", ask_reason, ask_id=ask.ask_id)

    def _new_ask(self, token, server, tool, args, cls, call_hash, tainted, confirm):
        now = self._clock.wall()
        cap = token.expires_at if token.expires_at > 0 else None
        ask = _Ask(ask_id=audit.new_id(), task_id=token.task_id, token_id=token.token_id, tier=token.tier,
                   server=server, tool=tool, cls=cls, call_hash=call_hash, args=json.loads(json.dumps(args)),
                   tainted=tainted, unknown_tool=cls == "unknown", confirm_always=confirm, created_at=audit.utc(now),
                   deadline=audit.Deadline(self._clock, self._ttl, cap), wall_cap=cap, seq=self._rules.next_seq())
        if len(json.dumps(ask.public())) > MAX_SHOWN:
            raise PolicyError("ask_too_large")      # the owner sees the whole call or is not asked; nothing is cut
        if cls in OUTWARD:
            self._shadow_line(ask)
        path = os.path.join(self._asks_dir, ask.ask_id)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            os.write(fd, json.dumps(ask.public(), sort_keys=True).encode("utf-8"))
        finally:
            os.close(fd)
        try:
            self._log.append("approval_requested", task_id=ask.task_id, approval_id=ask.ask_id,
                             reason="unknown_tool" if ask.unknown_tool else "requested", server=server, tool=tool,
                             call_hash=call_hash, token_id=token.token_id)
        except BaseException:
            self._unlink(ask)
            raise
        self._asks[ask.ask_id] = ask        # published only once its record is durable
        return ask

    # -- the band floor (5.4)
    def _band_reading(self, task_id):
        try:
            got = self._band_source(task_id) if self._band_source is not None else None
        except Exception:   # noqa: BLE001 - an unreachable band source is an unknown band
            got = None
        if not isinstance(got, dict):
            return None, True
        band, degraded, as_of = got.get("band"), got.get("degraded"), got.get("as_of")
        now = self._clock.wall()
        if (not isinstance(band, str) or band not in BANDS or degraded is not False
                or type(as_of) not in (int, float) or not (now - BAND_MAX_AGE_S <= as_of <= now + 60)):
            return None, degraded is not False
        return band, False

    def _band(self, task_id):
        """None when the floor passes; else the fixed refusal."""
        if self._floor is None:
            return "band_floor_unset"
        band, _degraded = self._band_reading(task_id)
        if band is None:
            return "band_unknown"
        if BANDS.index(band) < BANDS.index(self._floor):
            return "band_below_floor:" + band
        return None

    def _shadow_line(self, ask):
        band, degraded = self._band_reading(ask.task_id)
        line = {"ask_id": ask.ask_id, "task_id": ask.task_id, "class": ask.cls, "band": band or "unknown",
                "degraded": bool(degraded),
                "would_pass": {b: band is not None and BANDS.index(band) >= BANDS.index(b) for b in BANDS}}
        fd = os.open(self._shadow, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            data = (json.dumps(line, sort_keys=True) + "\n").encode("utf-8")
            if os.write(fd, data) != len(data):
                raise OSError(errno.EIO, "short write")
        finally:
            os.close(fd)

    # -- owner ops (owner.sock: the socket proved the peer is cortadosadmin)
    def approve(self, ask_id, cls, principal) -> dict:
        with self._mu:
            self._sweep()
            ask = self._asks.get(ask_id) if isinstance(ask_id, str) else None
            if ask is None:
                raise PolicyError("ask_not_found")
            if ask.cls in ("destructive", "spend"):
                ok = cls == ask.cls             # the class must be typed back (5.1)
            else:
                ok = cls is None or cls == ask.cls or (ask.cls == "unknown" and cls == "outward")
            if not ok:
                raise PolicyError("approval_class_mismatch")
            approved_at = audit.utc(self._clock.wall())
            self._log.append("approval_granted", task_id=ask.task_id, approval_id=ask.ask_id, principal=principal,
                             reason="owner", approving_principal="cortadosadmin", approved_at=approved_at,
                             server=ask.server, tool=ask.tool, call_hash=ask.call_hash, token_id=ask.token_id)
            del self._asks[ask.ask_id]
            self._unlink(ask)
            self._grants[(ask.task_id, ask.call_hash)] = _Grant(
                ask, approved_at, audit.Deadline(self._clock, self._ttl, ask.wall_cap))
            self._changed.notify_all()
            self._rules.note_approval(self._rules.shape(ask.server, ask.tool, ask.args, ask.cls), ask.tier, ask.tainted)
            out = {"ok": True, "ask_id": ask.ask_id}
            if ask.cls in OUTWARD and self._floor is None:
                out["warning"] = "band_floor_unset"     # 5.4: the admin CLI says so at approve
            return out

    def deny(self, ask_id, principal) -> dict:
        with self._mu:
            self._sweep()
            ask = self._asks.get(ask_id) if isinstance(ask_id, str) else None
            if ask is None:
                raise PolicyError("ask_not_found")
            self._log.append("approval_denied", task_id=ask.task_id, approval_id=ask.ask_id, reason="owner",
                             approving_principal="cortadosadmin", approved_at=audit.utc(self._clock.wall()),
                             server=ask.server, tool=ask.tool, call_hash=ask.call_hash, token_id=ask.token_id)
            del self._asks[ask.ask_id]
            self._unlink(ask)
            self._changed.notify_all()
            return {"ok": True, "ask_id": ask.ask_id}

    def pending(self, after=0) -> dict:
        """One page of asks and rule suggestions, oldest first; `next` is the `after` of the next page, or None."""
        with self._mu:
            self._sweep()
            items = [(a.seq, a) for a in self._asks.values()] + self._rules.suggestions()
            found, more = broker_rules.page([(seq, v.public() if isinstance(v, _Ask) else v) for seq, v in items], after)
            return {"asks": [v for _seq, v in found if "ask_id" in v],
                    "suggestions": [v for _seq, v in found if "ask_id" not in v], "next": more}

    def pending_count(self) -> int:
        with self._mu:
            self._sweep()
            return len(self._asks)

    def wait_for_grant(self, ask_id, timeout_s) -> bool:
        """5.2: the MCP call holds up to `ask_hold_s` for the owner; True once this ask became a grant."""
        deadline = time.monotonic() + timeout_s     # a real-time hold, not an authority deadline
        with self._changed:
            while True:
                if any(g.ask.ask_id == ask_id for g in self._grants.values()):
                    return True
                if ask_id not in self._asks:
                    return False
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._changed.wait(min(remaining, 0.25))

    def grant_count(self) -> int:
        with self._mu:
            return len(self._grants)

    # -- ends
    def end_task(self, task_id, reason):
        """The task's token ended: its asks and grants die with it (5.2) and nothing is decided for it again."""
        why = "expiry" if reason == "expiry" else "task_end"
        with self._mu:
            self._ended.add(task_id)
            self._tainted.discard(task_id)
            for ask in [a for a in self._asks.values() if a.task_id == task_id]:
                self._expire_ask(ask, why)
            for key in [k for k in self._grants if k[0] == task_id]:
                self._expire_grant(key, why)
            self._changed.notify_all()

    def _expire_ask(self, ask, why):
        self._log.append("approval_expired", task_id=ask.task_id, approval_id=ask.ask_id, reason=why,
                         server=ask.server, tool=ask.tool, call_hash=ask.call_hash)
        self._asks.pop(ask.ask_id, None)
        self._unlink(ask)

    def _expire_grant(self, key, why):
        grant = self._grants[key]
        ask = grant.ask
        self._log.append("approval_expired", task_id=ask.task_id, approval_id=ask.ask_id, reason=why,
                         server=ask.server, tool=ask.tool, call_hash=ask.call_hash)
        self._grants.pop(key, None)

    def _sweep(self):
        for ask in [a for a in self._asks.values() if a.deadline.expired()]:
            self._expire_ask(ask, "expiry")
        for key in [k for k, g in self._grants.items() if g.deadline.expired()]:
            self._expire_grant(key, "expiry")

    def sweep(self):
        with self._mu:
            self._sweep()

    def _unlink(self, ask):
        try:
            os.unlink(os.path.join(self._asks_dir, ask.ask_id))
        except FileNotFoundError:
            pass
