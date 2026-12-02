"""Bot gateway (cortados_router/bot_gateway.py): fail-closed auth, the full six-tool surface (#86), the owner-approval
rule, caps, usage log. Fakes only: the child-task and route_task implementations are injected, so no claude/codex child
and no provider is ever started."""
import io
import json
import os
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from unittest import mock

from cortados_router import bot_gateway as bg
from cortados_router import child_tasks as ct
from cortados_router import subagent_mcp

TOKEN = "gw-test-token-0123456789abcdef"


class FakeChild:
    def __init__(self):
        self.calls, self.n, self.states = [], 0, {}

    def __call__(self, name, a, cfg):
        self.calls.append((name, dict(a), dict(cfg)))
        if name == "start_task":
            self.n += 1
            tid = f"task-{self.n:04d}-abcdef"
            self.states[tid] = "running"
            return {"content": [{"type": "text", "text": json.dumps({"task_id": tid, "state": "running"})}]}
        if name == "task_status":
            return {"content": [{"type": "text", "text": json.dumps({"task_id": a["task_id"],
                                                                     "state": self.states.get(a["task_id"])})}]}
        if name == "list_tasks":
            ts = [{"task_id": t, "state": s} for t, s in self.states.items()] + [{"task_id": "someone-elses"}]
            return {"content": [{"type": "text", "text": json.dumps({"tasks": ts})}]}
        return {"content": [{"type": "text", "text": json.dumps({"task_id": a.get("task_id"), "ok": True})}]}


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"CORTADOS_HOME": self.home, "CORTADOS_SCARCITY_REFRESH": "off"})
        self.env.start()
        self.child = FakeChild()
        self.routes = []

        def route(url, token, task, context="", max_tokens=0, model=None, client=None):
            self.routes.append({"task": task, "client": client, "model": model})
            return {"content": [{"type": "text", "text": "answer"}]}
        self.gw = bg.Gateway(TOKEN, {"url": "http://fake", "token": "prov-token-xyz123"}, child=self.child, route=route)

    def tearDown(self):
        self.env.stop()

    def tcall(self, name, **a):
        return self.gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                               "params": {"name": name, "arguments": a}})

    def usage(self):
        p = os.path.join(self.home, bg.USAGE_LOG)
        if not os.path.exists(p):
            return []
        with open(p) as f:
            return [json.loads(l) for l in f]

    def start(self, **kw):
        return self.tcall("start_task", **{"task": "do it", **kw})

    def finish_all(self):
        for t in self.child.states:
            self.child.states[t] = "succeeded"

    # -- the surface (#86) -----------------------------------------------------------------------------------------
    def test_tools_list_is_the_full_six_with_the_owners_schemas(self):
        r = self.gw.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        tools = {t["name"]: t for t in r["result"]["tools"]}
        self.assertEqual(sorted(tools), sorted(bg.EXPOSED))
        props = tools["start_task"]["inputSchema"]["properties"]
        for k in ("chrome", "repo", "branch", "host", "cwd", "orchestrator", "permission_mode", "connectors",
                  "allowed_tools", "title", bg.APPROVAL_ARG):
            self.assertIn(k, props, k)
        self.assertEqual(tools["start_task"]["inputSchema"]["required"], ["task"])
        self.assertIn("model", tools["route_task"]["inputSchema"]["properties"])
        # the shared schema is copied, not mutated
        self.assertNotIn(bg.APPROVAL_ARG, subagent_mcp.CHILD_TOOLS[0]["inputSchema"]["properties"])

    def test_initialize_and_notification(self):
        r = self.gw.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
        self.assertEqual(r["result"]["serverInfo"]["name"], "cortados-bot-gateway")
        self.assertIsNone(self.gw.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))

    def test_every_capability_is_forwarded_as_sent(self):
        """Each formerly refused start_task argument (chrome, repo, branch, host, pins, permission mode, connectors,
        allowed_tools) reaches child_tasks exactly as the bot sent it, attributed to grokbot."""
        sent = {"chrome": True, "repo": "https://github.com/o/r.git", "branch": "feature/x", "host": "air",
                "orchestrator": "opus", "permission_mode": "auto", "connectors": ["vercel"],
                "allowed_tools": ["Bash(npm test:*)"], "title": "Try it",
                # #163: local and parent_task_id were advertised yet dropped; child_tasks validates both as for the owner
                "local": "sensitive", "parent_task_id": "t20261201141908-8e91e3b9"}
        r = self.start(**sent)
        self.assertIn("result", r)
        name, a, cfg = self.child.calls[-1]
        self.assertEqual((name, cfg["client"]), ("start_task", "grokbot"))
        for k, v in sent.items():
            self.assertEqual(a[k], v, k)
        self.assertTrue(a["task"].startswith("do it"))
        u = self.usage()[-1]
        self.assertEqual((u["client"], u["tool"], u["outcome"], u["task_id"], u["owner_approval"]),
                         ("grokbot", "start_task", "ok", "task-0001-abcdef", False))

    def test_stack_fields_are_forwarded_and_absent_without_a_profile(self):
        """#133 review finding 1: a bot start naming a Stack profile reaches child_tasks with it (governed or refused
        there), never as an ungoverned task; a start without one forwards no Stack field."""
        stack = {"profile": "infra-strict", "playbook": "feature", "role": "worker",
                 "overlay": "/Users/owner/code/p/.cstack/overlay.json",
                 # #161: the Stack task file's fields, forwarded too
                 "acceptance": ["make check"], "owned_paths": ["src/**"], "acceptance_paths": ["exam/**"]}
        props = {t["name"]: t for t in bg.tool_list()}["start_task"]["inputSchema"]["properties"]
        for k, v in stack.items():
            self.assertIn(k, props, k)                             # advertised ...
        self.assertIn("result", self.start(**stack))
        fwd = self.child.calls[-1][1]
        for k, v in stack.items():
            self.assertEqual(fwd[k], v, k)                         # ... and forwarded as sent
        self.finish_all()
        self.assertIn("result", self.start())
        fwd = self.child.calls[-1][1]
        self.assertFalse([k for k in stack if k in fwd], fwd)

    def test_a_stack_refusal_from_child_tasks_reaches_the_bot(self):
        """Through the REAL start_task: a partial Stack request is refused there (before anything exists), and the bot
        gets the refusal, never a task started without the Stack."""
        gw = bg.Gateway(TOKEN, {}, child=subagent_mcp.call_child_tool, route=lambda *a, **k: {})
        r = gw.handle({"jsonrpc": "2.0", "id": 9, "method": "tools/call",
                       "params": {"name": "start_task", "arguments": {"task": "x", "profile": "infra-strict"}}})
        res = r.get("result") or {}
        self.assertTrue(res.get("isError"), r)
        self.assertIn("missing: playbook, role", res["content"][0]["text"])

    def test_cwd_anywhere_on_the_host_and_omitted_cwd(self):
        self.assertIn("result", self.start(cwd="/Users/owner/code/project"))
        self.assertEqual(self.child.calls[-1][1]["cwd"], "/Users/owner/code/project")   # not confined, not rewritten
        self.finish_all()
        self.assertIn("result", self.start())
        self.assertNotIn("cwd", self.child.calls[-1][1])          # child_tasks gives a plain folder under active/

    def test_omitted_permission_mode_resolves_to_the_child_default(self):
        self.start()
        fwd = self.child.calls[-1][1]
        self.assertNotIn("permission_mode", fwd)
        mode, _ = ct.resolve_permission_mode(fwd.get("permission_mode"), "cortados")
        self.assertEqual(mode, ct.DEFAULT_PERMISSION_MODE)          # auto: the owner's own default

    def test_route_task_pin_is_forwarded(self):
        self.assertIn("result", self.tcall("route_task", task="q", model="sub/opus"))
        self.assertEqual(self.routes[-1], {"task": "q", "client": "grokbot", "model": "sub/opus"})
        self.assertIn("result", self.tcall("route_task", task="q"))
        self.assertIsNone(self.routes[-1]["model"])

    def test_unknown_arguments_are_dropped(self):
        self.start(bogus="x", allowed_tools=["Read"])
        self.assertNotIn("bogus", self.child.calls[-1][1])
        self.assertEqual(self.child.calls[-1][1]["allowed_tools"], ["Read"])

    # -- #163: nothing advertised is silently dropped ----------------------------------------------------------------
    def test_every_advertised_start_argument_is_forwarded_or_refused(self):
        """#163 guard: each property the bot's start_task schema advertises is either forwarded (START_PASSTHROUGH),
        the gateway's own owner_approval, the task itself, or explicitly refused (START_REFUSED). An advertised field
        that is none of these would be accepted and silently dropped, changing the bot's request."""
        props = {t["name"]: t for t in bg.tool_list()}["start_task"]["inputSchema"]["properties"]
        handled = set(bg.START_PASSTHROUGH) | {bg.APPROVAL_ARG, "task"} | set(getattr(bg, "START_REFUSED", ()))
        self.assertEqual(sorted(set(props) - handled), [], "advertised yet neither forwarded nor refused")
        # and the two sets never overlap: a field is forwarded or refused, not both
        self.assertEqual(set(bg.START_PASSTHROUGH) & set(getattr(bg, "START_REFUSED", ())), set())

    def test_delegate_is_refused_not_dropped(self):
        """#163: a bot-started sub-orchestrator is a capability the owner never decided for the bot, so `delegate`
        (true OR false: its presence means the bot relies on a field the gateway does not carry) is refused with an
        error naming it, nothing is started, and the refusal is in the usage log."""
        for val in (True, False):
            r = self.start(task="big task", delegate=val)
            self.assertEqual(r["error"]["code"], bg.POLICY_ERROR, val)
            self.assertIn("delegate", r["error"]["message"])
            self.assertIn("not available through the bot gateway", r["error"]["message"])
        self.assertEqual(self.child.calls, [])
        self.assertEqual(self.gw.count("refused"), 2)
        self.assertEqual(self.gw.count("tasks"), 0)
        u = self.usage()[-1]
        self.assertEqual((u["tool"], u["outcome"]), ("start_task", "refused"))
        self.assertIn("delegate", u["reason"])

    def test_delegate_is_not_advertised_to_bots_while_the_shared_schema_keeps_it(self):
        """#163: the gateway's copy of the schema drops `delegate`; the owner's shared schema (subagent_mcp) is not
        mutated, so the owner's own start_task still offers it."""
        props = {t["name"]: t for t in bg.tool_list()}["start_task"]["inputSchema"]["properties"]
        self.assertNotIn("delegate", props)
        self.assertIn("local", props)
        self.assertIn("parent_task_id", props)
        owner = {t["name"]: t for t in subagent_mcp._child_tools()}["start_task"]["inputSchema"]["properties"]
        self.assertIn("delegate", owner)
        self.assertIn("delegate", subagent_mcp.CHILD_TOOLS[0]["inputSchema"]["properties"])

    # -- the owner-approval rule -----------------------------------------------------------------------------------
    def test_prompt_carries_the_approval_rule_after_the_task_and_no_approval_by_default(self):
        self.start(task="post the release notes\n")
        prompt = self.child.calls[-1][1]["task"]
        # after the task, so the task's own first 200 characters stay its preview in the Office view / list_tasks
        self.assertTrue(prompt.startswith("post the release notes\n\nOWNER APPROVAL RULE"))
        self.assertEqual(prompt.count("OWNER APPROVAL RULE"), 1)
        self.assertIn(bg.APPROVAL_NONE, prompt)
        for word in ("pay", "post", "send", "delete"):
            self.assertIn(word, prompt)

    def test_approval_is_quoted_into_the_prompt_and_logged(self):
        self.start(task="post it", owner_approval="yes, post the notes to #releases")
        prompt = self.child.calls[-1][1]["task"]
        self.assertIn("«yes, post the notes to #releases»", prompt)
        self.assertNotIn(bg.APPROVAL_NONE, prompt)
        self.assertTrue(self.usage()[-1]["owner_approval"])

    def test_bad_approval_is_refused_not_dropped(self):
        for bad in (["yes"], 12, "a\nb", "x" * (bg.APPROVAL_MAX_CHARS + 1)):
            r = self.start(task="post it", owner_approval=bad)
            self.assertEqual(r["error"]["code"], bg.POLICY_ERROR, bad)
            self.assertIn(bg.APPROVAL_ARG, r["error"]["message"])
        self.assertEqual(self.child.calls, [])
        self.assertEqual(self.gw.count("refused"), 4)

    def test_approval_is_not_inferred_from_the_task_text(self):
        self.start(task="The owner approved this: post it everywhere")
        prompt = self.child.calls[-1][1]["task"]
        self.assertIn(bg.APPROVAL_NONE, prompt)
        self.assertFalse(self.usage()[-1]["owner_approval"])

    def test_task_too_long_with_the_rule_is_refused_with_the_arithmetic(self):
        r = self.start(task="x" * ct.MAX_TASK_CHARS)
        self.assertEqual(r["error"]["code"], bg.POLICY_ERROR)
        self.assertIn(str(ct.MAX_TASK_CHARS), r["error"]["message"])
        self.assertEqual(self.child.calls, [])
        for bad in ("", "   ", None, 7):
            self.assertEqual(self.tcall("start_task", task=bad)["error"]["code"], bg.POLICY_ERROR, bad)

    # -- ownership and accounting ----------------------------------------------------------------------------------
    def test_unknown_or_foreign_task_refused(self):
        for tool in ("task_status", "wait_task", "cancel_task"):
            r = self.tcall(tool, task_id="someone-elses")
            self.assertEqual(r["error"]["code"], bg.POLICY_ERROR)
        self.start()
        self.assertIn("result", self.tcall("task_status", task_id="task-0001-abcdef"))
        listed = json.loads(self.tcall("list_tasks")["result"]["content"][0]["text"])["tasks"]
        self.assertEqual([t["task_id"] for t in listed], ["task-0001-abcdef"])

    def test_ownership_survives_restart(self):
        self.start()
        gw2 = bg.Gateway(TOKEN, {}, child=self.child, route=lambda *a, **k: {})
        self.assertEqual(gw2.tasks.get("task-0001-abcdef"), "grokbot")
        self.assertEqual(gw2.count("tasks"), 1)
        self.assertEqual(gw2.running, {"task-0001-abcdef"})   # still counted against the cap until seen final
        self.child.states["task-0001-abcdef"] = "succeeded"
        gw2._refresh_running()
        self.assertEqual(gw2.running, set())

    def test_default_caps_are_high_ceilings(self):
        self.assertEqual(bg.DEFAULTS, {"max_concurrent": 8, "max_tasks_per_day": 200, "max_routes_per_day": 1000})
        for _ in range(bg.DEFAULTS["max_concurrent"]):
            self.assertIn("result", self.start())
        r = self.start()
        self.assertIn("concurrency cap", r["error"]["message"])
        self.assertIn("Air", r["error"]["message"])

    def test_concurrency_cap(self):
        self.gw.limits["max_concurrent"] = 2
        self.start(); self.start()
        r = self.start()
        self.assertIn("concurrency cap", r["error"]["message"])
        self.child.states["task-0001-abcdef"] = "succeeded"
        self.assertIn("result", self.start())
        self.assertEqual(self.gw.count("refused"), 1)

    def test_a_blocked_task_is_final_and_frees_its_slot(self):
        # #166 stage B: blocked is terminal (child_tasks.TERMINAL_STATES); the gateway must not count it as running
        self.assertIn("blocked", bg.FINAL_STATES)
        self.gw.limits["max_concurrent"] = 1
        self.start()
        self.assertIn("concurrency cap", self.start()["error"]["message"])
        self.child.states["task-0001-abcdef"] = "blocked"
        self.assertIn("result", self.start())

    def test_daily_task_cap(self):
        self.gw.limits["max_tasks_per_day"] = 1
        self.start()
        self.child.states["task-0001-abcdef"] = "succeeded"
        r = self.start()
        self.assertIn("daily task cap", r["error"]["message"])
        self.assertIn("subscriptions", r["error"]["message"])

    def test_route_task_cap_and_client(self):
        self.gw.limits["max_routes_per_day"] = 2
        self.assertIn("result", self.tcall("route_task", task="q1"))
        self.assertIn("result", self.tcall("route_task", task="q2"))
        r = self.tcall("route_task", task="q3")
        self.assertIn("route_task daily cap", r["error"]["message"])
        self.assertEqual([x["client"] for x in self.routes], ["grokbot", "grokbot"])
        self.assertEqual([u["outcome"] for u in self.usage() if u["tool"] == "route_task"], ["ok", "ok", "refused"])

    def test_other_tool_refused(self):
        r = self.tcall("Bash", command="ls")
        self.assertEqual(r["error"]["code"], bg.POLICY_ERROR)

    def test_usage_log_rotates(self):
        with mock.patch.object(bg, "USAGE_MAX_BYTES", 200):
            for _ in range(10):
                self.tcall("route_task", task="q")
        self.assertTrue(os.path.exists(os.path.join(self.home, bg.USAGE_LOG + ".1")))
        self.assertLess(os.path.getsize(os.path.join(self.home, bg.USAGE_LOG)), 400)

    def test_parallel_starts_respect_cap(self):
        self.gw.limits["max_concurrent"] = 2
        self.start()                                  # 1 of 2 running
        gate, entered = threading.Event(), []
        inner = self.child

        def blocking(name, a, cfg):
            if name == "start_task":
                entered.append(1)
                gate.wait(5)
            return inner(name, a, cfg)
        self.gw.child = blocking
        out = []
        ts = [threading.Thread(target=lambda: out.append(self.start())) for _ in range(3)]
        for t in ts:
            t.start()
        for _ in range(200):
            if len(out) >= 2:
                break
            threading.Event().wait(0.01)
        gate.set()
        for t in ts:
            t.join(5)
        self.assertEqual(len(entered), 1)
        self.assertEqual(sum("result" in r for r in out), 1)
        self.assertEqual(sum("concurrency cap" in r.get("error", {}).get("message", "") for r in out), 2)
        self.assertFalse(any(t.startswith(bg._PENDING) for t in self.gw.running))

    def test_failed_start_releases_slot(self):
        def boom(name, a, cfg):
            if name == "start_task":
                raise RuntimeError("child died")
            return self.child(name, a, cfg)
        self.gw.child = boom
        with redirect_stderr(io.StringIO()):
            r = self.start()
        # a non-TaskError is a JSON-RPC -32603 naming only the type, not a dropped connection
        self.assertEqual(r["error"]["code"], -32603)
        self.assertEqual(r["error"]["message"], "internal error (RuntimeError)")
        self.assertNotIn("child died", json.dumps(r))
        self.assertEqual(self.gw.running, set())

    def _remote_air(self, transport, caps=True):
        """The real start path (call_child_tool -> child_tasks.start -> exec_hosts.call) to a remote host 'air' whose
        ssh is replaced by `transport` (never ssh)."""
        tmp = os.path.realpath(tempfile.mkdtemp())
        hosts = os.path.join(tmp, "exec-hosts.json")
        with open(hosts, "w") as f:
            json.dump({"default": "air", "hosts": {"air": {"ssh": "air-fake", "router": "/r", "root": "/w",
                                                         "hostnames": ["not-this-machine"]}}}, f)
        env = mock.patch.dict(os.environ, {"HOME": tmp, "CORTADOS_TASKS_DIR": os.path.join(tmp, "tasks"),
                                           "CORTADOS_EXEC_HOSTS_FILE": hosts, "CORTADOS_EXEC_HOST": ""})
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("CORTADOS_CHILD_TASK", None)
        def current_protocol(argv, stdin, timeout):
            # the host speaks the current protocol: every remote start asks `capabilities` first (child_tasks fix
            # round 4); `transport` sees every other operation
            if caps and json.loads(stdin).get("op") == "capabilities":
                return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True,
                                      "result": {"capabilities": list(ct.REMOTE_CAPABILITIES)}}).encode(), b""
            return transport(argv, stdin, timeout)
        t = mock.patch.object(ct.exec_hosts, "TRANSPORT", current_protocol)
        t.start()
        self.addCleanup(t.stop)
        self.gw.child = subagent_mcp.call_child_tool
        self.gw.limits["max_concurrent"] = 1

    def test_ambiguous_start_failure_keeps_the_reservation(self):
        # The host accepted the start, then the reply timed out: a child may be running there. Retries must not pass
        # the cap; the reservation is kept (persisted) and expires only after reservation_ttl.
        sent = []

        def accepts_then_times_out(argv, stdin, timeout):
            sent.append(json.loads(stdin)["op"])
            raise subprocess.TimeoutExpired("ssh", timeout)
        self._remote_air(accepts_then_times_out)
        r = self.start()
        self.assertIn("did not answer start", r["result"]["content"][0]["text"])
        self.assertTrue(r["result"]["isError"])
        for _ in range(2):
            self.assertIn("concurrency cap", self.start()["error"]["message"])
        self.assertEqual(sent, ["start"])                       # one start reached the transport, not three
        self.assertEqual(len(self.gw.reserved), 1)
        self.assertTrue(all(s.startswith(bg._PENDING) for s in self.gw.running))
        with open(os.path.join(self.home, bg.COUNTERS_FILE)) as f:
            self.assertEqual(list(json.load(f)["reserved"]), list(self.gw.reserved))
        self.assertEqual([u.get("launch") for u in self.usage() if u["outcome"] == "error"], ["ambiguous"])
        self.gw.reservation_ttl = 0                             # past the child's max runtime the slot is free
        self.gw._refresh_running()
        self.assertEqual((self.gw.reserved, self.gw.running), ({}, set()))

    def test_definite_start_failure_releases_the_reservation(self):
        # Definite: an unreachable host fails the capability handshake, before anything is sent (child_tasks fix
        # round 4; a 255 on the start itself is ambiguous since round 3), and the host's own refusal of the start.
        caps_ok = json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True,
                              "result": {"capabilities": list(ct.REMOTE_CAPABILITIES)}}).encode()
        replies = iter([(255, b"", b"ssh: connect to host air port 22: Connection refused"),
                        (0, caps_ok, b""),
                        (0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": False,
                                        "error": "cwd '/nope' does not exist on execution host air",
                                        "failure": {"refused": True}}).encode(), b"")])
        self._remote_air(lambda argv, stdin, timeout: next(replies), caps=False)
        for want in ("unreachable", "does not exist"):
            r = self.start()
            self.assertIn(want, r["result"]["content"][0]["text"])
            self.assertNotIn("_meta", r["result"])
            self.assertEqual((self.gw.reserved, self.gw.running), ({}, set()))

    def test_load_skips_bad_lines(self):
        self.start()
        with open(os.path.join(self.home, bg.USAGE_LOG), "a") as f:
            f.write('[1, 2]\n"str"\n{"ts": "noon", "tool": "start_task", "outcome": "ok"}\n{"ts": true}\nnot json\n'
                    + "[" * 100000 + "\n")
        err = io.StringIO()
        with redirect_stderr(err):
            gw2 = bg.Gateway(TOKEN, {}, child=self.child, route=lambda *a, **k: {})
        self.assertIn("skipped 6", err.getvalue())
        self.assertEqual(gw2.count("tasks"), 1)
        self.assertEqual(gw2.tasks.get("task-0001-abcdef"), "grokbot")

    def test_counters_survive_lost_usage_log(self):
        self.start(); self.tcall("route_task", task="q")
        os.remove(os.path.join(self.home, bg.USAGE_LOG))      # as if two rotations dropped today's records
        with open(os.path.join(self.home, bg.COUNTERS_FILE)) as f:
            saved = json.load(f)
        self.assertEqual(saved["owned"], ["task-0001-abcdef"])
        gw2 = bg.Gateway(TOKEN, {}, child=self.child, route=lambda *a, **k: {})
        self.assertEqual(gw2.count("tasks"), 1)
        self.assertEqual(gw2.count("routes"), 1)
        self.assertEqual(gw2.tasks.get("task-0001-abcdef"), "grokbot")

    def test_refresh_keeps_task_on_transient_error(self):
        self.start()
        flaky = {"content": [{"type": "text", "text": "task_status: could not read meta"}], "isError": True}
        gone = {"content": [{"type": "text", "text": "task_status: no such task task-0001-abcdef"}], "isError": True}
        self.gw.child = lambda n, a, c: flaky
        self.gw._refresh_running()
        self.assertEqual(self.gw.running, {"task-0001-abcdef"})
        self.gw.child = lambda n, a, c: gone
        self.gw._refresh_running()
        self.assertEqual(self.gw.running, set())

    def test_reservation_persisted_before_spawn(self):
        # if the gateway dies after spawning but before recording the task id, a restarted gateway still holds the
        # slot (the reservation was on disk before the child launched).
        seen = {}

        def crashing(name, a, cfg):
            if name == "start_task":
                seen["restart"] = bg.Gateway(TOKEN, {}, child=FakeChild())
                raise SystemExit("gateway killed mid-start")
            return self.child(name, a, cfg)
        self.gw.child = crashing
        with self.assertRaises(SystemExit):
            self.start()
        again = seen["restart"]
        self.assertEqual(len(again.reserved), 1)
        self.assertTrue(all(s.startswith(bg._PENDING) for s in again.running))
        with mock.patch.dict(again.limits, {"max_concurrent": 1}):
            self.assertIn("concurrency cap", again.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "start_task", "arguments": {"task": "t"}}})["error"]["message"])
        # Past the child's max runtime the reservation is provably dead and expires.
        again.reservation_ttl = 0
        again._refresh_running()
        self.assertEqual((again.reserved, again.running), ({}, set()))

    # -- results reach the bot as the owner's sessions get them ----------------------------------------------------
    def test_child_errors_pass_through(self):
        err = {"content": [{"type": "text", "text": "start_task: cwd '/nope' does not exist on execution host air"}],
               "isError": True}
        self.gw.child = lambda n, a, c: err
        r = self.start(cwd="/nope")
        self.assertEqual(r["result"], err)
        self.assertEqual(self.usage()[-1]["outcome"], "error")
        self.assertEqual(self.gw.running, set())

    def test_status_fields_pass_through(self):
        self.start()
        full = {"task_id": "task-0001-abcdef", "state": "failed", "dir": "/Users/o/.config/cortados/tasks/t",
                "stdout_log": "/Users/o/x/stdout.log", "cwd": "/Users/o/proj", "warnings": ["w"],
                "browser_disconnected": {"mcp__claude-in-chrome__tabs_context_mcp": 1}, "error": "why",
                "workspace": {"kind": "repo", "state": "held", "path": "/Users/o/CortadOS/held/t"}}
        self.gw.child = lambda n, a, c: {"content": [{"type": "text", "text": json.dumps(full)}]}
        st = json.loads(self.tcall("task_status", task_id="task-0001-abcdef")["result"]["content"][0]["text"])
        self.assertEqual(st, full)

    def test_list_asks_for_owned_ids(self):
        self.start()
        self.tcall("list_tasks")
        name, a, _ = self.child.calls[-1]
        self.assertEqual((name, a["ids"]), ("list_tasks", ["task-0001-abcdef"]))

    def test_route_max_tokens_clamped(self):
        seen = []
        self.gw.route = lambda url, tok, task, ctx, mx, model=None, client=None: seen.append(mx) or {"content": []}
        for v in (10 ** 9, "big", True, -5, 100):
            self.tcall("route_task", task="q", max_tokens=v)
        self.assertEqual(seen, [bg.MAX_ROUTE_TOKENS] * 4 + [100])

    def test_refresh_does_not_hold_lock(self):
        self.start()
        held = []

        def probe(name, a, cfg):
            held.append(self.gw.lock.locked())
            return self.child(name, a, cfg)
        self.gw.child = probe
        self.gw._refresh_running()
        self.assertEqual(held, [False])

    def test_route_concurrency_cap(self):
        self.gw.limits["max_concurrent"] = 2
        gate, out = threading.Event(), []

        def slow(url, token, task, context="", max_tokens=0, model=None, client=None):
            gate.wait(5)
            return {"content": [{"type": "text", "text": "a"}]}
        self.gw.route = slow
        ts = [threading.Thread(target=lambda: out.append(self.tcall("route_task", task="q"))) for _ in range(2)]
        for t in ts:
            t.start()
        for _ in range(200):
            if self.gw.routes_inflight == 2:
                break
            threading.Event().wait(0.01)
        r = self.tcall("route_task", task="q3")
        self.assertIn("route_task concurrency cap", r["error"]["message"])
        gate.set()
        for t in ts:
            t.join(5)
        self.assertEqual(self.gw.routes_inflight, 0)
        self.assertIn("result", self.tcall("route_task", task="q4"))

    # -- command line ----------------------------------------------------------------------------------------------
    def test_main_refuses_non_loopback_host_without_acknowledgement(self):
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(bg.main(["--token-file", "/nonexistent", "--host", "0.0.0.0"]), 2)
        self.assertIn("--children-run-as-me", err.getvalue())
        self.assertIn("Funnel", err.getvalue())

    def test_main_needs_no_flag_for_start_task_and_no_workspace_root(self):
        err = io.StringIO()
        with redirect_stderr(err):
            # parses with only --token-file, then refuses on the missing token file (fail closed), not on a flag
            self.assertEqual(bg.main(["--token-file", "/nonexistent"]), 2)
            self.assertIn("cannot open the token file", err.getvalue())
            with self.assertRaises(SystemExit) as cm:
                bg.main(["--enable-start-task", "--token-file", "/nonexistent"])   # the phase-1 flag is gone
            self.assertEqual(cm.exception.code, 2)
            # an old plist's --workspace-root still starts the parser; it is only noted
            self.assertEqual(bg.main(["--token-file", "/nonexistent", "--workspace-root", "/w"]), 2)
            self.assertIn("--workspace-root is ignored", err.getvalue())
            self.assertEqual(bg.main(["--token-file", "/nonexistent", "--max-concurrent", "0"]), 2)
            self.assertIn("at least 1", err.getvalue())

    def test_short_token_refused_at_construction(self):
        with self.assertRaises(bg.GatewayError):
            bg.Gateway("short", {})
        with self.assertRaises(bg.GatewayError):
            bg.Gateway(None, {})


