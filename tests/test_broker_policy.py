"""Connector broker policy (#76 stage 2c, docs/CONNECTOR-BROKER.md 5.1-5.5): five classes on `connectors.decide`, exact-call
approvals consumed once, confirm-always servers, the outward band floor, taint. Real audit log; fake band source."""
import dataclasses
import json
import os
import stat
import threading
import unittest

from cortados_router.broker import audit, manifest as broker_manifest, policy, rules, tokens
from tests.broker_fixtures import ADMIN, RUNNER, TASK, TASK2, Stage2cBase, manifest
from tests.test_connector_broker_audit import eio

ALL = ("gmail", "slack", "drive", "tracker", "notes", "calendar")


class PolicyBase(Stage2cBase):
    floor = None

    def setUp(self):
        super().setUp()
        self.band = {"band": "R3", "degraded": False, "as_of": self.clock.wall()}
        self.book = rules.Rules(self.log, self.clock, manifest(), rules.validate_config(None))
        self.policy = self.make_policy(self.floor)
        self.toks = tokens.Tokens(self.log, self.clock, servers=frozenset(ALL), tailnet_enabled=False,
                                  broker_principal={"role": "broker", "uid": 0})
        self.n = 0

    def make_policy(self, floor):
        return policy.Policy(manifest(), self.log, self.clock, rules=self.book, band_floor=floor,
                             band_source=lambda task: dict(self.band) if self.band else None,
                             state_dir=self.state)

    def token(self, task=TASK, tier="owner-unattended"):
        if tier != "owner-unattended":       # bot and outcome-loop are never minted (4.1): the record as policy sees it
            return tokens.Token(token_id="f" * 64, task_id=task, tier=tier, servers=frozenset(ALL), listener="relay",
                                peer_ip=None)
        bearer = self.toks.mint(self.mint_request(task=task, servers=ALL), RUNNER)
        return self.toks.verify(bearer, "relay", "127.0.0.1")

    def call(self, tok, server, tool, args=None):
        self.n += 1
        return self.policy.decide_call(tok, server, tool, args if args is not None else {"n": 1}, "%032x" % self.n)

    def approve(self, decision, cls=None):
        return self.policy.approve(decision.ask_id, cls, ADMIN)


class Classes(PolicyBase):
    def test_reads_follow_decide(self):
        tok = self.token()
        for server, tool in (("gmail", "read_inbox"), ("slack", "read_channel"), ("drive", "list_files"),
                             ("calendar", "events")):
            with self.subTest(server):
                d = self.call(tok, server, tool)
                self.assertEqual((d.decision, d.reason), ("allowed", "manifest_read"))

    def test_bot_and_outcome_loop(self):
        bot = self.token(tier="bot")
        d = self.call(bot, "gmail", "read_inbox")
        self.assertEqual((d.decision, d.reason), ("denied", "bot_no_connectors"))
        loop = self.token(tier="outcome-loop")
        d = self.call(loop, "notes", "publish")
        self.assertEqual(d.decision, "denied")

    def test_plain_server_five_classes(self):
        tok = self.token()
        self.assertEqual(self.call(tok, "calendar", "add").decision, "allowed")
        self.assertEqual(self.call(tok, "notes", "update").decision, "allowed")
        d = self.call(tok, "notes", "publish")
        self.assertEqual((d.decision, d.confirm_always), ("ask", False))

    def test_unknown_outward(self):
        tok = self.token()
        for server in ("calendar", "gmail"):
            d = self.call(tok, server, "mystery_tool")
            self.assertEqual((d.decision, d.cls, d.unknown_tool), ("ask", "unknown", True))
            req = self.events_of("approval_requested", approval_id=d.ask_id)
            self.assertEqual(req[0]["reason"], "unknown_tool")
        d = self.call(self.token(task=TASK2, tier="bot"), "calendar", "mystery_tool")
        self.assertEqual(d.decision, "denied")

    def test_out_of_scope(self):
        bearer = self.toks.mint(self.mint_request(task=TASK2, servers=("calendar",)), RUNNER)
        tok = self.toks.verify(bearer, "relay", "127.0.0.1")
        d = self.call(tok, "gmail", "read_inbox")
        self.assertEqual((d.decision, d.reason), ("denied", "server_out_of_scope"))
        rec = self.events_of("call_decision")[-1]
        self.assertEqual((rec["decision"], rec["reason"]), ("denied", "server_out_of_scope"))

    def test_every_decision_is_audited_before_it_returns(self):
        tok = self.token()
        for server, tool, decision in (("gmail", "read_inbox", "allowed"), ("gmail", "draft", "ask"),
                                       ("gmail", "nope", "ask")):
            d = self.call(tok, server, tool)
            rec = self.events_of("call_decision")[-1]
            self.assertEqual((rec["decision"], rec["server"], rec["tool"], rec["call_id"], rec["task_id"]),
                             (decision, server, tool, d.call_id, TASK))
            self.assertEqual(rec["call_hash"], d.call_hash)


