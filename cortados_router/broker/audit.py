"""The connector broker's audit log (#76): docs/CONNECTOR-BROKER.md 6.1 (what), 6.2 (recovery), 6.3 (mechanics).

An append-only, hash-chained sequence of fsynced segments plus one root-owned checkpoint. Every actor (daemon, install,
`audit init`, offline verify) makes the same path checks, takes the same lock and runs the same read-only
classification; only the actor the result names may write.

For the broker's other modules:

    log = AuditLog.start(env, on_fatal=close_listeners_and_exit, clear_asks=remove_every_ask_file)
        S1-S5: checks, lock, classify, bounded repair, `broker_start`, replay, `broker_recovered`. Bind sockets only
        after it returns. Raises AuditError(fixed reason) having bound and dispatched nothing. `log.recovery` says what
        the replay ended (names and ids only; there is no authority in it to restore).
    log.append(event, **fields) -> record
        Returns only once the record is fsynced AND checkpointed. Act or acknowledge after it returns, never before.
        AuditRecordInvalid: refused by the closed schema (or redaction), nothing written, the log stays usable.
        AuditError("clock_untrusted"): a mint or grant refused, nothing written, the log stays usable.
        Any other AuditError: fatal. on_fatal(reason) has been called once; every later call raises the same reason.
    log.activate(event, effect, **fields)     append, then effect(record); returns effect's result
    log.token_status(token_id)                live | token_expired | token_revoked | broker_restarted | unknown
    log.secret_blocked(name), log.clock_trusted(), log.verify(), log.prune(), log.close()
    new_id(), utc(ts), policy_reason(text), Deadline(clock, ttl)

Redaction is by construction: a record holds only the fields of FIELDS, each with a closed validator. There is no field
for arguments, results, tokens, secrets or prompts; exceptions carry a fixed reason and no cause.
"""
import contextlib
import copy
import datetime
import errno
import fcntl
import hashlib
import ipaddress
import json
import os
import re
import secrets
import stat
import sys
import threading
import time
from collections import namedtuple
from dataclasses import dataclass, field
from typing import Optional

from cortados_router.broker import paths

LIVE = "audit.jsonl"
SEGMENT_RE = re.compile(r"audit-[0-9]{12}\.jsonl\Z")
LOCK, CHECKPOINT, CHECKPOINT_TMP, ARCHIVE, AUDIT_DIR = (
    "audit.lock", "checkpoint.json", "checkpoint.json.tmp", "archive", "audit")
MIN_NEWER_SEGMENTS = 30         # 6.3: one wrong clock reading must not prune retained evidence
MIN_AGE_S = 30 * 86400.0        # 6.1: one monthly incident-review window
MAX_FORWARD_JUMP_S = 86400.0    # 6.2 clock policy
MAX_RECORD_BYTES = 16 * 1024    # a full scope list of 64 names fits; anything larger is not one of our records
MAX_HELPER_BYTES = 4 << 20      # a manifest of thousands of segments

INVALID_NAME = "invalid_name"
RECOVERABLE = ("torn_tail", "unchecked_record", "pending_step")
OK_RESULTS = ("clean",) + RECOVERABLE