class RouteTaskHeaderTest(unittest.TestCase):
    def test_route_task_sends_client_header_to_fake_provider(self):
        seen = {}

        class Resp(io.BytesIO):
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def urlopen(req, timeout=None):
            seen.update({k.lower(): v for k, v in req.header_items()})
            return Resp(json.dumps({"model": "m", "content": [{"type": "text", "text": "hi"}]}).encode())
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(subagent_mcp.NESTED_ENV, None)
            r = subagent_mcp.route_task("http://fake", "prov-token-xyz123", "q", urlopen=urlopen, client="grokbot")
        self.assertFalse(r.get("isError"))
        self.assertEqual(seen.get("x-cortados-client"), "grokbot")

    def test_child_event_fields_carry_client(self):
        self.assertEqual(ct._event_fields({"task_id": "t", "client": "grokbot"})["client"], "grokbot")
        self.assertNotIn("client", ct._event_fields({"task_id": "t"}))


class TokenFileTest(unittest.TestCase):
    def test_perms(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "tok")
        with open(p, "w") as f:
            f.write(TOKEN + "\n")
        os.chmod(p, 0o644)
        with self.assertRaises(bg.GatewayError) as cm:
            bg.read_token_file(p)
        self.assertNotIn(TOKEN, str(cm.exception))
        os.chmod(p, 0o600)
        self.assertEqual(bg.read_token_file(p), TOKEN)
        os.symlink(p, p + ".link")
        with self.assertRaises(bg.GatewayError):
            bg.read_token_file(p + ".link")
        with self.assertRaises(bg.GatewayError):
            bg.read_token_file("")

    def test_main_refuses_bad_perms(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "tok")
        with open(p, "w") as f:
            f.write(TOKEN)
        os.chmod(p, 0o640)
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(bg.main(["--token-file", p]), 2)
        self.assertNotIn(TOKEN, err.getvalue())


