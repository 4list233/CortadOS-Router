"""The Office view (provider/office.py) and the scoped client tokens (provider/clients.py), over the real HTTP endpoint
with the fake Claude CLI (tests/fixtures/fake_claude_cli.py): no vendor CLI runs, state is a throwaway CORTADOS_HOME."""
import io
import json
import os
import sys
import tempfile
import threading
os.environ.setdefault("CORTADOS_HOME", tempfile.mkdtemp())
os.environ.setdefault("CORTADOS_SCARCITY_REFRESH", "off")
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from cortados_router import child_tasks
from cortados_router.provider import clients, office
from tests.test_provider import READ_TOOL, TOKEN, EndpointHarness
from tests.provider_fakes import setUpModule, tearDownModule  # noqa: F401  (FAKE_* reach the fake CLIs, #106)

OFFICE_TOKEN = "office-token-for-tests-0001"
SESSION = "3f9a1c2e9b7d4a10"
TAGS = {"x-cortados-session": SESSION, "x-cortados-project": "CortadOS-Router", "x-cortados-device": "pro"}


def write_clients(path, entries):
    Path(path).write_text(json.dumps({"version": 1, "clients": entries}))


class OfficeHarness(EndpointHarness):
    """The endpoint with one scoped client (office:read) registered from a throwaway clients.json."""

    def setUp(self):
        super().setUp()
        self.clients_file = os.path.join(self.scratch, "clients.json")
        write_clients(self.clients_file, [{"name": "claw3d", "token_sha256": clients.token_digest(OFFICE_TOKEN),
                                           "scopes": ["office:read"]}])
        self.reg.clients = clients.ClientTokens(path=Path(self.clients_file), owner_token=TOKEN)
        home = mock.patch.dict(os.environ, {"CORTADOS_HOME": tempfile.mkdtemp()})
        home.start()
        self.addCleanup(home.stop)

    def request(self, method, path, token=None, body=None, headers=None, header="authorization"):
        h = {"content-type": "application/json", **(headers or {})}
        if token is not None:
            h[header] = f"Bearer {token}" if header == "authorization" else token
        data = json.dumps(body).encode() if body is not None else (b"{}" if method == "POST" else None)
        req = urllib.request.Request(self.url + path, data=data, method=method, headers=h)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    def view(self, token=TOKEN):
        code, raw = self.request("GET", "/v1/cortados/office", token)
        self.assertEqual(code, 200, raw)
        return json.loads(raw), raw


class ScopeTests(OfficeHarness):
    GETS = ["/health", "/", "/dashboard", "/v1/models", "/resources", "/v1/cortados/usage", "/v1/cortados/tasks",
            "/v1/cortados/runs/abcdefgh12", "/v1/cortados/office/heartbeat", "/v1/cortados/office/x", "/nope",
            "/v1/cortados/office?x=1/../usage"]
    POSTS = ["/v1/messages", "/v1/responses", "/v1/messages/count_tokens", "/bridge/call",
             "/v1/cortados/office/heartbeat", "/v1/cortados/office", "/nope"]

    def test_the_office_token_opens_only_get_office(self):
        for header in ("authorization", "x-api-key", "x-cortados-token"):
            code, raw = self.request("GET", "/v1/cortados/office", OFFICE_TOKEN, header=header)
            self.assertEqual(code, 200, (header, raw))
            self.assertEqual(json.loads(raw)["version"], 1)
        for p in self.GETS:
            if p.startswith("/v1/cortados/office?"):
                continue                          # the query is ignored: that one IS the office view
            code, raw = self.request("GET", p, OFFICE_TOKEN)
            self.assertEqual(code, 403, (p, raw))
            self.assertEqual(json.loads(raw)["error"]["type"], "permission_error")
        for p in self.POSTS:
            body = {"model": "cortados", "messages": [{"role": "user", "content": "hi"}]}
            code, raw = self.request("POST", p, OFFICE_TOKEN, body=body)
            self.assertEqual(code, 403, (p, raw))
        # Review r1 corrects the old weak "not 2xx" expectation: every unsupported method must hit the scope gate.
        for m in ("HEAD", "PUT", "PATCH", "DELETE", "OPTIONS", "TRACE", "CONNECT", "PROPFIND", "CUSTOM", "X-ARBITRARY"):
            for path in ("/v1/cortados/office", "/health", "/nope"):
                with self.subTest(method=m, path=path):
                    code, raw = self.request(m, path, OFFICE_TOKEN)
                    self.assertEqual(code, 403, raw)
                    for tok in (TOKEN, None, "unknown-token-000000"):
                        self.assertEqual(self.request(m, path, tok)[0], 501)
        self.assertEqual(self.reg.sessions, {})   # nothing was routed with the office token
        self.assertIsNone(self.reg.runs.summary("abcdefgh12"))

    def test_the_owner_token_is_unchanged(self):
        self.assertEqual(self.request("GET", "/v1/cortados/office", TOKEN)[0], 200)
        self.assertEqual(self.request("GET", "/health")[0], 200)
        self.assertEqual(self.request("GET", "/v1/models", TOKEN)[0], 200)
        self.assertEqual(self.request("GET", "/v1/cortados/runs/abcdefgh12", TOKEN)[0], 404)
        code, raw = self.request("POST", "/v1/messages", TOKEN,
                                 body={"model": "cortados", "messages": [{"role": "user", "content": "hello"}]})
        self.assertEqual(code, 200, raw)
        # bad and missing tokens: 401 everywhere they were 401, the office included
        for tok in (None, "wrong-token-000000000000"):
            for p in ("/v1/cortados/office", "/v1/models", "/v1/cortados/usage", "/resources"):
                self.assertEqual(self.request("GET", p, tok)[0], 401, (p, tok))
            self.assertEqual(self.request("POST", "/v1/messages", tok, body={})[0], 401)
            self.assertEqual(self.request("POST", "/v1/cortados/office/heartbeat", tok, body={})[0], 401)

    def test_a_bad_clients_file_fails_closed(self):
        for bad in ("not json", json.dumps({"version": 1, "clients": [{"name": "claw3d", "scopes": ["office:write"],
                                                                        "token_sha256": clients.token_digest(OFFICE_TOKEN)}]}),
                    json.dumps({"version": 1, "clients": [{"name": "x", "scopes": ["office:read"],
                                                           "token_sha256": clients.token_digest(TOKEN)}]})):
            Path(self.clients_file).write_text(bad)
            os.utime(self.clients_file, (time.time() + 5, time.time() + 5))   # a new mtime: re-read for sure
            with self.assertLogs("cortados_router.provider.clients", "ERROR"):
                code, _ = self.request("GET", "/v1/cortados/office", OFFICE_TOKEN)
            self.assertEqual(code, 401)
            self.assertIsNotNone(self.reg.clients.error)
            self.assertEqual(self.request("GET", "/v1/cortados/office", TOKEN)[0], 200)   # the owner is unaffected

    def test_revoking_a_client_needs_no_restart(self):
        self.assertEqual(self.request("GET", "/v1/cortados/office", OFFICE_TOKEN)[0], 200)
        write_clients(self.clients_file, [])
        os.utime(self.clients_file, (time.time() + 5, time.time() + 5))
        self.assertEqual(self.request("GET", "/v1/cortados/office", OFFICE_TOKEN)[0], 401)


class ClientReadLimitTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "clients.json"
        write_clients(self.path, [{"name": "office", "token_sha256": clients.token_digest(OFFICE_TOKEN),
                                   "scopes": ["office:read"]}])
        self.tokens = clients.ClientTokens(path=self.path)

    def test_oversized_stat_revokes_cached_clients_without_opening(self):
        self.assertIsNotNone(self.tokens.match(OFFICE_TOKEN))
        self.path.write_bytes(b" " * (clients.MAX_CLIENTS_BYTES + 1))
        with mock.patch.object(Path, "open", side_effect=AssertionError("must reject before open")):
            with self.assertLogs("cortados_router.provider.clients", "ERROR"):
                self.assertIsNone(self.tokens.match(OFFICE_TOKEN))
        self.assertIn("limit", self.tokens.error)

    def test_growth_after_stat_is_bounded_and_fails_closed(self):
        reader = mock.MagicMock()
        reader.__enter__.return_value.read.return_value = b" " * (clients.MAX_CLIENTS_BYTES + 1)
        with mock.patch.object(Path, "open", return_value=reader):
            with self.assertLogs("cortados_router.provider.clients", "ERROR"):
                self.assertIsNone(self.tokens.match(OFFICE_TOKEN))
        reader.__enter__.return_value.read.assert_called_once_with(clients.MAX_CLIENTS_BYTES + 1)
        self.assertIn("limit", self.tokens.error)

    def test_exact_limit_valid_file_and_invalid_utf8(self):
        raw = self.path.read_bytes()
        self.path.write_bytes(raw + b" " * (clients.MAX_CLIENTS_BYTES - len(raw)))
        self.assertIsNotNone(self.tokens.match(OFFICE_TOKEN))
        self.path.write_bytes(b"\xff")
        with self.assertLogs("cortados_router.provider.clients", "ERROR"):
            self.assertIsNone(self.tokens.match(OFFICE_TOKEN))
        self.assertIn("UTF-8", self.tokens.error)