class ConfirmAlways(PolicyBase):
    def test_confirmation_rule(self):
        for kind in ("email", "slack", "google-drive"):
            value = manifest()
            entry = next(s for s in value["servers"] if s["kind"] == kind)
            del entry["confirm"]
            with self.subTest(kind), self.assertRaises(broker_manifest.ManifestError) as caught:
                policy.Policy(value, self.log, self.clock, rules=self.book, state_dir=self.state)
            self.assertEqual(str(caught.exception), "confirm_required:" + entry["name"])
        tok = self.token()
        for server, tool in (("gmail", "draft"), ("slack", "edit_message"), ("drive", "upload"),
                             ("tracker", "update"), ("slack", "react")):
            with self.subTest(server=server, tool=tool):
                d = self.call(tok, server, tool)
                self.assertEqual((d.decision, d.reason, d.confirm_always), ("ask", "confirm_always", True))
                ask = [a for a in self.policy.pending()["asks"] if a["ask_id"] == d.ask_id][0]
                self.assertIs(ask["confirm_always"], True)
        for tool in ("send", "delete", "buy", "unknown_thing"):
            self.assertEqual(self.call(tok, "gmail", tool).decision, "ask")

    def test_approved_write_runs_once(self):
        tok = self.token()
        d = self.call(tok, "gmail", "draft", {"to": "a@example.invalid"})
        self.approve(d)
        again = self.call(tok, "gmail", "draft", {"to": "a@example.invalid"})
        self.assertEqual((again.decision, again.approval_id), ("allowed", d.ask_id))
        rec = self.events_of("call_decision", call_id=again.call_id)[0]
        self.assertEqual((rec["approval_id"], rec["approving_principal"]), (d.ask_id, "cortadosadmin"))
        consumed = self.events_of("approval_consumed", approval_id=d.ask_id)
        self.assertEqual(len(consumed), 1)
        self.assertLess(consumed[0]["seq"], rec["seq"])
        third = self.call(tok, "gmail", "draft", {"to": "a@example.invalid"})
        self.assertEqual(third.decision, "ask")
        self.assertNotEqual(third.ask_id, d.ask_id)

    def test_deny_stays_deny(self):
        loop = self.token(tier="outcome-loop")
        self.assertEqual(self.call(loop, "gmail", "send").decision, "denied")


