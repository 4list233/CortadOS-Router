"""Connector broker crash recovery and the audit lifecycle table (#76, docs/CONNECTOR-BROKER.md 6.2, 6.3, 13.1)."""
import json
import os
import re
import sys
import unittest

from cortados_router.broker import audit
from tests import test_connector_broker_audit as exam
from tests.test_connector_broker_audit import DAY, OWNER, TASK, BrokerAuditBase, Crash, eio, enospc

STATES = ("N", "G", "V", "C", "R")
SERVED = ("G", "V", "C", "R")


class Replay(BrokerAuditBase):
    def test_restart_tokens(self):
        self.init()
        log = self.start()
        self.mint(log, 1)
        self.mint(log, 2, life=60)
        self.mint(log, 3)
        self.revoke(log, 3)
        self.mint(log, 4, life=60)
        log.append("token_expired", task_id=TASK, token_id=self.tid(4), reason="expiry")
        self.assertEqual(log.token_status(self.tid(1)), "live")
        self.clock.advance(120)
        # a forged token file claims token 1 is live: nothing reads it
        self.put(os.path.join(self.state, "token.json"), json.dumps({"sha256": self.tid(1)}).encode())
        self.kill(log)
        again = self.start()
        rec = again.recovery
        self.assertEqual(sorted(rec.revoked_tokens), sorted([self.tid(1), self.tid(2), self.tid(4)]))
        tail = [(r["event"], r["token_id"], r["reason"]) for r in self.records() if r["epoch"] == again.epoch]
        self.assertEqual(tail[0][0], "broker_start")
        self.assertEqual(tail[-1][0], "broker_recovered")
        for i in (1, 2, 4):
            self.assertEqual(tail.count(("token_revoked", self.tid(i), "restart")), 1)
        self.assertLess(tail.index(("token_expired", self.tid(2), "expiry")),
                        tail.index(("token_revoked", self.tid(2), "restart")))
        self.assertEqual([t for e, t, _ in tail if e == "token_expired"], [self.tid(2)])   # 4 already had its record
        self.assertEqual(again.token_status(self.tid(1)), "broker_restarted")
        self.assertEqual(again.token_status(self.tid(3)), "token_revoked")
        self.assertEqual(again.token_status("0" * 64), "unknown")
        self.kill(again)
        third = self.start()      # the tombstone survives another restart; nothing is revoked twice
        self.assertEqual(third.recovery.revoked_tokens, ())
        self.assertEqual(third.token_status(self.tid(1)), "broker_restarted")

    def test_graceful_stop_still_revokes(self):
        self.init()
        log = self.start()
        self.mint(log, 1)
        log.close()
        self.assertEqual(self.start().recovery.revoked_tokens, (self.tid(1),))

    def test_restart_approvals(self):
        self.init()
        log = self.start()
        asks = os.path.join(self.state, "asks")
        os.mkdir(asks, 0o700)
        for i in (1, 2, 3, 4):
            self.put(os.path.join(asks, self.cid(i)), b"private args")
            self.ask(log, i)
        self.grant(log, 2)
        self.grant(log, 3)
        self.consume(log, 3)
        log.append("approval_denied", task_id=TASK, approval_id=self.cid(4), principal=OWNER, reason="owner")
        log.append("approval_requested", task_id=TASK, approval_id=self.cid(5), reason="requested")  # a start approval
        self.kill(log)

        def clear():
            self.assertNotEqual(self.events()[-1], "broker_recovered")
            for n in os.listdir(asks):
                os.unlink(os.path.join(asks, n))
        again = self.start(clear_asks=clear)
        self.assertEqual(sorted(again.recovery.expired_approvals), sorted(self.cid(i) for i in (1, 2, 5)))
        self.assertEqual(os.listdir(asks), [])
        for i in (1, 2, 5):
            got = [(r["event"], r["reason"]) for r in self.records() if r["approval_id"] == self.cid(i)]
            self.assertEqual(got[-1], ("approval_expired", "restart"))
        self.assertEqual([r["event"] for r in self.records() if r["approval_id"] == self.cid(3)][-1],
                         "approval_consumed")
        self.assertEqual(set(audit.Recovery._fields),      # replay hands over no authority to load
                         {"revoked_tokens", "expired_approvals", "unknown_calls", "unknown_secrets",
                          "blocked_secrets", "repairs"})
        self.kill(again)
        self.assertEqual(self.start().recovery.expired_approvals, ())

    def test_clear_asks_failure_refuses_start(self):
        self.build("V")

        def clear():
            raise OSError("CANARY")
        self.refused("audit_write_failed:repair", self.start, clear_asks=clear)
        self.assertNotEqual(self.events()[-1], "broker_recovered")
        self.assertIsNone(self.run_actor("daemon"))      # lock released

    def test_mid_call_crash(self):
        for where in ("before", "after"):
            with self.subTest(where):
                self.fresh()
                self.init()
                log = self.start()
                dispatched = []
                self.allow(log, 1)
                if where == "after":
                    dispatched.append(1)
                self.kill(log)
                count = len(dispatched)
                again = self.start()
                self.assertEqual(again.recovery.unknown_calls, (self.cid(101),))
                self.assertEqual(len(dispatched), count)
                self.kill(again)
                third = self.start()
                self.assertEqual(third.recovery.unknown_calls, ())
                got = [r for r in self.records() if r["event"] == "call_outcome"]
                self.assertEqual([(r["decision"], r["reason"]) for r in got], [("unknown", "broker_restarted")])

    def test_secret_intents(self):
        self.init()
        log = self.start()
        log.append("secret_set", secret_name="p/a", operation_id=self.cid(1), principal=OWNER)
        log.append("secret_set", secret_name="p/b", operation_id=self.cid(2), principal=OWNER)
        log.append("secret_outcome", secret_name="p/b", operation_id=self.cid(2), decision="succeeded")
        self.kill(log)
        again = self.start()
        self.assertEqual(again.recovery.blocked_secrets, frozenset({"p/a"}))
        self.assertTrue(again.secret_blocked("p/a"))
        self.assertFalse(again.secret_blocked("p/b"))
        self.kill(again)
        third = self.start()        # still blocked, no duplicate outcome
        self.assertTrue(third.secret_blocked("p/a"))
        self.assertEqual(sum(1 for r in self.records() if r["event"] == "secret_outcome"), 2)
        third.append("secret_removed", secret_name="p/a", operation_id=self.cid(3), principal=OWNER)
        self.assertTrue(third.secret_blocked("p/a"))
        third.append("secret_outcome", secret_name="p/a", operation_id=self.cid(3), decision="succeeded")
        self.assertFalse(third.secret_blocked("p/a"))

    def test_recovery_is_idempotent_at_every_crash(self):
        """A crash at each operation of the start sequence: the next start only adds what is missing."""
        def busy():
            self.init()
            log = self.start()
            self.mint(log, 1)
            self.ask(log, 1)
            self.allow(log, 1)
            log.append("secret_set", secret_name="p/a", operation_id=self.cid(1), principal=OWNER)
            self.kill(log)
            self.fs.clear()
        busy()
        self.daemon_once()
        total = len(self.fs.trace)
        for k in range(total):
            with self.subTest(k=k):
                self.fresh()
                busy()
                self.fs.fail_index(k, Crash())
                self.crash_start()
                self.daemon_once()
                self.ends_ok()
                recs = self.records()
                for event in ("token_revoked", "approval_expired", "call_outcome", "secret_outcome"):
                    self.assertEqual(sum(1 for r in recs if r["event"] == event), 1, event)