class AuditError(Exception):
    """A fixed reason (docs/CONNECTOR-BROKER.md 12); never a payload, a path from disk or an OS error text."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class AuditRecordInvalid(AuditError):
    """The closed schema refused a record before anything was written; the log stays usable."""

    def __init__(self):
        super().__init__("audit_record_invalid")


class HelperRefused(AuditError):
    """The checkpoint helper refused; `reason` is one of its fixed codes."""


# ---------------------------------------------------------------- injectable seams

class SystemClock:
    def wall(self):
        return time.time()

    def monotonic(self):
        # CLOCK_MONOTONIC_RAW counts sleep on macOS (time.monotonic() does not), so a long sleep is not a "jump".
        return time.clock_gettime(getattr(time, "CLOCK_MONOTONIC_RAW", time.CLOCK_MONOTONIC))


class Fs:
    """Every filesystem call of this module. `at(point, when)` is the fault point around each mutating one."""

    def at(self, point, when):
        pass

    def sync(self, fd):
        full = getattr(fcntl, "F_FULLFSYNC", None)      # macOS fsync does not reach the platter; this does
        if full is not None:
            try:
                fcntl.fcntl(fd, full)
                return
            except OSError as exc:
                if exc.errno not in (errno.ENOTSUP, errno.EINVAL, errno.ENOTTY):
                    raise
        os.fsync(fd)

    def raw_write(self, fd, data):
        return os.write(fd, data)

    def _do(self, point, fn, *args, **kw):
        self.at(point, "before")
        out = fn(*args, **kw)
        self.at(point, "after")
        return out

    # mutating
    def open(self, name, flags, mode=0o600, dir_fd=None, point=None):
        flags |= os.O_NOFOLLOW | os.O_CLOEXEC
        if point is None:
            return os.open(name, flags, mode, dir_fd=dir_fd)
        return self._do(point, os.open, name, flags, mode, dir_fd=dir_fd)

    def write(self, fd, data, point):
        """One write of the whole record; a short one is a failure."""
        if self._do(point, self.raw_write, fd, data) != len(data):
            raise OSError(errno.EIO, "short write")

    def fsync(self, fd, point):
        self._do(point, self.sync, fd)

    def truncate(self, fd, size, point):
        self._do(point, os.ftruncate, fd, size)

    def rename(self, src, dst, src_dir, dst_dir, point):
        self._do(point, os.rename, src, dst, src_dir_fd=src_dir, dst_dir_fd=dst_dir)

    def unlink(self, name, dir_fd, point):
        self._do(point, os.unlink, name, dir_fd=dir_fd)

    def mkdir(self, name, mode, dir_fd, point):
        self._do(point, os.mkdir, name, mode, dir_fd=dir_fd)

    def own(self, fd, uid, gid, mode, point):
        """Give a file this process just created its final owner and mode, when they are not that already."""
        st = os.fstat(fd)
        if stat.S_IMODE(st.st_mode) != mode:
            self._do(point, os.fchmod, fd, mode)
        gid = -1 if gid is None else gid
        if st.st_uid != uid or (gid != -1 and st.st_gid != gid):
            self._do(point, os.fchown, fd, uid, gid)

    # reading
    def close(self, fd):
        os.close(fd)

    def fstat(self, fd):
        return os.fstat(fd)

    def lstat(self, name, dir_fd):
        return os.stat(name, dir_fd=dir_fd, follow_symlinks=False)

    def listdir(self, fd):
        return sorted(os.listdir(fd))

    def read(self, fd):
        chunks = []
        while True:
            chunk = os.read(fd, 1 << 20)
            if not chunk:
                return b"".join(chunks)
            chunks.append(chunk)

    def flock(self, fd):
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


@dataclass(frozen=True)
class Owners:
    """Who must own the audit paths. `group_gid` None: the group is not checked (tests)."""
    root_uid: int
    broker_uid: Optional[int]
    group_gid: Optional[int]


@dataclass(frozen=True)
class Versions:
    """Read sets and write versions. A read version leaves only after its last segment was pruned (6.3)."""
    record_read: frozenset = frozenset({1})
    record_write: int = 1
    cp_read: frozenset = frozenset({1})
    cp_write: int = 1


@dataclass
class Env:
    layout: paths.Layout
    owners: Owners
    fs: Fs = field(default_factory=Fs)
    clock: object = field(default_factory=SystemClock)
    versions: Versions = field(default_factory=Versions)
    helper: object = None       # HelperClient; only the daemon has one


def production_env(helper=None) -> Env:
    import grp
    import pwd
    try:
        layout = paths.production()
    except paths.PathsError:
        raise AuditError("production_paths_refused") from None
    try:
        broker_uid = pwd.getpwnam(paths.BROKER_USER).pw_uid
    except KeyError:
        broker_uid = None       # install step 1, before the user exists: any broker-owned path is then refused
    try:
        gid = grp.getgrnam(paths.BROKER_USER).gr_gid
    except KeyError:
        raise AuditError("broker_group_missing") from None
    return Env(layout=layout, owners=Owners(0, broker_uid, gid), helper=helper)


def utc(ts) -> str:
    t = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc)
    return t.strftime("%Y-%m-%dT%H:%M:%S.") + "%06dZ" % t.microsecond


def new_id() -> str:
    """128 random bits: call, approval, operation, history, boot and archive ids."""
    return secrets.token_hex(16)


class Deadline:
    """A TTL that wall-clock movement can shorten but never extend (6.2 clock policy)."""

    def __init__(self, clock, ttl_s, wall_expiry=None):
        self._clock = clock
        self._mono = clock.monotonic() + ttl_s
        wall = clock.wall() + ttl_s
        self._wall = wall if wall_expiry is None else min(wall, wall_expiry)
        self._done = False

    def expired(self) -> bool:
        if self._clock.monotonic() >= self._mono or self._clock.wall() >= self._wall:
            self._done = True
        return self._done


# ---------------------------------------------------------------- the closed record schema

FIELDS = ("v", "history_id", "seq", "wall_time", "event", "epoch", "genesis_mode", "prev_terminal_checkpoint", "segment",
          "anchor_seq", "anchor_hash", "repair", "task_id", "token_id", "principal", "tier", "scope", "expires_at",
          "listener", "peer_ip", "server", "tool", "call_hash", "call_id", "approval_id", "rule_id", "decision", "reason",
          "approving_principal", "approved_at", "secret_name", "operation_id", "count", "prev_hash", "record_hash")
CALLER_FIELDS = ("task_id", "token_id", "principal", "tier", "scope", "expires_at", "listener", "peer_ip", "server", "tool",
                 "call_hash", "call_id", "approval_id", "rule_id", "decision", "reason", "approving_principal",
                 "approved_at", "secret_name", "operation_id", "count")
_NAME_FIELDS = ("server", "tool", "secret_name")
_COMMON = frozenset({"v", "history_id", "seq", "wall_time", "event", "epoch", "prev_hash", "record_hash"})

_HEX64 = re.compile(r"[0-9a-f]{64}\Z")
_HEX32 = re.compile(r"[0-9a-f]{32}\Z")
_TASK = re.compile(r"t[0-9]{14}-[0-9a-f]{8}\Z")
_TIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{6}Z\Z")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,63}\Z")
# Credential shapes a model could pass as a "tool name". Deliberately broad: a wrongly masked name costs a word in the
# log, a missed one leaks. The last two are unseparated or mixed-case runs no identifier of ours has.
_SECRET = re.compile(
    r"(?<![A-Za-z0-9])(?:cbt_|gh[pousr]_|github_pat_|sk-|xox[a-z]-|ya29\.)|AKIA[0-9A-Z]{8}|AIza[0-9A-Za-z_-]{10}|eyJ[A-Za-z0-9_-]{6}|"
    r"[A-Za-z0-9]{32}|(?=[A-Za-z0-9_-]*[a-z])(?=[A-Za-z0-9_-]*[A-Z])(?=[A-Za-z0-9_-]*[0-9])[A-Za-z0-9_-]{40}")
_TIERS = frozenset({"owner-interactive", "owner-unattended", "bot", "outcome-loop"})

_REVOKE_REASONS = frozenset({"task_end", "cancel", "cap", "owner", "expiry", "restart"})
# docs/CONNECTOR-BROKER.md 12 and the policy core's decisions, as codes.
_POLICY_TEXT = {
    "unknown caller tier": "unknown_tier",
    "invalid trusted run state": "invalid_run_state",
    "invalid test-target list": "invalid_test_targets",
    "invalid manifest or call": "invalid_call",
    "outcome-loop server is not an explicit test target": "not_test_target",
    "bot is read-only": "bot_read_only",
    "outcome-loop cannot approve or perform outward calls": "outcome_loop_no_outward",
    "manifest grants read": "manifest_read",
    "manifest grants write": "manifest_write",
    "explicit approval matches exact server, tool and arguments": "approval_matched",
    "outside-content taint: exact-call owner approval required": "ask_tainted",
    "outward or unknown tool: exact-call owner approval required": "ask_outward",
}
# A request refused at a listener (6.4), possibly before any task, server or tool is known.
_REQUEST_REFUSALS = frozenset(
    "token_unknown token_expired token_revoked broker_restarted server_out_of_scope relay_stamp_mismatch peer_ip_mismatch "
    "listener_kind_mismatch host_header_refused origin_refused http_route_refused request_invalid request_too_large "
    "method_refused".split())
# Every fixed reason broker/adapters and gh_read_executor raise (tests/test_broker_contract.py).
_UPSTREAM_REASONS = frozenset(
    "busy task_revoked method_refused request_too_large credential_pattern_in_output oauth_refresh_failed "
    "upstream_timeout upstream_error upstream_unavailable upstream_closed upstream_too_large upstream_cleanup_failed "
    "upstream_invalid_json upstream_invalid_response upstream_invalid_session upstream_redirect_refused "
    "upstream_url_invalid stdio_command_invalid stdio_start_failed peer_uid_refused gh_read_owner_uid_refused "
    "gh_read_config_invalid gh_read_repo_not_allowed gh_read_not_found gh_read_rate_limited gh_read_too_large "
    "gh_read_auth_unavailable gh_read_error gh_read_request_invalid gh_read_busy gh_read_timeout gh_read_invalid_json "
    "gh_read_binary_invalid gh_read_socket_invalid gh_read_unavailable".split())
_CALL_REASONS = frozenset(_POLICY_TEXT.values()) | _REQUEST_REFUSALS | _UPSTREAM_REASONS | frozenset(
    "policy_refused unknown_tool approval_mismatch approval_class_mismatch bot_no_connectors start_not_approved "
    "confirm_always "       # 5.5: a write-or-stronger call on a confirm-always server asks although decide allowed it
    "start_approval_expired band_floor_unset band_unknown too_many_pending ask_too_large result_truncated rule "
    "rule_not_found clock_untrusted "
    "secret_state_unknown store_unset store_unavailable broker_unreachable".split())
_NAMED_REASONS = ("unknown_server", "not-signed-in", "secret_missing")      # <code>:<validated name>
_APPROVAL_END = frozenset({"expiry", "task_end", "restart"})
REASONS = _CALL_REASONS | _REVOKE_REASONS | _APPROVAL_END | frozenset({"requested", "consumed"})
_REPAIRS = ("torn_tail_truncated", "record_adopted", "rotation_completed", "prune_completed")


def policy_reason(text) -> str:
    """The fixed code of a `connectors.decide` reason; anything else is `policy_refused`, never the text."""
    return _POLICY_TEXT.get(text, "policy_refused") if isinstance(text, str) else "policy_refused"


def _name_ok(value) -> bool:
    return isinstance(value, str) and bool(_NAME.match(value)) and not _SECRET.search(value)


def clean_name(value) -> str:
    return value if _name_ok(value) else INVALID_NAME


def _is_int(value, low=0) -> bool:
    return type(value) is int and value >= low


def _matches(pattern):
    return lambda v: isinstance(v, str) and bool(pattern.match(v))


def _time_ok(value) -> bool:
    if not isinstance(value, str) or not _TIME.match(value):
        return False
    try:
        datetime.datetime.strptime(value, "%Y-%m-%dT%H:%M:%S.%fZ")
    except ValueError:
        return False
    return True


def _principal_ok(value) -> bool:
    return (isinstance(value, dict) and set(value) == {"role", "uid"} and value["role"] in ("runner", "owner", "broker")
            and _is_int(value["uid"]) and value["uid"] < 1 << 32)


def _prev_terminal_ok(value) -> bool:
    if not isinstance(value, dict) or set(value) != {"archive_id", "history_id", "seq", "record_hash"}:
        return False
    if not _matches(_HEX32)(value["archive_id"]):
        return False
    rest = (value["history_id"], value["seq"], value["record_hash"])
    return rest == (None, None, None) or (_matches(_HEX32)(rest[0]) and _is_int(rest[1]) and _matches(_HEX64)(rest[2]))


def _ip_ok(value) -> bool:
    """One canonical address literal, as getpeername() gives it: no port, name or scope id."""
    try:
        return isinstance(value, str) and "%" not in value and str(ipaddress.ip_address(value)) == value
    except ValueError:
        return False


_VALID = {
    "listener": lambda v: isinstance(v, str) and v in ("relay", "tailnet"), "peer_ip": _ip_ok,
    "rule_id": _matches(_HEX32),
    "history_id": _matches(_HEX32), "seq": _is_int, "wall_time": _time_ok, "record_hash": _matches(_HEX64),
    "epoch": lambda v: (type(v) is int and v == 0) or _matches(_HEX32)(v),
    "prev_hash": lambda v: v is None or _matches(_HEX64)(v),
    "genesis_mode": lambda v: isinstance(v, str) and v in ("install", "after_loss"),
    "prev_terminal_checkpoint": _prev_terminal_ok,
    "segment": _matches(SEGMENT_RE), "anchor_seq": _is_int, "anchor_hash": _matches(_HEX64),
    "repair": lambda v: isinstance(v, str) and v in _REPAIRS,
    "task_id": _matches(_TASK), "token_id": _matches(_HEX64), "principal": _principal_ok,
    "tier": lambda v: isinstance(v, str) and v in _TIERS,
    "scope": lambda v: isinstance(v, list) and len(v) <= 64 and all(_name_ok(x) for x in v),
    "expires_at": _time_ok, "server": _name_ok, "tool": _name_ok, "call_hash": _matches(_HEX64),
    "call_id": _matches(_HEX32), "approval_id": _matches(_HEX32), "operation_id": _matches(_HEX32),
    "approving_principal": lambda v: isinstance(v, str) and v == "cortadosadmin", "approved_at": _time_ok,
    "secret_name": _name_ok, "count": _is_int,
}

_Spec = namedtuple("_Spec", "required optional decisions reasons")


def _spec(required="", optional="", decisions=(), reasons=()):
    return _Spec(frozenset(required.split()), frozenset(optional.split()), frozenset(decisions), frozenset(reasons))


_ASK = "server tool call_hash call_id token_id principal"
_BY = "approving_principal approved_at"
_RULE = "rule_id server tool call_hash"         # 5.6: call_hash is the hash of the target values, never the values
_CALL = frozenset("task_id server tool call_hash".split())
_SPECS = {
    "token_minted": _spec("task_id token_id principal tier scope expires_at", "listener peer_ip"),
    "rule_suggested": _spec(_RULE),
    "rule_accepted": _spec(_RULE + " principal " + _BY),
    "rule_used": _spec(_RULE + " task_id call_id"),
    "rule_removed": _spec(_RULE, "principal"),
    "rule_expired": _spec(_RULE),
    "token_revoked": _spec("task_id token_id principal reason", reasons=_REVOKE_REASONS),
    "token_expired": _spec("task_id token_id", "principal reason", reasons={"expiry"}),
    "approval_requested": _spec("task_id approval_id reason", _ASK, reasons={"requested", "unknown_tool"}),
    "approval_granted": _spec("task_id approval_id principal reason " + _BY, _ASK, reasons={"owner"}),
    "approval_denied": _spec("task_id approval_id reason", _ASK + " " + _BY, reasons=_CALL_REASONS | {"owner"}),
    "approval_consumed": _spec("task_id approval_id call_hash reason " + _BY, _ASK, reasons={"consumed"}),
    "approval_expired": _spec("task_id approval_id reason", _ASK, reasons=_APPROVAL_END),
    "call_decision": _spec("call_id decision",      # and _CALL, unless refused at the listener (_fields_ok)
                           "task_id server tool call_hash token_id principal approval_id rule_id peer_ip reason " + _BY,
                           ("allowed", "ask", "denied"), _CALL_REASONS),
    "refusals_suppressed": _spec("listener decision count", "peer_ip reason task_id token_id",    # 6.4, refusals.py
                                 ("closed", "counting", "reopened"), _REQUEST_REFUSALS),
    "call_outcome": _spec("task_id call_id decision", "token_id principal server tool call_hash approval_id reason",
                          ("succeeded", "failed", "unknown"), _CALL_REASONS),
    "secret_set": _spec("secret_name operation_id principal"),
    "secret_removed": _spec("secret_name operation_id principal"),
    "secret_outcome": _spec("secret_name operation_id decision", "principal reason",
                            ("succeeded", "failed", "unknown"), _CALL_REASONS),
    "broker_start": _spec(), "broker_stop": _spec(), "broker_recovered": _spec(),
    "audit_genesis": _spec("genesis_mode", "prev_terminal_checkpoint"),
    "audit_rotated": _spec("segment"),
    "audit_retained": _spec("segment anchor_seq anchor_hash"),
    "audit_repaired": _spec("repair"),
}
EVENTS = frozenset(_SPECS)
_INTERNAL = frozenset(e for e in EVENTS if e.startswith(("audit_", "broker_")))     # only this module writes these
_CLOCK_GATED = frozenset({"token_minted", "approval_granted"})


def _reason_ok(reason, allowed) -> bool:
    if not isinstance(reason, str):
        return False
    if reason in allowed:
        return True
    if allowed >= _CALL_REASONS:        # the parameterised policy reasons go wherever the call reasons do
        code, sep, name = reason.partition(":")
        if sep and code == "band_below_floor":
            return name in ("R0", "R1", "R2", "R3")
        return bool(sep) and code in _NAMED_REASONS and _name_ok(name)
    return False


def _fields_ok(event, values) -> bool:
    """`values`: the non-null event fields (the common ones excluded)."""
    spec = _SPECS.get(event) if isinstance(event, str) else None
    if spec is None or not spec.required <= set(values) or not set(values) <= spec.required | spec.optional:
        return False
    for name, value in values.items():
        if name == "decision":
            ok = isinstance(value, str) and value in spec.decisions
        elif name == "reason":
            ok = _reason_ok(value, spec.reasons)
        else:
            ok = _VALID[name](value)
        if not ok:
            return False
    if ("approving_principal" in values) != ("approved_at" in values):
        return False
    if event == "token_minted":     # a tailnet token is bound to one peer address, a relay token to none (4.2)
        return (values.get("listener") == "tailnet") == ("peer_ip" in values)
    if event == "call_decision":
        allowed, reason = values["decision"] == "allowed", values.get("reason")
        if not _CALL <= set(values) and (values["decision"] != "denied" or reason not in _REQUEST_REFUSALS):
            return False
        if ("rule_id" in values) != (reason == "rule") or (reason == "rule" and not allowed):
            return False
        return not (allowed and "approval_id" in values) or "approved_at" in values
    if event == "audit_genesis":
        return (values["genesis_mode"] == "after_loss") == ("prev_terminal_checkpoint" in values)
    return True


def encode(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode() + b"\n"


def record_hash(body) -> str:
    return hashlib.sha256(encode(body)[:-1]).hexdigest()


def _make_record(event, values, **common) -> dict:
    rec = dict.fromkeys(FIELDS)
    rec.update(values)
    rec.update(common, event=event)
    del rec["record_hash"]
    rec["record_hash"] = record_hash(rec)
    return rec


def _refuse_constant(_text):
    raise ValueError


def _unique(pairs):
    out = dict(pairs)
    if len(out) != len(pairs):
        raise ValueError
    return out


def _parse(raw):
    """Strict JSON object, or None."""
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_refuse_constant)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def _record_ok(rec, raw, versions) -> bool:
    """`raw` is the canonical encoding of a schema-valid, self-consistent record."""
    if rec is None or set(rec) != set(FIELDS) or not _is_int(rec["v"]) or rec["v"] not in versions.record_read:
        return False
    if not all(_VALID[k](rec[k]) for k in _COMMON if k not in ("v", "event")):
        return False
    values = {k: v for k, v in rec.items() if v is not None and k not in _COMMON}
    if not _fields_ok(rec["event"], values):
        return False
    genesis = rec["event"] == "audit_genesis"
    if genesis != (rec["seq"] == 0) or genesis != (rec["epoch"] == 0) or genesis != (rec["prev_hash"] is None):
        return False
    try:
        if encode(rec) != raw:
            return False
    except (ValueError, TypeError, RecursionError):
        return False
    return record_hash({k: v for k, v in rec.items() if k != "record_hash"}) == rec["record_hash"]


# ---------------------------------------------------------------- the checkpoint

_CP_KEYS = {"format", "history_id", "seq", "record_hash", "live_bytes", "manifest", "anchor", "pending"}
_SEG_KEYS = {"name", "first_seq", "last_seq", "bytes", "prev_hash", "last_hash"}


def _segment_name(first_seq) -> str:
    return "audit-%012d.jsonl" % first_seq


def _entry_ok(e) -> bool:
    return (isinstance(e, dict) and set(e) == _SEG_KEYS and _is_int(e["first_seq"])
            and _is_int(e["last_seq"], e["first_seq"]) and _is_int(e["bytes"], 1) and _VALID["prev_hash"](e["prev_hash"])
            and (e["prev_hash"] is None) == (e["first_seq"] == 0) and _VALID["record_hash"](e["last_hash"])
            and e["name"] == _segment_name(e["first_seq"]))


def _contiguous(entries) -> bool:
    return all(b["first_seq"] == a["last_seq"] + 1 and b["prev_hash"] == a["last_hash"]
               for a, b in zip(entries, entries[1:]))


def _live_start(cp):
    """(first seq, prev_hash) of the live segment."""
    if cp["manifest"]:
        return cp["manifest"][-1]["last_seq"] + 1, cp["manifest"][-1]["last_hash"]
    return cp["anchor"]["seq"], cp["anchor"]["prev_hash"]


def _checkpoint_ok(cp) -> bool:
    if not isinstance(cp, dict) or set(cp) != _CP_KEYS or not _is_int(cp["format"], 1):
        return False
    if not (_VALID["history_id"](cp["history_id"]) and _is_int(cp["seq"]) and _VALID["record_hash"](cp["record_hash"])
            and _is_int(cp["live_bytes"])):
        return False
    anchor, manifest, pending = cp["anchor"], cp["manifest"], cp["pending"]
    if not (isinstance(anchor, dict) and set(anchor) == {"seq", "prev_hash"} and _is_int(anchor["seq"])
            and _VALID["prev_hash"](anchor["prev_hash"]) and (anchor["prev_hash"] is None) == (anchor["seq"] == 0)):
        return False
    if not (isinstance(manifest, list) and all(_entry_ok(e) for e in manifest) and _contiguous(manifest)):
        return False
    if manifest and (manifest[0]["first_seq"], manifest[0]["prev_hash"]) != (anchor["seq"], anchor["prev_hash"]):
        return False
    first, prev = _live_start(cp)
    if cp["live_bytes"] == 0:
        if not manifest or cp["seq"] != first - 1 or cp["record_hash"] != prev:
            return False
    elif cp["seq"] < first:
        return False
    if pending is None:
        return True
    if not isinstance(pending, dict):
        return False
    if pending.get("kind") == "rotation" and set(pending) == {"kind", "segment"}:
        return pending["segment"] == _rotation_entry(cp)
    if pending.get("kind") == "prune" and set(pending) == {"kind", "segments"}:
        gone = pending["segments"]
        return (isinstance(gone, list) and bool(gone) and bool(manifest) and all(_entry_ok(e) for e in gone)
                and _contiguous(gone + manifest[:1]))
    return False


def _rotation_entry(cp) -> dict:
    """The manifest entry the live segment becomes when it is closed at checkpoint `cp`."""
    first, prev = _live_start(cp)
    return {"name": _segment_name(first), "first_seq": first, "last_seq": cp["seq"], "bytes": cp["live_bytes"],
            "prev_hash": prev, "last_hash": cp["record_hash"]}


def _after_record(cp, rec, size, fmt):
    """The checkpoint that W3 writes for `rec`, or None for a rotation/retention record that does not fit `cp`."""
    new = dict(cp, format=fmt, seq=rec["seq"], record_hash=rec["record_hash"], live_bytes=cp["live_bytes"] + size)
    if rec["event"] == "audit_rotated":
        entry = _rotation_entry(new)
        if rec["segment"] != entry["name"]:
            return None
        new["pending"] = {"kind": "rotation", "segment": entry}
    elif rec["event"] == "audit_retained":
        names = [e["name"] for e in cp["manifest"]]
        if rec["segment"] not in names:
            return None
        cut = names.index(rec["segment"]) + 1
        gone, kept = cp["manifest"][:cut], cp["manifest"][cut:]
        if len(kept) < MIN_NEWER_SEGMENTS:
            return None
        anchor = {"seq": kept[0]["first_seq"], "prev_hash": kept[0]["prev_hash"]}
        if (rec["anchor_seq"], rec["anchor_hash"]) != (anchor["seq"], anchor["prev_hash"]):
            return None
        new.update(manifest=kept, anchor=anchor, pending={"kind": "prune", "segments": gone})
    return new


def _after_step(cp, fmt) -> dict:
    """The checkpoint that ends `cp`'s pending rotation (R5) or prune (P4)."""
    new = dict(cp, format=fmt, pending=None)
    if cp["pending"]["kind"] == "rotation":
        new.update(manifest=cp["manifest"] + [cp["pending"]["segment"]], live_bytes=0)
    return new