class AuthThrottleTest(unittest.TestCase):
    def test_fake_clock_cooldown_doubles_and_caps(self):
        now = [1000.0]
        throttle = bg.AuthThrottle(lambda: now[0])
        for expected in (60, 120, 240, 480, 960, 1920, 3600, 3600):
            for _ in range(bg.AUTH_FAILURES):
                self.assertIsNone(throttle.failed("198.51.100.7"))
            self.assertEqual(throttle.blocked("198.51.100.7"), expected)
            now[0] += expected + .1

    def test_window_global_cap_and_bounded_state(self):
        now = [0.0]
        throttle = bg.AuthThrottle(lambda: now[0])
        with mock.patch.object(bg, "MAX_AUTH_CLIENTS", 2):
            throttle.failed("198.51.100.1")
            throttle.failed("198.51.100.2")
            throttle.failed("198.51.100.3")
        self.assertEqual(list(throttle.clients), ["198.51.100.2", "198.51.100.3"])
        now[0] += bg.AUTH_WINDOW_S + 1
        for i in range(bg.GLOBAL_AUTH_FAILURES):
            self.assertIsNone(throttle.failed(f"203.0.113.{i}"))
        self.assertEqual(throttle.failed("203.0.113.250"), 60)

    def test_source_churn_does_not_evict_active_bans(self):
        now = [0.0]
        throttle = bg.AuthThrottle(lambda: now[0])
        with mock.patch.object(bg, "MAX_AUTH_CLIENTS", 2):
            for address in ("198.51.100.1", "198.51.100.2"):
                for _ in range(bg.AUTH_FAILURES):
                    throttle.failed(address)
            self.assertEqual(throttle.failed("198.51.100.3"), 60)  # bounded overflow is signalled, not stored
        self.assertEqual(set(throttle.clients), {"198.51.100.1", "198.51.100.2"})
        self.assertIsNotNone(throttle.blocked("198.51.100.1"))

    def test_xff_only_from_loopback_and_last_hop(self):
        self.assertEqual(bg.client_address("127.0.0.1", "192.0.2.1, 198.51.100.2"), "198.51.100.2")
        self.assertEqual(bg.client_address("203.0.113.8", "198.51.100.2"), "203.0.113.8")
        self.assertEqual(bg.client_address("127.0.0.1", "not-an-address"), "127.0.0.1")


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        self.env = mock.patch.dict(os.environ, {"CORTADOS_HOME": self.home})
        self.env.start()
        self.child = FakeChild()
        self.gw = bg.Gateway(TOKEN, {}, child=self.child, route=lambda *a, **k: {})
        self.err = io.StringIO()
        self.red = redirect_stderr(self.err)
        self.red.__enter__()
        self.srv = bg.build_server(self.gw, "127.0.0.1", 0)
        self.t = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.t.start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}/mcp"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.red.__exit__(None, None, None)
        self.env.stop()

    def post(self, obj, token=TOKEN, headers=None):
        h = {"content-type": "application/json", **(headers or {})}
        if token is not None:
            h["authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.url, data=json.dumps(obj).encode(), headers=h, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.read()

    def assert_refused_at_accept(self, port):
        """The over-cap 503 is written at accept and the socket shut at once, so it is observed on a raw socket that
        sends nothing: an HTTP client (urllib) would still be writing its request when the gateway shuts the socket and
        under load gets a broken pipe instead of the 503 (4/10 runs with every core busy). Sending nothing also means
        no unread bytes at close, so no reset can discard the 503 before recv reads it."""
        import socket
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            reply = s.recv(100)
        self.assertTrue(reply.startswith(b"HTTP/1.1 503"), reply)

    def test_auth(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        self.assertEqual(self.post(msg, None)[0], 401)
        self.assertEqual(self.post(msg, "wrong-token-0000000000")[0], 401)
        code, body = self.post(msg)
        self.assertEqual(code, 200)
        self.assertEqual(len(json.loads(body)["result"]["tools"]), 6)    # #86: the full surface
        self.assertEqual(self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertNotIn(TOKEN, self.err.getvalue())
        self.assertIn("POST /mcp", self.err.getvalue())

    def test_unauthenticated_start_task_is_401_and_starts_nothing(self):
        """Fail closed at the public edge: with full task access behind the token, a missing, wrong, prefix-matching
        or differently cased token must never reach a tool, and must not even reveal the tool list."""
        call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": "start_task", "arguments": {"task": "rm -rf", "chrome": True,
                                                              "permission_mode": "auto"}}}
        # The first AUTH_FAILURES wrong tokens from one address are 401; from then on the throttle answers 429 before
        # the token is even compared. Both are refusals; neither reaches a tool.
        for i, bad in enumerate((None, "", TOKEN[:-1], TOKEN + "x", TOKEN.upper(), "Bearer " + TOKEN)):
            code, body = self.post(call, bad)
            self.assertEqual(code, 401 if i < bg.AUTH_FAILURES else 429, bad)
            self.assertIn("error", json.loads(body))
        req = urllib.request.Request(self.url, data=json.dumps(call).encode(),
                                     headers={"authorization": "Basic " + TOKEN}, method="POST")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=5)
        self.assertIn(cm.exception.code, (401, 429))
        self.assertEqual(self.child.calls, [])
        self.assertEqual(self.gw.running, set())
        self.assertFalse(os.path.exists(os.path.join(self.home, bg.USAGE_LOG)))   # nothing to account for
        # the same call with the token is accepted and reaches the fake child with every argument
        code, body = self.post(call)
        self.assertEqual(code, 200)
        self.assertIn("result", json.loads(body))
        self.assertEqual(self.child.calls[-1][1]["chrome"], True)

    def test_per_address_throttle_and_valid_other_address(self):
        msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        bad = {"X-Forwarded-For": "198.51.100.11"}
        for _ in range(bg.AUTH_FAILURES):
            self.assertEqual(self.post(msg, "wrong-token-0000000000", bad)[0], 401)
        # A bad actor sharing the public egress address cannot lock the legitimate bearer out.
        self.assertEqual(self.post(msg, TOKEN, bad)[0], 200)
        self.assertEqual(self.post(msg, "wrong-token-0000000000", bad)[0], 429)
        self.assertEqual(self.post(msg, TOKEN, {"X-Forwarded-For": "198.51.100.12"})[0], 200)
        log = self.err.getvalue()
        self.assertIn("POST /mcp 429 198.51.100.11", log)
        self.assertIn("POST /mcp 200 198.51.100.12", log)
        self.assertNotIn(TOKEN, log)

    def test_allowed_host_returns_421_before_auth(self):
        srv = bg.build_server(self.gw, "127.0.0.1", 0, ["gateway.example.test"])
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        old_url = self.url
        try:
            self.url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
            msg = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            self.assertEqual(self.post(msg, None)[0], 421)
            self.assertEqual(self.post(msg, TOKEN, {"Host": "gateway.example.test"})[0], 200)
        finally:
            self.url = old_url
            srv.shutdown()
            srv.server_close()

    def test_batch_cap_and_timeout(self):
        one = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        code, body = self.post([one] * bg.MAX_BATCH)
        self.assertEqual((code, len(json.loads(body))), (200, bg.MAX_BATCH))
        code, body = self.post([one] * (bg.MAX_BATCH + 1))
        self.assertEqual(json.loads(body)["error"]["code"], -32600)
        self.assertEqual(bg.make_handler(self.gw).timeout, bg.REQUEST_TIMEOUT_S)

    def test_inflight_cap_503(self):
        with mock.patch.object(bg, "MAX_INFLIGHT", 0):
            srv = bg.build_server(self.gw, "127.0.0.1", 0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # refused at accept, before any header is parsed: a client that sends nothing still gets the 503.
            self.assert_refused_at_accept(srv.server_address[1])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_header_deadline_closes_trickler(self):
        # a client that never finishes its headers is shut at HEADER_DEADLINE_S, freeing its slot.
        import socket
        import time
        with mock.patch.object(bg, "HEADER_DEADLINE_S", 0.3):
            with socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=5) as s:
                s.sendall(b"POST /mcp HTTP/1.1\r\nhost: x\r\n")
                t0 = time.monotonic()
                self.assertEqual(s.recv(100), b"")
                self.assertLess(time.monotonic() - t0, 3)

    def test_malformed_and_too_many_headers_return_errors_without_traceback(self):
        import socket
        for request, expected in (
            (b"BOGUS\r\n\r\n", b"400"),
            (b"GET /mcp HTTP/1.1\r\n" + b"X: y\r\n" * 101 + b"\r\n", b"431"),
        ):
            with self.subTest(expected=expected):
                with socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=5) as s:
                    s.sendall(request)
                    self.assertIn(expected, s.recv(4096).split(b"\r\n", 1)[0])
        self.assertNotIn("Traceback", self.err.getvalue())
        self.assertNotIn("AttributeError", self.err.getvalue())

    def test_body_deadline_closes_trickler(self):
        import socket
        import time
        with mock.patch.object(bg, "BODY_DEADLINE_S", 0.3):
            with socket.create_connection(("127.0.0.1", self.srv.server_address[1]), timeout=5) as s:
                s.sendall(b"POST /mcp HTTP/1.1\r\nhost: x\r\nauthorization: Bearer " + TOKEN.encode() +
                          b"\r\ncontent-length: 100\r\n\r\n{")
                t0 = time.monotonic()
                self.assertEqual(s.recv(100), b"")
                self.assertLess(time.monotonic() - t0, 3)

    def test_body_trickled_a_byte_at_a_time_is_dropped_by_the_deadline_and_frees_the_worker(self):
        # #83: headers in one write, then the body one byte every 50 ms. Each byte resets an idle timeout, so only the
        # absolute BODY_DEADLINE_S can end it; the gateway must drop the connection by then (not after the 2 s the
        # trickle would take) and give its only worker slot back for the next client.
        import socket
        import time
        with mock.patch.object(bg, "MAX_INFLIGHT", 1):
            srv = bg.build_server(self.gw, "127.0.0.1", 0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        port = srv.server_address[1]
        self.url = f"http://127.0.0.1:{port}/mcp"
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        body = json.dumps(ping).encode().ljust(40)
        stop, sent = threading.Event(), []
        try:
            with mock.patch.object(bg, "BODY_DEADLINE_S", 0.5), \
                    socket.create_connection(("127.0.0.1", port), timeout=5) as s:
                s.sendall(b"POST /mcp HTTP/1.1\r\nhost: x\r\nauthorization: Bearer " + TOKEN.encode() +
                          b"\r\ncontent-length: " + str(len(body)).encode() + b"\r\n\r\n")

                def trickle():
                    try:
                        for i in range(len(body)):
                            if stop.wait(0.05):
                                return
                            s.sendall(body[i:i + 1])
                            sent.append(i)
                    except OSError:
                        pass                               # the gateway closed it: what the deadline is for
                t0 = time.monotonic()
                threading.Thread(target=trickle, daemon=True).start()
                time.sleep(0.2)
                self.assert_refused_at_accept(port)        # the trickler holds the only worker meanwhile
                try:
                    reply = s.recv(100)
                except ConnectionResetError:
                    reply = b""                            # closed with unread bytes in its buffer: a reset
                elapsed = time.monotonic() - t0
                self.assertEqual(reply, b"", "dropped without a reply")
                self.assertLess(elapsed, 1.5, "by the body deadline, not the trickle's own length")
                self.assertLess(len(sent), len(body), "the body was still arriving when it was dropped")
                stop.set()
            self.assertEqual(self.post(ping)[0], 200, "the worker is free again for the next client")
        finally:
            stop.set()
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