class Corrupt(BrokerAuditBase):
    def rehash(self, rec):
        body = {k: v for k, v in rec.items() if k != "record_hash"}
        return audit.encode(dict(body, record_hash=audit.record_hash(body)))

    def next_record(self, **change):
        last = self.records()[-1]
        return self.rehash(dict(dict(last, seq=last["seq"] + 1, prev_hash=last["record_hash"]), **change))

    def cp_edit(self, **change):
        self.edit(self.cp_path, lambda d: audit.encode(dict(json.loads(d), **change)))

    def test_corrupt_start(self):
        def closed_path():
            return os.path.join(self.audit_dir, "audit-000000000000.jsonl")

        def append(data):
            return lambda: self.edit(self.live, lambda d: d + (data() if callable(data) else data))

        def rewrite(index, **change):
            def go():
                lines = self.read(self.live).splitlines(True)
                lines[index] = self.rehash(dict(json.loads(lines[index]), **change))
                self.put(self.live, b"".join(lines))
            return go
        cases = {
            "bad json": lambda: self.edit(self.live, lambda d: b"[" + d[1:]),
            "changed byte": lambda: self.edit(self.live, lambda d: d.replace(b"task_end", b"task_enX", 1)),
            "broken hash": lambda: self.edit(self.live, lambda d: re.sub(
                rb'"record_hash":"[0-9a-f]{4}', b'"record_hash":"zzzz', d, 1)),
            "broken seq": rewrite(0, seq=999),
            "broken history": rewrite(0, history_id="f" * 32),
            "rewritten with a valid hash": rewrite(-1, reason="cancel"),
            "schema": rewrite(0, event="made_up"),
            "two torn fragments": append(b'{"a\n{"b'),
            "fragment followed by bytes": append(b'{"a\nxx'),
            "newline-terminated non-record": append(b"hello\n"),
            "blank line": append(b"\n"),
            "tail wrong seq": append(lambda: self.next_record(seq=999)),
            "tail wrong hash": append(lambda: self.next_record(prev_hash="0" * 64)),
            "tail wrong history": append(lambda: self.next_record(history_id="e" * 32)),
            "tail genesis": append(lambda: self.next_record(event="audit_genesis")),
            "two records past the checkpoint": append(lambda: self.next_record() * 2),
            "record then fragment": append(lambda: self.next_record() + b"{"),
            "live deleted": lambda: os.unlink(self.live),
            "live replaced": lambda: self.put(self.live, self.read(closed_path())),
            "live emptied": lambda: self.put(self.live, b""),
            "closed deleted": lambda: os.unlink(closed_path()),
            "closed truncated": lambda: self.edit(closed_path(), lambda d: d[:-1]),
            "closed extended": lambda: self.edit(closed_path(), lambda d: d + b"\n"),
            "unlisted segment": lambda: self.put(os.path.join(self.audit_dir, "audit-000000000099.jsonl"), b""),
            "unlisted file": lambda: self.put(os.path.join(self.audit_dir, "notes.txt"), b"x", 0o644),
            "unlisted directory": lambda: os.mkdir(os.path.join(self.audit_dir, "d")),
            "audit dir gone": lambda: os.rename(self.audit_dir, os.path.join(self.tmp, "gone")),
            "checkpoint not json": lambda: self.put(self.cp_path, b"{", 0o640),
            "checkpoint duplicate key": lambda: self.edit(self.cp_path, lambda d: d.replace(b"{", b'{"seq":1,', 1)),
            "checkpoint seq": lambda: self.cp_edit(seq=2),
            "checkpoint hash": lambda: self.cp_edit(record_hash="0" * 64),
            "checkpoint live_bytes into a record": lambda: self.cp_edit(live_bytes=10),
            "checkpoint bool seq": lambda: self.cp_edit(seq=True),
            "checkpoint anchor": lambda: self.cp_edit(anchor={"seq": 1, "prev_hash": "0" * 64}),
            "pending matching no phase": lambda: self.cp_edit(pending={
                "kind": "rotation", "segment": dict(self.checkpoint()["manifest"][0], name="audit-000000000009.jsonl",
                                                    first_seq=9)}),
        }
        for label, damage in cases.items():
            with self.subTest(label):
                self.fresh()
                self.build("R")
                if os.path.exists(os.path.join(self.tmp, "gone")):
                    os.rename(os.path.join(self.tmp, "gone"), os.path.join(self.tmp, "gone-" + label))
                damage()
                self.fs.trace = []
                self.refuses_unchanged("audit_corrupt")
                self.assertEqual(self.fs.trace, [])
                self.refuses_unchanged("audit_prior_state", ("init",))

    def test_corrupt_while_running(self):
        def replace():
            data = self.read(self.live)
            os.unlink(self.live)
            self.put(self.live, data)
        for label, damage in (("deleted", lambda: os.unlink(self.live)), ("replaced", replace),
                              ("foreign append", lambda: self.edit(self.live, lambda d: d + b"x"))):
            with self.subTest(label):
                self.fresh()
                self.build("V")
                log = self.start()
                damage()
                acted = []
                self.refused("audit_corrupt", log.activate, "token_minted", acted.append, **self.mint_fields(8))
                self.assertEqual((acted, self.fatal), ([], ["audit_corrupt"]))
                self.kill(log)
                if label == "deleted":
                    self.refuses_unchanged("audit_corrupt")

    def test_checkpoint_deleted_refuses(self):
        for state in SERVED:
            with self.subTest(state):
                self.fresh()
                self.build(state)
                os.unlink(self.cp_path)
                self.refuses_unchanged("audit_checkpoint_missing")
                self.refuses_unchanged("audit_prior_state", ("init",))
                self.put(self.cp_path + ".tmp", b"stale", 0o640)      # never read
                self.refuses_unchanged("audit_checkpoint_missing")
        self.fresh()
        self.build("V")
        log = self.start()
        os.unlink(self.cp_path)
        acted = []
        self.refused("audit_checkpoint_missing", log.activate, "token_minted", acted.append, **self.mint_fields(8))
        self.assertEqual((acted, self.fatal), ([], ["audit_checkpoint_missing"]))
        self.assertFalse(os.path.exists(self.cp_path))
        self.kill(log)
        self.refuses_unchanged("audit_checkpoint_missing")

    def test_stale_temp_is_ignored(self):
        self.build("V")
        self.put(self.cp_path + ".tmp", b"x" * 100000, 0o640)
        self.ends_ok()
        self.daemon_once()
        self.ends_ok()
        self.assertFalse(os.path.exists(self.cp_path + ".tmp"))