class Approvals(PolicyBase):
    def test_skipped_approval_never_allows(self):
        tok = self.token()
        first = self.call(tok, "gmail", "send", {"to": "x"})
        second = self.call(tok, "gmail", "send", {"to": "x"})
        self.assertEqual((first.decision, second.decision), ("ask", "ask"))
        self.assertEqual(first.ask_id, second.ask_id)      # one pending ask per exact call
        self.assertEqual(len(self.events_of("approval_requested")), 1)
        other = self.call(tok, "gmail", "send", {"to": "y"})
        self.approve(other)                               # approving another call authorizes nothing here
        self.assertEqual(self.call(tok, "gmail", "send", {"to": "x"}).decision, "ask")

    def test_changed_arguments_after_approval(self):
        self.policy = self.make_policy("R0")
        tok, tok2 = self.token(), self.token(task=TASK2)
        d = self.call(tok, "gmail", "send", {"to": "a@example.invalid", "body": "hi"})
        self.approve(d)
        for t, server, tool, args in ((tok, "gmail", "send", {"to": "evil@example.invalid", "body": "hi"}),
                                      (tok, "gmail", "send", {"to": "a@example.invalid", "body": "hi", "bcc": "x"}),
                                      (tok, "gmail", "draft", {"to": "a@example.invalid", "body": "hi"}),
                                      (tok, "slack", "send", {"to": "a@example.invalid", "body": "hi"}),
                                      (tok2, "gmail", "send", {"to": "a@example.invalid", "body": "hi"})):
            with self.subTest(task=t.task_id, server=server, tool=tool, args=args):
                self.assertNotEqual(self.call(t, server, tool, args).decision, "allowed")
        ok = self.call(tok, "gmail", "send", {"body": "hi", "to": "a@example.invalid"})   # key order is irrelevant
        self.assertEqual(ok.decision, "allowed")

    def test_class_must_be_typed_back(self):
        self.policy = self.make_policy("R0")
        tok = self.token()
        for tool, risk in (("delete", "destructive"), ("buy", "spend")):
            d = self.call(tok, "gmail", tool, {"item": 1})
            for wrong in (None, "outward", "spend" if risk == "destructive" else "destructive"):
                with self.subTest(tool=tool, cls=wrong), self.assertRaises(policy.PolicyError) as caught:
                    self.approve(d, wrong)
                self.assertEqual(caught.exception.reason, "approval_class_mismatch")
            self.assertEqual(self.call(tok, "gmail", tool, {"item": 1}).decision, "ask")
            self.approve(d, risk)
            self.assertEqual(self.call(tok, "gmail", tool, {"item": 1}).decision, "allowed")
        d = self.call(tok, "gmail", "send", {"to": 1})
        with self.assertRaises(policy.PolicyError):
            self.approve(d, "destructive")

    def test_concurrent_consumers_one_dispatch(self):
        self.policy = self.make_policy("R0")
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.approve(d)
        results, gate = [], threading.Barrier(8)

        def go(i):
            gate.wait()
            results.append(self.policy.decide_call(tok, "gmail", "send", {"to": "a"}, "%032x" % (500 + i)).decision)
        threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(results.count("allowed"), 1)
        self.assertEqual(len(self.events_of("approval_consumed")), 1)

    def test_unknown_or_expired_ask(self):
        tok = self.token()
        with self.assertRaises(policy.PolicyError) as caught:
            self.policy.approve("0" * 32, None, ADMIN)
        self.assertEqual(caught.exception.reason, "ask_not_found")
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.clock.advance(15 * 60 + 1)
        with self.assertRaises(policy.PolicyError):
            self.approve(d)
        self.assertEqual(self.events_of("approval_expired", approval_id=d.ask_id)[0]["reason"], "expiry")

    def test_grant_expires(self):
        self.policy = self.make_policy("R0")
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.approve(d)
        self.clock.advance(15 * 60 + 1)
        self.assertEqual(self.call(tok, "gmail", "send", {"to": "a"}).decision, "ask")
        self.assertEqual(self.events_of("approval_expired", approval_id=d.ask_id)[0]["reason"], "expiry")

    def test_deny(self):
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.policy.deny(d.ask_id, ADMIN)
        rec = self.events_of("approval_denied", approval_id=d.ask_id)[0]
        self.assertEqual((rec["reason"], rec["approving_principal"]), ("owner", "cortadosadmin"))
        again = self.call(tok, "gmail", "send", {"to": "a"})
        self.assertEqual(again.decision, "ask")
        self.assertNotEqual(again.ask_id, d.ask_id)

    def test_too_many_pending(self):
        tok = self.token()
        for i in range(20):
            self.assertEqual(self.call(tok, "gmail", "send", {"to": i}).decision, "ask")
        d = self.call(tok, "gmail", "send", {"to": 99})
        self.assertEqual((d.decision, d.reason), ("denied", "too_many_pending"))
        self.assertEqual(self.call(self.token(task=TASK2), "gmail", "send", {"to": 99}).decision, "ask")

    def test_grant_belongs_to_the_token_that_asked(self):
        """6.1: the exact task, hash, class AND token are rechecked when a grant is consumed."""
        tok = self.token()
        d = self.call(tok, "gmail", "draft", {"to": "a"})
        other = dataclasses.replace(tok, token_id="e" * 64)
        self.assertNotEqual(self.call(other, "gmail", "draft", {"to": "a"}).ask_id, d.ask_id)
        self.approve(d)
        got = self.call(other, "gmail", "draft", {"to": "a"})
        self.assertEqual((got.decision, got.reason), ("denied", "approval_mismatch"))
        self.assertEqual(self.events_of("approval_consumed"), [])
        self.assertEqual(self.call(tok, "gmail", "draft", {"to": "a"}).decision, "allowed")

    def test_an_ended_task_decides_nothing(self):
        """F5: a call verified just before the revocation gets no decision, ask or rule after it."""
        tok = self.token()
        self.policy.end_task(TASK, "task_end")
        for server, tool in (("gmail", "read_inbox"), ("gmail", "draft")):
            d = self.call(tok, server, tool)
            self.assertEqual((d.decision, d.reason), ("denied", "token_revoked"))
        self.assertEqual(self.policy.pending()["asks"], [])

    def test_an_ask_too_large_to_show_is_refused(self):
        """F3: the owner decides on the whole call or not at all; nothing is cut."""
        tok = self.token()
        for tool, args in (("draft", {"to": "a", "body": "x" * 600000}), ("n" * 600000, {"to": "a"}),
                           ("draft", {"to": "a", "body": "\u00e9" * 20000})):
            d = self.call(tok, "gmail", tool, args)
            self.assertEqual((d.decision, d.reason, d.ask_id), ("denied", "ask_too_large", None))
        self.assertEqual(self.events_of("approval_requested"), [])
        self.assertEqual(os.listdir(os.path.join(self.state, "asks")), [])

    def test_pending_is_paged_and_whole(self):
        """F3: every ask is reachable, each with its full arguments, and no page outgrows the socket."""
        tok, want, seen, after = self.token(), [], [], 0
        for i in range(20):
            args = {"to": str(i), "body": "x" * 60000}
            want.append((self.call(tok, "gmail", "draft", args).ask_id, args))
        for _ in range(20):
            page = self.policy.pending(after)
            self.assertLess(len(json.dumps(page)), 1024 * 1024)
            seen += [(a["ask_id"], a["args"]) for a in page["asks"]]
            after = page["next"]
            if after is None:
                break
        self.assertEqual(seen, want)

    def test_task_end_expires_asks_and_grants(self):
        tok = self.token()
        a = self.call(tok, "gmail", "send", {"to": 1})
        b = self.call(tok, "gmail", "send", {"to": 2})
        self.approve(b)
        self.policy.end_task(TASK, "task_end")
        reasons = {r["approval_id"]: r["reason"] for r in self.events_of("approval_expired")}
        self.assertEqual(reasons, {a.ask_id: "task_end", b.ask_id: "task_end"})
        self.assertEqual(self.policy.pending()["asks"], [])

    def test_ask_files_private_and_audit_carries_no_arguments(self):
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "CANARY-ARG-1234@example.invalid"})
        path = os.path.join(self.state, "asks", d.ask_id)
        st = os.lstat(path)
        self.assertEqual(stat.S_IMODE(st.st_mode), 0o600)
        with open(path) as f:
            self.assertEqual(json.load(f)["args"], {"to": "CANARY-ARG-1234@example.invalid"})
        self.assertNotIn("CANARY-ARG", self.audit_text())
        self.approve(d)
        self.assertFalse(os.path.exists(path))
        self.assertEqual(self.policy.pending()["asks"], [])

    def test_audit_failure_at_grant_grants_nothing(self):
        self.policy = self.make_policy("R0")
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.fs.fail_point("append.fsync", eio())
        with self.assertRaises(audit.AuditError):
            self.approve(d)
        self.fs.clear()
        with self.assertRaises(audit.AuditError):     # the log is closed for good: the daemon exits
            self.call(tok, "gmail", "send", {"to": "a"})
        self.assertEqual(self.policy.grant_count(), 0)

    def test_audit_failure_at_consume_loses_the_grant(self):
        self.policy = self.make_policy("R0")
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        self.approve(d)
        self.fs.fail_point("append.fsync", eio())
        with self.assertRaises(audit.AuditError):
            self.call(tok, "gmail", "send", {"to": "a"})
        self.assertEqual(self.policy.grant_count(), 0)
        self.assertEqual(self.events_of("call_decision", decision="allowed"), [])

    def test_wait_for_grant(self):
        tok = self.token()
        d = self.call(tok, "gmail", "draft", {"to": "a"})
        self.assertFalse(self.policy.wait_for_grant(d.ask_id, 0.01))
        threading.Timer(0.05, self.approve, args=(d,)).start()
        self.assertTrue(self.policy.wait_for_grant(d.ask_id, 5))