class ClientsCliTests(unittest.TestCase):
    def test_concurrent_revocations_are_serialized(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "clients.json"
            tokens = ["client-token-00000001", "client-token-00000002"]
            write_clients(path, [{"name": name, "token_sha256": clients.token_digest(token),
                                  "scopes": ["office:read"]} for name, token in zip(("one", "two"), tokens)])
            cache = clients.ClientTokens(path=path)
            self.assertTrue(all(cache.match(t) for t in tokens))
            first_loaded, release, second_loaded = threading.Event(), threading.Event(), threading.Event()
            load = clients._load_doc
            results = []
            def held_load(p):
                doc = load(p)
                if threading.current_thread().name == "first":
                    first_loaded.set()
                    if not release.wait(3):
                        raise AssertionError("first revocation timed out")
                else:
                    second_loaded.set()
                return doc
            def remove(name):
                results.append(clients.main(["remove", name]))
            with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_CLIENTS": str(path)}), \
                    mock.patch.object(clients, "_load_doc", side_effect=held_load), redirect_stdout(io.StringIO()):
                first = threading.Thread(target=remove, args=("one",), name="first")
                second = threading.Thread(target=remove, args=("two",), name="second")
                first.start()
                try:
                    self.assertTrue(first_loaded.wait(2))
                    second.start()
                    self.assertFalse(second_loaded.wait(.15), "second edit loaded before the first committed")
                finally:
                    release.set()
                    first.join(3)
                    if second.ident is not None:
                        second.join(3)
            self.assertFalse(first.is_alive())
            self.assertFalse(second.is_alive())
            self.assertEqual(sorted(results), [0, 0])
            self.assertEqual(json.loads(path.read_text())["clients"], [])
            self.assertTrue(all(cache.match(t) is None for t in tokens))

    def test_capacity_rejection_preserves_every_existing_credential(self):
        with tempfile.TemporaryDirectory() as d:
            path, tf = Path(d) / "clients.json", Path(d) / "overflow-token"
            tokens = [f"existing-token-{i:016d}" for i in range(clients.MAX_CLIENTS)]
            write_clients(path, [{"name": f"client-{i}", "token_sha256": clients.token_digest(t),
                                  "scopes": ["office:read"]} for i, t in enumerate(tokens)])
            before = path.read_bytes()
            cache = clients.ClientTokens(path=path)
            with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_CLIENTS": str(path)}):
                self.assertEqual(clients.main(["add", "overflow", "--scope", "office:read",
                                               "--token-file", str(tf)]), 1)
            self.assertFalse(tf.exists())
            self.assertEqual(path.read_bytes(), before)
            self.assertTrue(all(cache.match(t).allows("GET", clients.OFFICE_PATH) for t in tokens))

    def test_invalid_candidate_is_rejected_before_token_creation(self):
        with tempfile.TemporaryDirectory() as d:
            path, tf = Path(d) / "clients.json", Path(d) / "new-token"
            write_clients(path, [{"name": "existing", "token_sha256": clients.token_digest(OFFICE_TOKEN),
                                  "scopes": ["office:read"]}])
            before = path.read_bytes()
            with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_CLIENTS": str(path)}), \
                    mock.patch.object(clients.secrets, "token_urlsafe", return_value=OFFICE_TOKEN):
                self.assertEqual(clients.main(["add", "duplicate", "--scope", "office:read",
                                               "--token-file", str(tf)]), 1)
            self.assertFalse(tf.exists())
            self.assertEqual(path.read_bytes(), before)

    def test_add_list_remove_never_prints_the_token(self):
        d = tempfile.mkdtemp()
        cf, tf = os.path.join(d, "clients.json"), os.path.join(d, "sub", "office-token")
        with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_CLIENTS": cf}):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(clients.main(["add", "claw3d", "--scope", "office:read", "--token-file", tf]), 0)
                self.assertEqual(clients.main(["list"]), 0)
            token = Path(tf).read_text().strip()
            self.assertNotIn(token, out.getvalue())
            self.assertNotIn(token, Path(cf).read_text())                  # only its hash is stored
            self.assertEqual(os.stat(tf).st_mode & 0o777, 0o600)
            self.assertEqual(os.stat(cf).st_mode & 0o777, 0o600)
            c = clients.ClientTokens(path=Path(cf), owner_token="owner-token-xyz")
            self.assertEqual(c.match(token).name, "claw3d")
            self.assertTrue(c.match(token).allows("GET", "/v1/cortados/office"))
            self.assertFalse(c.match(token).allows("POST", "/v1/cortados/office"))
            self.assertIsNone(c.match("owner-token-xyz"))
            with redirect_stdout(io.StringIO()):
                self.assertEqual(clients.main(["add", "other", "--scope", "office:read", "--token-file", tf]), 1)
                self.assertEqual(clients.main(["remove", "claw3d"]), 0)
            os.utime(cf, (time.time() + 5, time.time() + 5))
            self.assertIsNone(c.match(token))


class HeaderValidationTests(unittest.TestCase):
    def test_valid_tags_are_kept_and_invalid_ones_dropped_and_counted(self):
        b = office.OfficeBoard()
        good = b.read_tags({**TAGS, "x-cortados-task-title": "fix the tests (round 2): ok"})
        self.assertEqual(good, {"session": SESSION, "project": "CortadOS-Router", "device": "pro",
                                "title": "fix the tests (round 2): ok"})
        cases = {
            "x-cortados-session": ["ABCDEF0123456789", "3f9a", "3f9a1c2e9b7d4a10zz", "g" * 16, "a" * 65],
            "x-cortados-project": ["a/b", "../etc", "x" * 65, "p\tq", "proj;rm"],
            "x-cortados-device": ["pro air", "host.local/x", "192.0.2.5"],
            "x-cortados-task-title": ["t" * 81, "line\nbreak", "café", "ping 198.51.100.20", "   "],
        }
        for name, values in cases.items():
            for v in values:
                self.assertEqual(b.read_tags({name: v}), {}, (name, v))
        self.assertEqual(b.dropped["x-cortados-session"], 5)
        self.assertEqual(b.dropped["x-cortados-task-title"], 5)
        self.assertEqual(sum(b.dropped.values()), 18)


class FloorTests(OfficeHarness):
    def post_routed(self, content, run_id=None, headers=None, tools=True, history=None):
        h = {**(headers or {})}
        if run_id:
            h["x-cortados-run-id"] = run_id
        body = {"model": "cortados", "messages": history or [{"role": "user", "content": content}]}
        if tools:
            body["tools"] = [READ_TOOL]
        return self.post(body, headers=h)

    def test_tagged_runs_group_into_floors_and_untagged_into_the_lobby(self):
        r = self.post_routed("please use tool", "run-floor-01",
                             {**TAGS, "x-cortados-task-title": "read the docs"})
        self.assertEqual(r["stop_reason"], "tool_use")
        self.post_routed("hello there", "run-floor-02", {**TAGS, "x-cortados-task-title": "say hi"})
        other = {"x-cortados-session": "aaaaaaaaaaaaaaaa", "x-cortados-project": "Other", "x-cortados-device": "air"}
        self.post_routed("hello other", "run-other-01", other)
        self.post_routed("hello lobby", "run-lobby-01")              # no tag: the lobby
        self.post_routed("hello no id", None, tools=True)            # no tag, no run id: the lobby, by conversation
        # a malformed tag never refuses the request: it is dropped (and counted)
        r = self.post_routed("hello bad", "run-floor-03", {**TAGS, "x-cortados-project": "a/b"})
        self.assertEqual(r["stop_reason"], "end_turn")
        v, _ = self.view()
        floors = {f["session"]: f for f in v["floors"]}
        self.assertEqual(set(floors), {SESSION, "aaaaaaaaaaaaaaaa"})
        f = floors[SESSION]
        self.assertEqual((f["project"], f["device"]), ("CortadOS-Router", "pro"))
        ws = {w["run_id"]: w for w in f["workers"]}
        self.assertEqual(set(ws), {"run-floor-01", "run-floor-02", "run-floor-03"})
        self.assertEqual((ws["run-floor-01"]["status"], ws["run-floor-01"]["tool"]), ("working", "Read"))
        self.assertEqual(ws["run-floor-01"]["title"], "read the docs")
        self.assertEqual((ws["run-floor-02"]["status"], ws["run-floor-02"]["tool"]), ("idle", None))
        self.assertEqual(ws["run-floor-01"]["provider"], "claude")   # a fixed-model endpoint runs the Claude CLI
        self.assertEqual(ws["run-floor-01"]["kind"], "subagent")
        self.assertIsNone(f["orchestrator"])                          # no heartbeat yet, the main loop does not route
        self.assertEqual([w["run_id"] for w in floors["aaaaaaaaaaaaaaaa"]["workers"]], ["run-other-01"])
        lobby = {w["run_id"] for w in v["lobby"]["workers"]}
        self.assertIn("run-lobby-01", lobby)
        self.assertEqual(len(lobby), 2)
        self.assertTrue(any(x.startswith("c-") for x in lobby))
        # an untagged conversation is not a subagent (review 2026-11-11); a run id in the lobby still is
        kinds = {w["run_id"]: w["kind"] for w in v["lobby"]["workers"]}
        self.assertEqual(kinds.pop("run-lobby-01"), "subagent")
        self.assertEqual(list(kinds.values()), ["conversation"])
        self.assertEqual(v["dropped_headers"], {"x-cortados-project": 1})
        # the office token sees exactly the same view
        self.assertEqual(self.view(OFFICE_TOKEN)[0]["floors"][0]["session"], v["floors"][0]["session"])

    def test_the_tool_result_turn_moves_the_worker_on(self):
        history = [{"role": "user", "content": "please use tool"}]
        r1 = self.post_routed(None, "run-turns-01", TAGS, history=history)
        use = r1["content"][-1]
        history += [{"role": "assistant", "content": r1["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use["id"], "content": "x"}]}]
        self.post_routed(None, "run-turns-01", TAGS, history=history)
        w = self.view()[0]["floors"][0]["workers"][0]
        self.assertEqual((w["status"], w["tool"]), ("idle", None))

    def test_a_main_loop_that_routes_is_the_orchestrator(self):
        self.post_routed("hello main", None, TAGS)                    # tagged, no run id: the session's main loop
        f = self.view()[0]["floors"][0]
        self.assertEqual(f["workers"], [])
        self.assertEqual((f["orchestrator"]["source"], f["orchestrator"]["status"]), ("routed", "idle"))

    def test_no_prompt_tool_or_command_content_reaches_the_view(self):
        marker = "SECRETMARKER7731"
        history = [{"role": "user", "content": f"please use tool {marker} rm -rf /tmp/{marker}"}]
        r1 = self.post_routed(None, "run-marker-1", {**TAGS, "x-cortados-task-title": "marker run"}, history=history)
        use = r1["content"][-1]
        history += [{"role": "assistant", "content": r1["content"]},
                    {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use["id"],
                                                  "content": f"file says {marker} /Users/someone/{marker}"}]}]
        self.post_routed(None, "run-marker-1", TAGS, history=history)
        self.post(({"model": "cortados", "system": f"sys {marker}",
                    "messages": [{"role": "user", "content": f"{marker} lobby"}]}))
        self.request("POST", "/v1/cortados/office/heartbeat", TOKEN,
                     body={"session": SESSION, "status": "working", "tool": "Bash", "model": "claude-opus-5-5"})
        child_tasks.log_event("started", task_id="t20261104120000-0a1b2c3d", cwd=f"/Users/x/{marker}",
                              orchestrator="cortados", permission_mode="auto", chrome=False, title="child label",
                              session=SESSION, project="CortadOS-Router", task_preview=f"{marker} prompt")
        for tok in (TOKEN, OFFICE_TOKEN):
            v, raw = self.view(tok)
            self.assertNotIn(marker, raw)
            self.assertNotIn("/Users", raw)
            self.assertNotIn("f0.md", raw)                            # the tool call's argument
            self.assertNotIn(TOKEN, raw)
            self.assertNotIn(OFFICE_TOKEN, raw)
            self.assertIn("child label", raw)


class HeartbeatTests(OfficeHarness):
    def beat(self, body, token=TOKEN):
        return self.request("POST", "/v1/cortados/office/heartbeat", token, body=body)

    def test_heartbeat_validation_and_scope(self):
        ok = {"session": SESSION, "project": "CortadOS-Router", "device": "pro", "model": "claude-opus-5-5",
              "status": "working", "tool": "mcp__cortados-route__start_task"}
        self.assertEqual(self.beat(ok)[0], 200)
        for bad in ({**ok, "session": "nothex"}, {**ok, "status": "busy"}, {**ok, "tool": "Bash(rm -rf)"},
                    {**ok, "prompt": "hello"}, {**ok, "project": "a/b"}, [1]):
            self.assertEqual(self.beat(bad)[0], 400, bad)
        self.assertEqual(self.beat(ok, OFFICE_TOKEN)[0], 403)

    def test_a_heartbeat_shows_only_on_a_floor_that_routes(self):
        self.beat({"session": SESSION, "status": "working", "tool": "Agent", "model": "claude-opus-5-5"})
        self.assertEqual(self.view()[0]["floors"], [])               # held, not shown: the session has not routed
        self.post({"model": "cortados", "messages": [{"role": "user", "content": "hello"}]},
                  headers={**TAGS, "x-cortados-run-id": "run-hb-0001"})
        o = self.view()[0]["floors"][0]["orchestrator"]
        self.assertEqual((o["status"], o["tool"], o["model"], o["source"]),
                         ("working", "Agent", "claude-opus-5-5", "heartbeat"))
        self.beat({"session": SESSION, "status": "ended"})
        self.assertIsNone(self.view()[0]["floors"][0]["orchestrator"])

    def test_an_address_like_name_is_dropped_and_every_heartbeat_still_lands(self):
        # Reviewer 2026-11-28: the session title is free text; one holding an address made each heartbeat a 400, so the
        # session's status and its final `ended` never reached the Office. The provider drops the name instead.
        self.post({"model": "cortados", "messages": [{"role": "user", "content": "hello"}]},
                  headers={**TAGS, "x-cortados-run-id": "run-hb-0002"})
        code, body = self.beat({"session": SESSION, "status": "working", "tool": "Bash", "name": "Debug 192.168.1.10"})
        self.assertEqual(code, 200)
        o = self.view()[0]["floors"][0]["orchestrator"]
        self.assertEqual((o["status"], o["tool"], o["name"]), ("working", "Bash", None))
        self.assertNotIn("192.168", json.dumps(self.view()[0]))
        self.assertEqual(self.beat({"session": SESSION, "status": "ended", "name": "Debug 192.168.1.10"})[0], 200)
        self.assertIsNone(self.view()[0]["floors"][0]["orchestrator"])

    def test_heartbeat_ttl_expiry(self):
        b = office.OfficeBoard()
        t0 = 1_000_000.0
        b.turn_start("r:run-ttl-001", {"session": SESSION}, run_id="run-ttl-001", provider="codex", lane="codex",
                     model="gpt-6.1-sol", now=t0)
        b.heartbeat({"session": SESSION, "status": "working", "tool": "Bash", "model": "m", "project": None,
                     "device": None}, now=t0)
        orch = lambda now: b.view([], now=now)["floors"][0]["orchestrator"]   # noqa: E731
        self.assertEqual(orch(t0 + office.HEARTBEAT_TTL_S - 1)["status"], "working")
        self.assertIsNone(orch(t0 + office.HEARTBEAT_TTL_S + 1))     # a working claim not refreshed: gone
        b.heartbeat({"session": SESSION, "status": "idle", "tool": None, "model": "m", "project": None,
                     "device": None}, now=t0 + 200)
        self.assertEqual(orch(t0 + 200 + office.HEARTBEAT_TTL_S + 1)["status"], "idle")   # idle lives longer
        # the floor itself goes FLOOR_TTL_S after its last activity (the idle heartbeat at t0+200 counted)
        self.assertEqual(b.view([], now=t0 + 200 + office.FLOOR_TTL_S + 1)["floors"], [])

    def test_worker_lifecycle_idle_done_dropped(self):
        b = office.OfficeBoard()
        t0 = 2_000_000.0
        b.turn_start("r:run-life-01", {"session": SESSION}, run_id="run-life-01", provider="local", lane="local-studio",
                     model="qwen3-32b", now=t0)
        b.turn_end("r:run-life-01", {"session": SESSION}, status="idle", now=t0 + 1)
        w = lambda now: b.view([], now=now)["floors"][0]["workers"]   # noqa: E731
        self.assertEqual(w(t0 + 2)[0]["status"], "idle")
        self.assertEqual(w(t0 + 1 + office.DONE_AFTER_S + 1)[0]["status"], "done")
        self.assertEqual(w(t0 + 1 + office.DONE_AFTER_S + office.WORKER_KEEP_S + 2), [])

    def test_a_running_child_between_turns_is_idle_not_done(self):
        # Bug (2026-11-11): a child task waiting on a long background command (its last turn ended, its log has no end
        # event) read "done" after 60 s while the tasks section said running. Its log says when it ends.
        b = office.OfficeBoard()
        t0 = 2_000_000.0
        tid = "t20261111150000-0a1b2c3d"
        b.turn_start("r:" + tid, {"session": SESSION}, run_id=tid, provider="claude", lane="claude#b",
                     model="claude-opus-5", now=t0)
        b.turn_end("r:" + tid, {"session": SESSION}, status="idle", now=t0 + 1)
        started = [{"ts": t0, "event": "started", "task_id": tid, "session": SESSION}]
        at = t0 + 1 + office.DONE_AFTER_S + 30
        self.assertEqual(b.view(started, now=at)["floors"][0]["workers"][0]["status"], "idle")
        ended = started + [{"ts": at, "event": "finished", "task_id": tid, "status": "succeeded"}]
        self.assertEqual(b.view(ended, now=at + 1)["floors"][0]["workers"][0]["status"], "done")


class OriginHeaderTests(unittest.TestCase):
    """Review round 4: x-cortados-origin, the child runner's own statement of its orchestrator, recorded by the
    provider per worker (compared by the live view's joins, never published)."""

    def test_the_rule_and_name_are_child_tasks_own(self):
        from cortados_router import session as launcher
        self.assertEqual(office._ORIGIN_RE.pattern, child_tasks.ORIGIN_SESSION_RE.pattern)
        self.assertEqual(office.ORIGIN_HEADER, child_tasks.ORIGIN_HEADER)
        self.assertIn(office.ORIGIN_HEADER, launcher.OFFICE_HEADERS)
        self.assertNotIn(office.ORIGIN_HEADER, office.TAG_FIELDS)     # no floor tag

    def test_read_origin_and_the_worker_record(self):
        b = office.OfficeBoard()
        self.assertEqual(b.read_origin({"x-cortados-origin": "a" * 16}), "a" * 16)
        self.assertEqual(b.read_origin({"x-cortados-origin": "grokbot"}), "grokbot")
        self.assertIsNone(b.read_origin({}))
        self.assertIsNone(b.read_origin({"x-cortados-origin": "NOT-A-TAG"}))
        self.assertEqual(b.view([], uncapped=True)["dropped_headers"], {"x-cortados-origin": 1})
        rid = "t20261104120000-0a1b2c3d"
        b.turn_start("r:" + rid, {"session": SESSION}, run_id=rid, provider="claude", lane=None, model=None,
                     origin="a" * 16)
        b.turn_start("r:" + rid, {"session": SESSION}, run_id=rid, provider="claude", lane=None, model=None)
        v = b.view([], uncapped=True)
        self.assertEqual([w["origin"] for w in v["workers_all"]], ["a" * 16])
        self.assertNotIn("a" * 16, json.dumps({k: v[k] for k in v if k != "workers_all"}))   # the Office never shows it
        b.turn_start("r:" + rid, {}, run_id=rid, provider="claude", lane=None, model=None, origin="b" * 16)
        self.assertEqual([w["origin"] for w in b.view([], uncapped=True)["workers_all"]], [office.ORIGIN_CONFLICT])


class ChildTaskViewTests(OfficeHarness):
    def test_child_events_make_workers_and_floors(self):
        self.assertEqual(office.CHILD_EVENT_LOG, child_tasks.EVENT_LOG)
        tid, tid2 = "t20261104120000-0a1b2c3d", "t20261104120001-0a1b2c3e"
        child_tasks.log_event("started", task_id=tid, cwd="/x/CortadOS-Router", orchestrator="cortados",
                              permission_mode="auto", chrome=False, title="draft README section", session=SESSION,
                              project="CortadOS-Router", device="pro")
        child_tasks.log_event("started", task_id=tid2, cwd="/x/y", orchestrator="cortados", permission_mode="auto",
                              chrome=False, title="bot job", client="grokbot")
        v, _ = self.view()
        f = v["floors"][0]
        self.assertEqual((f["session"], f["project"]), (SESSION, "CortadOS-Router"))
        w = f["workers"][0]
        self.assertEqual((w["run_id"], w["kind"], w["title"], w["status"]), (tid, "child_task", "draft README section",
                                                                             "working"))
        self.assertEqual([x["run_id"] for x in v["lobby"]["workers"]], [tid2])
        # the child's own routed traffic (run id = task id) fills in provider and tool
        self.post({"model": "cortados", "tools": [READ_TOOL], "messages": [{"role": "user", "content": "please use tool"}]},
                  headers={**TAGS, "x-cortados-run-id": tid})
        w = self.view()[0]["floors"][0]["workers"][0]
        self.assertEqual((w["kind"], w["provider"], w["tool"], w["title"]), ("child_task", "claude", "Read",
                                                                              "draft README section"))
        child_tasks.log_event("finished", task_id=tid, session=SESSION, status="failed")
        w = self.view()[0]["floors"][0]["workers"][0]
        self.assertEqual((w["status"], w["tool"]), ("error", None))
        self.assertIsNotNone(w["ended_at"])

    def test_a_blocked_child_is_a_blocked_worker(self):
        """#166 stage B (§3.5): a finished event with status blocked is a new final value beside done/error (the
        Claw3D floor may draw it as error until it learns it); it expires like the other ended workers."""
        tid = "t20261201120000-0a1b2c3e"
        now = time.time()
        child_tasks.log_event("started", task_id=tid, cwd="/x/CortadOS-Router", orchestrator="cortados",
                              permission_mode="auto", chrome=False, title="blocked job", session=SESSION,
                              project="CortadOS-Router", device="pro")
        child_tasks.log_event("finished", task_id=tid, session=SESSION, status="blocked", blocked_by="policy")
        w = self.view()[0]["floors"][0]["workers"][0]
        self.assertEqual((w["run_id"], w["status"], w["tool"]), (tid, "blocked", None))
        self.assertIsNotNone(w["ended_at"])
        self.assertIn("blocked", office.FINAL_STATUSES)
        b = office.OfficeBoard()
        evs = [{"ts": now - 10, "event": "started", "task_id": tid, "session": SESSION},
               {"ts": now - 5, "event": "finished", "task_id": tid, "status": "blocked"}]
        self.assertEqual(b.view(evs, now=now)["floors"][0]["workers"][0]["status"], "blocked")
        self.assertEqual(b.view(evs, now=now + office.WORKER_KEEP_S + 10)["lobby"]["workers"], [])

    def test_a_record_slightly_in_the_future_still_counts(self):
        # #154: log_event rounded ts to the millisecond, up to 0.5 ms ahead of the reader's clock, and the office
        # dropped every ts > now, so a record written just before a view was read flickered out. Now ts is floored
        # and the reader allows office.CHILD_TS_SKEW_S of skew; further ahead is still not real activity.
        now, tid = 1_800_000_000.0, "t20261104120000-0a1b2c40"
        ev = lambda ts: [{"event": "started", "task_id": tid, "ts": ts, "title": "just now"}]
        for ahead in (0.0005, 0.001, office.CHILD_TS_SKEW_S):
            self.assertEqual(len(office.recent_child_events(ev(now + ahead), now)), 1, ahead)
            w = office.OfficeBoard().view(office.recent_child_events(ev(now + ahead), now), now=now)["lobby"]["workers"]
            self.assertEqual([x["run_id"] for x in w], [tid], ahead)
        self.assertEqual(office.recent_child_events(ev(now + office.CHILD_TS_SKEW_S + 0.001), now), [])
        # and the writer never writes a ts ahead of its own clock
        with mock.patch.object(child_tasks.time, "time", return_value=1_800_000_000.0009):
            child_tasks.log_event("started", task_id=tid)
        rec = json.loads((Path(os.environ["CORTADOS_HOME"]) / child_tasks.EVENT_LOG).read_text().splitlines()[-1])
        self.assertEqual(rec["ts"], 1_800_000_000.0)

    def test_a_long_queued_child_stays_open_until_its_end_event(self):
        # Review (2026-11-11): the Office read only 4 h of the child log, so a child that waited hours for the Chrome
        # lock lost its start event and its idle worker turned "done" 11 min after its last turn.
        self.assertGreaterEqual(office.CHILD_WINDOW_S, child_tasks.CHROME_QUEUE_MAX_S + child_tasks.CHILD_MAX_S_DEFAULT)
        now, tid = 1_800_000_000.0, "t20261104120000-0a1b2c3f"
        b = office.OfficeBoard()
        b.turn_start("r:" + tid, {}, run_id=tid, provider="claude", lane="claude#a", model="claude-sonnet-5",
                     now=now - 1800)
        b.turn_end("r:" + tid, {}, status="idle", now=now - 1500)               # idle 25 min (a long Bash)
        started = [{"event": "started", "task_id": tid, "ts": now - 8 * 3600, "title": "slow one"}]
        w = b.view(office.recent_child_events(started, now), now=now)["lobby"]["workers"][0]
        self.assertEqual((w["run_id"], w["kind"], w["status"]), (tid, "child_task", "idle"))
        done = started + [{"event": "finished", "task_id": tid, "ts": now - 60, "status": "succeeded"}]
        w = b.view(office.recent_child_events(done, now), now=now)["lobby"]["workers"][0]
        self.assertEqual(w["status"], "done")

    def test_malformed_child_timestamps_never_break_the_http_view(self):
        now = time.time()
        record = {"event": "started", "task_id": "run-valid-0001", "session": SESSION, "ts": now}
        bad = [None, True, False, "123", {}, [], float("nan"), float("inf"), -float("inf"),
               now + 3600, now - office.CHILD_WINDOW_S - 1, 10 ** 1000, -(10 ** 1000)]
        path = Path(os.environ["CORTADOS_HOME"]) / office.CHILD_EVENT_LOG
        rows = [{**record, "ts": ts, "task_id": f"run-bad-{i:04d}"} for i, ts in enumerate(bad)]
        rows += [{k: v for k, v in record.items() if k != "ts"}, record]
        # Include an exponent overflow (valid JSON numeric syntax, not just Python's Infinity extension).
        path.write_text("\n".join(json.dumps(row) for row in rows) +
                        '\n{"event":"started","task_id":"run-overflow","ts":1e400}\nnot json\n[]\n')
        self.assertEqual(office.read_child_events(path, now), [record])
        # Defense in depth: direct callers must not trust the reader.
        self.assertEqual(set(office._children(rows + [None, [], {"ts": now}], now)), {"run-valid-0001"})
        v, raw = self.view()
        self.assertEqual([w["run_id"] for w in v["floors"][0]["workers"]], ["run-valid-0001"])
        self.assertNotIn("Infinity", raw)
        self.assertNotIn("NaN", raw)

    def test_child_timestamp_window_is_two_sided_and_inclusive(self):
        now = 100_000.0
        make = lambda ts: {"event": "started", "task_id": "run-window-001", "ts": ts}
        # the future side allows office.CHILD_TS_SKEW_S of clock skew (#154)
        for ts in (now, now + office.CHILD_TS_SKEW_S, now - office.CHILD_WINDOW_S):
            self.assertEqual(set(office._children([make(ts)], now)), {"run-window-001"})
        for ts in (now + office.CHILD_TS_SKEW_S + .001, now - office.CHILD_WINDOW_S - .001):
            self.assertEqual(office._children([make(ts)], now), {})

    def test_login_mode_events_do_not_create_floors_or_lobby_workers(self):
        child_tasks.log_event("started", task_id="run-login-001", chrome=True, session=SESSION,
                              project="CortadOS-Router", title="browser task", lane=child_tasks.LOGIN_LANE)
        v, _ = self.view()
        self.assertEqual(v["floors"], [])
        self.assertEqual(v["lobby"]["workers"], [])

    def test_global_caps_apply_after_merging_live_and_log_workers(self):
        now = 100_000.0
        b = office.OfficeBoard()
        b.turn_start("r:run-live-0001", {"session": SESSION}, run_id="run-live-0001",
                     provider="codex", lane="codex", model="gpt-6.1-sol", now=now)
        events = [{"event": "started", "task_id": f"run-child-{i:04d}", "ts": now - i - 1,
                   "session": f"{i + 1:016x}"} for i in range(6)]
        # Small caps exercise the real merge boundary and prove recent live state beats older log entries.
        with mock.patch.multiple(office, MAX_FLOORS=3, MAX_WORKERS=2):
            v = b.view(events, now=now)
        self.assertEqual([f["session"] for f in v["floors"]], [SESSION, "0000000000000001", "0000000000000002"])
        self.assertEqual(v["floors_hidden"], 4)
        self.assertEqual(v["workers_hidden"], 5)
        self.assertEqual([w["run_id"] for f in v["floors"] for w in f["workers"]],
                         ["run-live-0001", "run-child-0000"])
        self.assertEqual(v["lobby"]["workers"], [])  # hidden floors never spill into the lobby

    def test_resumed_old_worker_survives_floor_and_lobby_caps(self):
        now = 100_000.0
        for session, cap in ((SESSION, office.MAX_WORKERS_PER_FLOOR), (None, office.MAX_LOBBY)):
            with self.subTest(session=session):
                b = office.OfficeBoard()
                tags = {"session": session} if session else {}
                for i in range(cap + 1):
                    b.turn_start(f"r:run-cap-{i:04d}", tags, run_id=f"run-cap-{i:04d}",
                                 provider="codex", lane="codex", model="gpt-6.1-sol", now=now - 100 + i)
                # Oldest start, newest activity: it must be selected before all the newer-started workers.
                b.turn_end("r:run-cap-0000", tags, status="working", now=now)
                v = b.view([], now=now)
                group = v["floors"][0] if session else v["lobby"]
                self.assertEqual(len(group["workers"]), cap)
                self.assertEqual(group["workers_hidden"], 1)
                self.assertEqual(group["workers"][0]["run_id"], "run-cap-0000")
                self.assertNotIn(f"run-cap-{1:04d}", [w["run_id"] for w in group["workers"]])
                self.assertTrue(all("updated" not in w for w in group["workers"]))

    def test_global_worker_cap_precedes_per_floor_and_lobby_caps(self):
        now = 100_000.0
        events = [{"event": "started", "task_id": f"run-child-{i:04d}", "ts": now - i,
                   **({"session": SESSION} if i % 2 else {})} for i in range(10)]
        with mock.patch.multiple(office, MAX_WORKERS=6, MAX_WORKERS_PER_FLOOR=2, MAX_LOBBY=2):
            v = office.OfficeBoard().view(events, now=now)
        self.assertEqual(v["workers_hidden"], 4)
        self.assertEqual(v["floors_hidden"], 0)
        self.assertEqual(v["floors"][0]["workers_hidden"], 1)
        self.assertEqual(v["lobby"]["workers_hidden"], 1)
        self.assertEqual([w["run_id"] for w in v["lobby"]["workers"]], ["run-child-0000", "run-child-0002"])

    def test_an_unreadable_child_log_is_an_error_not_silence(self):
        d = Path(os.environ["CORTADOS_HOME"])
        d.mkdir(parents=True, exist_ok=True)
        (d / office.CHILD_EVENT_LOG).mkdir()                          # a directory: open() fails
        v, _ = self.view()
        self.assertEqual(v["errors"], [{"source": "child_tasks", "error": "IsADirectoryError"}])


class LocalBackendTests(unittest.TestCase):
    """#77 fix round: the local node's backend is published per local worker (and a routed local main loop), so the
    Office's llama means Ollama for a fact, not a guess from the model id's shape. Fakes only: no gate, no node."""

    RID = "t20261122120000-0a1b2c3d"

    def tearDown(self):
        from cortados_router.provider import local_lane
        for n in ("pro-test", "studio-test"):
            local_lane._gate_reports.pop(n, None)
            local_lane._node_backends.pop(n, None)

    def test_the_vocabulary_is_local_backends_own(self):
        from cortados_router import local_backend
        from cortados_router.provider import local_lane
        self.assertEqual(set(office.LOCAL_BACKENDS), set(local_backend.BACKENDS))
        self.assertEqual(set(local_lane.NODE_BACKENDS), set(local_backend.BACKENDS))

    def test_a_local_worker_carries_its_backend_and_others_carry_none(self):
        b = office.OfficeBoard()
        b.turn_start("r:" + self.RID, {"session": SESSION}, run_id=self.RID, provider="local", lane="local-pro",
                     model="mlx-community/Qwen3-27B-4bit", backend="vllm-mlx")
        b.turn_start("r:run-ollama-01", {"session": SESSION}, run_id="run-ollama-01", provider="local",
                     lane="local-studio", model="qwen3:27b", backend="ollama")
        b.turn_start("r:run-unknown-1", {"session": SESSION}, run_id="run-unknown-1", provider="local",
                     lane="local-air", model="qwen3:8b", backend=None)
        b.turn_start("r:run-claude-01", {"session": SESSION}, run_id="run-claude-01", provider="claude",
                     lane="claude#b", model="claude-sonnet-5", backend="ollama")    # not local: never published
        b.turn_start("r:run-junk-0001", {"session": SESSION}, run_id="run-junk-0001", provider="local",
                     lane="local-pro", model="x", backend="llama.cpp; rm -rf /")    # not in the vocabulary
        ws = {w["run_id"]: w for w in b.view([])["floors"][0]["workers"]}
        self.assertEqual(ws[self.RID]["local_backend"], "vllm-mlx")
        self.assertEqual(ws["run-ollama-01"]["local_backend"], "ollama")
        self.assertIsNone(ws["run-unknown-1"]["local_backend"])
        self.assertIsNone(ws["run-claude-01"]["local_backend"])
        self.assertIsNone(ws["run-junk-0001"]["local_backend"])
        self.assertNotIn("rm -rf", json.dumps(b.view([], uncapped=True)))
        # the same run moved to a cloud lane: the old backend does not stick
        b.turn_start("r:" + self.RID, {"session": SESSION}, run_id=self.RID, provider="codex", lane="codex",
                     model="gpt-6.1", backend=None)
        ws = {w["run_id"]: w for w in b.view([], uncapped=True)["workers_all"]}
        self.assertIsNone(ws[self.RID]["local_backend"])

    def test_a_child_task_worker_from_the_log_has_the_key_as_none(self):
        now = time.time()
        v = office.OfficeBoard().view([{"ts": now - 5, "event": "started", "task_id": self.RID, "session": SESSION}],
                                      now=now)
        self.assertIsNone(v["floors"][0]["workers"][0]["local_backend"])

    def test_a_routed_local_main_loop_shows_its_backend_on_the_orchestrator(self):
        b = office.OfficeBoard()
        b.turn_start("main:" + SESSION, {"session": SESSION}, run_id=None, provider="local", lane="local-studio",
                     model="qwen3:27b", backend="ollama")
        orch = b.view([])["floors"][0]["orchestrator"]
        self.assertEqual((orch["source"], orch["local_backend"]), ("routed", "ollama"))
        hb, _ = office.validate_heartbeat({"session": SESSION, "status": "working", "model": "qwen3:27b"})
        b.heartbeat(hb)
        self.assertEqual(b.view([])["floors"][0]["orchestrator"]["local_backend"], "ollama")
        hb, _ = office.validate_heartbeat({"session": SESSION, "status": "working", "model": "claude-opus-5-5"})
        b.heartbeat(hb)                                          # a different model: the backend says nothing of it
        self.assertIsNone(b.view([])["floors"][0]["orchestrator"]["local_backend"])

    def test_node_backend_is_the_gates_last_word_and_outlives_the_report_ttl(self):
        from cortados_router.provider import local_lane
        node = {"node": "pro-test"}
        self.assertIsNone(local_lane.node_backend("pro-test"))
        local_lane._note_gate(node, {"limit": 2, "inflight": 0, "backend": "vllm-mlx"})
        self.assertEqual(local_lane.node_backend("pro-test"), "vllm-mlx")
        local_lane._note_gate(node, {"limit": 2, "inflight": 0})                        # silent: the last word stays
        local_lane._note_gate(node, {"limit": 2, "inflight": 0, "backend": "tensorrt"})  # unknown: ignored
        with mock.patch.object(local_lane.time, "monotonic", return_value=time.monotonic() + 3600):
            self.assertIsNone(local_lane.gate_report(node))
            self.assertEqual(local_lane.node_backend("pro-test"), "vllm-mlx")
        local_lane._note_gate(node, {"limit": 2, "inflight": 0, "backend": "ollama"})
        self.assertEqual(local_lane.node_backend("pro-test"), "ollama")
        self.assertIsNone(local_lane.node_backend(None))
        self.assertIsNone(local_lane.node_backend("studio-test"))

    def test_the_handler_passes_the_routed_nodes_backend_to_the_board(self):
        from types import SimpleNamespace
        from cortados_router.provider import local_lane, server
        local_lane._note_gate({"node": "studio-test"}, {"limit": 1, "inflight": 0, "backend": "ollama"})
        board = office.OfficeBoard()
        fake = SimpleNamespace(server=SimpleNamespace(registry=SimpleNamespace(office=board)),
                               _office_tags={"session": SESSION}, _office_origin=None,
                               _run_id=lambda: ("run-handler-01", True))
        local = SimpleNamespace(id="c1", route={"provider": "local-studio-test", "model": "qwen3:27b"}, model=None)
        self.assertEqual(server.Handler._office_turn_start(fake, local, one_shot=False), "r:run-handler-01")
        fake._run_id = lambda: ("run-handler-02", True)
        cloud = SimpleNamespace(id="c2", route={"provider": "claude-cli#b", "model": "claude-sonnet-5"}, model=None)
        server.Handler._office_turn_start(fake, cloud, one_shot=False)
        ws = {w["run_id"]: w for w in board.view([])["floors"][0]["workers"]}
        self.assertEqual((ws["run-handler-01"]["provider"], ws["run-handler-01"]["local_backend"]), ("local", "ollama"))
        self.assertEqual((ws["run-handler-02"]["provider"], ws["run-handler-02"]["local_backend"]), ("claude", None))


if __name__ == "__main__":
    unittest.main()
