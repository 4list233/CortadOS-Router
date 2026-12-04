"""The clients.json contract for the run:ended scope (docs/RUN-ENDED.md): exact, narrow, fail closed."""
import json
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("CORTADOS_HOME", tempfile.mkdtemp())
from cortados_router.provider import clients, server

ENDED = "/v1/cortados/runs/ended"
SHA = "a" * 64


def doc(**entry):
    return json.dumps({"version": 1, "clients": [{"name": "studio", "token_sha256": SHA, **entry}]})


class RunEndedScopeTests(unittest.TestCase):
    def test_the_scope_opens_one_method_and_path(self):
        self.assertEqual(clients.SCOPES["run:ended"], frozenset({("POST", ENDED)}))
        self.assertEqual((clients.RUN_ENDED_PATH, server.RUN_ENDED_PATH), (ENDED, ENDED))
        c = clients.Client("x", frozenset({"run:ended"}))
        self.assertTrue(c.allows("POST", ENDED))
        for m, p in (("GET", ENDED), ("POST", ENDED + "/"), ("POST", ENDED + "/x"), ("POST", "/v1/messages"),
                     ("GET", "/v1/cortados/runs/t20261202000000-aaaaaaaa"), ("POST", clients.LIVE_HEARTBEAT_PATH)):
            self.assertFalse(c.allows(m, p), (m, p))

    def test_no_other_scope_opens_it(self):
        for name in clients.SCOPES:
            if name != "run:ended":
                self.assertFalse(clients.Client("x", frozenset({name})).allows("POST", ENDED), name)

    def test_it_joins_a_heartbeat_client_and_keeps_its_host_binding(self):
        (_, c), = clients.parse(doc(scopes=["live:heartbeat", "run:ended"]))
        self.assertEqual(c.host, "studio")
        self.assertTrue(c.allows("POST", ENDED) and c.allows("POST", clients.LIVE_HEARTBEAT_PATH))

    def test_alone_it_is_bound_to_a_host_too(self):
        """Owner decision 2026-12-03: it ends only its own host's runs."""
        (_, c), = clients.parse(doc(scopes=["run:ended"], host="air"))
        self.assertEqual(c.host, "air")
        (_, c), = clients.parse(doc(scopes=["run:ended"]))
        self.assertEqual(c.host, "studio")                  # its name, as for a heartbeat client
        for bad in (dict(name="9_x", scopes=["run:ended"]), dict(scopes=["run:ended"], host="Not A Host"),
                    dict(scopes=["office:read"], host="studio")):
            with self.assertRaises(clients.ClientsError):
                clients.parse(doc(**bad))

    def test_a_misspelled_scope_still_loads_no_client(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "clients.json"
            token = "run-ended-token-0000001"
            p.write_text(json.dumps({"version": 1, "clients": [
                {"name": "a", "token_sha256": clients.token_digest(token), "scopes": ["run:ended"]},
                {"name": "b", "token_sha256": SHA, "scopes": ["run:end"]}]}))
            with self.assertLogs("cortados_router.provider.clients", "ERROR"):
                self.assertIsNone(clients.ClientTokens(path=p).match(token))


if __name__ == "__main__":
    unittest.main()