class Tail(BrokerAuditBase):
    def recoverable_unchanged(self, condition):
        before = self.tree()
        self.assertEqual(self.install(), condition)
        got = self.verify()
        self.assertEqual((got.exit_code, got.condition), (3, condition))
        self.assertEqual(self.tree(), before)

    def test_torn_tail_truncated_once(self):
        for state in SERVED:
            with self.subTest(state):
                self.fresh()
                self.build(state)
                good = self.read(self.live)
                self.assertEqual(self.checkpoint()["live_bytes"], len(good))
                self.edit(self.live, lambda d: d + b'{"anchor_hash":nul')
                self.recoverable_unchanged("torn_tail")
                self.fs.trace = []
                log = self.start()
                self.assertEqual(self.fs.trace.count("repair.truncate"), 1)
                now = self.read(self.live)
                self.assertTrue(now.startswith(good))
                new = [json.loads(x) for x in now[len(good):].splitlines()]
                self.assertEqual([(r["event"], r["repair"]) for r in new[:2]],
                                 [("audit_repaired", "torn_tail_truncated"), ("broker_start", None)])
                self.assertEqual(log.recovery.repairs, ("torn_tail_truncated",))
                self.kill(log)
                self.ends_ok()

    def test_every_torn_length(self):
        """A real append torn at several byte counts below the whole record."""
        for state in SERVED:
            for part in (1, 100, -1):
                with self.subTest(state=state, part=part):
                    self.fresh()
                    self.build(state)
                    self.fs.tear = lambda d: (part if part > 0 else len(d) + part, Crash())
                    self.crash_start()        # broker_start itself is torn
                    self.recoverable_unchanged("torn_tail")
                    self.daemon_once()
                    self.ends_ok()
                    self.assertEqual([r["repair"] for r in self.records() if r["event"] == "audit_repaired"],
                                     ["torn_tail_truncated"])

    def test_torn_repair_crash_converges(self):
        self.build("R")
        self.edit(self.live, lambda d: d + b'{"x')
        self.fs.clear()
        self.daemon_once()
        ops = len(self.fs.trace)
        for k in range(ops):
            with self.subTest(k=k):
                self.fresh()
                self.build("R")
                last = self.records()[-1]["record_hash"]
                self.edit(self.live, lambda d: d + b'{"x')
                self.fs.clear()
                self.fs.fail_index(k, Crash())
                self.crash_start()
                self.daemon_once()
                self.ends_ok()
                self.assertIn(last, [r["record_hash"] for r in self.records()])

    def crash_unchecked(self, act):
        log = self.start()
        self.fs.fail_point("checkpoint.write", Crash())
        with self.assertRaises(Crash):
            act(log)
        self.fs.clear()
        self.kill(log)
        self.recoverable_unchanged("unchecked_record")

    def test_unchecked_record_adopted(self):
        self.build("V")
        self.crash_unchecked(lambda log: log.append("secret_set", secret_name="p/n", operation_id=self.cid(1),
                                                    principal=OWNER))
        adopted = self.records()[-1]
        log = self.start()
        after = [r for r in self.records() if r["seq"] > adopted["seq"]]
        self.assertEqual((after[0]["event"], after[0]["repair"]), ("audit_repaired", "record_adopted"))
        self.assertEqual(after[0]["prev_hash"], adopted["record_hash"])
        self.assertEqual(after[1]["event"], "broker_start")
        self.assertTrue(log.secret_blocked("p/n"))
        self.kill(log)
        self.ends_ok()

        def rotate(log):
            self.clock.advance(DAY)
            self.mint(log, 7)
        for label, act in (("mint", lambda log: self.mint(log, 7)), ("allowed", lambda log: self.allow(log, 7)),
                           ("rotated", rotate)):
            with self.subTest(label):
                self.fresh()
                self.build("V")
                self.crash_unchecked(act)
                event = self.events()[-1]
                log = self.start()
                repairs = [r["repair"] for r in self.records() if r["event"] == "audit_repaired"]
                if label == "mint":
                    self.assertEqual(log.recovery.revoked_tokens, (self.tid(7),))
                elif label == "allowed":
                    self.assertEqual(log.recovery.unknown_calls, (self.cid(107),))
                else:
                    self.assertEqual(event, "audit_rotated")
                    self.assertEqual(self.segments(), ["audit-000000000000.jsonl"])
                    self.assertEqual(repairs, ["record_adopted", "rotation_completed"])
                self.kill(log)
                self.ends_ok()
        for state in ("G", "C", "R"):
            with self.subTest(state):
                self.fresh()
                self.build(state)
                self.fs.fail_point("checkpoint.write", Crash())
                self.crash_start()        # broker_start is the unchecked record
                self.recoverable_unchanged("unchecked_record")
                self.daemon_once()
                self.ends_ok()

    def test_adopted_retained_record_continues_the_prune(self):
        log, act = Phases.make_prune(self)
        self.fs.fail_point("checkpoint.write", Crash())
        with self.assertRaises(Crash):
            act()
        self.fs.clear()
        self.kill(log)
        self.assertEqual(self.events()[-1], "audit_retained")
        self.recoverable_unchanged("unchecked_record")
        self.daemon_once()
        self.assertEqual(len(self.segments()), 30)
        self.assertEqual([r["repair"] for r in self.records() if r["event"] == "audit_repaired"],
                         ["record_adopted", "prune_completed"])
        self.ends_ok()

    def test_repairs_and_rotation_are_synced_before_the_checkpoint(self):
        self.build("V")
        self.crash_unchecked(lambda log: self.mint(log, 7))
        self.kill(self.start())
        trace = self.fs.trace
        self.assertLess(trace.index("repair.fsync"), trace.index("checkpoint.rename"))
        self.fresh()
        log, act = Phases.make_rotation(self)
        act()
        created = self.fs.trace.index("rotate.create")
        after = self.fs.trace[created:]
        self.assertLess(after.index("rotate.fsync"), after.index("rotate.dirsync"))
        self.assertLess(after.index("rotate.dirsync"), after.index("checkpoint.write"))

    def test_forged_retention_anchor_is_not_adopted(self):
        for wrong in (False, True):
            with self.subTest(wrong=wrong):
                self.fresh()
                log, _act = Phases.make_prune(self)
                self.kill(log)
                kept = self.checkpoint()["manifest"][1]
                last = self.records()[-1]
                rec = dict.fromkeys(audit.FIELDS)
                rec.update(v=1, history_id=last["history_id"], seq=last["seq"] + 1, wall_time=last["wall_time"],
                           epoch=last["epoch"], prev_hash=last["record_hash"], event="audit_retained",
                           segment="audit-000000000000.jsonl", anchor_seq=kept["first_seq"],
                           anchor_hash="0" * 64 if wrong else kept["prev_hash"])
                body = {k: v for k, v in rec.items() if k != "record_hash"}
                line = audit.encode(dict(body, record_hash=audit.record_hash(body)))
                self.edit(self.live, lambda d: d + line)
                if wrong:
                    self.refuses_unchanged("audit_corrupt")
                else:
                    self.recoverable_unchanged("unchecked_record")

    def test_adopted_structural_records_must_fit(self):
        """A forged audit_rotated / audit_retained past the checkpoint is not adopted."""
        for change in (dict(event="audit_rotated", segment="audit-000000000077.jsonl"),
                       dict(event="audit_retained", segment="audit-000000000000.jsonl", anchor_seq=5,
                            anchor_hash="0" * 64)):
            with self.subTest(change["event"]):
                self.fresh()
                self.build("R")
                last = self.records()[-1]
                rec = {k: None for k in audit.FIELDS}
                rec.update(v=1, history_id=last["history_id"], seq=last["seq"] + 1, wall_time=last["wall_time"],
                           epoch=last["epoch"], prev_hash=last["record_hash"], **change)
                body = {k: v for k, v in rec.items() if k != "record_hash"}
                line = audit.encode(dict(body, record_hash=audit.record_hash(body)))
                self.edit(self.live, lambda d: d + line)
                self.refuses_unchanged("audit_corrupt")


