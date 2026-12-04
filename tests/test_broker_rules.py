"""Narrow one-off rules (#76 stage 2c, docs/CONNECTOR-BROKER.md 5.6; OD-1 defaults): suggested after three identical
owner approvals, existing only after the owner accepts, bounded in uses, age, class, tier and taint."""
import unittest

from cortados_router.broker import policy, rules
from tests.broker_fixtures import ADMIN, TASK, TASK2, manifest
from tests.test_broker_policy import PolicyBase

CANARY = "C0CANARYCHANNEL"
SAME = "the same message"     # a confirm: always server: a rule covers the identical call only (F1)


class RuleBase(PolicyBase):
    floor = "R0"

    def approve_shape(self, tok, server, tool, args, cls=None):
        d = self.call(tok, server, tool, args)
        self.assertEqual(d.decision, "ask", (server, tool, args, d.reason))
        self.approve(d, cls)
        got = self.call(tok, server, tool, args)            # consume, so the next identical call asks again
        self.assertEqual(got.decision, "allowed")
        return d

    def suggest(self, tok, server="slack", tool="post_message", channel=CANARY, times=3):
        for _ in range(times):
            self.approve_shape(tok, server, tool, {"channel": channel, "text": SAME})
        return [s for s in self.policy.pending()["suggestions"] if s["server"] == server and s["tool"] == tool]

    def accepted(self, tok, **kw):
        suggestion = self.suggest(tok, **kw)[0]
        self.book.accept(suggestion["rule_id"], ADMIN)
        return suggestion["rule_id"]


