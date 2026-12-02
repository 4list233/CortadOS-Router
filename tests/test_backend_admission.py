"""#103: backend process lifetime admission, with no real vendor process."""
import threading
import unittest
from types import SimpleNamespace
from unittest import mock
from cortados_router.provider import backend_admission as admission


class BackendAdmissionTests(unittest.TestCase):
    def test_a_waiter_cannot_start_until_a_process_closes(self):
        gate = admission.Admission(1, queue_limit=2, wait_s=2)
        a = gate.start(lambda: SimpleNamespace(close=mock.Mock()))
        queued = threading.Event()
        done = threading.Event()
        result = []
        def factory():
            queued.set()
            return SimpleNamespace(close=mock.Mock())
        def waiter():
            result.append(gate.start(factory))
            done.set()
        thread = threading.Thread(target=waiter)
        thread.start()
        self.assertFalse(queued.wait(.05))
        self.assertEqual(gate.snapshot()["active"], 1)
        a.close()
        self.assertTrue(done.wait(2))
        thread.join(2)
        self.assertTrue(queued.is_set())
        a.close()  # double close must not release the next process slot
        self.assertEqual(gate.snapshot()["active"], 1)
        result[0].close()
        self.assertEqual(gate.snapshot()["active"], 0)

    def test_failed_spawn_returns_slot_and_queue_timeout_does_not_spawn(self):
        gate = admission.Admission(1, queue_limit=1, wait_s=0)
        with self.assertRaises(ValueError):
            gate.start(mock.Mock(side_effect=ValueError("fake")))
        self.assertEqual(gate.snapshot()["active"], 0)
        a = gate.start(lambda: SimpleNamespace(close=mock.Mock()))
        factory = mock.Mock()
        with self.assertRaises(admission.Busy):
            gate.start(factory)
        factory.assert_not_called()
        self.assertEqual(gate.snapshot()["queued"], 0)
        a.close()

    def test_failed_close_retains_reservation_until_confirmed_closed(self):
        gate = admission.Admission(1, queue_limit=1, wait_s=0)
        close = mock.Mock(side_effect=[ValueError("not confirmed"), None])
        a = gate.start(lambda: SimpleNamespace(close=close))
        with self.assertRaises(ValueError):
            a.close()
        self.assertEqual(gate.snapshot()["active"], 1)
        a.close()
        self.assertEqual(gate.snapshot()["active"], 0)

    def test_registry_admits_before_start_and_returns_failed_opening_reservation(self):
        from tests import test_provider
        fixture = test_provider.RebuildRegistryTests()
        fixture.setUp()
        fixture.reg.backend_admission = admission.Admission(1, queue_limit=1, wait_s=0)
        old = fixture.reg.new(fixture.turn([]), keep=True,
            route={"provider": "claude-cli#b", "model": "fake"},
            scope=fixture.SCOPE, wire_path=fixture.WIRE, client=fixture.CLIENT)
        with self.assertRaises(test_provider.server.UnservedProvider):
            fixture.opened(["b"])
        self.assertEqual(fixture.reg._opening, 0)
        old.close()
        new = fixture.opened(["b"])
        self.assertEqual(fixture.reg.backend_admission.snapshot()["active"], 1)
        new.close()

    def test_disabled_gate_changes_no_close_contract(self):
        gate = admission.Admission(None, queue_limit=1, wait_s=0)
        session = SimpleNamespace(close=mock.Mock())
        close = session.close
        self.assertIs(gate.start(lambda: session), session)
        self.assertIs(session.close, close)
        self.assertFalse(gate.snapshot()["enabled"])