class Phases(BrokerAuditBase):
    def make_rotation(self):
        self.build("V")
        log = self.start()
        self.clock.advance(DAY)
        self.fs.clear()
        return log, lambda: self.mint(log, 7)

    def make_prune(self):
        self.init()
        log = self.start()
        self.ask(log, 1)            # pins
        self.rotate_days(log, 33)
        log.append("approval_expired", task_id=TASK, approval_id=self.cid(1), reason="expiry")
        self.fs.clear()
        return log, log.prune

    def phases(self, make, repair, kind, first):
        log, act = make()
        act()
        points = list(self.fs.trace)
        self.kill(log)
        self.ends_ok()
        self.assertIn(first, points)
        done = 0
        for k in range(len(points)):
            with self.subTest(op=points[k], k=k):
                self.fresh()
                log, act = make()
                before = self.records()
                segments = len(self.segments())
                self.fs.fail_index(k, Crash())
                with self.assertRaises(Crash):
                    act()
                self.fs.clear()
                self.kill(log)
                tree = self.tree()
                got = self.verify()
                self.assertIn(got.exit_code, (0, 3))
                self.assertEqual(self.install(), got.condition or "clean")
                self.assertEqual(self.tree(), tree)
                pending = self.checkpoint()["pending"]
                self.daemon_once()
                self.ends_ok()
                recs = self.records()
                repairs = [r["repair"] for r in recs if r["event"] == "audit_repaired"]
                if pending:
                    done += 1
                    self.assertEqual(got.condition, "pending_step")
                    self.assertEqual(repairs, [repair])
                    self.assertEqual(sum(1 for r in recs if r["event"] == kind and r["seq"] > before[-1]["seq"]), 1)
                    self.assertEqual(len(self.segments()), segments + 1 if kind == "audit_rotated" else 30)
                # nothing retained is lost
                have = {r["record_hash"] for r in recs}
                floor = self.checkpoint()["anchor"]["seq"]
                self.assertTrue({r["record_hash"] for r in before if r["seq"] >= floor} <= have)
                self.daemon_once()      # exactly once
                self.assertEqual([r["repair"] for r in self.records() if r["event"] == "audit_repaired"], repairs)
        self.assertGreaterEqual(done, 3)

    def test_rotation_crash_each_phase(self):
        self.phases(self.make_rotation, "rotation_completed", "audit_rotated", "rotate.rename")

    def test_prune_crash_each_phase(self):
        self.phases(self.make_prune, "prune_completed", "audit_retained", "prune.unlink")

    def damage_phase(self, make, point, nth, damages):
        for label, damage in damages.items():
            with self.subTest(point=point, damage=label):
                self.fresh()
                log, act = make()
                self.fs.fail_point(point, Crash(), nth=nth)
                with self.assertRaises(Crash):
                    act()
                self.fs.clear()
                self.kill(log)
                self.assertEqual(self.verify().condition, "pending_step")
                damage()
                self.refuses_unchanged("audit_corrupt")

    def flip(self, name):
        def go():
            path = os.path.join(self.audit_dir, name)
            self.edit(path, lambda d: d[:50] + (b"0" if d[50:51] != b"0" else b"1") + d[51:])
        return go

    def test_rotation_phase_one_file_changed(self):
        target = "audit-000000000000.jsonl"

        def tpath():
            return os.path.join(self.audit_dir, target)
        self.damage_phase(self.make_rotation, "rotate.rename", 0, {     # after R2
            "live byte": self.flip("audit.jsonl"), "live longer": lambda: self.edit(self.live, lambda d: d + b"x"),
            "live gone": lambda: os.unlink(self.live), "target appears": lambda: self.put(tpath(), b""),
            "unlisted": lambda: self.put(os.path.join(self.audit_dir, "n"), b"")})
        self.damage_phase(self.make_rotation, "rotate.create", 0, {     # after R3
            "target byte": self.flip(target), "target gone": lambda: os.unlink(tpath()),
            "live not empty": lambda: self.put(self.live, b"x")})
        self.damage_phase(self.make_rotation, "checkpoint.write", 1, {  # after R4
            "target byte": self.flip(target), "live not empty": lambda: self.put(self.live, b"x"),
            "target gone": lambda: os.unlink(tpath())})

    def test_prune_phase_one_file_changed(self):
        oldest = "audit-000000000000.jsonl"
        self.damage_phase(self.make_prune, "prune.unlink", 0, {
            "pruned segment byte": self.flip(oldest), "live byte": self.flip("audit.jsonl"),
            "kept gone": lambda: os.unlink(os.path.join(self.audit_dir, self.segments()[-1])),
            "tail": lambda: self.edit(self.live, lambda d: d + b"x"),
            "unlisted": lambda: self.put(os.path.join(self.audit_dir, "n"), b"")})