def _transition_ok(old, new) -> bool:
    """What the helper lets the daemon do; everything else is refused."""
    if new["format"] < old["format"] or new["history_id"] != old["history_id"]:
        return False
    if dict(new, format=0) == dict(old, format=0):
        return True
    if old["pending"] is not None:
        return new == _after_step(old, new["format"])
    if new["seq"] != old["seq"] + 1 or new["live_bytes"] <= old["live_bytes"]:
        return False
    pending = new["pending"]
    if pending is None or pending["kind"] == "rotation":    # _checkpoint_ok tied a rotation entry to the live segment
        return new["manifest"] == old["manifest"] and new["anchor"] == old["anchor"]
    kept = new["manifest"]
    return (pending["segments"] + kept == old["manifest"] and len(kept) >= MIN_NEWER_SEGMENTS
            and new["anchor"] == {"seq": kept[0]["first_seq"], "prev_hash": kept[0]["prev_hash"]})


def _replace_checkpoint_file(env, root_fd, cp, prefix, created=None):
    """W3, root side: temp, fsync, rename, directory fsync."""
    fs, owners = env.fs, env.owners
    flags = os.O_WRONLY | os.O_NONBLOCK
    try:
        fd = fs.open(CHECKPOINT_TMP, flags | os.O_CREAT | os.O_EXCL, 0o640, dir_fd=root_fd, point=prefix + ".create")
        fresh = True
    except FileExistsError:
        fd = fs.open(CHECKPOINT_TMP, flags, dir_fd=root_fd)
        fresh = False
    try:
        if created is not None:
            created.append((root_fd, (CHECKPOINT, CHECKPOINT_TMP), os.fstat(fd).st_ino))
        if fresh:
            fs.own(fd, owners.root_uid, owners.group_gid, 0o640, prefix + ".own")
        else:
            _require(fs.fstat(fd), "file", owners.root_uid, owners.group_gid, 0o640, CHECKPOINT_TMP)
            fs.truncate(fd, 0, prefix + ".truncate")
        fs.write(fd, encode(cp), prefix + ".write")
        fs.fsync(fd, prefix + ".fsync")
    finally:
        fs.close(fd)
    fs.rename(CHECKPOINT_TMP, CHECKPOINT, root_fd, root_fd, prefix + ".rename")
    fs.fsync(root_fd, prefix + ".dirsync")