class BandFloor(PolicyBase):
    def test_floor_unset_denies_after_approval(self):
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "a"})
        result = self.approve(d)
        self.assertEqual(result.get("warning"), "band_floor_unset")
        again = self.call(tok, "gmail", "send", {"to": "a"})
        self.assertEqual((again.decision, again.reason), ("denied", "band_floor_unset"))
        self.assertEqual(self.policy.grant_count(), 1)      # a failed check consumes nothing
        self.assertEqual(self.events_of("approval_consumed"), [])

    def test_floor_values(self):
        self.policy = self.make_policy("R2")
        tok = self.token()
        cases = (({"band": "R3", "degraded": False, "as_of": self.clock.wall()}, "allowed", "approval_matched"),
                 ({"band": "R2", "degraded": False, "as_of": self.clock.wall()}, "allowed", "approval_matched"),
                 ({"band": "R1", "degraded": False, "as_of": self.clock.wall()}, "denied", "band_below_floor:R1"),
                 ({"band": "R3", "degraded": True, "as_of": self.clock.wall()}, "denied", "band_unknown"),
                 ({"band": "R3", "degraded": False, "as_of": self.clock.wall() - 31 * 60}, "denied", "band_unknown"),
                 ({"band": "R9", "degraded": False, "as_of": self.clock.wall()}, "denied", "band_unknown"),
                 (None, "denied", "band_unknown"))
        for i, (band, decision, reason) in enumerate(cases):
            with self.subTest(band=band):
                self.band = band
                d = self.call(tok, "gmail", "send", {"to": i})
                self.approve(d)
                got = self.call(tok, "gmail", "send", {"to": i})
                self.assertEqual((got.decision, got.reason), (decision, reason))

    def test_floor_config(self):
        for bad in ("R4", "r1", 1, ""):
            with self.subTest(bad), self.assertRaises(policy.PolicyError) as caught:
                self.make_policy(bad)
            self.assertEqual(caught.exception.reason, "config_invalid:outward_band_floor")

    def test_writes_ignore_the_floor(self):
        tok = self.token()
        d = self.call(tok, "gmail", "draft", {"to": "a"})
        self.approve(d)
        self.assertEqual(self.call(tok, "gmail", "draft", {"to": "a"}).decision, "allowed")

    def test_shadow_line_per_outward_ask(self):
        tok = self.token()
        d = self.call(tok, "gmail", "send", {"to": "CANARY-SHADOW"})
        self.call(tok, "gmail", "draft", {"to": "b"})
        with open(os.path.join(self.state, "band-shadow.jsonl")) as f:
            lines = [json.loads(x) for x in f]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0], {"ask_id": d.ask_id, "task_id": TASK, "class": "outward", "band": "R3",
                                    "degraded": False, "would_pass": {"R0": True, "R1": True, "R2": True, "R3": True}})


class Taint(PolicyBase):
    def test_taint_after_external_result(self):
        tok = self.token()
        self.policy.note_result(TASK, "notes")         # content: owner
        self.assertEqual(self.call(tok, "calendar", "mystery").reason, "ask_outward")
        self.policy.note_result(TASK, "gmail")         # content absent: external (5.3)
        d = self.call(tok, "calendar", "mystery2")
        self.assertEqual(d.reason, "ask_tainted")
        ask = [a for a in self.policy.pending()["asks"] if a["ask_id"] == d.ask_id][0]
        self.assertIs(ask["tainted"], True)
        self.assertTrue(self.policy.tainted(TASK))
        self.assertFalse(self.policy.tainted(TASK2))


if __name__ == "__main__":
    unittest.main()