class DiskFull(BrokerAuditBase):
    def records_on_disk(self):
        return {n: [x for x in self.read(os.path.join(self.audit_dir, n)).splitlines(True) if x.endswith(b"\n")]
                for n in os.listdir(self.audit_dir)}

    def check_restart(self, kind, exc):
        """The next start with space still short refuses again; with space back it repairs and verifies."""
        before = self.records_on_disk()
        self.fs.clear()
        self.fs.fail_index(0, exc(), persistent=True)
        with self.assertRaises(audit.AuditError) as caught:
            self.start()
        self.assertEqual(caught.exception.reason.split(":")[0], kind)
        self.fs.clear()
        self.assertEqual(self.records_on_disk(), before)
        self.daemon_once()
        self.ends_ok()

    def test_enospc_fail_closed(self):
        for exc, kind in ((enospc, "audit_disk_full"), (eio, "audit_write_failed")):
            for state in SERVED:        # append and checkpoint (L20, L21)
                for point in exam.WriteOrder.W:
                    with self.subTest(kind=kind, state=state, point=point):
                        self.fresh()
                        self.build(state)
                        log = self.start()
                        self.fs.fail_point(point, exc())
                        reason = kind + ":" + point.split(".")[0]
                        acted = []
                        self.refused(reason, log.activate, "token_minted", acted.append, **self.mint_fields(9))
                        self.assertEqual((acted, self.fatal), ([], [reason]))
                        self.kill(log)
                        self.check_restart(kind, exc)
            for make, phase in ((Phases.make_rotation, "rotate"), (Phases.make_prune, "prune")):   # L22
                self.fresh()
                log, act = make(self)
                act()
                points = list(self.fs.trace)
                last = max(i for i, p in enumerate(points) if p.startswith(phase))
                end = points.index("checkpoint.dirsync", last)
                for k in range(end + 1):
                    with self.subTest(kind=kind, phase=phase, op=points[k], k=k):
                        self.fresh()
                        log, act = make(self)
                        self.fs.fail_index(k, exc())
                        self.refused(kind + ":" + phase, act)
                        self.assertEqual(self.fatal, [kind + ":" + phase])
                        self.kill(log)
                        self.check_restart(kind, exc)
            for state in SERVED:        # start repairs
                for repair in ("torn", "unchecked"):
                    for k in range(2):
                        with self.subTest(kind=kind, state=state, repair=repair, k=k):
                            self.fresh()
                            self.build(state)
                            if repair == "torn":
                                self.edit(self.live, lambda d: d + b"{")
                            else:
                                self.fs.fail_point("checkpoint.write", Crash())
                                self.crash_start()
                            self.fs.clear()
                            self.fs.fail_index(k, exc())
                            self.refused(kind + ":repair", self.start)
                            self.fs.clear()
                            self.daemon_once()
                            self.ends_ok()

    def test_partial_write_then_enospc(self):
        self.build("V")
        log = self.start()
        self.fs.tear = lambda d: (20, enospc())
        self.refused("audit_disk_full:append", self.mint, log, 9)
        self.kill(log)
        self.fs.clear()
        self.assertEqual(self.verify().condition, "torn_tail")
        self.daemon_once()
        self.ends_ok()