class CheckpointHelper:
    """The root side of the checkpoint protocol (stage 4 installs it; tests call it in process).

    Two closed requests from the broker uid: `{"op": "replace", "checkpoint": {...}}` and `{"op": "archive_entries"}`
    (archive/ is 0700 root, so the daemon cannot list it itself). It never creates a checkpoint where none exists and
    allows only the transitions of `_transition_ok`.
    """

    def __init__(self, env):
        self._env = env
        self._mu = threading.Lock()

    def handle(self, request: bytes, peer_uid: int) -> bytes:
        try:
            with self._mu:
                out = self._handle(request, peer_uid)
        except AuditError as exc:
            out = {"ok": False, "error": exc.reason}
        except OSError as exc:
            out = {"ok": False, "error": "disk_full" if exc.errno == errno.ENOSPC else "write_failed"}
        except Exception:   # noqa: BLE001 - the answer is a fixed code, never a traceback
            out = {"ok": False, "error": "write_failed"}
        return encode(out)

    def _handle(self, request, peer_uid):
        if self._env.owners.broker_uid is None or peer_uid != self._env.owners.broker_uid:
            raise HelperRefused("peer_uid_refused")
        msg = _parse(request) if len(request) <= MAX_HELPER_BYTES else None
        op = msg.get("op") if msg else None
        if op == "archive_entries" and set(msg) == {"op"}:
            return self._with_root(lambda fd: {"ok": True, "entries": _archive_entries(self._env, fd)})
        if op == "replace" and set(msg) == {"op", "checkpoint"}:
            return self._with_root(lambda fd: self._replace(fd, msg["checkpoint"]))
        raise HelperRefused("request_invalid")

    def _with_root(self, fn):
        fd = _open_dir(self._env, self._env.layout.root_dir, None, self._env.owners.root_uid,
                       self._env.owners.group_gid, 0o750, "cortados-broker")
        if fd is None:
            raise HelperRefused("audit_checkpoint_missing")
        try:
            return fn(fd)
        finally:
            self._env.fs.close(fd)

    def _replace(self, root_fd, new):
        env = self._env
        raw = _read_root_file(env, root_fd, CHECKPOINT)
        if raw is None:
            raise HelperRefused("audit_checkpoint_missing")
        old = _parse(raw)
        if not _checkpoint_ok(old) or old["format"] not in env.versions.cp_read:
            raise HelperRefused("checkpoint_unreadable")
        if not _checkpoint_ok(new) or new["format"] not in env.versions.cp_read:
            raise HelperRefused("checkpoint_invalid")
        if not _transition_ok(old, new):
            raise HelperRefused("checkpoint_transition_refused")
        _replace_checkpoint_file(env, root_fd, new, "checkpoint")
        return {"ok": True}


class HelperClient:
    """The daemon's side: `transport(request bytes) -> response bytes` reaches the root helper."""

    def __init__(self, transport):
        self._transport = transport

    def _ask(self, msg, keys):
        answer = _parse(self._transport(encode(msg)))
        if answer is not None and answer.get("ok") is True and set(answer) == keys:
            return answer
        code = answer.get("error") if answer is not None and answer.get("ok") is False else None
        raise HelperRefused(code if isinstance(code, str) and _HELPER_CODE.match(code) else "helper_failed")

    def replace(self, checkpoint):
        self._ask({"op": "replace", "checkpoint": checkpoint}, {"ok"})

    def archive_entries(self) -> bool:
        got = self._ask({"op": "archive_entries"}, {"ok", "entries"})["entries"]
        if type(got) is not bool:
            raise HelperRefused("helper_failed")
        return got


_HELPER_CODE = re.compile(r"[a-z_]{1,40}(:[A-Za-z0-9._/-]{1,120})?\Z")


# ---------------------------------------------------------------- path checks (S1) and the lock (S2)

def _invalid(label):
    return AuditError("audit_dir_invalid:" + label)


class _Unreadable(AuditError):
    """`audit_dir_invalid` for an actor that must be able to read; the offline verifier says `audit_unreadable`."""


def _label(name) -> str:
    return name if re.match(r"[A-Za-z0-9._-]{1,64}\Z", name) else INVALID_NAME


def _require(st, kind, uid, gid, mode, label):
    good = stat.S_ISDIR(st.st_mode) if kind == "dir" else stat.S_ISREG(st.st_mode)
    if not good or st.st_uid != uid or (gid is not None and st.st_gid != gid):
        raise _invalid(label)
    if mode is None:
        if st.st_mode & 0o022:
            raise _invalid(label)
    elif stat.S_IMODE(st.st_mode) != mode:
        raise _invalid(label)


def _open_dir(env, name, dir_fd, uid, gid, mode, label):
    """A verified descriptor of a directory, None when it does not exist. Never follows a symlink at `name`."""
    try:
        fd = env.fs.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except PermissionError:
        raise
    except OSError:
        raise _invalid(label) from None
    try:
        _require(env.fs.fstat(fd), "dir", uid, gid, mode, label)
    except BaseException:
        env.fs.close(fd)
        raise
    return fd


def _checked_dir(env, name, dir_fd, uid, gid, mode, label):
    try:
        return _open_dir(env, name, dir_fd, uid, gid, mode, label)
    except PermissionError:
        raise _Unreadable(_invalid(label).reason) from None


def _lstat(env, name, dir_fd):
    try:
        return env.fs.lstat(name, dir_fd)
    except FileNotFoundError:
        return None


def _archive_entries(env, root_fd) -> bool:
    """Whether archive/ holds anything; every entry must be a root-owned 0700 directory."""
    fd = _open_dir(env, ARCHIVE, root_fd, env.owners.root_uid, None, 0o700, ARCHIVE)
    if fd is None:
        return False
    try:
        names = env.fs.listdir(fd)
        for name in names:
            st = _lstat(env, name, fd)
            if st is not None:
                _require(st, "dir", env.owners.root_uid, None, 0o700, ARCHIVE + "/" + _label(name))
        return bool(names)
    finally:
        env.fs.close(fd)


class _Dirs:
    """One survey of the audit paths: verified directory descriptors and what exists. Reads no file content."""

    def __init__(self, env):
        self._env = env
        self.root = self.state = self.audit = None
        self.lock_st = None
        self.has_checkpoint = self.has_tmp = self.archived = False
        self.entries = []

    @property
    def prior(self) -> bool:
        return bool(self.has_checkpoint or self.has_tmp or self.entries or self.archived)

    def close(self):
        for name in ("audit", "state", "root"):
            fd = getattr(self, name)
            setattr(self, name, None)
            if fd is not None:
                self._env.fs.close(fd)