class Boundaries(RuleBase):
    def test_suggested_on_the_third_approval_only(self):
        tok = self.token()
        self.assertEqual(self.suggest(tok, times=2), [])
        self.assertEqual(self.events_of("rule_suggested"), [])
        got = self.suggest(tok, times=1)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["target"], got[0]["approvals_seen"]), ({"channel": CANARY}, 3))
        self.assertEqual(len(self.events_of("rule_suggested", rule_id=got[0]["rule_id"])), 1)
        self.assertEqual(self.book.list(), [])                          # a suggestion grants nothing
        self.assertEqual(self.call(tok, "slack", "post_message", {"channel": CANARY, "text": SAME}).decision, "ask")

    def test_counts_across_tasks_within_a_boot(self):          # OD-1 default
        self.approve_shape(self.token(), "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.approve_shape(self.token(task=TASK2), "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.approve_shape(self.token(task="t20261202174352-39d6cd06"), "slack", "post_message",
                           {"channel": CANARY, "text": SAME})
        self.assertEqual(len(self.policy.pending()["suggestions"]), 1)

    def test_accepted_rule_allows_identical_shape(self):
        tok = self.token()
        rule_id = self.accepted(tok)
        rec = self.events_of("rule_accepted", rule_id=rule_id)[0]
        self.assertEqual((rec["approving_principal"], rec["principal"]), ("cortadosadmin", ADMIN))
        d = self.call(tok, "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.assertEqual((d.decision, d.reason, d.rule_id), ("allowed", "rule", rule_id))
        rec = self.events_of("call_decision", call_id=d.call_id)[0]
        self.assertEqual((rec["reason"], rec["rule_id"]), ("rule", rule_id))
        self.assertEqual(len(self.events_of("rule_used", rule_id=rule_id)), 1)
        self.assertEqual(self.book.list()[0]["uses_left"], 9)

    def test_no_match_outside_the_shape(self):
        tok = self.token()
        self.accepted(tok)
        loop = self.token(task=TASK2, tier="outcome-loop")
        bot = self.token(task=TASK2, tier="bot")
        cases = ((tok, "slack", "post_message", {"channel": "OTHER", "text": "x"}),
                 (tok, "slack", "edit_message", {"channel": CANARY, "text": "x"}),
                 (tok, "gmail", "send", {"channel": CANARY, "to": "x"}),
                 (tok, "slack", "post_message", {"text": "no channel"}),
                 (tok, "slack", "react", {"channel": CANARY}),
                 (tok, "slack", "unknown_tool", {"channel": CANARY}),
                 (bot, "slack", "post_message", {"channel": CANARY, "text": "x"}),
                 (loop, "slack", "post_message", {"channel": CANARY, "text": "x"}))
        for t, server, tool, args in cases:
            with self.subTest(tier=t.tier, server=server, tool=tool, args=args):
                d = self.call(t, server, tool, args)
                self.assertIn(d.decision, ("ask", "denied"))
                self.assertIsNone(d.rule_id)
        self.policy.note_result(TASK, "gmail")
        d = self.call(tok, "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.assertEqual((d.decision, d.rule_id), ("ask", None))
        self.assertEqual(len(self.events_of("rule_used")), 0)

    def test_ineligible_shapes_are_never_counted(self):
        tok = self.token()
        for _ in range(3):
            self.approve_shape(tok, "slack", "react", {"emoji": "x"})                 # no targets declared
            self.approve_shape(tok, "slack", "post_message", {"text": "no channel"})  # target missing
            self.approve_shape(tok, "gmail", "buy", {"item": "x"}, "spend")           # spend
            self.approve_shape(tok, "slack", "mystery", {"channel": CANARY})          # unknown tool
        self.assertEqual(self.policy.pending()["suggestions"], [])
        tainted = self.token(task=TASK2)
        self.policy.note_result(TASK2, "gmail")
        for i in range(3):
            self.approve_shape(tainted, "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.assertEqual(self.policy.pending()["suggestions"], [])

    def test_eleventh_use_asks(self):
        tok = self.token()
        rule_id = self.accepted(tok, server="slack", tool="edit_message")
        for i in range(10):
            d = self.call(tok, "slack", "edit_message", {"channel": CANARY, "text": SAME})
            self.assertEqual(d.reason, "rule")
        d = self.call(tok, "slack", "edit_message", {"channel": CANARY, "text": SAME})
        self.assertEqual(d.decision, "ask")
        self.assertEqual(len(self.events_of("rule_expired", rule_id=rule_id)), 1)
        self.assertEqual(self.book.list(), [])

    def test_expires_after_24h(self):
        tok = self.token()
        rule_id = self.accepted(tok, server="slack", tool="edit_message")
        self.clock.advance(86400 + 1)
        tok = self.token(task=TASK2)
        d = self.call(tok, "slack", "edit_message", {"channel": CANARY, "text": SAME})
        self.assertEqual(d.decision, "ask")
        self.assertEqual(len(self.events_of("rule_expired", rule_id=rule_id)), 1)

    def test_remove(self):
        tok = self.token()
        rule_id = self.accepted(tok, server="slack", tool="edit_message")
        self.book.remove(rule_id, ADMIN)
        self.assertEqual(len(self.events_of("rule_removed", rule_id=rule_id)), 1)
        self.assertEqual(self.call(tok, "slack", "edit_message", {"channel": CANARY, "text": SAME}).decision, "ask")
        with self.assertRaises(rules.RuleError) as caught:
            self.book.remove(rule_id, ADMIN)
        self.assertEqual(caught.exception.reason, "rule_not_found")
        with self.assertRaises(rules.RuleError):
            self.book.accept("0" * 32, ADMIN)

    def test_restart_forgets(self):
        tok = self.token()
        self.accepted(tok, server="slack", tool="edit_message")
        self.suggest(tok, server="drive", tool="upload", channel=None, times=0)
        fresh = rules.Rules(self.log, self.clock, manifest(), rules.validate_config(None))
        self.assertEqual((fresh.list(), fresh.suggestions()), ([], []))

    def test_outward_rule_with_floor_unset(self):
        tok = self.token()
        rule_id = self.accepted(tok)
        self.policy = policy.Policy(manifest(), self.log, self.clock, rules=self.book, band_floor=None,
                                    band_source=lambda t: dict(self.band), state_dir=self.state)
        d = self.call(tok, "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.assertEqual((d.decision, d.reason), ("denied", "band_floor_unset"))
        self.assertEqual(self.book.list()[0]["uses_left"], 10)
        self.assertEqual(self.events_of("rule_used", rule_id=rule_id), [])

    def test_config_bounds(self):
        self.assertEqual(rules.validate_config(None), rules.RulesConfig(3, 10, 86400))
        self.assertEqual(rules.validate_config({"suggest_after": 2, "max_uses": 100, "max_age_s": 7 * 86400}),
                         rules.RulesConfig(2, 100, 7 * 86400))
        for bad in ({"suggest_after": 1}, {"max_uses": 1000}, {"max_age_s": 7 * 86400 + 1}, {"max_uses": 0},
                    {"suggest_after": True}, {"other": 1}, [], {"max_age_s": 1.5}):
            with self.subTest(bad), self.assertRaises(rules.RuleError) as caught:
                rules.validate_config(bad)
            self.assertEqual(caught.exception.reason, "config_invalid:rules")

    def test_target_values_never_audited(self):
        tok = self.token()
        rule_id = self.accepted(tok, server="slack", tool="edit_message")
        self.assertEqual(self.call(tok, "slack", "edit_message", {"channel": CANARY, "text": SAME}).reason, "rule")
        self.book.remove(rule_id, ADMIN)
        self.assertNotIn(CANARY, self.audit_text())
        self.assertNotIn(TASK + CANARY, self.audit_text())


class ConfirmAlwaysExact(RuleBase):
    """F1: on a `confirm: always` server a rule covers the identical call, never just its declared targets."""

    def accept_after(self, tok, server, tool, args):
        for _ in range(3):
            self.approve_shape(tok, server, tool, args)
        found = [s for s in self.policy.pending()["suggestions"] if s["tool"] == tool]
        self.assertEqual(len(found), 1)
        self.book.accept(found[0]["rule_id"], ADMIN)
        return found[0]

    def test_any_changed_argument_asks(self):
        tok = self.token()
        args = {"to": "a@example.invalid", "body": "hi"}
        suggestion = self.accept_after(tok, "gmail", "send", args)
        self.assertEqual(self.call(tok, "gmail", "send", dict(args)).reason, "rule")
        for changed in (dict(args, cc="evil@example.invalid"), dict(args, body="other"), dict(args, attachments=["x"]),
                        {"to": "a@example.invalid"}):
            with self.subTest(changed):
                d = self.call(tok, "gmail", "send", changed)
                self.assertEqual((d.decision, d.rule_id), ("ask", None))
        self.assertEqual((suggestion["exact"], suggestion["args"]), (True, args))     # the owner saw what it covers

    def test_every_confirm_always_server(self):
        tok = self.token()
        for server, tool, args in (("slack", "edit_message", {"channel": "C"}), ("drive", "upload", {"folder_id": "F"}),
                                   ("tracker", "update", {"id": "7"})):
            with self.subTest(server):
                self.accept_after(tok, server, tool, args)
                self.assertEqual(self.call(tok, server, tool, args).reason, "rule")
                self.assertEqual(self.call(tok, server, tool, dict(args, extra=1)).decision, "ask")

    def test_different_calls_never_add_up(self):
        tok = self.token()
        for i in range(4):
            self.approve_shape(tok, "gmail", "send", {"to": "a@example.invalid", "body": str(i)})
        self.assertEqual(self.policy.pending()["suggestions"], [])

    def test_other_servers_keep_the_target_rule(self):
        tok = self.token()
        for i in range(3):
            self.approve_shape(tok, "notes", "publish", {"page": "P", "text": str(i)})
        suggestion = self.policy.pending()["suggestions"][0]
        self.assertIs(suggestion["exact"], False)
        self.book.accept(suggestion["rule_id"], ADMIN)
        self.assertEqual(self.call(tok, "notes", "publish", {"page": "P", "text": "new"}).reason, "rule")


class RemovedMidDecision(RuleBase):
    def test_refused_and_audited(self):
        """F6: the owner removes the rule between the match and its use."""
        tok = self.token()
        rule_id = self.accepted(tok)
        real = self.book.match

        def match(*a):
            rule = real(*a)
            self.book.remove(rule_id, ADMIN)
            return rule
        self.book.match = match
        d = self.call(tok, "slack", "post_message", {"channel": CANARY, "text": SAME})
        self.assertEqual((d.decision, d.reason, d.rule_id), ("denied", "rule_not_found", None))
        rec = self.events_of("call_decision", call_id=d.call_id)[0]
        self.assertEqual((rec["decision"], rec["reason"]), ("denied", "rule_not_found"))
        self.assertEqual(self.events_of("rule_used"), [])


if __name__ == "__main__":
    unittest.main()