class VersionsAndClock(BrokerAuditBase):
    V2 = audit.Versions(frozenset({1, 2}), 2, frozenset({1, 2}), 2)
    V2_ONLY = audit.Versions(frozenset({2}), 2, frozenset({1, 2}), 2)

    def test_upgrade_mixed_versions_verify(self):
        for state in SERVED:
            with self.subTest(state):
                self.fresh()
                self.build(state)
                old = self.records()
                env = self.make_env(self.V2)
                before = self.tree()
                self.assertEqual(self.install(env), "clean")
                self.assertEqual(self.verify(env).exit_code, 0)
                self.assertEqual(self.tree(), before)
                self.assertEqual(self.checkpoint()["format"], 1)
                log = self.start(env)
                self.assertEqual(self.checkpoint()["format"], 2)
                self.mint(log, 5)
                self.kill(log)
                self.assertEqual(self.verify(env).exit_code, 0)
                new = self.records()
                self.assertEqual(new[:len(old)], old)
                self.assertEqual({r["v"] for r in new[len(old):]}, {2})

    def test_version_unsupported_refuses(self):
        cp_both = frozenset({1, 2})
        for state in SERVED:
            with self.subTest(state):
                self.fresh()
                self.build(state)
                self.daemon_once(self.make_env(self.V2))
                # a downgraded binary: the checkpoint format, then the records alone
                self.refuses_unchanged("audit_version_unsupported")
                self.refuses_unchanged("audit_version_unsupported", ("after_loss",))
                old_records = self.make_env(audit.Versions(frozenset({1}), 1, cp_both, 2))
                self.refuses_unchanged("audit_version_unsupported", env=old_records)
                # a read version dropped while a retained segment still holds it
                self.refuses_unchanged("audit_version_unsupported", env=self.make_env(self.V2_ONLY))
                # reading both but writing the older one would make v decrease
                back = self.make_env(audit.Versions(frozenset({1, 2}), 1, cp_both, 2))
                self.refuses_unchanged("audit_version_unsupported", ("daemon",), env=back)
        self.fresh()
        self.build("V")
        lines = self.read(self.live).splitlines(True)
        lines[1] = audit.encode(dict(json.loads(lines[1]), v=2))
        self.put(self.live, b"".join(lines))
        self.refuses_unchanged("audit_version_unsupported", env=self.make_env(self.V2))     # 2 then 1: decreasing
        self.fresh()
        self.build("V")
        last = self.records()[-1]
        self.edit(self.live, lambda d: d + audit.encode(dict(last, v=3, seq=last["seq"] + 1)))
        self.refuses_unchanged("audit_version_unsupported")       # the tail's version

    def test_clock_skew_seq_order(self):
        self.init()
        log = self.start()
        self.mint(log, 1)
        self.revoke(log, 1)
        self.clock.wall_t -= 5 * DAY
        self.assertFalse(log.clock_trusted())
        self.refused("clock_untrusted", self.mint, log, 2)
        self.refused("clock_untrusted", self.grant, log, 2)
        self.assertIsNone(log.failed)
        self.call(log, 1)                         # appends continue
        self.assertEqual(self.segments(), [])     # no rotation on a rolled-back clock
        self.kill(log)
        self.ends_ok()
        log = self.start()                        # starts, and still knows: the latest persisted time is ahead
        self.refused("clock_untrusted", self.mint, log, 2)
        self.clock.advance(5 * DAY + 1)           # corrected
        self.assertTrue(log.clock_trusted())
        self.mint(log, 2)
        self.assertEqual(log.verify().exit_code, 0)
        self.clock.wall_t += 25 * 3600            # forward jump, monotonic still
        self.refused("clock_untrusted", self.mint, log, 3)
        self.call(log, 3)
        for n in range(6):                        # rollback and forward across many rotations
            self.clock.wall_t += (3 if n % 2 else -2) * DAY
            self.call(log, 10 + n)
        names = self.segments()
        self.assertGreater(len(names), 1)
        recs = self.records()                     # names sort by seq and cover it without a gap
        self.assertEqual([r["seq"] for r in recs], list(range(len(recs))))
        self.kill(log)
        self.ends_ok()
        self.daemon_once()
        self.ends_ok()
        self.fresh()                              # within 24 h is ordinary
        self.init()
        log = self.start()
        self.clock.wall_t += 23 * 3600
        self.mint(log, 1)

    def test_clock_never_prunes_early(self):
        self.init()
        log = self.start()
        self.rotate_days(log, 5)
        self.clock.wall_t += 400 * DAY            # jump: suspended within the boot
        self.call(log, 1)
        self.assertEqual(log.prune(), 0)
        self.kill(log)
        log = self.start()                        # a restart hides the jump; 30 newer segments are still needed
        self.assertTrue(log.clock_trusted())
        self.call(log, 2)
        self.assertEqual(log.prune(), 0)
        self.assertEqual(len([r for r in self.records() if r["seq"] == 0]), 1)
        log, _ = self.prunable()
        self.clock.wall_t -= 3600                 # rollback with enough old segments: no pruning
        self.assertEqual(log.prune(), 0)
        self.clock.wall_t += 3600
        self.assertGreater(log.prune(), 0)

    def prunable(self):
        self.fresh()
        return Phases.make_prune(self)

    def test_clock_expiry(self):
        self.init()
        log = self.start()
        self.mint(log, 1, life=900)
        d = audit.Deadline(self.clock, 900)
        self.clock.wall_t -= 3600                 # rollback: the monotonic deadline does not move
        self.clock.mono_t += 899
        self.assertFalse(d.expired())
        self.clock.mono_t += 1
        self.assertTrue(d.expired())
        self.refused("clock_untrusted", self.mint, log, 2)
        self.clock.wall_t += 7200
        d2 = audit.Deadline(self.clock, 900)
        self.clock.wall_t += 901                  # forward past the wall expiry: early, never later
        self.assertTrue(d2.expired())
        self.clock.wall_t -= 901                  # once expired, always expired
        self.assertTrue(d2.expired())
        self.kill(log)
        again = self.start()
        self.assertNotEqual(again.token_status(self.tid(1)), "live")
        self.assertEqual(again.recovery.revoked_tokens, (self.tid(1),))


