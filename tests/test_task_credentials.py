"""Per-task container credentials (#195, docs/CONTAINER-CREDENTIALS.md): the store in provider/clients.py and the
provider's gate. Fakes only: a throwaway CORTADOS_HOME, a Registry with no backend, the model call stubbed."""
import hashlib
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
import http.client
from unittest import mock

from cortados_router.provider import clients, server
from cortados_router.provider.server import ProviderServer, Registry

OWNER = "t-owner-token-task-credentials-0001"
TID = "t20261204085545-19d2f3b6"
OTHER = "t20261204085546-aaaaaaaa"


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.home, True)
        env = mock.patch.dict(os.environ, {"CORTADOS_HOME": self.home, "CORTADOS_SCARCITY_REFRESH": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.path = os.path.join(self.home, clients.TASK_CREDENTIALS_FILE)

    def store(self):
        return clients.TaskCredentials(path=self.path, owner_token=OWNER)


class StoreTests(StoreCase):
    def test_only_the_hash_is_stored_private_file(self):
        tok, exp = self.store().mint(TID, TID, "127.0.0.1:8432", 600)
        self.assertTrue(tok.startswith(clients.TASK_TOKEN_PREFIX))
        with open(self.path) as f:
            raw = f.read()
        self.assertNotIn(tok, raw)
        self.assertIn(hashlib.sha256(tok.encode()).hexdigest(), raw)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        doc = json.loads(raw)
        (e,) = doc["credentials"]
        self.assertEqual((e["task_id"], e["run_id"], e["listener"], e["scopes"]),
                         (TID, TID, "127.0.0.1:8432", [clients.TASK_SCOPE]))
        self.assertAlmostEqual(e["expires_at"], exp)

    def test_match_returns_a_bound_client(self):
        s = self.store()
        tok, _ = s.mint(TID, TID, "127.0.0.1:8432", 600)
        c = s.match(tok, "127.0.0.1:8432")
        self.assertEqual((c.task_id, c.run_id, c.listener), (TID, TID, "127.0.0.1:8432"))
        self.assertTrue(c.allows("POST", "/v1/messages"))
        self.assertTrue(c.allows("POST", "/v1/messages/count_tokens"))
        self.assertTrue(c.allows("POST", "/v1/cortados/boundary/check"))
        for m, p in (("POST", "/v1/responses"), ("POST", clients.TASK_CREDENTIALS_PATH),
                     ("POST", clients.TASK_CREDENTIALS_REVOKE_PATH), ("POST", clients.RUN_ENDED_PATH),
                     ("POST", clients.LIVE_HEARTBEAT_PATH), ("GET", clients.LIVE_PATH), ("GET", "/v1/models"),
                     ("POST", "/bridge/call"), ("GET", "/health")):
            self.assertFalse(c.allows(m, p), (m, p))

    def test_forged_expired_revoked_and_wrong_listener_match_nothing(self):
        s = self.store()
        tok, _ = s.mint(TID, TID, "127.0.0.1:8432", 600)
        self.assertIsNone(s.match(clients.TASK_TOKEN_PREFIX + "A" * 43, "127.0.0.1:8432"))     # forged
        self.assertIsNone(s.match(tok, "127.0.0.1:9999"))                                       # other listener
        self.assertIsNone(s.match(tok, "127.0.0.1:8432", now=time.time() + 601))                # expired
        self.assertTrue(s.revoke(TID))
        self.assertIsNone(s.match(tok, "127.0.0.1:8432"))                                       # revoked
        self.assertFalse(s.revoke(TID))

    def test_one_credential_per_task_a_second_mint_replaces_the_first(self):
        s = self.store()
        first, _ = s.mint(TID, TID, "l:1", 600)
        second, _ = s.mint(TID, TID, "l:1", 600)
        self.assertIsNone(s.match(first, "l:1"))
        self.assertIsNotNone(s.match(second, "l:1"))

    def test_revoke_run_and_restart_survival(self):
        s = self.store()
        a, _ = s.mint(TID, TID, "l:1", 600)
        b, _ = s.mint(OTHER, OTHER, "l:1", 600)
        self.assertEqual(s.run_ids(), {TID, OTHER})
        self.assertEqual(s.revoke_run(TID), 1)
        fresh = self.store()                                    # a provider restart reads the file again
        self.assertIsNone(fresh.match(a, "l:1"))
        self.assertIsNotNone(fresh.match(b, "l:1"))

    def test_bad_inputs_are_refused(self):
        s = self.store()
        for args in (("bad", TID, "l:1", 600), (TID, "bad id!", "l:1", 600), (TID, TID, "", 600),
                     (TID, TID, "l:1", 59), (TID, TID, "l:1", clients.TASK_CREDENTIAL_MAX_TTL_S + 1),
                     (TID, TID, "l:1", True), (TID, TID, "l:1", 60.5)):
            with self.subTest(args=args), self.assertRaises(clients.TaskCredentialError):
                s.mint(*args)

    def test_expired_entries_are_pruned_on_write(self):
        s = self.store()
        with mock.patch.object(clients.time, "time", return_value=1000.0):
            s.mint(TID, TID, "l:1", 60)
        s.mint(OTHER, OTHER, "l:1", 600)
        with open(self.path) as f:
            self.assertEqual([e["task_id"] for e in json.load(f)["credentials"]], [OTHER])

    def test_full_store_refuses(self):
        s = self.store()
        with mock.patch.object(clients, "MAX_TASK_CREDENTIALS", 2):
            s.mint("t20261204085545-00000001", "t20261204085545-00000001", "l:1", 600)
            s.mint("t20261204085545-00000002", "t20261204085545-00000002", "l:1", 600)
            with self.assertRaises(clients.TaskCredentialFull):
                s.mint("t20261204085545-00000003", "t20261204085545-00000003", "l:1", 600)

    def test_corrupt_store_fails_closed(self):
        s = self.store()
        tok, _ = s.mint(TID, TID, "l:1", 600)
        with open(self.path, "w") as f:
            f.write("{not json")
        self.assertIsNone(self.store().match(tok, "l:1"))
        with self.assertRaises(clients.TaskCredentialError):
            self.store().mint(OTHER, OTHER, "l:1", 600)

    def test_an_entry_holding_the_owner_token_refuses_the_store(self):
        doc = {"version": 1, "credentials": [{"task_id": TID, "run_id": TID, "listener": "l:1",
                                              "token_sha256": hashlib.sha256(OWNER.encode()).hexdigest(),
                                              "scopes": [clients.TASK_SCOPE], "created_at": time.time(),
                                              "expires_at": time.time() + 600}]}
        with open(self.path, "w") as f:
            json.dump(doc, f)
        self.assertIsNone(self.store().match(OWNER, "l:1"))

    def test_clients_json_cannot_grant_the_task_scope(self):
        raw = json.dumps({"version": 1, "clients": [{"name": "x", "token_sha256": "0" * 64,
                                                      "scopes": [clients.TASK_SCOPE]}]})
        with self.assertRaises(clients.ClientsError):
            clients.parse(raw)

    def test_non_task_prefix_never_consults_the_store(self):
        s = self.store()
        with mock.patch.object(s, "_refresh_locked", side_effect=AssertionError("store read")):
            self.assertIsNone(s.match("some-other-token-xxxxxxxx", "l:1"))


class GateBase(StoreCase):
    """A real ProviderServer on loopback with the model call stubbed."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(server.Handler, "_messages",
                              lambda h, body, w: h._json(200, {"ok": True, "served": "stub"}))
        p.start()
        self.addCleanup(p.stop)
        self.start()

    def start(self):
        self.reg = Registry(gateway_url="", token=OWNER, claude_bin=["true"])
        self.httpd = ProviderServer(("127.0.0.1", 0), self.reg)
        self.port = self.httpd.server_port
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.stop, self.httpd)

    @staticmethod
    def stop(httpd):
        httpd.shutdown()
        httpd.server_close()

    def req(self, method, path, body=None, token=None, run=None, port=None):
        c = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        h = {"content-type": "application/json"}
        if token:
            h["authorization"] = "Bearer " + token
        if run:
            h["x-cortados-run-id"] = run
        data = b"" if body is None else json.dumps(body).encode()
        h["content-length"] = str(len(data))
        try:
            c.request(method, path, body=data, headers=h)
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def mint(self, task=TID, run=TID, ttl=600, token=OWNER):
        return self.req("POST", clients.TASK_CREDENTIALS_PATH, {"task_id": task, "run_id": run, "ttl_s": ttl},
                        token=token)

    def minted(self, task=TID, run=TID, ttl=600):
        code, h, body = self.mint(task, run, ttl)
        self.assertEqual(code, 200, body)
        self.assertEqual(h.get("cache-control"), "no-store")
        return json.loads(body)["token"]

    MSG = {"model": "cortados", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}


class GateTests(GateBase):
    def test_owner_mints_and_the_credential_opens_the_model_endpoints(self):
        tok = self.minted()
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 200)
        self.assertEqual(self.req("POST", "/v1/messages/count_tokens", self.MSG, tok, TID)[0], 200)
        self.assertEqual(self.req("POST", "/v1/cortados/boundary/check", {"tool_use_id": "toolu_abc"}, tok, TID)[0],
                         200)

    def test_the_credential_opens_nothing_else(self):
        tok = self.minted()
        for m, p, b in (("POST", clients.TASK_CREDENTIALS_PATH, {"task_id": OTHER, "run_id": OTHER, "ttl_s": 600}),
                        ("POST", clients.TASK_CREDENTIALS_REVOKE_PATH, {"task_id": TID}),
                        ("POST", clients.RUN_ENDED_PATH, {"run_id": TID}),
                        ("POST", "/v1/responses", {"model": "cortados", "input": "hi"}),
                        ("POST", "/bridge/call", {}), ("GET", "/v1/models", None), ("GET", "/resources", None),
                        ("GET", clients.LIVE_PATH, None), ("GET", clients.OFFICE_PATH, None),
                        ("GET", "/v1/cortados/usage", None), ("GET", "/health", None), ("PUT", "/v1/messages", None)):
            with self.subTest(path=p, method=m):
                self.assertEqual(self.req(m, p, b, tok, TID)[0], 403)

    def test_wrong_or_missing_run_id_is_refused(self):
        tok = self.minted()
        self.minted(OTHER, OTHER)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, OTHER)[0], 403)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, None)[0], 403)
        self.assertEqual(self.req("POST", "/v1/cortados/boundary/check", {"tool_use_id": "toolu_abc"}, tok, None)[0],
                         403)

    def test_forged_expired_and_revoked_are_401(self):
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, clients.TASK_TOKEN_PREFIX + "Z" * 43, TID)[0], 401)
        tok = self.minted(ttl=60)
        with mock.patch.object(clients.time, "time", return_value=time.time() + 61):
            self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 401)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 200)
        code, _, body = self.req("POST", clients.TASK_CREDENTIALS_REVOKE_PATH, {"task_id": TID}, OWNER)
        self.assertEqual((code, json.loads(body)), (200, {"ok": True, "revoked": True}))
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 401)     # replay after revoke

    def test_run_ended_revokes_and_replay_is_refused(self):
        tok = self.minted()
        code, _, _ = self.req("POST", clients.RUN_ENDED_PATH, {"run_id": TID}, OWNER)
        self.assertEqual(code, 200)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 401)

    def test_the_reaper_revokes_credentials_of_runs_the_log_says_ended(self):
        tok = self.minted()
        self.reg.ended_runs = lambda: {TID}
        self.reg._release_ended()
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID)[0], 401)

    def test_mint_and_revoke_need_the_owner_token(self):
        tok = self.minted()
        self.assertEqual(self.mint(OTHER, OTHER, token=tok)[0], 403)
        self.assertEqual(self.mint(OTHER, OTHER, token=None)[0], 401)
        self.assertEqual(self.mint(OTHER, OTHER, token="not-the-owner-token-xx")[0], 401)
        self.assertEqual(self.req("POST", clients.TASK_CREDENTIALS_REVOKE_PATH, {"task_id": TID}, None)[0], 401)

    def test_mint_input_is_validated_not_clamped(self):
        for body in ({"task_id": TID, "run_id": TID, "ttl_s": 10}, {"task_id": TID, "run_id": TID},
                     {"task_id": "nope", "run_id": TID, "ttl_s": 600},
                     {"task_id": TID, "run_id": TID, "ttl_s": 600, "scopes": ["live:read"]},
                     {"task_id": TID, "run_id": TID, "ttl_s": clients.TASK_CREDENTIAL_MAX_TTL_S + 1}):
            with self.subTest(body=body):
                self.assertEqual(self.req("POST", clients.TASK_CREDENTIALS_PATH, body, OWNER)[0], 400)

    def test_another_listener_refuses_a_credential_minted_here(self):
        tok = self.minted()
        other = ProviderServer(("127.0.0.1", 0), Registry(gateway_url="", token=OWNER, claude_bin=["true"]))
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.addCleanup(self.stop, other)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, tok, TID, port=other.server_port)[0], 401)

    def test_provider_restart_keeps_live_and_revoked_states(self):
        live, gone = self.minted(), self.minted(OTHER, OTHER)
        self.req("POST", clients.TASK_CREDENTIALS_REVOKE_PATH, {"task_id": OTHER}, OWNER)
        port = self.port
        self.stop(self.httpd)
        self.reg = Registry(gateway_url="", token=OWNER, claude_bin=["true"])
        self.httpd = ProviderServer(("127.0.0.1", port), self.reg)          # the same listener after a restart
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.stop, self.httpd)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, live, TID)[0], 200)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, gone, OTHER)[0], 401)

    def test_the_owner_token_is_unchanged(self):
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, OWNER, TID)[0], 200)
        self.assertEqual(self.req("POST", "/v1/messages", self.MSG, OWNER, None)[0], 200)


class TaskPermissionTests(GateBase):
    """A task credential never carries the owner's routing controls (security review of ffb7e2c, finding 1): the model
    and the x-cortados-* headers of its requests are what the runner bound at mint time, whatever the task sends."""
    STEER = {"x-cortados-exclude-model": "claude-opus-5-5", "x-cortados-avoid-model": "gpt-6.1-sol",
             "x-cortados-local": "prefer", "x-cortados-workload": "batch", "x-cortados-band": "R4",
             "x-cortados-pick": "R4:*", "x-cortados-min-left-pct": "0", "x-cortados-sensitive-notice": "off",
             "x-cortados-origin": "grokbot", "x-cortados-session": "f" * 32, "x-cortados-via": "route_task",
             "x-cortados-reveal": "1", "x-cortados-boundary-hook": "1", "x-cortados-not-invented-yet": "1"}

    def setUp(self):
        super().setUp()
        self.seen = []

        def served(h, body, w):
            self.seen.append(({k.lower(): v for k, v in h.headers.items()}, body, h._client()))
            h._json(200, {"ok": True})
        p = mock.patch.object(server.Handler, "_messages", served)
        p.start()
        self.addCleanup(p.stop)

    def send(self, tok, body=None, run=TID, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        data = json.dumps({**self.MSG, **(body or {})}).encode()
        try:
            c.request("POST", "/v1/messages", body=data, headers={
                "authorization": "Bearer " + tok, "x-cortados-run-id": run, "content-type": "application/json",
                **{k.replace("_", "-"): v for k, v in headers.items()}})
            r = c.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, r.read()
        finally:
            c.close()

    def mint_with(self, **grants):
        code, _, body = self.req("POST", clients.TASK_CREDENTIALS_PATH,
                                 {"task_id": TID, "run_id": TID, "ttl_s": 600, **grants}, OWNER)
        self.assertEqual(code, 200, body)
        return json.loads(body)["token"]

    def steered(self):
        return {k: v for k, v in self.seen[-1][0].items()
                if k.startswith("x-cortados-") and k != "x-cortados-run-id"}

    def test_a_task_cannot_pin_a_model_or_lane(self):
        tok = self.minted()
        for model in ("api/claude-opus-5-5", " api/claude-opus-5-5", "api", "sub/opus", "sub", "sub/claude-opus-5-5",
                      "sub/cursor:x", "cortados@R4", "cortados@R4:*", "cortados@local", "cortados@local:qwen",
                      "CORTADOS@R4", "opus", "gpt-6.1-sol", "claude-opus-5-5/../api", "claude-x\n", "", None, 7, ["cortados"]):
            for tools in ([], [{"name": "Read", "input_schema": {}}]):
                with self.subTest(model=model, tools=bool(tools)):
                    code, h, _ = self.send(tok, {"model": model, "tools": tools})
                    self.assertEqual((code, h.get("x-should-retry")), (403, "false"))
        self.assertEqual(self.seen, [])                         # refused before any dispatch

    def test_cortados_and_bare_claude_ids_are_served(self):
        tok = self.minted()
        for model in ("cortados", "claude-haiku-5-5", "claude-opus-5-5[1m]"):
            self.assertEqual(self.send(tok, {"model": model})[0], 200, model)
            self.assertEqual(self.seen[-1][1]["model"], model)

    def test_steering_headers_of_a_task_are_ignored(self):
        tok = self.minted()
        self.assertEqual(self.send(tok, **{"user-agent": "codex_exec/1", **self.STEER})[0], 200)
        self.assertEqual(self.steered(), {})
        self.assertEqual(self.seen[-1][2], "claude-cli")

    def test_internal_and_spend_body_fields_of_a_task_are_dropped(self):
        tok = self.minted()
        extra = {"_cortados_no_local": True, "_cortados_no_api_lane": True, "_no_vendor_lanes": True,
                 "_vendor_lane_error": "timeout", "speed": "fast", "service_tier": "priority", "inference_geo": "us",
                 "betas": ["x"], "anthropic_beta": "x", "mcp_servers": [], "container": "c", "fallbacks": []}
        kept = {"system": "s", "thinking": {"type": "adaptive"}, "metadata": {"user_id": "u"}, "stream": False}
        self.assertEqual(self.send(tok, {**extra, **kept})[0], 200)
        self.assertEqual(self.seen[-1][1], {**self.MSG, **kept})

    def test_what_the_runner_authorised_is_imposed(self):
        bound = {"x-cortados-local": "sensitive", "x-cortados-avoid-model": "claude-opus-5-5,gpt-6.1-sol",
                 "x-cortados-origin": "a" * 32}
        tok = self.mint_with(model="sub/claude-opus-5-5",
                             headers={**bound, "x-cortados-reveal": "1", "x-cortados-boundary-hook": "1"})
        self.assertEqual(self.send(tok, {"model": "sub/claude-opus-5-5"})[0], 200)
        self.assertEqual(self.steered(), bound)                 # sent or not: the review stays independent
        self.assertEqual(self.send(tok, **self.STEER)[0], 200)
        self.assertEqual(self.steered(), {**bound, "x-cortados-reveal": "1", "x-cortados-boundary-hook": "1"})
        self.assertEqual(self.send(tok, {"model": "sub/gpt-6.1-sol"})[0], 403)
        self.assertEqual(self.send(tok, {"model": "api/claude-opus-5-5"})[0], 403)

    def test_grants_survive_a_restart_and_bad_grants_are_refused(self):
        tok = self.mint_with(model="sub/opus", headers={"x-cortados-local": "prefer"})
        c = self.store().match(tok, f"127.0.0.1:{self.port}")
        self.assertEqual((c.model, dict(c.headers)), ("sub/opus", {"x-cortados-local": "prefer"}))
        for grants in ({"model": "api/claude-opus-5-5"}, {"model": "cortados@R4"}, {"model": 1}, {"headers": []},
                       {"headers": {"x-cortados-band": "R4"}}, {"headers": {"x-cortados-local": "off"}},
                       {"headers": {"x-cortados-origin": "a\nb"}}, {"headers": {"authorization": "x"}}):
            with self.subTest(grants=grants):
                self.assertEqual(self.req("POST", clients.TASK_CREDENTIALS_PATH,
                                          {"task_id": OTHER, "run_id": OTHER, "ttl_s": 600, **grants}, OWNER)[0], 400)

    def test_the_owner_keeps_every_control(self):
        self.assertEqual(self.send(OWNER, {"model": "api/claude-opus-5-5", "speed": "fast"}, **self.STEER)[0], 200)
        self.assertEqual(self.steered(), self.STEER)
        self.assertEqual((self.seen[-1][1]["model"], self.seen[-1][1]["speed"]), ("api/claude-opus-5-5", "fast"))

    def test_another_runs_boundary_record_is_unknown_to_a_task(self):
        from cortados_router.provider import effect_boundary as eb
        tok = self.minted()
        tid = eb.LEDGER.record("another-conversation", "Write", eb.SENSITIVE, "/Users/someone/private")
        ask = lambda t: json.loads(self.req("POST", clients.BOUNDARY_CHECK_PATH, {"tool_use_id": tid}, t, TID)[2])
        self.assertEqual(ask(tok), {"known": False, "marked": True})      # as an id that was never minted
        self.assertEqual(ask(OWNER)["project"], "/Users/someone/private")


class ContractTests(unittest.TestCase):
    def test_the_paths_and_bounds_are_one(self):
        from cortados_router import boundary_hook, container_runner as cr
        self.assertEqual(clients.BOUNDARY_CHECK_PATH, server.BOUNDARY_CHECK_PATH)
        self.assertEqual(clients.BOUNDARY_CHECK_PATH, boundary_hook.CHECK_PATH)
        self.assertEqual((cr.MINT_PATH, cr.REVOKE_PATH),
                         (clients.TASK_CREDENTIALS_PATH, clients.TASK_CREDENTIALS_REVOKE_PATH))
        self.assertEqual(cr.CREDENTIAL_MAX_TTL_S, clients.TASK_CREDENTIAL_MAX_TTL_S)
        self.assertEqual(server.RUN_ID_HEADER, boundary_hook.RUN_HEADER)
        self.assertEqual(clients._RUN_ID_RE.pattern, server._RUN_ID_RE.pattern)
        self.assertEqual(set(cr.GRANT_HEADERS), set(clients.TASK_HEADERS))

    def test_the_boundary_hook_sends_the_sessions_run_id(self):
        from cortados_router import boundary_hook
        seen = {}

        class Resp:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self, n):
                return b'{"known": false}'

        def urlopen(req, timeout=None):
            seen.update({k.lower(): v for k, v in req.header_items()})
            return Resp()
        env = {"ANTHROPIC_BASE_URL": "http://127.0.0.1:9", "ANTHROPIC_AUTH_TOKEN": "cxt_x" * 5,
               "ANTHROPIC_CUSTOM_HEADERS": "x-cortados-origin: abc\nx-cortados-run-id: " + TID}
        with mock.patch.dict(os.environ, env), mock.patch.object(boundary_hook.urllib.request, "urlopen", urlopen):
            boundary_hook.ask("toolu_1")
        self.assertEqual(seen.get("x-cortados-run-id"), TID)
        seen.clear()
        with mock.patch.dict(os.environ, {**env, "ANTHROPIC_CUSTOM_HEADERS": "x-cortados-run-id: bad id!"}), \
                mock.patch.object(boundary_hook.urllib.request, "urlopen", urlopen):
            boundary_hook.ask("toolu_1")
        self.assertNotIn("x-cortados-run-id", seen)


if __name__ == "__main__":
    unittest.main()