def _survey(env) -> _Dirs:
    d, o, fs = _Dirs(env), env.owners, env.fs
    try:
        d.root = _checked_dir(env, env.layout.root_dir, None, o.root_uid, o.group_gid, 0o750, "cortados-broker")
        if d.root is not None:
            found = {}
            for name in (LOCK, CHECKPOINT, CHECKPOINT_TMP):
                found[name] = _lstat(env, name, d.root)
                if found[name] is not None:
                    _require(found[name], "file", o.root_uid, o.group_gid, 0o640, name)
            d.lock_st = found[LOCK]
            d.has_checkpoint, d.has_tmp = found[CHECKPOINT] is not None, found[CHECKPOINT_TMP] is not None
            try:
                d.archived = _archive_entries(env, d.root)
            except PermissionError:
                d.archived = _archived_by_helper(env, d.root)
        d.state = _checked_dir(env, env.layout.state_dir, None, o.broker_uid, None, None, "state")
        if d.state is not None:
            d.audit = _checked_dir(env, AUDIT_DIR, d.state, o.broker_uid, None, 0o700, AUDIT_DIR)
        if d.audit is not None:
            d.entries = fs.listdir(d.audit)
            for name in d.entries:
                st = _lstat(env, name, d.audit)
                label = AUDIT_DIR + "/" + _label(name)
                if st is None:
                    continue
                if name == LIVE or SEGMENT_RE.match(name):
                    _require(st, "file", o.broker_uid, None, 0o600, label)
                elif stat.S_ISLNK(st.st_mode):      # any other unlisted name is audit_corrupt, decided later
                    raise _invalid(label)
        return d
    except BaseException:
        d.close()
        raise


def _archived_by_helper(env, root_fd) -> bool:
    st = _lstat(env, ARCHIVE, root_fd)
    if st is None:
        return False
    _require(st, "dir", env.owners.root_uid, None, 0o700, ARCHIVE)
    label = ARCHIVE
    try:
        if env.helper is not None:
            return env.helper.archive_entries()
    except HelperRefused as exc:
        if exc.reason.startswith("audit_dir_invalid:archive"):
            label = exc.reason.partition(":")[2]
    except Exception:   # noqa: BLE001 - an unreachable helper: refuse, fixed reason
        pass
    raise _invalid(label) from None