class Install(BrokerAuditBase):
    def test_reinstall_after_serving_no_change(self):
        for state in SERVED:
            with self.subTest(state):
                self.fresh()
                self.build(state)
                before = self.tree()
                self.fs.trace = []
                self.assertEqual(self.install(), "clean")
                self.assertEqual(self.install(self.make_env(VersionsAndClock.V2)), "clean")
                self.assertEqual((self.tree(), self.fs.trace), (before, []))

    def test_reinstall_recoverable_tail_no_change(self):
        def crash(point):
            def go():
                log = self.start()
                self.clock.advance(DAY)
                self.fs.fail_point(point, Crash())
                with self.assertRaises(Crash):
                    self.mint(log, 7)
                self.fs.clear()
                self.kill(log)
            return go
        for state in ("V", "R"):
            for want, damage in (("torn_tail", lambda: self.edit(self.live, lambda d: d + b"{")),
                                 ("unchecked_record", crash("checkpoint.write")),
                                 ("pending_step", crash("rotate.rename")),
                                 ("pending_step", crash("rotate.create"))):
                with self.subTest(state=state, want=want):
                    self.fresh()
                    self.build(state)
                    damage()
                    before = self.tree()
                    self.assertEqual(self.install(), want)
                    self.assertEqual(self.tree(), before)
                    self.daemon_once()
                    self.ends_ok()

    def test_reinstall_log_deleted_refuses(self):
        cases = {
            "live": (lambda: os.unlink(self.live), "audit_corrupt"),
            "closed": (lambda: os.unlink(os.path.join(self.audit_dir, self.segments()[0])), "audit_corrupt"),
            "truncated": (lambda: self.edit(self.live, lambda d: d[:-1]), "audit_corrupt"),
            "checkpoint": (lambda: os.unlink(self.cp_path), "audit_checkpoint_missing")}
        for label, (damage, reason) in cases.items():
            for state in SERVED:
                if label == "closed" and state != "R":
                    continue
                with self.subTest(label=label, state=state):
                    self.fresh()
                    self.build(state)
                    damage()
                    self.refuses_unchanged(reason)


def L(*rows):
    return frozenset(rows)


