"""Connector broker task tokens (#76 stage 2c, docs/CONNECTOR-BROKER.md 4.2, 6.1, 6.2): mint, constant-time verify,
expiry, revocation, listener binding. A real audit log on throwaway state; nothing else is touched."""
import hashlib
import hmac
import re
import threading
import unittest
from unittest import mock

from cortados_router.broker import audit, tokens
from tests.broker_fixtures import (PEER_IP, RUNNER, TASK, TASK2, Stage2cBase)
from tests.test_connector_broker_audit import eio, enospc

SERVERS = frozenset({"gmail", "slack", "notes"})


class TokenBase(Stage2cBase):
    def setUp(self):
        super().setUp()
        self.revoked_tasks = []
        self.tokens = self.make(self.log)

    def make(self, log, tailnet=True):
        return tokens.Tokens(log, self.clock, servers=SERVERS, tailnet_enabled=tailnet,
                             broker_principal={"role": "broker", "uid": 0},
                             on_revoke=lambda task, reason: self.revoked_tasks.append((task, reason)))

    def mint(self, **kw):
        return self.tokens.mint(self.mint_request(**kw), RUNNER)

    def refused(self, reason, fn, *a, **kw):
        with self.assertRaises(tokens.TokenError) as caught:
            fn(*a, **kw)
        self.assertEqual(caught.exception.reason, reason)
        return caught.exception


class Mint(TokenBase):
    def test_shape_and_digest_only(self):
        bearer = self.mint()
        self.assertRegex(bearer, r"\Acbt_[A-Za-z0-9_-]{43}\Z")
        minted = self.events_of("token_minted")
        self.assertEqual(len(minted), 1)
        self.assertEqual(minted[0]["token_id"], hashlib.sha256(bearer.encode()).hexdigest())
        self.assertEqual((minted[0]["task_id"], minted[0]["tier"], minted[0]["scope"], minted[0]["listener"]),
                         (TASK, "owner-unattended", ["gmail"], "relay"))
        self.assertIsNone(minted[0]["peer_ip"])
        self.assertNotIn(bearer, self.audit_text())
        self.assertNotIn(bearer[4:], self.audit_text())
        self.assertNotEqual(self.mint(task=TASK2), bearer)

    def test_minted_record_precedes_delivery(self):
        """6.1: no token delivery precedes its durable, checkpointed event."""
        self.fs.fail_point("append.fsync", eio())
        with self.assertRaises(audit.AuditError):
            self.mint()
        self.assertEqual(self.tokens.live_count(), 0)
        self.assertEqual(self.fatal, ["audit_write_failed:append"])

    def test_disk_full_refuses_the_mint(self):
        self.fs.fail_point("append.write", enospc())
        with self.assertRaises(audit.AuditError) as caught:
            self.mint()
        self.assertEqual(caught.exception.reason, "audit_disk_full:append")
        self.assertEqual(self.tokens.live_count(), 0)

    def test_refusals(self):
        self.refused("bot_no_connectors", self.mint, tier="bot")
        self.refused("bot_no_connectors", self.mint, origin="grokbot")
        self.refused("request_invalid", self.mint, tier="outcome-loop")
        self.refused("request_invalid", self.mint, tier="owner-interactive")
        self.refused("request_invalid", self.mint, tier="root")
        self.refused("unknown_server:github", self.mint, servers=("gmail", "github"))
        self.refused("request_invalid", self.mint, servers=())
        self.refused("request_invalid", self.mint, task="../../etc")
        self.refused("request_invalid", self.mint, life=-1)
        self.refused("request_invalid", self.mint, life=6 * 3600 + 901)
        self.refused("peer_ip_invalid", self.mint, listener="tailnet")
        self.refused("peer_ip_invalid", self.mint, listener="tailnet", peer_ip="192.168.1.5")
        self.refused("peer_ip_invalid", self.mint, listener="relay", peer_ip=PEER_IP)
        no_tailnet = self.make(self.log, tailnet=False)
        self.refused("tailnet_disabled", no_tailnet.mint, self.mint_request(listener="tailnet", peer_ip=PEER_IP), RUNNER)
        self.assertEqual(self.events_of("token_minted"), [])

    def test_one_live_token_per_task(self):
        self.mint()
        self.refused("request_invalid", self.mint)

    def test_an_ended_task_never_gets_another_token(self):
        """F8: its upstreams are fenced and its taint is gone, so a second token is refused, not silently useless."""
        self.mint()
        self.tokens.revoke(TASK, "task_end", RUNNER)
        self.refused("task_revoked", self.mint)
        self.mint(task=TASK2, life=60)
        self.clock.advance(61)
        self.refused("task_revoked", self.mint, task=TASK2)         # past its life, not yet swept
        self.tokens.expire_due()
        self.refused("task_revoked", self.mint, task=TASK2)
        self.assertEqual(len(self.events_of("token_minted")), 2)

    def test_ended_ids_have_a_hard_bound(self):
        """Re-review 3: past it nothing is minted; no ended id is dropped early to make room."""
        with mock.patch.object(tokens, "MAX_ENDED", 1):
            self.mint()
            self.tokens.revoke(TASK, "task_end", RUNNER)
            self.refused("busy", self.mint, task=TASK2)
            self.refused("task_revoked", self.mint)

    def test_untrusted_clock_refuses(self):
        self.mint()
        self.clock.wall_t -= 3600      # wall rollback below the last audit time
        with self.assertRaises(audit.AuditError) as caught:
            self.mint(task=TASK2)
        self.assertEqual(caught.exception.reason, "clock_untrusted")
        self.assertEqual(self.tokens.live_count(), 1)

    def test_tailnet_mint_records_peer(self):
        self.mint(listener="tailnet", peer_ip=PEER_IP)
        rec = self.events_of("token_minted")[0]
        self.assertEqual((rec["listener"], rec["peer_ip"]), ("tailnet", PEER_IP))


