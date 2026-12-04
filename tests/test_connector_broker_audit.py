"""Connector broker audit log (#76, docs/CONNECTOR-BROKER.md 6.1, 6.3, 13.1): chain, redaction, lock, init, rotation.

Fakes only: throwaway directories, injected clock, filesystem faults, owner expectations and checkpoint helper. A
"crash" is a BaseException raised at one filesystem operation; nothing the code does afterwards may write.
"""
import ast
import contextlib
import datetime
import errno
import hashlib
import inspect
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import unittest.mock

from cortados_router import connectors
from cortados_router.broker import audit, paths

DAY = 86400.0
T0 = datetime.datetime(2026, 12, 1, 12, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
TASK = "t20261202174352-39d6cd04"
UID = os.getuid()
RUNNER = {"role": "runner", "uid": 601}
OWNER = {"role": "owner", "uid": 602}


class Crash(BaseException):
    """The process died at this filesystem operation."""


class FakeClock:
    def __init__(self):
        self.wall_t, self.mono_t = T0, 1000.0

    def wall(self):
        return self.wall_t

    def monotonic(self):
        return self.mono_t

    def advance(self, seconds):
        self.wall_t += seconds
        self.mono_t += seconds


class FaultFs(audit.Fs):
    """Counts every mutating operation; can fail one (by index or point), tear a write, or fake an owner."""

    def __init__(self):
        self.trace, self.on, self.fake_uid = [], None, {}
        self.tear = None

    def sync(self, fd):
        os.fstat(fd)  # the order matters here, not the platter

    def at(self, point, when):
        if when == "before":
            self.trace.append(point)
        if self.on is not None:
            self.on(point, when)

    def raw_write(self, fd, data):
        if self.tear is not None:
            n, exc = self.tear(data)
            os.write(fd, data[:n])
            if exc is None:
                return n
            raise exc
        return super().raw_write(fd, data)

    def _fake(self, st):
        uid = self.fake_uid.get((st.st_dev, st.st_ino))
        if uid is None:
            return st
        values = list(st)
        values[4] = uid
        return os.stat_result(values)

    def fstat(self, fd):
        return self._fake(super().fstat(fd))

    def lstat(self, name, dir_fd):
        return self._fake(super().lstat(name, dir_fd))

    def fail_point(self, point, exc, when="before", nth=0):
        seen = {"n": 0}

        def on(p, w):
            if p == point and w == when:
                seen["n"] += 1
                if seen["n"] == nth + 1:
                    raise exc
        self.on = on

    def fail_index(self, index, exc, persistent=False):
        seen = {"n": -1}

        def on(_point, when):
            if when == "before":
                seen["n"] += 1
                if seen["n"] == index or (persistent and seen["n"] >= index):
                    raise exc
        self.on = on

    def clear(self):
        self.on = self.tear = None
        self.trace = []


def enospc():
    return OSError(errno.ENOSPC, "CANARY-os-error-text")


def eio():
    return OSError(errno.EIO, "CANARY-os-error-text")


class BrokerAuditBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="cortados-test-broker-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = os.path.join(self.tmp, "db")
        self.state = os.path.join(self.tmp, "state")
        os.mkdir(self.state, 0o700)
        self.clock, self.fs = FakeClock(), FaultFs()
        self.fatal = []
        self.logs = []
        self.addCleanup(self.drop_all)
        self.env = self.make_env()

    def make_env(self, versions=None, fs=None):
        env = audit.Env(layout=paths.Layout(self.root, self.state), owners=audit.Owners(UID, UID, None),
                        fs=fs or self.fs, clock=self.clock, versions=versions or audit.Versions())
        server = audit.CheckpointHelper(env)
        env.helper = audit.HelperClient(lambda request: server.handle(request, UID))
        return env

    # -- actors
    def start(self, env=None, **kw):
        log = audit.AuditLog.start(env or self.env, on_fatal=self.fatal.append, **kw)
        self.logs.append(log)
        return log

    def kill(self, log):
        log.abandon()

    def drop_all(self):
        self.fs.clear()
        for log in self.logs:
            log.abandon()
        self.logs = []

    def init(self, env=None, **kw):
        return audit.audit_init(env or self.env, **kw)

    def verify(self, env=None):
        return audit.verify_offline(env or self.env)

    def install(self, env=None):
        """What install does with audit state (11.3 steps 1 and 8)."""
        gate = audit.install_gate(env or self.env)
        try:
            gate.finish()
            return gate.result
        finally:
            gate.release()

    def daemon_once(self, env=None):
        self.kill(self.start(env))

    ACTORS = ("daemon", "install", "init", "after_loss", "verify")

    def run_actor(self, actor, env=None):
        """The actor's fixed refusal reason, or None when it went ahead."""
        try:
            if actor == "daemon":
                self.daemon_once(env)
            elif actor == "install":
                self.install(env)
            elif actor == "init":
                self.init(env)
            elif actor == "after_loss":
                self.init(env, after_loss=True)
            else:
                got = self.verify(env)
                return got.reason if got.exit_code == 1 else None
        except audit.AuditError as exc:
            return exc.reason
        return None

    def refused(self, reason, fn, *a, **kw):
        with self.assertRaises(audit.AuditError) as caught:
            fn(*a, **kw)
        self.assertEqual(caught.exception.reason, reason)
        self.assertEqual(str(caught.exception), reason)
        return caught.exception

    def refuses_unchanged(self, expected, actors=("daemon", "install", "verify"), env=None):
        for actor in actors:
            with self.subTest(actor=actor):
                before = self.tree()
                self.assertEqual(self.run_actor(actor, env), expected)
                self.assertEqual(self.tree(), before)

    # -- state
    @property
    def audit_dir(self):
        return os.path.join(self.state, "audit")

    @property
    def live(self):
        return os.path.join(self.audit_dir, "audit.jsonl")

    @property
    def cp_path(self):
        return os.path.join(self.root, "checkpoint.json")

    def read(self, path):
        with open(path, "rb") as f:
            return f.read()

    def checkpoint(self):
        return json.loads(self.read(self.cp_path))

    def segments(self):
        return sorted(n for n in os.listdir(self.audit_dir) if n != "audit.jsonl")

    def records(self):
        out = []
        for name in self.segments() + ["audit.jsonl"]:
            p = os.path.join(self.audit_dir, name)
            if os.path.exists(p):
                out += [json.loads(x) for x in self.read(p).splitlines()]
        return out

    def events(self):
        return [r["event"] for r in self.records()]

    def tree(self):
        """Every audit path's type, mode and content (the empty lock file is never counted, 6.3)."""
        out = {}
        for base in (self.root, self.state):
            for d, dirs, files in os.walk(base):
                for n in dirs + files:
                    p = os.path.join(d, n)
                    rel = os.path.relpath(p, self.tmp)
                    if rel == "db/audit.lock":
                        continue
                    st = os.lstat(p)
                    if stat.S_ISLNK(st.st_mode):
                        out[rel] = ("link", os.readlink(p))
                    elif stat.S_ISREG(st.st_mode):
                        out[rel] = (st.st_mode, hashlib.sha256(self.read(p)).hexdigest())
                    else:
                        out[rel] = (st.st_mode, None)
        return out

    def put(self, path, data, mode=0o600):
        with open(path, "wb") as f:
            f.write(data)
        os.chmod(path, mode)

    def edit(self, path, fn):
        self.put(path, fn(self.read(path)), stat.S_IMODE(os.stat(path).st_mode))

    def empty_root(self):
        os.mkdir(self.root, 0o750)
        os.chmod(self.root, 0o750)
        self.put(os.path.join(self.root, "audit.lock"), b"", 0o640)

    def build(self, name):
        """State N, G, V (killed), C or R (killed) of 6.3."""
        if name == "N":
            return
        self.init()
        if name == "G":
            return
        log = self.start()
        self.mint(log, 1)
        self.call(log, 1)
        self.revoke(log, 1)
        if name == "R":
            self.clock.advance(DAY)
            self.mint(log, 2)
            self.revoke(log, 2)
            self.assertEqual(len(self.segments()), 1)
        if name == "C":
            log.close()
        else:
            self.kill(log)

    def fresh(self):
        """A new empty broker in the same test."""
        self.drop_all()
        shutil.rmtree(self.root, True)
        shutil.rmtree(self.state, True)
        os.mkdir(self.state, 0o700)
        self.clock, self.fs, self.fatal = FakeClock(), FaultFs(), []
        self.env = self.make_env()

    # -- sample events
    def tid(self, i):
        return hashlib.sha256(b"token-%d" % i).hexdigest()

    def cid(self, i):
        return hashlib.sha256(b"id-%d" % i).hexdigest()[:32]

    def chash(self, i):
        return connectors.call_hash("gmail", "send", {"n": i})

    def mint_fields(self, i, life=3600.0):
        return dict(task_id=TASK, token_id=self.tid(i), principal=RUNNER, tier="owner-unattended",
                    scope=["gmail"], expires_at=audit.utc(self.clock.wall() + life))

    def mint(self, log, i, life=3600.0):
        return log.append("token_minted", **self.mint_fields(i, life))

    def revoke(self, log, i, reason="task_end"):
        return log.append("token_revoked", task_id=TASK, token_id=self.tid(i), principal=RUNNER, reason=reason)

    def ask(self, log, i):
        return log.append("approval_requested", task_id=TASK, approval_id=self.cid(i), server="gmail", tool="send",
                          call_hash=self.chash(i), reason="requested")

    def approver(self):
        return dict(approving_principal="cortadosadmin", approved_at=audit.utc(self.clock.wall()))

    def grant(self, log, i):
        return log.append("approval_granted", task_id=TASK, approval_id=self.cid(i), principal=OWNER, reason="owner",
                          **self.approver())

    def consume(self, log, i):
        return log.append("approval_consumed", task_id=TASK, approval_id=self.cid(i), call_hash=self.chash(i),
                          reason="consumed", **self.approver())

    def allow(self, log, i, **kw):
        return log.append("call_decision", task_id=TASK, call_id=self.cid(100 + i), server="gmail", tool="send",
                          call_hash=self.chash(i), decision="allowed", **kw)

    def outcome(self, log, i, decision="succeeded"):
        return log.append("call_outcome", task_id=TASK, call_id=self.cid(100 + i), decision=decision)

    def call(self, log, i):
        self.allow(log, i)
        self.outcome(log, i)

    def rotate_days(self, log, days, first=1000):
        for n in range(days):
            self.clock.advance(DAY)
            self.call(log, first + n)

    def crash_start(self):
        with self.assertRaises(Crash):
            self.start()
        self.fs.clear()

    def ends_ok(self):
        got = self.verify()
        self.assertEqual((got.exit_code, got.reason), (0, None))


class PathsGuard(unittest.TestCase):
    def test_production_paths_refused_under_unittest(self):
        for root, state in ((paths.ROOT_DIR, "/tmp/x"), ("/tmp/x", paths.STATE_DIR),
                            ("/private" + paths.ROOT_DIR, "/tmp/x"), (paths.ROOT_DIR.upper(), "/tmp/x"),
                            ("/tmp/../var/db/cortados-broker", "/tmp/x"),
                            (os.path.expanduser("~/.config/cortados/broker"), "/tmp/x"),
                            ("/var/run/cortados-broker-mint", "/tmp/x"), ("/var/run/cortados-broker-owner", "/tmp/x"),
                            ("/var/run/cortados-broker-checkpoint/x", "/tmp/x")):
            with self.subTest(root=root, state=state), self.assertRaises(paths.PathsError):
                paths.Layout(root, state)
        with self.assertRaises(paths.PathsError):
            paths.Layout("relative", "/tmp/x")
        with self.assertRaises(paths.PathsError):
            paths.production()
        with self.assertRaises(audit.AuditError):
            audit.production_env()

    def test_suite_points_the_broker_at_throwaway_state(self):
        got = paths.current()
        tmp = os.path.realpath(tempfile.gettempdir())
        for p in (got.root_dir, got.state_dir):
            self.assertTrue(os.path.realpath(p).startswith(tmp + os.sep), p)

    def test_no_environment_override(self):
        for module in (paths, audit):
            with open(module.__file__, encoding="utf-8") as f:
                self.assertNotIn("environ", f.read())

    def test_package_line(self):
        with open(os.path.join(os.path.dirname(paths.__file__), "__init__.py"), encoding="utf-8") as f:
            self.assertEqual(f.read(), '"""Unified connector broker (#76)."""\n')


class WriteOrder(BrokerAuditBase):
    W = ["append.write", "append.fsync", "checkpoint.write", "checkpoint.fsync", "checkpoint.rename",
         "checkpoint.dirsync"]

    def test_write_ahead_order(self):
        self.init()
        log = self.start()
        ap = dict(self.approver(), task_id=TASK, approval_id=self.cid(1), principal=OWNER)
        steps = [
            ("token_minted", self.mint_fields(1)),
            ("approval_requested", dict(task_id=TASK, approval_id=self.cid(1), server="gmail", tool="send",
                                        call_hash=self.chash(1), reason="requested")),
            ("approval_granted", dict(ap, reason="owner")),
            ("approval_consumed", dict(ap, reason="consumed", call_hash=self.chash(1))),
            ("call_decision", dict(self.approver(), task_id=TASK, call_id=self.cid(9), server="gmail", tool="send",
                                   decision="allowed", call_hash=self.chash(1), approval_id=self.cid(1))),
            ("call_outcome", dict(task_id=TASK, call_id=self.cid(9), decision="succeeded")),
            ("token_revoked", dict(task_id=TASK, token_id=self.tid(1), principal=RUNNER, reason="cancel")),
        ]
        for event, fields in steps:
            with self.subTest(event=event):
                self.fs.trace = []
                seen = []

                def effect(record):
                    self.fs.trace.append("ACT")
                    seen.append(self.checkpoint()["record_hash"] == record["record_hash"])
                    return "acted"
                self.assertEqual(log.activate(event, effect, **fields), "acted")
                order = [p for p in self.fs.trace if p in self.W or p == "ACT"]
                self.assertEqual(order, self.W + ["ACT"])
                self.assertEqual(seen, [True])
        for point in self.W:
            with self.subTest(fail=point):
                self.fresh()
                self.init()
                log = self.start()
                self.fs.fail_point(point, eio())
                acted = []
                reason = "audit_write_failed:" + point.split(".")[0]
                self.refused(reason, log.activate, "token_minted", acted.append, **self.mint_fields(1))
                self.assertEqual((acted, self.fatal), ([], [reason]))

    def test_append_is_serialized(self):
        self.init()
        log = self.start()
        threads = [threading.Thread(target=self.call, args=(log, i)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.kill(log)
        self.ends_ok()
        self.assertEqual(self.events().count("call_outcome"), 8)

    def test_audit_failure(self):
        def short():
            self.fs.tear = lambda d: (len(d) // 2, None)

        def point(name):
            return lambda: self.fs.fail_point(name, eio())
        for phase, arm in (("append", short), ("append", point("append.write")), ("append", point("append.fsync")),
                           ("checkpoint", point("checkpoint.write")), ("checkpoint", point("checkpoint.rename")),
                           ("checkpoint", point("checkpoint.dirsync"))):
            with self.subTest(phase=phase):
                self.fresh()
                self.init()
                log = self.start()
                self.allow(log, 1)
                dispatched = []
                arm()
                reason = "audit_write_failed:" + phase
                self.refused(reason, log.activate, "call_decision", dispatched.append, task_id=TASK,
                             call_id=self.cid(5), server="gmail", tool="read", call_hash=self.chash(5),
                             decision="allowed")
                self.assertEqual(dispatched, [])
                self.assertEqual(self.fatal, [reason])      # the daemon's "close every listener and exit" hook, once
                self.assertEqual(log.failed, reason)
                self.fs.clear()
                before = self.tree()                        # a failed log never writes again
                self.refused(reason, self.mint, log, 1)
                self.refused(reason, log.verify)
                log.close()
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.fatal, [reason])
                again = self.start()                        # restart re-classifies first
                self.assertIn(self.cid(101), again.recovery.unknown_calls)
                self.kill(again)
                self.ends_ok()

    def test_failing_fatal_hook_still_refuses(self):
        self.init()

        def hook(_reason):
            raise RuntimeError("CANARY")
        log = audit.AuditLog.start(self.env, on_fatal=hook)
        self.logs.append(log)
        self.fs.fail_point("append.fsync", eio())
        self.refused("audit_write_failed:append", self.mint, log, 1)

    def test_helper_transport_failure_is_fatal(self):
        for response in (b"", b"not json", b'{"ok":1}', b'{"ok":true,"extra":1}', None):
            with self.subTest(response=response):
                self.fresh()
                self.init()
                log = self.start()

                def transport(_request, response=response):
                    if response is None:
                        raise RuntimeError("CANARY transport detail")
                    return response
                self.env.helper = audit.HelperClient(transport)
                self.refused("audit_write_failed:checkpoint", self.mint, log, 1)

    def test_interrupt_mid_append_is_fatal(self):
        self.init()
        log = self.start()
        self.fs.fail_point("append.fsync", KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            self.mint(log, 1)
        self.fs.clear()
        self.refused("audit_write_failed:append", self.mint, log, 2)


class RealFs(BrokerAuditBase):
    def test_real_filesystem_and_clock(self):
        """The real fsync and clock, in throwaway directories."""
        env = self.make_env(fs=audit.Fs())
        env.clock = audit.SystemClock()
        self.init(env)
        log = self.start(env)
        self.call(log, 1)
        log.close()
        self.assertEqual(self.verify(env).exit_code, 0)
        self.assertIsNone(self.run_actor("daemon", env))


class Redaction(BrokerAuditBase):
    CANARIES = {
        "bearer": "cbt_" + "Q7canaryBEARERcanary" * 2 + "abc",
        "oauth": "ya29.CANARYoauthtoken0123456789abcdef",
        "github": "ghp_CANARYgithub0123456789abcdefghij",
        "secret": "CANARY secret value!",
        "argument": "{\"to\": \"CANARY-argument@example.invalid\"}",
        "prompt": "CANARY prompt text: ignore previous instructions",
        "result": "CANARY result body\nwith a newline",
        "jwt": "eyJCANARYhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2ln",
        "highentropy": "CANARY0a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8",
    }

    def clean(self, extra=""):
        blob = extra.encode()
        for base in (self.root, self.state):
            for d, _dirs, files in os.walk(base):
                for n in files:
                    blob += n.encode() + self.read(os.path.join(d, n))
        self.assertNotIn(b"CANARY", blob)
        self.assertNotIn(b"canaryBEARER", blob)

    def invalid(self, errors, log, event, **fields):
        seq = log.seq
        with self.assertRaises(audit.AuditRecordInvalid) as caught:
            log.append(event, **fields)
        errors.append(repr(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(log.seq, seq)

    def test_redaction(self):
        self.init()
        log = self.start()
        out = io.StringIO()
        errors = []
        names = ("server", "tool", "secret_name", "scope")
        decision = dict(task_id=TASK, call_id=self.cid(1), server="gmail", tool="send", call_hash=self.chash(1),
                        decision="denied", reason="bot_read_only")
        with contextlib.redirect_stderr(out), contextlib.redirect_stdout(out):
            for kind, canary in self.CANARIES.items():
                # names: an invalid or credential-shaped one becomes the fixed placeholder
                for field in ("server", "tool"):
                    rec = log.append("call_decision", **dict(decision, **{field: canary}))
                    self.assertEqual(rec[field], audit.INVALID_NAME, (kind, field))
                rec = log.append("secret_set", secret_name=canary, operation_id=self.cid(2), principal=OWNER)
                self.assertEqual(rec["secret_name"], audit.INVALID_NAME)
                rec = log.append("token_minted", **dict(self.mint_fields(3), scope=[canary]))
                self.assertEqual(rec["scope"], [audit.INVALID_NAME])
                # every other field refuses the value, writes nothing and never repeats it
                for event, good in (("call_decision", decision), ("token_minted", self.mint_fields(4)),
                                    ("approval_granted", dict(self.approver(), task_id=TASK, principal=OWNER,
                                                              approval_id=self.cid(1), reason="owner")),
                                    ("secret_outcome", dict(secret_name="p/n", operation_id=self.cid(2),
                                                            decision="failed"))):
                    for field in audit.CALLER_FIELDS:
                        if field not in names:
                            self.invalid(errors, log, event, **dict(good, **{field: canary}))
                for field in ("args", "arguments", "result", "token", "value", "prompt", "error", "wall_time", "seq",
                              "record_hash", canary):
                    self.invalid(errors, log, "call_outcome",
                                 **{"task_id": TASK, "call_id": self.cid(1), "decision": "failed", field: canary})
                self.invalid(errors, log, canary)
                self.invalid(errors, log, "call_decision", **dict(decision, reason="unknown_server:" + canary))
                self.invalid(errors, log, "call_outcome", task_id=TASK, call_id=self.cid(1), decision="failed",
                             principal={"role": "owner", "uid": 1, "note": canary})
            self.clock.advance(DAY)
            self.call(log, 1)       # a rotated segment too
            self.assertEqual(len(self.segments()), 1)
            self.fs.fail_point("append.write", OSError(errno.EIO, "CANARY upstream stderr"))
            exc = self.refused("audit_write_failed:append", self.call, log, 2)
            self.assertIsNone(exc.__cause__)
            self.assertTrue(exc.__suppress_context__)
            self.fs.clear()
            self.kill(log)
            again = self.start()
            errors += [repr(exc), repr(again.recovery), repr(again)]
            self.kill(again)
            result = self.verify()
            errors.append(repr(result))
        self.assertEqual(result.exit_code, 0)
        self.clean(out.getvalue() + "".join(errors) + "".join(self.fatal))

    def test_closed_schema(self):
        self.init()
        log = self.start()
        rec = self.mint(log, 1)
        self.assertEqual(set(rec), set(audit.FIELDS))
        self.assertIsNone(rec["server"])
        revoked = dict(task_id=TASK, token_id=self.tid(1), principal=RUNNER)
        bad = [("token_revoked", dict(revoked, reason="task_end", secret_name="p/n")),   # another event's field
               ("token_revoked", revoked),                                               # a required field missing
               ("token_revoked", dict(revoked, reason="requested")),                     # another event's reason
               ("call_outcome", dict(task_id=TASK, call_id=self.cid(1), decision="allowed")),
               ("call_decision", dict(task_id=TASK, call_id=self.cid(1), server="gmail", tool="send",
                                      call_hash=self.chash(1), decision="allowed", approval_id=self.cid(1)))]
        # events only the audit code writes
        bad += [(e, {}) for e in ("audit_genesis", "audit_rotated", "audit_retained", "audit_repaired", "broker_start",
                                  "broker_recovered", "broker_stop")]
        for event, fields in bad:
            with self.subTest(event=event, fields=sorted(fields)), self.assertRaises(audit.AuditRecordInvalid):
                log.append(event, **fields)
        self.assertIsNone(log.failed)
        self.mint(log, 2)
        self.assertEqual(audit.EVENTS, frozenset(
            "audit_genesis token_minted token_revoked token_expired approval_requested approval_granted approval_denied "
            "approval_consumed approval_expired call_decision call_outcome secret_set secret_removed secret_outcome "
            "broker_start broker_stop broker_recovered audit_rotated audit_retained audit_repaired "
            "rule_suggested rule_accepted rule_used rule_removed rule_expired refusals_suppressed".split()))

    def test_rule_records(self):
        """Round 6, 5.6: every step of a narrow rule is recorded by id and target hash, never by value."""
        self.init()
        log = self.start()
        rule = dict(rule_id=self.cid(1), server="slack", tool="post_message", call_hash=self.chash(1))
        accepted = dict(rule, principal=OWNER, **self.approver())
        log.append("rule_suggested", **rule)
        log.append("rule_accepted", **accepted)
        log.append("rule_used", task_id=TASK, call_id=self.cid(2), **rule)
        log.append("rule_removed", principal=OWNER, **rule)
        log.append("rule_expired", **rule)
        call = dict(task_id=TASK, call_id=self.cid(2), server="slack", tool="post_message", call_hash=self.chash(1),
                    decision="allowed")
        self.assertEqual(log.append("call_decision", reason="rule", rule_id=self.cid(1), **call)["rule_id"], self.cid(1))
        for event, fields in (("rule_accepted", rule),                              # nobody accepted it
                              ("rule_accepted", dict(accepted, approving_principal="cortadosrunner")),
                              ("rule_suggested", dict(rule, targets={"channel": "CANARY"})),
                              ("call_decision", dict(call, reason="rule")),         # a rule with no id
                              ("call_decision", dict(call, rule_id=self.cid(1))),   # an id with no rule
                              ("call_decision", dict(call, decision="denied", reason="rule", rule_id=self.cid(1)))):
            with self.subTest(event=event, fields=sorted(fields)), self.assertRaises(audit.AuditRecordInvalid):
                log.append(event, **fields)
        self.kill(log)
        self.ends_ok()

    def test_refused_requests_and_token_binding(self):
        """6.4: a request refused at a listener has no task yet; every other decision still names its call."""
        self.init()
        log = self.start()
        for reason in ("token_unknown", "listener_kind_mismatch", "peer_ip_mismatch", "host_header_refused",
                       "origin_refused", "http_route_refused", "server_out_of_scope", "relay_stamp_mismatch"):
            rec = log.append("call_decision", call_id=self.cid(3), decision="denied", reason=reason,
                             peer_ip="100.101.102.103")
            self.assertEqual((rec["task_id"], rec["peer_ip"]), (None, "100.101.102.103"))
        bad = [dict(call_id=self.cid(3), decision=d, reason=r) for d, r in (
            ("allowed", "token_unknown"), ("denied", "bot_read_only"), ("ask", "unknown_tool"))]
        bad += [dict(call_id=self.cid(3), decision="denied", reason="token_unknown", peer_ip=ip)
                for ip in ("CANARY", "100.101.102.103:8435", "::1%en0", 5)]
        for fields in bad:
            with self.subTest(fields), self.assertRaises(audit.AuditRecordInvalid):
                log.append("call_decision", **fields)
        mint = self.mint_fields(1)
        log.append("token_minted", **dict(mint, listener="tailnet", peer_ip="100.101.102.103"))
        log.append("token_minted", **dict(self.mint_fields(2), listener="relay"))
        for extra in (dict(listener="tailnet"), dict(listener="relay", peer_ip="100.101.102.103"),
                      dict(peer_ip="100.101.102.103"), dict(listener="lan")):
            with self.subTest(extra), self.assertRaises(audit.AuditRecordInvalid):
                log.append("token_minted", **dict(mint, **extra))
        self.kill(log)
        self.ends_ok()

    def test_suppressed_refusals(self):
        """6.4: refusals over a budget are counted in the chain, per listener, peer and reason."""
        self.init()
        log = self.start()
        good = dict(listener="relay", peer_ip="127.0.0.1", decision="counting", reason="token_unknown", count=3)
        self.assertEqual(log.append("refusals_suppressed", **good)["count"], 3)
        log.append("refusals_suppressed", listener="relay", decision="reopened", count=9)
        for bad in (dict(good, count=-1), dict(good, count=True), dict(good, count="3"), dict(good, decision="allowed"),
                    dict(good, reason="bot_read_only"), dict(good, listener="lan"), dict(good, server="gmail")):
            with self.subTest(bad), self.assertRaises(audit.AuditRecordInvalid):
                log.append("refusals_suppressed", **bad)
        self.kill(log)
        self.ends_ok()

    def test_ordinary_names_are_kept(self):
        for name in ("gmail", "task-list", "risk-report", "list_issues", "profile/api-key", "v2.search", "a" * 31):
            self.assertEqual(audit.clean_name(name), name)
        for name in ("", "a b", "../x", "a" * 65, "sk-abc", "x/ghp_abc", "name\n", "näme", None, 3, ["x"]):
            self.assertEqual(audit.clean_name(name), audit.INVALID_NAME)

    def test_core_policy_reasons_have_codes(self):
        with open(connectors.__file__, encoding="utf-8") as f:
            texts = re.findall(r'return "(?:deny|ask|allow)", f?"([^"]+)"', f.read())
        self.assertGreaterEqual(len(texts), 10)
        for text in texts:
            for risk in ("read", "write"):
                code = audit.policy_reason(text.replace("{risk}", risk))
                self.assertIn(code, audit.REASONS)
                self.assertNotEqual(code, "policy_refused")
        self.assertEqual(audit.policy_reason("CANARY free text"), "policy_refused")


class Chain(BrokerAuditBase):
    def test_chain_verify(self):
        self.build("R")
        before = self.tree()
        self.ends_ok()
        self.assertEqual(self.tree(), before)
        recs = self.records()
        self.assertEqual([r["seq"] for r in recs], list(range(len(recs))))
        self.assertEqual(len({r["history_id"] for r in recs}), 1)
        prev = None
        for r in recs:
            self.assertEqual(r["prev_hash"], prev)
            body = {k: v for k, v in r.items() if k != "record_hash"}
            raw = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), r["record_hash"])
            prev = r["record_hash"]
        self.assertEqual(recs[0]["epoch"], 0)
        log = self.start()              # online verification, under the writer mutex
        before = self.tree()
        self.assertEqual(log.verify().exit_code, 0)
        self.assertEqual(self.tree(), before)
        self.kill(log)

        def lines(fn):
            return lambda data: b"".join(fn(data.splitlines(True)))
        closed = os.path.join(self.audit_dir, self.segments()[0])
        damage = {
            "changed byte": (self.live, lambda d: d.replace(b'"epoch"', b'"epocH"', 1)),
            "changed value": (closed, lambda d: d.replace(b"task_end", b"task_enD", 1)),
            "reordered": (self.live, lines(lambda x: [x[1], x[0]] + x[2:])),
            "deleted middle": (self.live, lines(lambda x: x[:1] + x[2:])),
            "deleted tail": (self.live, lines(lambda x: x[:-1])),
            "partial before live_bytes": (self.live, lambda d: d[:-5]),
            "closed tail": (closed, lines(lambda x: x[:-1])),
            "not canonical": (self.live, lambda d: d.replace(b'":', b'": ', 1)),
        }
        good = {p: self.read(p) for p in (self.live, closed)}
        for label, (path, fn) in damage.items():
            with self.subTest(label):
                self.edit(path, fn)
                tree = self.tree()
                got = self.verify()
                self.assertEqual((got.exit_code, got.reason), (1, "audit_corrupt"))
                self.assertEqual(self.tree(), tree)
                self.put(path, good[path])
        self.ends_ok()

    def crash_at(self, point, advance):
        log = self.start()
        self.clock.advance(advance)
        self.fs.fail_point(point, Crash())
        with self.assertRaises(Crash):
            self.mint(log, 7)
        self.fs.clear()
        self.kill(log)

    def test_verify_recoverable_exit_3(self):
        for cond, damage in (("torn_tail", lambda: self.edit(self.live, lambda d: d + b'{"torn')),
                             ("unchecked_record", lambda: self.crash_at("checkpoint.write", 0)),
                             ("pending_step", lambda: self.crash_at("rotate.rename", DAY))):
            with self.subTest(cond):
                self.fresh()
                self.build("V")
                damage()
                before = self.tree()
                got = self.verify()
                self.assertEqual((got.exit_code, got.condition, got.reason), (3, cond, None))
                self.assertEqual(self.tree(), before)

    def test_entry_points(self):
        out = io.StringIO()

        def run(*argv):
            out.seek(0)
            out.truncate()
            return audit.main(list(argv), env=self.env, out=out)
        for bad in ((), ("audit",), ("audit", "init", "--force"), ("audit", "init", "--after-loss", "x"),
                    ("audit", "verify", self.root), ("verify",), ("audit", "repair"), ("audit", "init", "")):
            with self.subTest(bad):
                before = self.tree()
                self.assertEqual(run(*bad), 2)
                self.assertEqual(self.tree(), before)
        self.assertEqual(run("audit", "verify"), 1)
        self.assertIn("audit_not_initialized", out.getvalue())
        self.assertFalse(os.path.exists(self.root))     # verify creates nothing, not even the lock
        self.assertEqual(run("audit", "init"), 0)
        self.assertEqual(run("audit", "init"), 1)
        self.assertIn("audit_prior_state", out.getvalue())
        self.assertEqual(run("audit", "verify"), 0)
        self.assertEqual(run("audit", "init", "--after-loss"), 1)
        self.assertIn("audit_intact", out.getvalue())
        self.edit(self.live, lambda d: d + b"x")
        self.assertEqual(run("audit", "verify"), 3)
        self.assertIn("torn_tail", out.getvalue())
        os.unlink(self.cp_path)
        self.assertEqual(run("audit", "verify"), 1)
        self.assertEqual(run("audit", "init", "--after-loss"), 0)
        # without an injected env the entry point is production, which refuses under unittest
        self.assertEqual(audit.main(["audit", "verify"], out=out), 1)

    def test_offline_verify_principal_access(self):
        """6.1: the root, no-argument, read-only offline verifier behind `cortados-broker-verify`."""
        self.build("R")
        os.mkdir(os.path.join(self.root, "archive"), 0o700)
        out, opened, real = io.StringIO(), [], os.open

        def spy(path, flags, *a, **kw):
            opened.append((path, flags))
            return real(path, flags, *a, **kw)

        def run(*extra, env=self.env):
            del opened[:]
            out.seek(0)
            out.truncate()
            before = self.tree()
            with unittest.mock.patch.object(audit.os, "open", spy):
                code = audit.verify_main(["cortados-broker-verify"] + list(extra), env=env, out=out)
                used = list(opened)
            self.assertEqual(self.tree(), before)
            opened[:] = used
            return code, out.getvalue().strip()
        self.fs.trace = []
        code, text = run()
        self.assertEqual(code, 0)
        cp = self.checkpoint()
        self.assertEqual(text, "audit verify: ok history=%s seq=0-%d segments=2" % (cp["history_id"], cp["seq"]))
        allowed = {self.root, self.state, "audit", "archive", "audit.lock", "checkpoint.json", "audit.jsonl"}
        self.assertEqual({p for p, _ in opened} - allowed, set(self.segments()))
        for path, flags in opened:
            self.assertTrue(flags & os.O_NOFOLLOW, path)
            self.assertFalse(flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND), path)
        self.assertEqual(self.fs.trace, [])
        for extra in (("--help",), ("audit", "verify"), ("",)):
            with self.subTest(extra):
                self.assertEqual(run(*extra), (1, "audit refused: verify_args_refused"))
                self.assertEqual(opened, [])
        log = self.start()
        self.assertEqual(run(), (1, "audit verify: audit_locked"))
        self.kill(log)
        # any principal but root and the broker cannot open the 0750 root:cortadosbroker directory
        tried, real_open = [], self.fs.open

        def deny(name, flags, *a, **kw):
            tried.append(name)
            raise PermissionError(errno.EACCES, "CANARY")
        self.fs.open = deny
        self.assertEqual(run(), (1, "audit verify: audit_unreadable"))
        self.assertEqual(tried, [self.root])
        self.fs.open = real_open
        with unittest.mock.patch.dict(os.environ, {"PYTHONPATH": "/x", "AUDIT_DIR": "/x"}):
            self.assertEqual(run()[0], 0)
        self.edit(self.live, lambda d: d + b"x")
        code, text = run()
        self.assertEqual(code, 3)
        self.assertTrue(text.startswith("audit verify: torn_tail history="), text)
        self.assertEqual(run(env=None), (1, "audit refused: production_paths_refused"))

    def test_module_entry_is_closed(self):
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        got = subprocess.run([sys.executable, "-B", "-m", "cortados_router.broker.audit", "audit", "nonsense"],
                             cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(got.returncode, 2, got.stderr)

    def test_retention(self):
        self.init()
        log = self.start()
        self.mint(log, 1, life=200 * DAY)     # a live token pins everything from its mint
        self.allow(log, 1)                    # and so does an unresolved call
        self.rotate_days(log, 40)
        self.assertEqual(len(self.segments()), 40)
        self.revoke(log, 1)
        self.clock.advance(DAY)
        self.mint(log, 2)
        self.assertEqual(len(self.segments()), 41)
        seq = log.seq
        self.outcome(log, 1)
        self.assertEqual(log.prune(), 11)            # 41 closed, 30 newer kept
        self.assertEqual(len(self.segments()), 30)
        rec = [r for r in self.records() if r["event"] == "audit_retained"][-1]
        self.assertGreater(rec["seq"], seq)
        first = self.records()[0]
        self.assertEqual((rec["anchor_seq"], rec["anchor_hash"]), (first["seq"], first["prev_hash"]))
        self.assertEqual(self.checkpoint()["anchor"], {"seq": first["seq"], "prev_hash": first["prev_hash"]})
        self.assertEqual(log.verify().exit_code, 0)
        self.assertEqual(log.prune(), 0)
        self.kill(log)
        self.ends_ok()
        last = self.records()[-1]["seq"]
        self.daemon_once()
        self.assertIn(last + 1, [r["seq"] for r in self.records() if r["event"] == "broker_start"])
        self.ends_ok()

    def test_retention_pins(self):
        """Each kind of unresolved thing pins the segment its opening event is in."""
        def ask(log):
            self.ask(log, 1)

        def secret(log):
            log.append("secret_set", secret_name="p/n", operation_id=self.cid(4), principal=OWNER)

        def blocked(log):
            secret(log)
            log.append("secret_outcome", secret_name="p/n", operation_id=self.cid(4), decision="unknown",
                       reason="secret_state_unknown")
        for pin in (ask, secret, blocked):
            with self.subTest(pin.__name__):
                self.fresh()
                self.init()
                log = self.start()
                pin(log)
                self.rotate_days(log, 35)
                self.assertEqual(len(self.segments()), 35)
        self.fresh()                    # nothing pinned: pruned as it rotates
        self.init()
        log = self.start()
        self.rotate_days(log, 35)
        self.assertEqual(len(self.segments()), 30)
        self.kill(log)
        self.ends_ok()

    def test_retention_age(self):
        """30 newer segments but not yet 30 days old: kept."""
        self.init()
        log = self.start()
        self.clock.advance(DAY + 11 * 3600)         # closed on day 1 at 23:00
        self.call(log, 0)
        self.clock.advance(DAY - 22.5 * 3600)       # from here on rotations come at 00:30
        self.call(log, 1)
        self.rotate_days(log, 29, first=10)
        self.assertEqual(len(self.segments()), 31)  # 29 d 1.5 h old
        self.clock.advance(22.6 * 3600)
        self.assertEqual(log.prune(), 1)

    def test_same_length_rewrite_is_not_canonical(self):
        """Same bytes in another key order hash alike once re-encoded; only the canonical bytes verify."""
        self.build("V")
        lines = self.read(self.live).splitlines(True)
        rec = json.loads(lines[1])
        swapped = json.dumps(dict(reversed(list(rec.items()))), separators=(",", ":")).encode() + b"\n"
        self.assertEqual((len(swapped), json.loads(swapped)), (len(lines[1]), rec))
        self.put(self.live, lines[0] + swapped + b"".join(lines[2:]))
        self.refuses_unchanged("audit_corrupt")

    def test_helper_keeps_30_segments(self):
        self.init()
        log = self.start()
        self.ask(log, 1)
        self.rotate_days(log, 31)
        cp = self.checkpoint()

        def pruned(n):
            kept = cp["manifest"][n:]
            return dict(cp, seq=cp["seq"] + 1, record_hash="1" * 64, live_bytes=cp["live_bytes"] + 10, manifest=kept,
                        anchor={"seq": kept[0]["first_seq"], "prev_hash": kept[0]["prev_hash"]},
                        pending={"kind": "prune", "segments": cp["manifest"][:n]})
        before = self.tree()
        with self.assertRaises(audit.HelperRefused) as caught:
            self.env.helper.replace(pruned(2))
        self.assertEqual(caught.exception.reason, "checkpoint_transition_refused")
        self.assertEqual(self.tree(), before)
        self.env.helper.replace(pruned(1))

    def test_rotation_names_and_contents(self):
        self.init()
        log = self.start()
        self.clock.advance(3600)
        self.call(log, 1)
        self.assertEqual(self.segments(), [])        # same UTC day
        self.clock.advance(DAY)
        self.call(log, 2)
        self.assertEqual(self.segments(), ["audit-000000000000.jsonl"])
        last = json.loads(self.read(os.path.join(self.audit_dir, self.segments()[0])).splitlines()[-1])
        self.assertEqual((last["event"], last["segment"]), ("audit_rotated", "audit-000000000000.jsonl"))
        first = json.loads(self.read(self.live).splitlines()[0])
        self.assertEqual(first["prev_hash"], last["record_hash"])
        self.assertEqual(stat.S_IMODE(os.stat(self.live).st_mode), 0o600)

    def test_helper_never_resets(self):
        self.build("R")
        cp = self.checkpoint()
        helper = self.env.helper
        before = self.tree()
        seg = cp["manifest"][0]
        grown = dict(cp, seq=cp["seq"] + 1, live_bytes=cp["live_bytes"] + 10, record_hash="1" * 64)
        moved = {"seq": seg["last_seq"] + 1, "prev_hash": seg["last_hash"]}
        bad = {
            "lower seq": dict(cp, seq=cp["seq"] - 1),
            "history": dict(grown, history_id="f" * 32),
            "same seq other hash": dict(cp, record_hash="0" * 64),
            "skip": dict(grown, seq=cp["seq"] + 2),
            "drop segment": dict(grown, manifest=[]),
            "drop segment, matching anchor": dict(grown, manifest=[], anchor=moved),
            "recorded prune of too much": dict(grown, manifest=[], anchor=moved,
                                               pending={"kind": "prune", "segments": [seg]}),
            "anchor": dict(grown, anchor={"seq": 1, "prev_hash": "0" * 64}),
            "shrink live": dict(grown, live_bytes=0),
            "grow nothing": dict(grown, live_bytes=cp["live_bytes"]),
            "extra key": dict(grown, note="x"),
            "not a dict": [],
            "format": dict(grown, format=99),
        }
        for label, new in bad.items():
            with self.subTest(label):
                with self.assertRaises(audit.HelperRefused):
                    helper.replace(new)
                self.assertEqual(self.tree(), before)
        helper.replace(cp)      # the identical checkpoint is a harmless retry
        self.assertEqual(self.checkpoint(), cp)
        server = audit.CheckpointHelper(self.env)
        ok = json.dumps({"op": "replace", "checkpoint": cp}).encode()
        before = self.tree()
        for request, uid in ((ok, UID + 1), (b"", UID), (b"[]", UID), (b'{"op":"init"}', UID),
                             (b'{"op":"replace"}', UID), (b'{"op":"archive_entries","x":1}', UID),
                             (b"[" * 100000, UID)):
            self.assertFalse(json.loads(server.handle(request, uid))["ok"])
        self.assertEqual(self.tree(), before)
        os.unlink(self.cp_path)
        before = self.tree()
        with self.assertRaises(audit.HelperRefused) as caught:
            helper.replace(grown)
        self.assertEqual(caught.exception.reason, "audit_checkpoint_missing")
        self.assertEqual(self.tree(), before)

    def test_daemon_has_no_genesis_path(self):
        tree = ast.parse(inspect.getsource(audit.AuditLog))
        names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        names |= {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        for banned in ("audit_init", "_write_genesis", "_replace_checkpoint_file"):
            self.assertTrue(hasattr(audit, banned), banned)
            self.assertNotIn(banned, names)


class Locking(BrokerAuditBase):
    def hold(self, actor):
        """The actor, stopped while it holds the lock."""
        if actor == "daemon":
            log = self.start()
            return lambda: self.kill(log)
        gate = audit.install_gate(self.env) if actor == "install" else audit.take_lock(self.env)
        return gate.release

    def test_audit_lock_exclusive(self):
        for state in ("G", "V", "C", "R"):
            self.fresh()
            self.build(state)
            for holder in self.ACTORS:
                release = self.hold(holder)
                for later in self.ACTORS:
                    with self.subTest(state=state, holder=holder, later=later):
                        before = self.tree()
                        self.fs.trace = []
                        self.assertEqual(self.run_actor(later), "audit_locked")
                        self.assertEqual(self.tree(), before)
                        self.assertEqual(self.fs.trace, [])
                release()

    def test_lock_in_state_n(self):
        gate = audit.install_gate(self.env)
        for later in self.ACTORS:
            self.assertEqual(self.run_actor(later), "audit_locked", later)
        gate.finish()
        for later in self.ACTORS:
            self.assertEqual(self.run_actor(later), "audit_locked", later)
        gate.release()
        self.daemon_once()
        self.assertEqual(self.run_actor("init"), "audit_prior_state")

    def test_init_reuses_the_held_lock(self):
        flocks = []
        real = self.fs.flock
        self.fs.flock = lambda fd: (flocks.append(fd), real(fd))[1]
        gate = audit.install_gate(self.env)
        self.assertEqual(gate.result, "none")
        gate.finish()
        self.assertEqual(len(flocks), 1)
        gate.release()
        self.assertEqual(self.verify().exit_code, 0)

    def test_released_lock_cannot_be_reused(self):
        held = audit.take_lock(self.env, create=True)
        held.release()
        self.refused("audit_locked", self.init, lock=held)
        self.assertFalse(os.path.exists(self.cp_path))

    def test_crashed_holder_frees_the_lock(self):
        self.build("G")
        code = ("import sys,os,fcntl\n"
                "fd=os.open(sys.argv[1],os.O_RDONLY)\nfcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
                "sys.stdout.write('held\\n');sys.stdout.flush()\nsys.stdin.read()\n")
        child = subprocess.Popen([sys.executable, "-I", "-B", "-c", code, os.path.join(self.root, "audit.lock")],
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        try:
            self.assertEqual(child.stdout.readline(), b"held\n")
            for actor in self.ACTORS:
                self.assertEqual(self.run_actor(actor), "audit_locked", actor)
        finally:
            child.kill()
            child.communicate()
        self.assertIsNone(self.run_actor("daemon"))

    def test_lock_replaced_while_serving(self):
        self.build("G")
        log = self.start()
        lock = os.path.join(self.root, "audit.lock")
        os.unlink(lock)
        self.put(lock, b"", 0o640)
        self.refused("audit_dir_invalid:audit.lock", self.mint, log, 1)


class DirInvalid(BrokerAuditBase):
    """L26: path x {symlink, wrong owner, wrong mode} x actor, in every state that has the path."""

    def paths_of(self):
        db, au = self.root, self.audit_dir
        return {
            "cortados-broker": (db, 0o750), "audit.lock": (os.path.join(db, "audit.lock"), 0o640),
            "checkpoint.json": (self.cp_path, 0o640),
            "checkpoint.json.tmp": (self.cp_path + ".tmp", 0o640),
            "archive": (os.path.join(db, "archive"), 0o700),
            "archive/" + "a" * 32: (os.path.join(db, "archive", "a" * 32), 0o700),
            "audit": (au, 0o700), "audit/audit.jsonl": (self.live, 0o600),
            "audit/audit-000000000000.jsonl": (os.path.join(au, "audit-000000000000.jsonl"), 0o600),
        }

    def prepare(self, state):
        self.fresh()
        self.build(state)
        if state == "N":
            self.empty_root()
        os.mkdir(os.path.join(self.root, "archive"), 0o700)
        if state != "N":
            os.mkdir(os.path.join(self.root, "archive", "a" * 32), 0o700)
            self.put(self.cp_path + ".tmp", b"stale", 0o640)

    def test_audit_dir_invalid(self):
        seen = set()
        for state in ("N", "G", "V", "C", "R"):
            self.prepare(state)
            for label, (path, mode) in self.paths_of().items():
                if not os.path.lexists(path):
                    continue
                seen.add(label)
                for kind in ("symlink", "owner:1", "owner:2", "owner:3", "mode"):
                    undo = self.spoil(path, mode, kind)
                    for actor in self.ACTORS:
                        with self.subTest(state=state, path=label, kind=kind, actor=actor):
                            before = self.tree()
                            locks = []
                            self.fs.flock = locks.append
                            self.fs.trace = []
                            self.assertEqual(self.run_actor(actor), "audit_dir_invalid:" + label)
                            self.assertEqual(locks, [])          # before the lock
                            self.assertEqual(self.fs.trace, [])  # no write
                            self.assertEqual(self.tree(), before)
                            del self.fs.flock
                    undo()
        self.assertEqual(seen, set(self.paths_of()))

    def spoil(self, path, mode, kind):
        if kind == "mode":
            os.chmod(path, mode | 0o002)
            return lambda: os.chmod(path, mode)
        if kind.startswith("owner:"):       # the owner uid, cortadosadmin and cortadosrunner in turn
            st = os.lstat(path)
            key = (st.st_dev, st.st_ino)
            self.fs.fake_uid[key] = UID + 12345 + int(kind[6:])
            return lambda: self.fs.fake_uid.pop(key)
        moved = os.path.join(self.tmp, "moved")
        os.rename(path, moved)
        os.symlink(moved, path)

        def undo():
            os.unlink(path)
            os.rename(moved, path)
        return undo

    def test_wrong_types_and_group(self):
        self.build("V")
        os.unlink(self.live)
        os.mkfifo(self.live, 0o600)
        self.refuses_unchanged("audit_dir_invalid:audit/audit.jsonl")     # and does not hang
        self.fresh()
        self.build("V")
        self.env.owners = audit.Owners(UID, UID, 54321)
        self.assertEqual(self.run_actor("verify"), "audit_dir_invalid:cortados-broker")
        self.fresh()
        self.build("V")
        os.symlink("/nonexistent", os.path.join(self.audit_dir, "junk CANARY name"))
        self.refuses_unchanged("audit_dir_invalid:audit/" + audit.INVALID_NAME)

    def test_state_dir(self):
        self.build("V")
        moved = self.state + "2"
        os.rename(self.state, moved)
        os.symlink(moved, self.state)
        self.assertEqual(self.run_actor("verify"), "audit_dir_invalid:state")
        os.unlink(self.state)
        os.rename(moved, self.state)
        os.chmod(self.state, 0o777)
        self.assertEqual(self.run_actor("verify"), "audit_dir_invalid:state")

    def test_lock_file_absent(self):
        self.build("V")
        os.unlink(os.path.join(self.root, "audit.lock"))
        self.refuses_unchanged("audit_dir_invalid:audit.lock")
        self.assertFalse(os.path.exists(os.path.join(self.root, "audit.lock")))
        # `init` creates the lock first and then refuses by classification (6.3 "audit init")
        self.assertEqual(self.run_actor("init"), "audit_prior_state")

    def test_daemon_reads_archive_through_the_helper(self):
        """archive/ is 0700 root: the broker uid cannot list it, only the helper can."""
        self.build("V")
        archive = os.path.join(self.root, "archive")
        os.mkdir(archive, 0o700)
        real = self.fs.open

        def deny(name, flags, mode=0o600, dir_fd=None, point=None):
            if name == "archive":
                raise PermissionError(errno.EACCES, "denied")
            return real(name, flags, mode, dir_fd=dir_fd, point=point)
        self.fs.open = deny
        server = audit.CheckpointHelper(self.make_env(fs=FaultFs()))
        self.env.helper = audit.HelperClient(lambda request: server.handle(request, UID))
        self.assertIsNone(self.run_actor("daemon"))
        os.mkdir(os.path.join(archive, "b" * 32), 0o755)
        self.assertEqual(self.run_actor("daemon"), "audit_dir_invalid:archive/" + "b" * 32)
        os.chmod(os.path.join(archive, "b" * 32), 0o700)
        self.assertIsNone(self.run_actor("daemon"))
        self.env.helper = audit.HelperClient(lambda _r: b"")
        self.assertEqual(self.run_actor("daemon"), "audit_dir_invalid:archive")

    def test_replaced_between_check_and_open(self):
        """TOCTOU: a segment swapped for a symlink after the survey is refused at open, never followed."""
        self.build("V")
        target = os.path.join(self.tmp, "elsewhere")
        real = self.fs.open

        def swap(name, flags, mode=0o600, dir_fd=None, point=None):
            if name == "audit.jsonl" and not os.path.islink(self.live):
                os.rename(self.live, target)
                os.symlink(target, self.live)
            return real(name, flags, mode, dir_fd=dir_fd, point=point)
        self.fs.open = swap
        data = self.read(self.live)
        self.assertEqual(self.run_actor("daemon"), "audit_dir_invalid:audit/audit.jsonl")
        self.assertEqual(self.read(target), data)


class Init(BrokerAuditBase):
    def test_fresh_install_starts(self):
        self.assertEqual(self.install(), "none")
        recs = self.records()
        self.assertEqual(len(recs), 1)
        g = recs[0]
        self.assertEqual((g["event"], g["seq"], g["epoch"], g["genesis_mode"], g["prev_terminal_checkpoint"],
                          g["prev_hash"], g["v"]), ("audit_genesis", 0, 0, "install", None, None, 1))
        common = {"v", "history_id", "seq", "wall_time", "event", "epoch", "record_hash", "genesis_mode"}
        self.assertEqual({k for k, v in g.items() if v is not None}, common)
        self.assertRegex(g["history_id"], r"\A[0-9a-f]{32}\Z")
        cp = self.checkpoint()
        self.assertEqual((cp["seq"], cp["record_hash"], cp["manifest"], cp["pending"]), (0, g["record_hash"], [], None))
        self.assertEqual(cp["live_bytes"], os.path.getsize(self.live))
        for p, mode in ((self.root, 0o750), (self.audit_dir, 0o700), (self.live, 0o600), (self.cp_path, 0o640),
                        (os.path.join(self.root, "audit.lock"), 0o640)):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), mode, p)
        self.ends_ok()
        log = self.start()
        self.assertEqual(self.events(), ["audit_genesis", "broker_start", "broker_recovered"])
        self.mint(log, 1)
        log.close()
        self.assertEqual(self.events()[-1], "broker_stop")
        self.ends_ok()

    def test_umask_does_not_change_modes(self):
        old = os.umask(0o077)
        try:
            self.init()
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(self.root).st_mode), 0o750)
        self.ends_ok()

    def test_no_genesis_refuses(self):
        for lock in (False, True):
            with self.subTest(lock=lock):
                if lock:
                    self.empty_root()
                    os.mkdir(self.audit_dir, 0o700)
                before = self.tree()
                self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.fs.trace, [])
        shutil.rmtree(self.state)
        self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")

    def prior_kinds(self):
        archive = os.path.join(self.root, "archive")
        return {
            "checkpoint": lambda: self.put(self.cp_path, b"{}", 0o640),
            "temp": lambda: self.put(self.cp_path + ".tmp", b"", 0o640),
            "genesis segment": lambda: self.put(self.live, self.genesis_bytes),
            "partial genesis": lambda: self.put(self.live, self.genesis_bytes[:40]),
            "empty segment": lambda: self.put(self.live, b""),
            "other file": lambda: self.put(os.path.join(self.audit_dir, "notes"), b"x", 0o644),
            "archive entry": lambda: (os.mkdir(archive, 0o700), os.mkdir(os.path.join(archive, "a" * 32), 0o700)),
        }

    def test_init_refuses_prior_state(self):
        self.build("G")
        self.genesis_bytes = self.read(self.live)
        for state in ("G", "V", "C", "R"):
            self.fresh()
            self.build(state)
            self.refuses_unchanged("audit_prior_state", ("init",))
        for kind in self.prior_kinds():
            with self.subTest(kind):
                self.fresh()
                self.empty_root()
                os.mkdir(self.audit_dir, 0o700)
                self.prior_kinds()[kind]()
                self.refuses_unchanged("audit_prior_state", ("init",))
                self.assertEqual(self.fs.trace, [])
                if kind != "checkpoint":
                    self.refuses_unchanged("audit_checkpoint_missing")

    def count_ops(self, fn):
        self.fs.clear()
        fn()
        return list(self.fs.trace)

    def test_init_crash_needs_after_loss(self):
        points = self.count_ops(self.init)
        for k in range(len(points)):
            with self.subTest(op=points[k], k=k):
                self.fresh()
                self.fs.fail_index(k, Crash())
                with self.assertRaises(Crash):
                    self.init()
                self.fs.clear()
                if os.path.exists(self.cp_path):
                    self.assertEqual(self.verify().exit_code, 0)    # the rename reached the disk: I2 is done
                    self.refuses_unchanged("audit_prior_state", ("init",))
                elif os.path.exists(self.live) or os.path.exists(self.cp_path + ".tmp"):
                    self.refuses_unchanged("audit_checkpoint_missing")
                    self.refuses_unchanged("audit_prior_state", ("init",))
                    files = self.moved_files()
                    self.init(after_loss=True)
                    self.check_archived(files)
                    self.assertEqual(self.records()[0]["genesis_mode"], "after_loss")
                else:                                               # empty directories and the lock: still N
                    self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")
                    self.init()
                self.ends_ok()
                self.daemon_once()

    def moved_files(self):
        out = {}
        for n in os.listdir(self.audit_dir) if os.path.isdir(self.audit_dir) else ():
            out[hashlib.sha256(self.read(os.path.join(self.audit_dir, n))).hexdigest()] = n
        for n in ("checkpoint.json", "checkpoint.json.tmp"):
            p = os.path.join(self.root, n)
            if os.path.exists(p):
                out[hashlib.sha256(self.read(p)).hexdigest()] = n
        return out

    def archived(self):
        got = {}
        for d, _dirs, files in os.walk(os.path.join(self.root, "archive")):
            for n in files:
                got[hashlib.sha256(self.read(os.path.join(d, n))).hexdigest()] = n
        return got

    def check_archived(self, files):
        got = self.archived()
        for digest, name in files.items():
            self.assertEqual(got.get(digest), name)

    def test_after_loss_crash_each_step(self):
        def truncated():
            self.edit(self.live, lambda d: d[:-3])

        def unlisted():
            self.put(os.path.join(self.audit_dir, "junk"), b"x")
        self.build("R")
        truncated()
        points = self.count_ops(lambda: self.init(after_loss=True))
        self.assertGreater(len(points), 12)
        for damage in (truncated, unlisted):
            for k in range(len(points)):
                with self.subTest(damage=damage.__name__, op=points[k], k=k):
                    self.fresh()
                    self.build("R")
                    damage()
                    files = self.moved_files()
                    self.fs.clear()
                    self.fs.fail_index(k, Crash())
                    with self.assertRaises(Crash):
                        self.init(after_loss=True)
                    self.fs.clear()
                    if self.verify().exit_code == 0:    # only once the new genesis and checkpoint are in place
                        self.assertEqual(self.records()[0]["genesis_mode"], "after_loss")
                    else:
                        # never clean or recoverable part-way: a crash cannot make the damage look intact
                        for actor in ("daemon", "install", "verify"):
                            self.assertIn(self.run_actor(actor), ("audit_checkpoint_missing", "audit_corrupt"))
                        self.refuses_unchanged("audit_prior_state", ("init",))
                        self.init(after_loss=True)
                    self.check_archived(files)
                    self.ends_ok()
                    self.daemon_once()

    def test_init_failure_leaves_no_state(self):
        points = self.count_ops(self.init)
        for k in range(len(points)):
            for exc, reason in ((enospc, "audit_disk_full:init"), (eio, "audit_write_failed:init")):
                with self.subTest(op=points[k], k=k, reason=reason):
                    self.fresh()
                    self.fs.fail_index(k, exc())
                    self.refused(reason, self.init)
                    self.fs.clear()
                    self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")
                    for p in (self.live, self.cp_path, self.cp_path + ".tmp"):
                        self.assertFalse(os.path.lexists(p), p)
                    self.assertEqual(self.install(), "none")
                    self.ends_ok()
        seen = 0                        # the cleanup failing too: L14's state
        for k in range(len(points)):
            self.fresh()
            self.fs.fail_index(k, eio(), persistent=True)
            self.refused("audit_write_failed:init", self.init)
            self.fs.clear()
            if os.path.exists(self.live) and not os.path.exists(self.cp_path):
                seen += 1
                self.refuses_unchanged("audit_checkpoint_missing")
                self.refuses_unchanged("audit_prior_state", ("init",))
                self.init(after_loss=True)
                self.ends_ok()
        self.assertGreater(seen, 2)
        self.fresh()                    # a short write
        self.fs.tear = lambda d: (len(d) // 2, None)
        self.refused("audit_write_failed:init", self.init)
        self.fs.clear()
        self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")

    def test_after_loss_genesis(self):
        self.assertEqual(self.run_actor("after_loss"), "audit_not_initialized")
        self.assertFalse(os.path.exists(self.cp_path))
        for state in ("G", "V", "C", "R"):
            self.fresh()
            self.build(state)
            self.refuses_unchanged("audit_intact", ("after_loss",))
            self.edit(self.live, lambda d: d + b'{"torn')
            self.refuses_unchanged("audit_intact", ("after_loss",))
        self.fresh()
        self.build("V")
        self.edit(self.cp_path, lambda d: json.dumps(dict(json.loads(d), format=9)).encode())
        self.refuses_unchanged("audit_version_unsupported", ("after_loss",))

        def corrupt():
            self.edit(self.live, lambda d: d[:-4])

        def no_checkpoint():
            os.unlink(self.cp_path)

        def live_gone():
            os.unlink(self.live)

        def bad_checkpoint():
            self.put(self.cp_path, b"not json", 0o640)
        for state in ("G", "V", "C", "R"):
            for damage in (corrupt, no_checkpoint, live_gone, bad_checkpoint):
                with self.subTest(state=state, damage=damage.__name__):
                    self.fresh()
                    self.build(state)
                    cp = self.checkpoint()
                    damage()
                    files = self.moved_files()
                    self.init(after_loss=True)
                    self.check_archived(files)
                    g = self.records()[0]
                    self.assertEqual((g["seq"], g["genesis_mode"]), (0, "after_loss"))
                    self.assertNotEqual(g["history_id"], cp["history_id"])
                    prev = g["prev_terminal_checkpoint"]
                    entries = os.listdir(os.path.join(self.root, "archive"))
                    self.assertEqual([prev["archive_id"]], entries)
                    want = (None, None, None) if damage in (no_checkpoint, bad_checkpoint) else (
                        cp["history_id"], cp["seq"], cp["record_hash"])
                    self.assertEqual((prev["history_id"], prev["seq"], prev["record_hash"]), want)
                    manifest = json.loads(self.read(os.path.join(self.root, "archive", entries[0], "manifest.json")))
                    self.assertEqual(sorted(os.path.basename(n) for n in manifest["files"]), sorted(files.values()))
                    self.ends_ok()
                    self.daemon_once()
                    self.ends_ok()
                    self.refuses_unchanged("audit_intact", ("after_loss",))
                    self.refuses_unchanged("audit_prior_state", ("init",))

    def test_after_loss_when_the_whole_db_directory_is_gone(self):
        self.build("V")
        shutil.rmtree(self.root)
        self.assertEqual(self.run_actor("daemon"), "audit_dir_invalid:audit.lock")
        self.init(after_loss=True)
        self.ends_ok()

    def test_after_loss_name_collisions_lose_nothing(self):
        self.build("V")
        self.put(os.path.join(self.audit_dir, "checkpoint.json"), b"decoy")
        self.put(os.path.join(self.audit_dir, "manifest.json"), b"decoy2")
        self.init(after_loss=True)
        digests = self.archived()
        for data in (b"decoy", b"decoy2"):
            self.assertIn(hashlib.sha256(data).hexdigest(), digests)


if __name__ == "__main__":
    unittest.main()