# The 6.3 coverage matrix as data: event -> the rows of each state's cell, in the order N, G, V, C, R.
MATRIX = {
    "Daemon start": (L(8), L(9), L(9, 10, 11, 4), L(9), L(9, 10, 11, 12, 4)),
    "Fresh install": (L(1), L(2), L(2, 3, 4), L(2), L(2, 3, 4)),
    "Reinstall": (L(1), L(2), L(2, 3, 4), L(2), L(2, 3, 4)),
    "Upgrade (record/checkpoint version change)": (L(1), L(6, 7), L(6, 7, 4), L(6, 7), L(6, 7, 4)),
    "Crash mid-write: torn last line": (L(14), L(10), L(10), L(10), L(10)),
    "Crash between append and checkpoint": (L(14), L(11), L(11), L(11), L(11)),
    "Crash during rotation": (L(25), L(25), L(12), L(25), L(12)),
    "Crash during `init`": (L(14), L(15), L(15), L(15), L(15)),
    "Live log deleted": (L(25), L(16), L(16), L(16), L(16)),
    "Rotated segment deleted": (L(25), L(25), L(25), L(25), L(16)),
    "Checkpoint deleted": (L(25), L(17), L(17), L(17), L(17)),
    "Log truncated": (L(25), L(16), L(16, 10), L(16), L(16, 10)),
    "Clock backwards": (L(18),) * 5,
    "Clock forwards": (L(19),) * 5,
    "`ENOSPC` on append": (L(23), L(20), L(20), L(20), L(20)),
    "`ENOSPC` on checkpoint": (L(23), L(21), L(21), L(21), L(21)),
    "`ENOSPC` on rotation": (L(25), L(25), L(22), L(25), L(22)),
    "Two daemons": (L(8, 4), L(4, 9), L(4, 9, 10, 11), L(4, 9), L(4, 9, 10, 11, 12)),
    "Daemon + install": (L(1, 9, 8, 4), L(4, 9, 2), L(4, 9, 10, 11, 2, 3), L(4, 9, 2), L(4, 9, 12, 2, 3)),
    "Two installs": (L(4, 1), L(4, 2), L(4, 2, 3), L(4, 2), L(4, 2, 3)),
    "`init` racing `init`": (L(4, 1, 15), L(4, 15), L(4, 15), L(4, 15), L(4, 15)),
    "Owner `--after-loss`": (L(24),) * 5,
    "Invalid symlink/owner/mode path (dir, lock, checkpoint, temp, archive or segment)": (L(26),) * 5,
}
ROWS = {
    1: ("test_fresh_install_starts",), 2: ("test_reinstall_after_serving_no_change",),
    3: ("test_reinstall_recoverable_tail_no_change",), 4: ("test_audit_lock_exclusive",),
    5: ("test_reinstall_log_deleted_refuses",), 6: ("test_upgrade_mixed_versions_verify",),
    7: ("test_version_unsupported_refuses",), 8: ("test_no_genesis_refuses",),
    9: ("test_fresh_install_starts", "test_restart_tokens"), 10: ("test_torn_tail_truncated_once",),
    11: ("test_unchecked_record_adopted",), 12: ("test_rotation_crash_each_phase", "test_prune_crash_each_phase"),
    13: ("test_corrupt_start",), 14: ("test_init_crash_needs_after_loss",), 15: ("test_init_refuses_prior_state",),
    16: ("test_reinstall_log_deleted_refuses", "test_corrupt_start"), 17: ("test_checkpoint_deleted_refuses",),
    18: ("test_clock_skew_seq_order",), 19: ("test_clock_skew_seq_order",), 20: ("test_enospc_fail_closed",),
    21: ("test_enospc_fail_closed",), 22: ("test_enospc_fail_closed",), 23: ("test_init_failure_leaves_no_state",),
    24: ("test_after_loss_genesis",), 25: ("test_lifecycle_table_complete",), 26: ("test_audit_dir_invalid",),
}


class Lifecycle(BrokerAuditBase):
    def doc(self):
        here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        with open(os.path.join(here, "docs", "CONNECTOR-BROKER.md"), encoding="utf-8") as f:
            return f.read()

    def cells(self, line):
        return [c.strip() for c in re.split(r"(?<!\\)\|", line)[1:-1]]

    def rows_in(self, text):
        out = set()
        for a, b in re.findall(r"L(\d+)(?:–L(\d+))?", text):
            out |= set(range(int(a), int(b or a) + 1))
        return frozenset(out)

    def test_lifecycle_table_complete(self):
        text = self.doc()
        section = text[text.index("**Coverage matrix.**"):text.index("The table is the specification")]
        table = {}
        for line in section.splitlines():
            if line.startswith("| ") and not line.startswith("| Event"):
                c = self.cells(line)
                self.assertEqual(len(c), 6, line)
                table[c[0]] = tuple(self.rows_in(x) for x in c[1:])
        self.assertEqual(table, MATRIX)
        tests = set()
        for module in (exam, sys.modules[__name__]):
            for obj in vars(module).values():
                if isinstance(obj, type) and issubclass(obj, unittest.TestCase):
                    tests |= {n for n in dir(obj) if n.startswith("test_")}
        for event, cells in MATRIX.items():
            self.assertEqual(len(cells), len(STATES))
            for state, rows in zip(STATES, cells):
                self.assertTrue(rows and rows <= set(ROWS), (event, state))
        self.assertEqual(set(ROWS), set(range(1, 27)))
        for row, names in ROWS.items():
            for name in names:
                self.assertIn(name, tests, f"L{row}")
            line = next(x for x in text.splitlines() if x.startswith(f"| L{row} |"))
            self.assertEqual(set(re.findall(r"`(test_\w+)`", self.cells(line)[-1])), set(names), f"L{row}")
        for event, cells in MATRIX.items():
            for state, rows in zip(STATES, cells):
                if rows == {25}:
                    with self.subTest(event=event, state=state):
                        self.impossible(event, state)

    def impossible(self, event, state):
        """L25: the event has nothing to act on; the state is byte-identical and its own rows still apply."""
        self.fresh()
        self.build(state)
        before = self.tree()
        if event in ("Live log deleted", "Log truncated"):
            self.assertFalse(os.path.lexists(self.live))
        elif event == "Checkpoint deleted":
            self.assertFalse(os.path.lexists(self.cp_path))
        elif event == "Rotated segment deleted":
            self.assertEqual(self.segments() if os.path.isdir(self.audit_dir) else [], [])
        else:       # no daemon serves, so no actor can reach a rotation step, however late it is
            self.clock.advance(3 * DAY)

            def on(point, _when):
                if point.startswith(("rotate.", "prune.")):
                    raise Crash() if "Crash" in event else enospc()
            self.fs.on = on
            self.run_actor("verify")
            if state != "N":
                self.assertEqual(self.install(), "clean")
        self.assertEqual(self.tree(), before)
        if state == "N":
            self.assertEqual(self.run_actor("daemon"), "audit_not_initialized")
            self.assertEqual(self.tree(), before)
        else:
            self.assertIsNone(self.run_actor("daemon"))     # the start sequence itself never rotates
            self.fs.clear()
            self.ends_ok()


if __name__ == "__main__":
    unittest.main()