class Verify(TokenBase):
    def test_valid(self):
        bearer = self.mint(servers=("gmail", "slack"))
        record = self.tokens.verify(bearer, "relay", "127.0.0.1")
        self.assertEqual((record.task_id, record.tier, record.servers), (TASK, "owner-unattended",
                                                                         frozenset({"gmail", "slack"})))

    def test_constant_time_compare(self):
        bearer = self.mint()
        with mock.patch.object(tokens.hmac, "compare_digest", wraps=hmac.compare_digest) as spy:
            self.tokens.verify(bearer, "relay", "127.0.0.1")
        self.assertTrue(spy.called)

    def test_forged_tokens(self):
        bearer = self.mint()
        digest = hashlib.sha256(bearer.encode()).hexdigest()
        flipped = bearer[:-1] + ("A" if bearer[-1] != "A" else "B")
        for forged in ("", "Bearer", "cbt_", "cbt_" + "A" * 43, flipped, bearer + "A", bearer[:-1], bearer.upper(),
                       digest, "cbt_" + digest[:43], " " + bearer, bearer + "\n", "ghp_" + bearer[4:], None, 7,
                       bearer.encode()):
            with self.subTest(forged=forged):
                self.refused("token_unknown", self.tokens.verify, forged, "relay", "127.0.0.1")
        self.assertEqual(self.tokens.verify(bearer, "relay", "127.0.0.1").task_id, TASK)

    def test_expired(self):
        bearer = self.mint(life=60)
        self.clock.advance(61)
        error = self.refused("token_expired", self.tokens.verify, bearer, "relay", "127.0.0.1")
        self.assertEqual(error.status, 401)
        events = [(r["event"], r["reason"]) for r in self.records() if r["event"].startswith("token_")]
        self.assertEqual(events[-2:], [("token_expired", "expiry"), ("token_revoked", "expiry")])
        self.assertEqual(self.revoked_tasks, [(TASK, "expiry")])
        self.refused("token_expired", self.tokens.verify, bearer, "relay", "127.0.0.1")
        self.assertEqual(len(self.events_of("token_revoked")), 1)

    def test_backward_wall_never_extends(self):
        bearer = self.mint(life=60)
        self.clock.mono_t += 61        # a minute passes; the wall clock is set back
        self.refused("token_expired", self.tokens.verify, bearer, "relay", "127.0.0.1")

    def test_forward_wall_jump_expires(self):
        bearer = self.mint(life=600)
        self.clock.wall_t += 601
        self.refused("token_expired", self.tokens.verify, bearer, "relay", "127.0.0.1")

    def test_revoked(self):
        bearer = self.mint()
        other = self.mint(task=TASK2)
        self.assertEqual(self.tokens.revoke(TASK, "task_end", RUNNER), 1)
        rec = self.events_of("token_revoked")[-1]
        self.assertEqual((rec["task_id"], rec["reason"], rec["principal"]), (TASK, "task_end", RUNNER))
        error = self.refused("token_revoked", self.tokens.verify, bearer, "relay", "127.0.0.1")
        self.assertEqual(error.status, 401)
        self.assertEqual(self.revoked_tasks, [(TASK, "task_end")])
        self.assertEqual(self.tokens.verify(other, "relay", "127.0.0.1").task_id, TASK2)
        self.assertEqual(self.tokens.revoke(TASK, "task_end", RUNNER), 0)      # idempotent, nothing written
        self.assertEqual(len(self.events_of("token_revoked")), 1)

    def test_revocation_is_not_acknowledged_before_its_record(self):
        bearer = self.mint()
        self.fs.fail_point("append.fsync", eio())
        with self.assertRaises(audit.AuditError):
            self.tokens.revoke(TASK, "cancel", RUNNER)
        # the token never comes back, although no record says so: the daemon exits and restart revokes it
        self.refused("token_revoked", self.tokens.verify, bearer, "relay", "127.0.0.1")

    def test_listener_binding(self):
        relay = self.mint()
        tail = self.mint(task=TASK2, listener="tailnet", peer_ip=PEER_IP)
        error = self.refused("listener_kind_mismatch", self.tokens.verify, relay, "tailnet", PEER_IP)
        self.assertEqual(error.status, 403)
        self.refused("listener_kind_mismatch", self.tokens.verify, tail, "relay", "127.0.0.1")
        self.refused("peer_ip_mismatch", self.tokens.verify, tail, "tailnet", "100.90.1.3")
        self.refused("peer_ip_mismatch", self.tokens.verify, tail, "tailnet", None)
        self.assertEqual(self.tokens.verify(tail, "tailnet", PEER_IP).task_id, TASK2)

    def test_restart_gives_broker_restarted(self):
        bearer = self.mint()
        self.kill(self.log)
        log = self.start()
        again = self.make(log)
        error = self.refused("broker_restarted", again.verify, bearer, "relay", "127.0.0.1")
        self.assertEqual(error.status, 401)

    def test_sweep_expires_without_a_call(self):
        self.mint(life=60)
        self.clock.advance(61)
        self.assertEqual(self.tokens.expire_due(), 1)
        self.assertEqual([r["reason"] for r in self.events_of("token_revoked")], ["expiry"])
        self.assertEqual(self.tokens.expire_due(), 0)

    def test_slow_cleanup_never_blocks_another_task(self):
        """F5: `on_revoke` closes upstreams, which can take minutes; no other task's verify or mint waits for it."""
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def slow(task, reason):
            started.set()
            release.wait(10)
        self.tokens = tokens.Tokens(self.log, self.clock, servers=SERVERS, tailnet_enabled=True,
                                    broker_principal={"role": "broker", "uid": 0}, on_revoke=slow)
        mine, other = self.mint(), self.mint(task=TASK2)
        revoking = threading.Thread(target=self.tokens.revoke, args=(TASK, "cancel", RUNNER), daemon=True)
        revoking.start()
        self.assertTrue(started.wait(5))
        got = []
        verifying = threading.Thread(target=lambda: got.append(self.tokens.verify(other, "relay", "127.0.0.1")),
                                     daemon=True)
        verifying.start()
        verifying.join(2)
        self.assertEqual([t.task_id for t in got], [TASK2])
        self.refused("token_revoked", self.tokens.verify, mine, "relay", "127.0.0.1")
        release.set()
        revoking.join(5)

    def test_dead_entries_are_bounded(self):
        """F9: an ended token's entry goes; it stays refused."""
        first = None
        for i in range(tokens.MAX_DEAD + 5):
            task = "t20261202174352-%08x" % i
            bearer = self.mint(task=task)
            first = first or bearer
            self.tokens.revoke(task, "task_end", RUNNER)
        self.assertLessEqual(len(self.tokens._by_id), tokens.MAX_DEAD)
        self.refused("token_revoked", self.tokens.verify, first, "relay", "127.0.0.1")

    def test_token_never_in_repr_or_errors(self):
        bearer = self.mint()
        record = self.tokens.verify(bearer, "relay", "127.0.0.1")
        self.assertNotIn(bearer, repr(record))
        self.assertNotIn(bearer[4:20], repr(self.tokens.__dict__))
        try:
            self.tokens.verify(bearer + "x", "relay", "127.0.0.1")
        except tokens.TokenError as exc:
            self.assertNotIn(bearer, str(exc))
        self.assertFalse(re.search(r"cbt_[A-Za-z0-9_-]{20}", self.audit_text()))


if __name__ == "__main__":
    unittest.main()