class HeldLock:
    """The audit lock, held until release() (or process exit: the kernel drops it)."""

    def __init__(self, env, fd, ino):
        self._env, self._fd, self._ino = env, fd, ino

    @property
    def released(self) -> bool:
        return self._fd is None

    def check(self, st):
        if st is None or (st.st_dev, st.st_ino) != self._ino:
            raise _invalid(LOCK)

    def release(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            self._env.fs.close(fd)


@contextlib.contextmanager
def _no_umask():
    """Root entry points only (single-threaded): a path is created with its final mode, so no crash leaves another."""
    old = os.umask(0)
    try:
        yield
    finally:
        os.umask(old)


def _io_reason(exc, phase) -> str:
    return ("audit_disk_full:" if getattr(exc, "errno", None) == errno.ENOSPC else "audit_write_failed:") + phase


def _create_lock(env, d):
    fs, o = env.fs, env.owners
    if d.root is None:
        fs.mkdir(env.layout.root_dir, 0o750, None, "init.mkdir")
        fd = fs.open(env.layout.root_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fs.own(fd, o.root_uid, o.group_gid, 0o750, "init.own")
        finally:
            fs.close(fd)
        parent = os.open(os.path.dirname(env.layout.root_dir), os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            fs.fsync(parent, "init.dirsync")
        finally:
            fs.close(parent)
        d.root = _checked_dir(env, env.layout.root_dir, None, o.root_uid, o.group_gid, 0o750, "cortados-broker")
    try:
        fd = fs.open(LOCK, os.O_RDONLY | os.O_CREAT | os.O_EXCL, 0o640, dir_fd=d.root, point="init.lock")
    except FileExistsError:
        return      # a racing actor made it; the lock itself decides who goes first
    try:
        fs.own(fd, o.root_uid, o.group_gid, 0o640, "init.own")
    finally:
        fs.close(fd)
    fs.fsync(d.root, "init.dirsync")


def take_lock(env, create=False) -> HeldLock:
    """S1 + S2. `create`: False (daemon, verify), "install" (only where no prior state exists) or True (`audit init`)."""
    d = _survey(env)
    try:
        if d.lock_st is None:
            if create is not True and d.prior:
                raise _invalid(LOCK)
            if not create:
                raise AuditError("audit_not_initialized")
            reason = None
            try:
                with _no_umask():
                    _create_lock(env, d)
            except OSError as exc:
                reason = _io_reason(exc, "init")
            if reason:
                raise AuditError(reason)
        reason = None
        try:
            fd = env.fs.open(LOCK, os.O_RDONLY | os.O_NONBLOCK, dir_fd=d.root)
        except OSError:
            reason = "audit_dir_invalid:" + LOCK
        if reason:
            raise AuditError(reason)
        held = None
        try:
            st = env.fs.fstat(fd)
            _require(st, "file", env.owners.root_uid, env.owners.group_gid, 0o640, LOCK)
            try:
                env.fs.flock(fd)
                held = HeldLock(env, fd, (st.st_dev, st.st_ino))
            except OSError:
                pass
            if held is None:
                raise AuditError("audit_locked")
            held.check(_lstat(env, LOCK, d.root))
            return held
        except BaseException:
            env.fs.close(fd)
            raise
    finally:
        d.close()


def _survey_locked(env, lock) -> _Dirs:
    d = _survey(env)
    try:
        lock.check(d.lock_st)
        return d
    except BaseException:
        d.close()
        raise


# ---------------------------------------------------------------- replay state

class _State:
    """What the chain leaves open: recovery and retention accounting only, never authority."""

    def __init__(self):
        self.tokens, self.tombs, self.ended = {}, {}, set()
        self.approvals, self.calls, self.secrets, self.blocked = {}, {}, {}, {}

    def apply(self, r):
        event, seq = r["event"], r["seq"]
        if event == "token_minted":
            self.tokens[r["token_id"]] = {"task_id": r["task_id"], "seq": seq, "expires_at": r["expires_at"],
                                          "expired": False}
        elif event == "token_expired":
            if r["token_id"] in self.tokens:
                self.tokens[r["token_id"]]["expired"] = True
        elif event == "token_revoked":
            t = self.tokens.pop(r["token_id"], None)
            if r["reason"] == "restart" and t is not None:
                self.tombs[r["token_id"]] = t
            else:
                self.ended.add(r["token_id"])
        elif event == "approval_requested":
            self.approvals[r["approval_id"]] = (r["task_id"], seq)
        elif event == "approval_granted":
            self.approvals.setdefault(r["approval_id"], (r["task_id"], seq))
        elif event in ("approval_denied", "approval_consumed", "approval_expired"):
            self.approvals.pop(r["approval_id"], None)
        elif event == "call_decision" and r["decision"] == "allowed":
            self.calls[r["call_id"]] = (r["task_id"], seq)
        elif event == "call_outcome":
            self.calls.pop(r["call_id"], None)
        elif event in ("secret_set", "secret_removed"):
            self.secrets[r["operation_id"]] = (r["secret_name"], seq)
        elif event == "secret_outcome":
            _name, opened = self.secrets.pop(r["operation_id"], (None, seq))
            if r["decision"] == "unknown":
                self.blocked.setdefault(r["secret_name"], opened)
            elif r["decision"] == "succeeded":
                self.blocked.pop(r["secret_name"], None)

    def oldest_needed(self, now):
        """The oldest seq something still unresolved needs (None: nothing)."""
        seqs = [t["seq"] for t in self.tokens.values()]
        seqs += [t["seq"] for t in self.tombs.values() if t["expires_at"] > now]
        seqs += [s for _, s in self.approvals.values()] + [s for _, s in self.calls.values()]
        seqs += [s for _, s in self.secrets.values()] + list(self.blocked.values())
        return min(seqs) if seqs else None


Recovery = namedtuple("Recovery", "revoked_tokens expired_approvals unknown_calls unknown_secrets blocked_secrets repairs")
# `summary`: (history id, first seq, last seq, segment count) of a chain that verified, for the fixed output of 6.1.
VerifyResult = namedtuple("VerifyResult", "exit_code condition reason summary", defaults=(None,))


# ---------------------------------------------------------------- classification (read-only, shared by every actor)

class _Chain:
    def __init__(self):
        self.state = _State()
        self.last_v = 0
        self.last_wall = self.max_wall = ""
        self.live_first_wall = None
        self.segment_wall = {}      # closed segment -> wall time of its last record
        self.tail_record, self.tail_bytes = None, 0

    def add(self, rec):
        self.state.apply(rec)
        self.last_v = rec["v"]
        self.last_wall = rec["wall_time"]
        self.max_wall = max(self.max_wall, rec["wall_time"])


class _Classified:
    def __init__(self, result, cp=None, chain=None):
        self.result, self.cp, self.chain = result, cp, chain


class _Corrupt(Exception):
    pass


class _Segment:
    def __init__(self, data):
        self.data = data
        self.lines = data.split(b"\n")
        self.fragment = self.lines.pop()
        self.parsed = [_parse(x) for x in self.lines]


def _read_file(env, dir_fd, name, uid, gid, mode, label):
    """Content of a verified regular file (checked on the descriptor, not the path), None when absent."""
    reason = None
    try:
        fd = env.fs.open(name, os.O_RDONLY | os.O_NONBLOCK, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError:
        reason = "audit_dir_invalid:" + label
    if reason:
        raise AuditError(reason)
    try:
        _require(env.fs.fstat(fd), "file", uid, gid, mode, label)
        return env.fs.read(fd)
    except OSError:
        reason = "audit_corrupt"    # an unreadable file proves nothing; refuse (and `--after-loss` refuses too)
    finally:
        env.fs.close(fd)
    raise AuditError(reason)


def _read_root_file(env, root_fd, name):
    return _read_file(env, root_fd, name, env.owners.root_uid, env.owners.group_gid, 0o640, name)


def _classify(env, d) -> _Classified:
    if not d.prior:
        return _Classified("none")
    raw = _read_root_file(env, d.root, CHECKPOINT) if d.has_checkpoint else None
    if raw is None:
        return _Classified("audit_checkpoint_missing")
    cp = _parse(raw)
    if cp is not None and _is_int(cp.get("format")) and cp["format"] not in env.versions.cp_read:
        return _Classified("audit_version_unsupported")
    segs = {}
    for name in d.entries:
        if name == LIVE or SEGMENT_RE.match(name):
            data = _read_file(env, d.audit, name, env.owners.broker_uid, None, 0o600, AUDIT_DIR + "/" + name)
            if data is not None:
                segs[name] = _Segment(data)
    last = 0
    for name in sorted(segs, key=lambda n: (n == LIVE, n)):     # closed segments by first seq, then the live one
        for obj in segs[name].parsed:
            if obj is not None and _is_int(obj.get("v")):
                if obj["v"] not in env.versions.record_read or obj["v"] < last:
                    return _Classified("audit_version_unsupported")
                last = obj["v"]
    if not _checkpoint_ok(cp):
        return _Classified("audit_corrupt")
    chain = _Chain()
    try:
        result = _walk(env, d, cp, segs, chain)
    except _Corrupt:
        result = "audit_corrupt"
    return _Classified(result, cp, chain)


def _need(ok):
    if not ok:
        raise _Corrupt


def _walk(env, d, cp, segs, chain) -> str:
    """Compare every retained byte with the checkpoint; the result, or _Corrupt."""
    present, pending = set(d.entries), cp["pending"]
    closed = list(cp["manifest"])
    listed = {e["name"] for e in closed}
    live_bytes, gone = cp["live_bytes"], []
    if pending is None:
        _need(present == listed | {LIVE})
    elif pending["kind"] == "rotation":
        target = pending["segment"]["name"]
        if present != listed | {LIVE}:                  # R3 done, R4 maybe: the target holds what the live one did
            _need(present in (listed | {target}, listed | {target, LIVE}))
            closed.append(pending["segment"])
            live_bytes = 0
            _need(LIVE not in segs or not segs[LIVE].data)
    else:
        gone = [e for e in pending["segments"] if e["name"] in present]
        _need(present == listed | {LIVE} | {e["name"] for e in gone})
    _need(set(segs) == present)
    for e in gone:                                      # still-present pruned segments: each as recorded
        _closed(env, cp, e, segs[e["name"]], None)
    at = (cp["anchor"]["seq"], cp["anchor"]["prev_hash"])
    for e in closed:
        _need((e["first_seq"], e["prev_hash"]) == at)
        _closed(env, cp, e, segs[e["name"]], chain)
        at = (e["last_seq"] + 1, e["last_hash"])
    live = segs.get(LIVE) or _Segment(b"")
    _need(len(live.data) >= live_bytes and (live_bytes == 0 or live.data[live_bytes - 1:live_bytes] == b"\n"))
    rotating = pending is not None and pending["kind"] == "rotation"
    n, used, last_rec = 0, 0, None
    while used < live_bytes:
        last_rec = live.parsed[n]
        _record(env, cp, last_rec, live.lines[n], at)
        used += len(live.lines[n]) + 1
        at = (last_rec["seq"] + 1, last_rec["record_hash"])
        chain.add(last_rec)
        if n == 0:
            chain.live_first_wall = last_rec["wall_time"]
        if last_rec["event"] == "audit_rotated":
            _need(rotating and used == live_bytes and last_rec["segment"] == pending["segment"]["name"])
        n += 1
    _need(used == live_bytes and at == (cp["seq"] + 1, cp["record_hash"]))
    tail = live.data[live_bytes:]
    if pending is not None:
        _need(not tail)
        if live_bytes:
            want = "audit_rotated" if rotating else "audit_retained"
            _need(last_rec["event"] == want)
            _need(rotating or last_rec["segment"] == pending["segments"][-1]["name"])
        return "pending_step"
    if not tail:
        return "clean"
    if b"\n" not in tail:
        chain.tail_bytes = len(tail)
        return "torn_tail"
    _need(not live.fragment and n == len(live.lines) - 1)   # exactly one newline-terminated record
    rec = live.parsed[n]
    _record(env, cp, rec, live.lines[n], at)
    _need(_after_record(cp, rec, len(tail), cp["format"]) is not None)
    chain.tail_record, chain.tail_bytes = rec, len(tail)
    if n == 0:
        chain.live_first_wall = rec["wall_time"]
    return "unchecked_record"


def _record(env, cp, rec, line, at):
    _need(_record_ok(rec, line + b"\n", env.versions))
    _need((rec["seq"], rec["prev_hash"]) == at and rec["history_id"] == cp["history_id"])


def _closed(env, cp, e, seg, chain):
    """One closed segment, exactly as its manifest entry records it."""
    _need(len(seg.data) == e["bytes"] and not seg.fragment and bool(seg.lines))
    at = (e["first_seq"], e["prev_hash"])
    for i, (line, rec) in enumerate(zip(seg.lines, seg.parsed)):
        _record(env, cp, rec, line, at)
        at = (rec["seq"] + 1, rec["record_hash"])
        _need((rec["event"] == "audit_rotated") == (i == len(seg.lines) - 1))
        if chain is not None:
            chain.add(rec)
    _need(at == (e["last_seq"] + 1, e["last_hash"]) and rec["segment"] == e["name"])
    if chain is not None:
        chain.segment_wall[e["name"]] = rec["wall_time"]


def _classified_now(env, lock) -> _Classified:
    d = _survey_locked(env, lock)
    try:
        return _classify(env, d)
    finally:
        d.close()


def _as_verify(c) -> VerifyResult:
    if c.result in OK_RESULTS:
        summary = (c.cp["history_id"], c.cp["anchor"]["seq"], c.cp["seq"], len(c.cp["manifest"]) + 1)
        return VerifyResult(*((0, None) if c.result == "clean" else (3, c.result)), None, summary)
    return VerifyResult(1, None, "audit_not_initialized" if c.result == "none" else c.result)


def verify_offline(env) -> VerifyResult:
    """Under the lock, writing nothing. Exit 0 exact, 3 one named recoverable condition, 1 a fixed refusal."""
    try:
        lock = take_lock(env)
        try:
            return _as_verify(_classified_now(env, lock))
        finally:
            lock.release()
    except _Unreadable:
        return VerifyResult(1, None, "audit_unreadable")
    except AuditError as exc:
        return VerifyResult(1, None, exc.reason)


# ---------------------------------------------------------------- `audit init` (the only genesis writer)

def audit_init(env, lock=None, after_loss=False) -> str:
    """Root only. `lock`: the HeldLock install already took (never a second flock, 6.3). Returns the history id."""
    if lock is not None and lock.released:
        raise AuditError("audit_locked")
    mine = lock is None
    if mine:
        lock = take_lock(env, create=True)
    reason = None
    try:
        with _no_umask():
            return _init_locked(env, lock, after_loss)
    except OSError as exc:
        reason = _io_reason(exc, "init")
    finally:
        if mine:
            lock.release()
    raise AuditError(reason) from None


def _init_locked(env, lock, after_loss):
    d = _survey_locked(env, lock)
    try:
        c = _classify(env, d)
        prev = None
        if not after_loss:
            if c.result != "none":
                raise AuditError("audit_prior_state")
        elif c.result == "none":
            raise AuditError("audit_not_initialized")
        elif c.result in OK_RESULTS:
            raise AuditError("audit_intact")
        elif c.result not in ("audit_checkpoint_missing", "audit_corrupt"):
            raise AuditError(c.result)
        if d.state is None:
            raise _invalid("state")
        if after_loss:
            prev = _archive(env, d, c)
        return _write_genesis(env, d, prev)
    finally:
        d.close()


def _new_dir(env, name, parent_fd, uid, gid, mode, prefix):
    """Create a directory and return its descriptor; a directory swapped in under the name is refused, not adopted."""
    fs = env.fs
    fs.mkdir(name, mode, parent_fd, prefix + ".mkdir")
    fd = fs.open(name, os.O_RDONLY | os.O_DIRECTORY, dir_fd=parent_fd)
    try:
        if os.fstat(fd).st_uid != os.geteuid():
            raise _invalid(_label(name))
        fs.own(fd, uid, gid, mode, prefix + ".own")
        fs.fsync(parent_fd, prefix + ".dirsync")
        return fd
    except BaseException:
        fs.close(fd)
        raise


def _archive(env, d, c):
    """`--after-loss`: move (never delete) the old state. The audit directory moves in one rename, first: from then on,
    until the new checkpoint exists, no crash can leave a subset of the old files that classifies clean or recoverable.
    It stays a directory in the archive, so no file name in it can collide with the checkpoint's or the manifest's."""
    fs, uid, archive_id = env.fs, env.owners.root_uid, new_id()
    files = [AUDIT_DIR + "/" + n for n in d.entries]
    files += [n for n, there in ((CHECKPOINT_TMP, d.has_tmp), (CHECKPOINT, d.has_checkpoint)) if there]
    top = _checked_dir(env, ARCHIVE, d.root, uid, None, 0o700, ARCHIVE)
    if top is None:
        top = _new_dir(env, ARCHIVE, d.root, uid, None, 0o700, "archive")
    box = None
    try:
        box = _new_dir(env, archive_id, top, uid, None, 0o700, "archive")
        fd = fs.open("manifest.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=box, point="archive.create")
        try:
            fs.write(fd, encode({"archive_id": archive_id, "classified": c.result, "files": files}), "archive.write")
            fs.fsync(fd, "archive.fsync")
        finally:
            fs.close(fd)
        fs.fsync(box, "archive.dirsync")
        if d.audit is not None:
            fs.rename(AUDIT_DIR, AUDIT_DIR, d.state, box, "archive.rename")
            fd, d.audit, d.entries = d.audit, None, []
            fs.close(fd)
            fs.fsync(box, "archive.dirsync")
            fs.fsync(d.state, "archive.dirsync")
        for name in (CHECKPOINT_TMP, CHECKPOINT):
            if name in files:
                fs.rename(name, name, d.root, box, "archive.rename")
                fs.fsync(box, "archive.dirsync")
                fs.fsync(d.root, "archive.dirsync")
    finally:
        if box is not None:
            fs.close(box)
        fs.close(top)
    cp = c.cp or dict.fromkeys(("history_id", "seq", "record_hash"))    # unreadable or absent: nulls
    return {"archive_id": archive_id, "history_id": cp["history_id"], "seq": cp["seq"], "record_hash": cp["record_hash"]}


def _write_genesis(env, d, prev) -> str:
    """I1 the genesis segment, I2 the first checkpoint. On an I/O error: remove, by inode, what this run created."""
    fs, o, history = env.fs, env.owners, new_id()
    created = []
    try:
        if o.broker_uid is None:
            raise _invalid("state")
        if d.audit is None:
            d.audit = _new_dir(env, AUDIT_DIR, d.state, o.broker_uid, o.group_gid, 0o700, "init")
        else:
            fs.fsync(d.state, "init.dirsync")       # an interrupted earlier run made it, perhaps not durably
        values = {"genesis_mode": "after_loss" if prev else "install"}
        if prev:
            values["prev_terminal_checkpoint"] = prev
        rec = _make_record("audit_genesis", values, v=env.versions.record_write, history_id=history, seq=0,
                           wall_time=utc(env.clock.wall()), epoch=0, prev_hash=None)
        line = encode(rec)
        fd = fs.open(LIVE, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_APPEND, 0o600, dir_fd=d.audit, point="init.create")
        try:
            created.append((d.audit, (LIVE,), os.fstat(fd).st_ino))
            fs.own(fd, o.broker_uid, o.group_gid, 0o600, "init.own")
            fs.write(fd, line, "init.write")
            fs.fsync(fd, "init.fsync")
        finally:
            fs.close(fd)
        fs.fsync(d.audit, "init.dirsync")
        cp = {"format": env.versions.cp_write, "history_id": history, "seq": 0, "record_hash": rec["record_hash"],
              "live_bytes": len(line), "manifest": [], "anchor": {"seq": 0, "prev_hash": None}, "pending": None}
        _replace_checkpoint_file(env, d.root, cp, "init", created)
        return history
    except OSError:
        for dir_fd, names, ino in reversed(created):    # checkpoint first: a left-over segment alone is L14's state
            for name in names:
                try:
                    if env.fs.lstat(name, dir_fd).st_ino == ino:
                        fs.unlink(name, dir_fd, "init.unlink")
                        fs.fsync(dir_fd, "init.dirsync")
                except OSError:
                    pass
        raise


class InstallGate:
    """Install's whole contact with audit state (11.3): construct at step 1, `finish()` at step 8, then `release()`."""

    def __init__(self, env):
        self._env = env
        self.lock = take_lock(env, create="install")
        try:
            self.result = _classified_now(env, self.lock).result
            if self.result != "none" and self.result not in OK_RESULTS:
                raise AuditError(self.result)
        except BaseException:
            self.release()
            raise

    def finish(self):
        if self.result == "none":
            audit_init(self._env, lock=self.lock)

    def release(self):
        self.lock.release()


def install_gate(env) -> InstallGate:
    return InstallGate(env)


# ---------------------------------------------------------------- the daemon's log

class AuditLog:
    """The one serialized writer. See the module docstring for the interface; construct with `AuditLog.start`."""

    def __init__(self, env, lock, dirs, classified):
        chain = classified.chain
        self._env, self._fs, self._lock, self._dirs = env, env.fs, lock, dirs
        self._cp, self._state = classified.cp, chain.state
        self._last_wall, self._max_wall = chain.last_wall, chain.max_wall
        self._live_first_wall, self._segment_wall = chain.live_first_wall, dict(chain.segment_wall)
        self._mu = threading.RLock()
        self._fd = None
        self._on_fatal = None
        self._serving = False
        self._closed = False
        self._wall0, self._mono0 = env.clock.wall(), env.clock.monotonic()
        self.epoch = new_id()
        self.failed = None
        self.recovery = None

    def __repr__(self):
        return "<AuditLog seq=%d failed=%s>" % (self._cp["seq"], self.failed)

    @classmethod
    def start(cls, env, on_fatal=None, clear_asks=None):
        lock = take_lock(env)                                   # S1, S2
        dirs = log = None
        try:
            dirs = _survey_locked(env, lock)
            c = _classify(env, dirs)                            # S3
            if c.result not in OK_RESULTS:
                raise AuditError("audit_not_initialized" if c.result == "none" else c.result)
            last_v = c.chain.tail_record["v"] if c.chain.tail_record else c.chain.last_v
            if env.versions.record_write < last_v or env.versions.cp_write < c.cp["format"]:
                raise AuditError("audit_version_unsupported")   # this build could only make a version decrease
            log = cls(env, lock, dirs, c)
            repairs = log._repair(c)                            # S4
            log._boot(repairs, clear_asks)                      # S5
            log._on_fatal, log._serving = on_fatal, True
            return log
        except BaseException:
            if log is not None:
                log.abandon()
            else:
                if dirs is not None:
                    dirs.close()
                lock.release()
            raise

    # -- failure
    def _fail(self, reason):
        if self.failed is None:
            self.failed = reason
            if self._on_fatal is not None:
                try:
                    self._on_fatal(reason)
                except Exception:   # noqa: BLE001 - the refusal below must still reach the caller
                    pass

    def _step(self, phase, fn):
        """Run one write step; any failure is fatal to this log with its fixed reason."""
        try:
            return fn()
        except HelperRefused as exc:
            code = exc.reason
            if code == "audit_checkpoint_missing" or code.startswith("audit_dir_invalid:"):
                reason = code
            else:
                reason = ("audit_disk_full:" if code == "disk_full" else "audit_write_failed:") + phase
        except AuditError as exc:
            reason = exc.reason
        except Exception as exc:    # noqa: BLE001
            reason = _io_reason(exc, phase)
        except BaseException:
            self._fail("audit_write_failed:" + phase)
            raise
        self._fail(reason)
        raise AuditError(reason) from None

    def _require_open(self):
        if self.failed is not None:
            raise AuditError(self.failed)
        if self._closed:
            raise AuditError("audit_closed")

    # -- the write order
    def _open_live(self):
        fd = self._fs.open(LIVE, os.O_RDWR | os.O_APPEND | os.O_NONBLOCK, dir_fd=self._dirs.audit)
        self._fd = fd
        _require(self._fs.fstat(fd), "file", self._env.owners.broker_uid, None, 0o600, AUDIT_DIR + "/" + LIVE)

    def _close_live(self):
        fd, self._fd = self._fd, None
        if fd is not None:
            self._fs.close(fd)

    def _check_paths(self, expected_bytes):
        """Before each W3: the live path, the audit directory and the lock are still the ones this process holds."""
        d, fs = self._dirs, self._fs

        def same(st, fd):
            mine = fs.fstat(fd)
            return st is not None and (st.st_dev, st.st_ino) == (mine.st_dev, mine.st_ino)
        st = _lstat(self._env, LIVE, d.audit)
        if not same(st, self._fd) or st.st_size != expected_bytes or not same(
                _lstat(self._env, AUDIT_DIR, d.state), d.audit):
            raise AuditError("audit_corrupt")
        self._lock.check(_lstat(self._env, LOCK, d.root))

    def _w3(self, cp):
        self._env.helper.replace(cp)
        self._cp = cp

    def _write(self, event, values, append_phase="append", checkpoint_phase="checkpoint"):
        def w1_w2():
            rec = _make_record(event, values, v=self._env.versions.record_write, history_id=self._cp["history_id"],
                               seq=self._cp["seq"] + 1, wall_time=utc(self._env.clock.wall()), epoch=self.epoch,
                               prev_hash=self._cp["record_hash"])
            line = encode(rec)
            self._fs.write(self._fd, line, "append.write")
            self._fs.fsync(self._fd, "append.fsync")
            return rec, len(line)

        def w3():
            cp = _after_record(self._cp, rec, size, self._env.versions.cp_write)
            self._check_paths(cp["live_bytes"])
            self._w3(cp)
        rec, size = self._step(append_phase, w1_w2)
        self._step(checkpoint_phase, w3)
        self._note(rec)
        return rec

    def _note(self, rec):
        """A record became durable and checkpointed."""
        self._state.apply(rec)
        self._last_wall = rec["wall_time"]
        self._max_wall = max(self._max_wall, rec["wall_time"])
        if self._live_first_wall is None:
            self._live_first_wall = rec["wall_time"]

    # -- rotation and pruning (two-phase; the same code finishes a step after a crash)
    def _finish_pending(self, phase):
        self._step(phase, self._finish_rotation if self._cp["pending"]["kind"] == "rotation" else self._finish_prune)

    def _finish_rotation(self):
        fs, audit, target = self._fs, self._dirs.audit, self._cp["pending"]["segment"]["name"]
        names = fs.listdir(audit)
        if target not in names:                                                     # R3
            fs.rename(LIVE, target, audit, audit, "rotate.rename")
            names = [n for n in names if n != LIVE]
        self._close_live()
        if LIVE not in names:                                                       # R4
            fs.fsync(audit, "rotate.dirsync")
            fd = fs.open(LIVE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=audit, point="rotate.create")
            try:
                fs.own(fd, self._env.owners.broker_uid, None, 0o600, "rotate.own")
            finally:
                fs.close(fd)
        self._open_live()
        fs.fsync(self._fd, "rotate.fsync")
        fs.fsync(audit, "rotate.dirsync")
        self._w3(_after_step(self._cp, self._env.versions.cp_write))                # R5
        self._segment_wall[target] = self._last_wall    # audit_rotated is the last record of its segment
        self._live_first_wall = None

    def _finish_prune(self):
        fs, audit = self._fs, self._dirs.audit
        present = set(fs.listdir(audit))
        for e in self._cp["pending"]["segments"]:                                   # P3
            if e["name"] in present:
                fs.unlink(e["name"], audit, "prune.unlink")
            self._segment_wall.pop(e["name"], None)
        fs.fsync(audit, "prune.dirsync")
        self._w3(_after_step(self._cp, self._env.versions.cp_write))                # P4

    def _maintain(self):
        if self._live_first_wall is not None and self._live_first_wall[:10] < utc(self._env.clock.wall())[:10]:
            self._write("audit_rotated", {"segment": _segment_name(_live_start(self._cp)[0])}, "rotate", "rotate")
            self._finish_pending("rotate")
        self._prune()

    def _prune(self) -> int:
        if not self._clock_ok():
            return 0
        now = self._env.clock.wall()
        cutoff, needed = utc(now - MIN_AGE_S), self._state.oldest_needed(utc(now))
        manifest, n = self._cp["manifest"], 0
        while (n < len(manifest) - MIN_NEWER_SEGMENTS and self._segment_wall[manifest[n]["name"]] <= cutoff
               and (needed is None or manifest[n]["last_seq"] < needed)):
            n += 1
        if n:
            self._write("audit_retained", {"segment": manifest[n - 1]["name"], "anchor_seq": manifest[n]["first_seq"],
                                           "anchor_hash": manifest[n]["prev_hash"]}, "prune", "prune")
            self._finish_pending("prune")
        return n

    # -- S4 and S5
    def _repair(self, c):
        repairs = []
        if LIVE in self._dirs.entries:
            self._step("repair", self._open_live)
        if c.result == "torn_tail":
            def truncate():
                self._fs.truncate(self._fd, self._cp["live_bytes"], "repair.truncate")
                self._fs.fsync(self._fd, "repair.fsync")
            self._step("repair", truncate)
            repairs.append("torn_tail_truncated")
        elif c.result == "unchecked_record":
            rec = c.chain.tail_record

            def adopt():
                self._fs.fsync(self._fd, "repair.fsync")        # the crash may have come before W2
                self._w3(_after_record(self._cp, rec, c.chain.tail_bytes, self._env.versions.cp_write))
            self._step("repair", adopt)
            self._note(rec)
            repairs.append("record_adopted")
        if self._cp["pending"] is not None:
            repairs.append("rotation_completed" if self._cp["pending"]["kind"] == "rotation" else "prune_completed")
            self._finish_pending("repair")
        for code in repairs:
            self._write("audit_repaired", {"repair": code}, "repair", "repair")
        return tuple(repairs)

    def _boot(self, repairs, clear_asks):
        """6.2: end everything the last boot left open. Each record is missing-only, so a crash here just resumes."""
        self._write("broker_start", {})
        state, me = self._state, {"role": "broker", "uid": self._env.owners.broker_uid}
        now = utc(self._env.clock.wall())
        tokens = tuple(state.tokens.items())
        for token_id, t in tokens:
            base = {"task_id": t["task_id"], "token_id": token_id, "principal": me}
            if t["expires_at"] <= now and not t["expired"]:
                self._write("token_expired", dict(base, reason="expiry"))
            self._write("token_revoked", dict(base, reason="restart"))
        approvals = tuple(state.approvals.items())
        for approval_id, (task_id, _seq) in approvals:
            self._write("approval_expired", {"task_id": task_id, "approval_id": approval_id, "reason": "restart"})
        if clear_asks is not None:
            def clear():
                try:
                    clear_asks()
                except Exception:   # noqa: BLE001 - private ask files left behind: refuse to serve
                    raise OSError(errno.EIO, "clear_asks") from None
            self._step("repair", clear)
        calls = tuple(state.calls.items())
        for call_id, (task_id, _seq) in calls:
            self._write("call_outcome", {"task_id": task_id, "call_id": call_id, "decision": "unknown",
                                         "reason": "broker_restarted"})
        ops = tuple(state.secrets.items())
        for op, (name, _seq) in ops:
            self._write("secret_outcome", {"secret_name": name, "operation_id": op, "decision": "unknown",
                                           "reason": "broker_restarted"})
        self._write("broker_recovered", {})
        self.recovery = Recovery(tuple(t for t, _ in tokens), tuple(a for a, _ in approvals), tuple(c for c, _ in calls),
                                 tuple(sorted({n for _, (n, _s) in ops})), frozenset(state.blocked), repairs)

    # -- the interface
    @property
    def seq(self) -> int:
        with self._mu:
            return self._cp["seq"]

    def append(self, event, /, **fields) -> dict:
        with self._mu:
            self._require_open()
            values = _caller_values(event, fields)
            if values is None:
                raise AuditRecordInvalid()
            if event in _CLOCK_GATED and not self._clock_ok():
                raise AuditError("clock_untrusted")
            self._maintain()
            return copy.deepcopy(self._write(event, values))

    def activate(self, event, effect, /, **fields):
        return effect(self.append(event, **fields))

    def prune(self) -> int:
        with self._mu:
            self._require_open()
            return self._prune()

    def verify(self) -> VerifyResult:
        with self._mu:
            self._require_open()
            try:
                return _as_verify(_classified_now(self._env, self._lock))
            except AuditError as exc:
                return VerifyResult(1, None, exc.reason)

    def _clock_ok(self) -> bool:
        wall, mono = self._env.clock.wall(), self._env.clock.monotonic()
        # Against the LATEST persisted wall time, so neither another append nor a restart makes a rollback look healthy.
        return utc(wall) >= self._max_wall and (wall - self._wall0) - (mono - self._mono0) <= MAX_FORWARD_JUMP_S

    def clock_trusted(self) -> bool:
        with self._mu:
            return self._clock_ok()

    def token_status(self, token_id) -> str:
        with self._mu:
            token = self._state.tokens.get(token_id)
            if token is not None:
                due = token["expired"] or token["expires_at"] <= utc(self._env.clock.wall())
                return "token_expired" if due else "live"
            if token_id in self._state.tombs:
                return "broker_restarted"
            return "token_revoked" if token_id in self._state.ended else "unknown"

    def secret_blocked(self, name) -> bool:
        """An operation on this name has no certain outcome: do not inject it (`secret_state_unknown`)."""
        name = clean_name(name)
        with self._mu:
            return name in self._state.blocked or any(n == name for n, _ in self._state.secrets.values())

    def close(self):
        """Graceful stop: `broker_stop`, then release the lock. It exempts nothing from the next start's replay."""
        with self._mu:
            try:
                if not self._closed and self.failed is None:
                    self._write("broker_stop", {})
            finally:
                self.abandon()

    def abandon(self):
        """Drop every descriptor and the lock without writing (after a fatal error, or a failed start)."""
        with self._mu:
            self._closed = True
            self._close_live()
            self._dirs.close()
            self._lock.release()


def _caller_values(event, fields):
    """The validated, redacted fields of a caller's event, or None."""
    if not isinstance(event, str) or event not in EVENTS or event in _INTERNAL:
        return None
    if not set(fields) <= set(CALLER_FIELDS):
        return None
    values = {}
    for name, value in fields.items():
        if value is None:
            continue
        if name in _NAME_FIELDS:
            value = clean_name(value)
        elif name == "scope":
            if not isinstance(value, (list, tuple)):
                return None
            value = [clean_name(x) for x in value]
        values[name] = copy.deepcopy(value)
    if not _fields_ok(event, values):
        return None
    if len(encode(values)) > MAX_RECORD_BYTES:
        return None
    return values


# ---------------------------------------------------------------- closed-argument entry point

USAGE = "usage: cortados-broker audit init [--after-loss] | audit verify"
_COMMANDS = {("audit", "init"): "init", ("audit", "init", "--after-loss"): "after_loss", ("audit", "verify"): "verify"}


def main(argv=None, env=None, out=None) -> int:
    """Exactly the three commands above. Exit 0 ok, 3 verify found one recoverable condition, 1 refused, 2 usage."""
    out = sys.stdout if out is None else out
    command = _COMMANDS.get(tuple(sys.argv[1:] if argv is None else argv))
    if command is None:
        print(USAGE, file=out)
        return 2
    try:
        if env is None:
            env = production_env()
            if os.geteuid() != 0:
                raise AuditError("root_required")
        if command == "verify":
            return _print_verify(env, out)
        audit_init(env, after_loss=command == "after_loss")
        print("audit init: ok", file=out)
        return 0
    except AuditError as exc:
        reason = exc.reason
    except Exception:   # noqa: BLE001 - a fixed word, never a traceback with paths or payloads
        reason = "internal_error"
    print("audit refused: " + reason, file=out)
    return 1


def _print_verify(env, out) -> int:
    """6.1: the fixed result only (reason, history id, seq range, segment count), never a record."""
    got = verify_offline(env)
    text = "audit verify: " + (got.reason or got.condition or "ok")
    if got.summary is not None:
        text += " history=%s seq=%d-%d segments=%d" % got.summary
    print(text, file=out)
    return got.exit_code


def verify_main(argv=None, env=None, out=None) -> int:
    """`cortados-broker-verify` (6.1): root, read-only, no arguments, no shell variables. Stage 3 installs the program."""
    out = sys.stdout if out is None else out
    try:
        if len(sys.argv if argv is None else argv) > 1:
            raise AuditError("verify_args_refused")
        return _print_verify(production_env() if env is None else env, out)
    except AuditError as exc:
        reason = exc.reason
    except Exception:   # noqa: BLE001 - a fixed word, never a traceback with paths or payloads
        reason = "internal_error"
    print("audit refused: " + reason, file=out)
    return 1


if __name__ == "__main__":
    sys.exit(main())
