"""Task run export (#91): the finalized, redacted, append-only record of each child run, for Grounds to capture.
Fakes only (the fake claude of tests/test_child_tasks.py, a throwaway CORTADOS_HOME and tasks dir): no real child, no
provider, never ~/.cortados."""
import io
import json
import os
import signal
import stat
import subprocess
import sys
import time
import unittest
from unittest import mock

from cortados_router import child_tasks as ct
from tests.test_child_tasks import ChildTaskBase, _events, _load, _wait_file

TOKEN = "tok-test-000000001"            # the fixture's provider token: the child's ANTHROPIC_AUTH_TOKEN


def _wait_export(d, timeout=30):
    """result.json once the runner has recorded its export (it is written right after the final result)."""
    end = time.time() + timeout
    while time.time() < end:
        try:
            res = _load(os.path.join(d, "result.json"))
            if "export" in res:
                return res
        except (FileNotFoundError, ValueError):
            pass
        time.sleep(0.05)
    raise AssertionError("the runner recorded no export")


class TaskExportTests(ChildTaskBase):
    def test_result_caps_denials_but_export_keeps_all_and_late_policy(self):
        tid, d = self._manual_task("stream-export")
        events = []
        listed = []
        for i in range(60):
            tool_id = "denial_%d" % i
            listed.append({"tool_use_id": tool_id, "tool_name": "Bash", "tool_input": {"command": "check"}})
            events.append({"type": "system", "subtype": "permission_denied", "tool_use_id": tool_id,
                           "tool_name": "Bash", "decision_reason_type": "classifier",
                           "decision_reason": ("Data Exfiltration: blocked" if i == 59 else "Classifier unavailable")})
        output = {"type": "result", "subtype": "success", "is_error": False,
                  "result": "done", "permission_denials": listed}
        events.append(output)
        def summary(path, cwd):
            with open(path, "w") as f:
                for event in events:
                    f.write(json.dumps(event) + "\n")
            return real_summary(path, cwd)
        real_summary = ct.summarize_stream
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        with mock.patch.object(ct, "summarize_stream", side_effect=summary):
            self.assertEqual(ct._run(d), 0)
        res = _load(os.path.join(d, "result.json"))
        self.assertEqual(len(res["activity"]["denials"]), 50)
        self.assertEqual(ct.classify(res), "blocked")
        self.assertEqual(ct.blocked_cause(res), "policy")
        status = {}
        ct._activity(status, res.get("output"), res["activity"], {})
        self.assertEqual(status["denials"]["total"], 60)
        self.assertEqual(status["denials"]["by_cause"]["policy"], 1)
        [rec] = self.records()
        self.assertEqual(len(rec["denials"]["items"]), 60)
        self.assertEqual(rec["denials"]["total"], 60)
        self.assertEqual(rec["blocked_by"], "policy")
        # A later prune/recovery export has only the capped result, but the redacted stream is retained.
        rebuilt = ct.build_export_record(d, _load(os.path.join(d, "meta.json")), res, ct.Redactor([TOKEN]), None)
        self.assertEqual(len(rebuilt["denials"]["items"]), 60)
        self.assertEqual(rebuilt["denials"]["by_cause"], rec["denials"]["by_cause"])
        with mock.patch.object(ct, "summarize_stream", return_value={"denials": []}):
            with self.assertRaises(ValueError):
                ct.build_export_record(d, {}, res, ct.Redactor([TOKEN]), None)

    def test_recovery_projects_all_denials(self):
        tid, d = self._manual_task("stream-export")
        meta = {"task_id": tid, "cwd": self.work, "started_at": 1,
                "cred_fingerprints": ct.credential_fingerprints([TOKEN])}
        ct._write_json(os.path.join(d, "meta.json"), meta)
        events, listed = [], []
        for i in range(60):
            tool_id = "recover_%d" % i
            listed.append({"tool_use_id": tool_id, "tool_name": "Bash",
                           "tool_input": {"command": TOKEN + "x" * 10000}})
            events.append({"type": "system", "subtype": "permission_denied",
                           "tool_use_id": tool_id, "tool_name": "Bash",
                           "decision_reason_type": "classifier",
                           "decision_reason": "Data Exfiltration: blocked" if i == 59 else "Classifier unavailable"})
        output = {"type": "result", "subtype": "success", "is_error": False,
                  "result": "done", "permission_denials": listed}
        events.append(output)
        with open(os.path.join(d, "stdout.log"), "w") as f:
            f.write("\n".join(json.dumps(e) for e in events) + "\n")
        with open(os.path.join(d, "stderr.log"), "w") as f:
            f.write(TOKEN)
        res = {"exit_code": 0, "ended_at": 2, "output": {"type": "result", "is_error": False,
                                                                        "result": "done"},
               "logs_unredacted": True}
        ct._write_json(os.path.join(d, "result.json"), res)
        st = ct.status(tid, red=ct.Redactor([TOKEN]))
        disk = _load(os.path.join(d, "result.json"))
        self.assertEqual(len(disk["activity"]["denials"]), ct.MAX_ACTIVITY_PATHS)
        self.assertNotIn("policy_inputs", disk["activity"])
        self.assertEqual(disk["activity"]["denial_counts"]["total"], 60)
        self.assertEqual(disk["activity"]["denial_counts"]["by_cause"]["policy"], 1)
        self.assertEqual((st["state"], st["blocked_by"], st["needs_owner"]), ("blocked", "policy", True))
        actions = _load(os.path.join(d, ct.OWNER_ACTIONS_FILE))
        self.assertEqual(actions, disk["owner_actions"])
        # Two callers can both have read the original unredacted recovery record.
        from concurrent.futures import ThreadPoolExecutor
        def recover(_):
            snapshot = json.loads(json.dumps(res))
            self.assertTrue(ct._release_recovered_logs(d, meta, snapshot, ct.Redactor([TOKEN])))
            return snapshot["owner_actions"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            projections = list(pool.map(recover, range(2)))
        self.assertEqual(projections, [actions, actions])
        self.assertEqual(recover(0), actions)
        self.assertEqual(_load(os.path.join(d, ct.OWNER_ACTIONS_FILE)), actions)
        self.assertEqual([a["tool_use_id"] for a in actions], ["recover_59"])
        self.assertEqual(actions[0]["input"],
                         {"command": "***" + "x" * (ct.OWNER_ACTION_INPUT_CHARS - 3)})
        self.assertTrue(st["export"]["ok"], st["export"])
        rebuilt = ct.build_export_record(d, meta, disk, ct.Redactor([TOKEN]), None)
        self.assertEqual(rebuilt["denials"]["total"], 60)
        self.assertEqual(len(rebuilt["denials"]["items"]), 60)
        with mock.patch.object(ct, "summarize_stream", return_value={"denials": []}):
            with self.assertRaises(ValueError):
                ct.build_export_record(d, meta, disk, ct.Redactor([TOKEN]), None)
        self.assertNotIn(TOKEN, json.dumps([disk, st, actions, rebuilt, self.records()]))
        # A genuine crashed runner's error still wins, with the cause retained.
        disk["error"] = "runner crashed"
        self.assertEqual((ct.classify(disk), ct._blocked_fields(disk)["blocked_by"]), ("failed", "policy"))

    def test_owner_action_projection_is_stable_and_preserves_decisions(self):
        from concurrent.futures import ThreadPoolExecutor
        tid, d = self._manual_task("stream-export")
        denials = [{"cause": "policy", "tool": "Bash", "tool_use_id": v}
                   for v in ("same", "same", None, None)]
        def project(_):
            res = {"exit_code": 0, "activity": {"denials": denials, "policy_inputs": {}}}
            ct._project_result_activity(d, res, self.work, ct.Redactor())
            return res["owner_actions"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = list(pool.map(project, range(2)))
        self.assertEqual(first, second)
        self.assertEqual(first, _load(os.path.join(d, ct.OWNER_ACTIONS_FILE)))
        self.assertEqual(len({a["id"] for a in first}), 4)
        first[0]["decision"] = "approved"
        first[0]["recorded"] = "keep this entry"
        ct._write_json(os.path.join(d, ct.OWNER_ACTIONS_FILE), first)
        self.assertEqual(project(0), first)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(d, ct.OWNER_ACTIONS_FILE)).st_mode), 0o600)

    def test_corrupt_owner_actions_do_not_break_status_or_watch(self):
        cases = [b"{", b"42", b"{}", b"[null, 42, []]",
                 b'[{"decision":"approved"}]', b'[{"id":42,"decision":"approved"}]',
                 b" " * (1024 * 1024 + 1), b"\xff", b"[" * 2000 + b"]" * 2000,
                 json.dumps([{"id": "retained", "decision": "rejected"}, None]).encode()]
        for raw in cases:
            for entrypoint in ("status", "watch"):
                with self.subTest(raw=raw[:80], entrypoint=entrypoint):
                    tid, d = self._manual_task("stream-export")
                    ct._write_json(os.path.join(d, "meta.json"),
                                   {"task_id": tid, "cwd": self.work, "cred_fingerprints": []})
                    res = {"exit_code": 0, "ended_at": 2, "logs_unredacted": True,
                           "output": {"type": "result", "result": "done"},
                           "activity": {"denials": [{"cause": "policy", "tool": "Bash",
                                                    "tool_use_id": "denied"}]}}
                    ct._write_json(os.path.join(d, "result.json"), res)
                    path = os.path.join(d, ct.OWNER_ACTIONS_FILE)
                    with open(path, "wb") as f:
                        f.write(raw)
                    if entrypoint == "status":
                        row = ct.status(tid)
                    else:
                        buf = io.StringIO()
                        self.assertEqual(ct.watch([tid], out=buf, interval_s=0.1), 1)
                        row = json.loads(buf.getvalue())
                    self.assertEqual(row["state"], "blocked")
                    self.assertTrue(row["needs_owner"])
                    actions = _load(path)
                    self.assertIsNone(actions[0]["decision"])
                    if b"retained" in raw:
                        self.assertEqual(actions[-1], {"id": "retained", "decision": "rejected"})
                    else:
                        self.assertEqual(len(actions), 1)
                    with open(path + ".corrupt", "rb") as f:
                        self.assertEqual(f.read(), raw)
                    self.assertEqual(stat.S_IMODE(os.stat(path + ".corrupt").st_mode), 0o600)
                    self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

    def test_owner_action_hash_collisions_are_resolved_stably(self):
        tid, d = self._manual_task("stream-export")
        denials = [{"cause": "policy", "tool_use_id": v} for v in ("a", "b", None, None)]
        with mock.patch.object(ct.hashlib, "sha256") as digest:
            digest.return_value.hexdigest.return_value = "0" * 64
            first = ct._owner_actions(d, denials, {}, self.work, ct.Redactor())
            second = ct._owner_actions(d, denials, {}, self.work, ct.Redactor())
        self.assertEqual(first, second)
        self.assertEqual([a["id"] for a in first], ["00000000", "00000001", "00000002", "00000003"])

    def test_released_logs_survive_credential_rotation(self):
        tid, d = self._manual_task("stream-export")
        ct._write_json(os.path.join(d, "meta.json"),
                       {"task_id": tid, "cwd": self.work, "started_at": 1,
                        "cred_fingerprints": ct.credential_fingerprints([TOKEN])})
        res = {"exit_code": 0, "ended_at": 2, "logs_redacted": True,
               "output": {"type": "result", "result": "released"},
               "activity": {"denials": [{"cause": "mode"}]}}
        ct._write_json(os.path.join(d, "result.json"), res)
        with mock.patch.object(ct, "_release_recovered_logs", wraps=ct._release_recovered_logs) as release:
            status = ct.status(tid, red=ct.Redactor(["rotated-token-00000001"]))
        release.assert_not_called()
        self.assertEqual(status["result"], "released")
        self.assertEqual(status["stdout_log"], os.path.join(d, "stdout.log"))

    def export_file(self):
        return os.path.join(os.environ["CORTADOS_HOME"], "exports", "task-runs.jsonl")

    def lines(self, path=None):
        with open(path or self.export_file(), "rb") as f:
            return f.read().split(b"\n")[:-1]

    def records(self, path=None):
        return [json.loads(x) for x in self.lines(path)]

    def _manual_task(self, mode):
        """A task dir prepared by hand, for driving ct._run in-process (as ChildTaskTests._manual_task)."""
        tid = ct._new_id()
        d = os.path.join(ct._private_root(), tid)
        os.mkdir(d, 0o700)
        with open(os.path.join(d, "prompt.txt"), "w") as f:
            f.write("p")
        ct._write_json(os.path.join(d, "cmd.json"), {"argv": [os.environ["CORTADOS_CHILD_CLAUDE_BIN"]], "cwd": self.work,
                                                    "max_s": 60, "grace_s": 1, "event": {"task_id": tid},
                                                    "started_at": time.time()})
        ct._write_json(os.path.join(d, "meta.json"), {"task_id": tid, "started_at": time.time(), "runner_pid": None})
        os.environ["FAKE_CLAUDE_MODE"] = mode
        return tid, d

    def run_export_task(self, **kw):
        os.environ["FAKE_CLAUDE_MODE"] = "stream-export"
        tid = self.start(**kw)
        self.call("wait_task", task_id=tid, timeout_s=30)
        d = ct.task_path(tid)
        return tid, d, _wait_export(d)

    # --- written only after redaction, from the redacted run --------------------------------------------------------
    def test_export_is_redacted_complete_and_written_after_the_final_result(self):
        tid, d, res = self.run_export_task(task="export me", title="Export test")
        self.assertEqual(res["export"]["ok"], True, res["export"])
        self.assertEqual(res["export"]["path_kind"], "default")
        path = self.export_file()
        with open(path, "rb") as f:
            raw = f.read()
        self.assertNotIn(TOKEN.encode(), raw)                     # the planted token, in no spelling
        self.assertNotIn(json.dumps(TOKEN)[1:-1].encode(), raw)
        self.assertNotIn(b"000000001", raw)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        [rec] = self.records()
        self.assertEqual(rec["schema"], "cortados.task-run/2")
        self.assertEqual(rec["task_id"], tid)
        self.assertEqual(rec["state"], "succeeded")
        self.assertEqual(rec["title"], "Export test")
        self.assertEqual(rec["prompt"], "export me")
        self.assertEqual(rec["logs"], "included")
        self.assertEqual(rec["orchestrator"], "cortados")
        self.assertEqual(rec["host"], "here")
        self.assertIn("router_run", rec)                          # the runner's fetch (a field, also when it fails)
        self.assertEqual(rec["tool_uses"], {"Bash": 1})
        kinds = [e["type"] for e in rec["events"]]
        self.assertEqual(kinds, ["text", "tool_use", "tool_result", "withheld", "text", "result"])
        self.assertEqual(rec["event_counts"], {"text": 2, "tool_use": 1, "tool_result": 1, "withheld": 1, "result": 1})
        ev = rec["events"]
        self.assertEqual(ev[0]["text"], "planning with ***")
        self.assertEqual(ev[1]["name"], "Bash")
        self.assertEqual(ev[1]["input"], {"command": "echo ***"})
        self.assertEqual(ev[2], {"type": "tool_result", "tool_use_id": "toolu_1", "is_error": False,
                                 "content": "out ***", "attempt": 1})
        self.assertEqual({e["attempt"] for e in ev}, {1})               # #166 stage C: every event names its attempt
        self.assertIsNone(rec["requeue"])                                 # one attempt, never re-queued
        self.assertEqual(ev[5]["text"], "done ***")
        # the unparseable line was withheld by the runner and carried over as its count
        self.assertEqual(res["redact_unparsed_lines"], 1)
        self.assertEqual(rec["redact_unparsed_lines"], 1)
        self.assertEqual(rec["withheld"], 1)
        # the 40000-character text is cut at the field cap, with a marker, and counted
        self.assertEqual(rec["truncated"], 1)
        self.assertTrue(ev[4]["text"].startswith("L" * ct.EXPORT_TEXT_CHARS))
        self.assertIn("[truncated by cortados: 8000 of 40000 characters cut]", ev[4]["text"])
        # after the final result: the export line is newer than result.json's end, and the lifecycle log has it after
        # `finished`
        self.assertGreaterEqual(rec["exported_at"], res["ended_at"])
        names = [e["event"] for e in _events(all_events=True) if e.get("task_id") == tid]
        self.assertLess(names.index("finished"), names.index("task_exported"))
        _, st = self.call("task_status", task_id=tid)
        self.assertTrue(st["export"]["ok"])

    def test_runner_exports_only_after_redaction(self):
        """In-process runner: when the export is built, stdout.log on disk is already redacted and result.json final."""
        tid, d = self._manual_task("stream-export")
        seen = {}
        real = ct._export_task

        def spy(d_, meta, res, red, router_run):
            with open(os.path.join(d_, "stdout.log")) as f:
                seen["stdout"] = f.read()
            seen["result"] = _load(os.path.join(d_, "result.json"))
            return real(d_, meta, res, red, router_run)
        old = signal.getsignal(signal.SIGTERM)
        self.addCleanup(signal.signal, signal.SIGTERM, old)
        with mock.patch.object(ct, "_export_task", spy), \
                mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": "runner-token-000001"}):
            ct._run(d)
        self.assertNotIn("runner-token-000001", seen["stdout"])
        self.assertIn("ended_at", seen["result"])               # final, before the export
        self.assertNotIn("export", seen["result"])
        res = _load(os.path.join(d, "result.json"))
        self.assertTrue(res["export"]["ok"])
        with open(self.export_file()) as f:
            self.assertNotIn("runner-token-000001", f.read())

    # --- parent marker ---------------------------------------------------------------------------------------------
    def test_missing_parent_marker(self):
        tid, d, _ = self.run_export_task()
        [rec] = self.records()
        self.assertIsNone(rec["parent_task_id"])
        self.assertEqual(rec["parent"], "missing")

    def test_parent_from_the_argument_or_the_environment(self):
        parent = "t20261110000000-0123abcd"
        self.run_export_task(parent_task_id=parent)
        os.environ[ct.PARENT_ENV] = "t20261110000001-0123abce"
        self.run_export_task()
        os.environ[ct.PARENT_ENV] = "not-a-task-id"
        self.run_export_task()
        a, b, c = self.records()
        self.assertEqual((a["parent_task_id"], a["parent"]), (parent, "known"))
        self.assertEqual((b["parent_task_id"], b["parent"]), ("t20261110000001-0123abce", "known"))
        self.assertEqual((c["parent_task_id"], c["parent"]), (None, "missing"))
        self.assertIn(ct.PARENT_ENV, c["parent_note"])

    def test_invalid_parent_argument_is_refused(self):
        r, _ = self.call("start_task", task="x", cwd=self.work, parent_task_id="../../etc")
        self.assertTrue(r.get("isError"))
        self.assertIn("parent_task_id", r["content"][0]["text"])

    # --- append-only, written once ------------------------------------------------------------------------------------
    def test_append_only_and_written_once(self):
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        with open(path, "wb") as f:
            f.write(b'{"schema":"someone-else","task_id":"t20200101000000-00000001"}\n')
        tid, d, res = self.run_export_task()
        first = self.lines()
        self.assertEqual(first[0], b'{"schema":"someone-else","task_id":"t20200101000000-00000001"}')
        self.assertEqual(len(first), 2)
        meta = _load(os.path.join(d, "meta.json"))
        red = ct.Redactor([TOKEN])
        # a second finish (e.g. a retry after a lost result.json write): recognised by id, nothing appended
        again = ct._export_task(d, meta, res, red, None)
        self.assertEqual(again["ok"], True)
        self.assertTrue(again["already"])
        # the sidecar index lost: the file itself is read, still no duplicate
        os.unlink(path + ".ids")
        self.assertTrue(ct._export_task(d, meta, res, red, None)["already"])
        # a writer that died between its line and its id: the file's tail is read
        with open(path + ".ids", "w") as f:
            f.write(f"t20200101000000-00000001 {len(first[0]) + 1}\n")
        self.assertTrue(ct._export_task(d, meta, res, red, None)["already"])
        self.assertEqual(self.lines(), first)                     # the existing lines untouched, none added
        # status and prune of an exported task export nothing again
        self.call("task_status", task_id=tid)
        ct.prune(ct._private_root(), now=time.time() + ct.PRUNE_AGE_S + 60)
        self.assertEqual(self.lines(), first)
        self.assertFalse(os.path.exists(d))                       # exported: pruned as usual

    def test_a_torn_last_line_does_not_swallow_the_next_record(self):
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        with open(path, "wb") as f:
            f.write(b'{"task_id":"t2020')                          # a writer died mid-line
        ct.append_export(b'{"task_id":"t20200101000000-0000000c"}\n', "t20200101000000-0000000c")
        self.assertEqual(self.lines(), [b'{"task_id":"t2020', b'{"task_id":"t20200101000000-0000000c"}'])

    def test_concurrent_writers_never_interleave(self):
        path = os.path.join(self.tmp, "exp", "runs.jsonl")
        code = ("import sys; from cortados_router import child_tasks as ct\n"
                "tid = sys.argv[1]\n"
                "line = ('{\"task_id\":\"%s\",\"pad\":\"%s\"}\\n' % (tid, tid[-1] * 400000)).encode()\n"
                "ct.append_export(line, tid)\n")
        tids = [f"t20200101000000-000000{i:02x}" for i in range(8)]
        procs = [subprocess.Popen([sys.executable, "-B", "-c", code, t], cwd=str(ct.REPO_ROOT),
                                  env={**os.environ, ct.EXPORT_ENV: path}) for t in tids]
        for p in procs:
            self.assertEqual(p.wait(timeout=60), 0)
        recs = self.records(path)
        self.assertEqual(sorted(r["task_id"] for r in recs), tids)   # each once, each whole
        for r in recs:
            self.assertEqual(r["pad"], r["task_id"][-1] * 400000)

    # --- a failed export is recorded, and prune keeps the task until it succeeds ---------------------------------------
    def test_failed_export_is_recorded_and_prune_keeps_then_exports(self):
        blocker = os.path.join(self.tmp, "not-a-dir")
        with open(blocker, "w") as f:
            f.write("x")
        os.environ[ct.EXPORT_ENV] = os.path.join(blocker, "runs.jsonl")   # its parent is a file: the export fails
        tid, d, res = self.run_export_task()
        self.assertEqual(res["export"]["ok"], False)
        self.assertIn(res["export"]["error"], ("NotADirectoryError", "FileExistsError"))
        _, st = self.call("task_status", task_id=tid)
        self.assertFalse(st["export"]["ok"])
        self.assertIn("task_export_failed", [e["event"] for e in _events(all_events=True) if e.get("task_id") == tid])
        later = time.time() + ct.PRUNE_AGE_S + 60
        errors = []
        self.assertEqual(ct.prune(ct._private_root(), now=later, errors=errors), [])
        self.assertTrue(os.path.isdir(d))                         # kept ...
        self.assertTrue(any(tid in e and "not pruned" in e for e in errors), errors)   # ... and reported
        self.assertIn("task_kept_unexported", [e["event"] for e in _events(all_events=True) if e.get("task_id") == tid])
        del os.environ[ct.EXPORT_ENV]                             # fixed: the next prune exports, then removes it
        errors = []
        self.assertEqual(ct.prune(ct._private_root(), now=later, errors=errors), [tid])
        self.assertEqual(errors, [])
        [rec] = self.records()
        self.assertEqual(rec["task_id"], tid)
        self.assertNotIn(TOKEN, json.dumps(rec))
        self.assertEqual(rec["router_run"], ct.EXPORT_LATE_ROUTER_RUN)

    def test_prune_retries_a_bounded_number_of_exports_per_call(self):
        root = ct._private_root()
        tids = [f"t20200101000000-0000010{i}" for i in range(3)]
        for t in tids:
            os.mkdir(os.path.join(root, t), 0o700)
            ct._write_json(os.path.join(root, t, "meta.json"), {"task_id": t, "started_at": 1.0, "runner_pid": 0})
            ct._write_json(os.path.join(root, t, "result.json"), {"exit_code": 0, "ended_at": 2.0})
        errors = []
        with mock.patch.object(ct, "PRUNE_EXPORT_RETRIES", 2):
            removed = ct.prune(root, errors=errors)
        self.assertEqual(len(removed), 2)                         # exported (pre-#91 records), then removed
        self.assertEqual(len(errors), 1)
        self.assertIn("export not retried in this prune", errors[0])
        self.assertEqual(sorted(r["task_id"] for r in self.records()), sorted(removed))
        self.assertEqual(ct.prune(root), [next(t for t in tids if t not in removed)])   # the next prune takes it

    # --- recovery of a dead runner -----------------------------------------------------------------------------------
    def _kill_runner(self, tid):
        pid = _load(os.path.join(ct.task_path(tid), "meta.json"))["runner_pid"]
        os.kill(pid, signal.SIGKILL)
        ct._REAP[tid].wait()

    def test_recovered_task_is_exported_once_its_logs_are_released(self):
        os.environ["FAKE_CLAUDE_MODE"] = "echo-sleep"
        tid = self.start()
        self.assertTrue(_wait_file(os.path.join(self.work, "echoed")))
        self._kill_runner(tid)
        _, st = self.call("task_status", task_id=tid)
        self.assertEqual(st["state"], "failed")
        self.assertTrue(st["export"]["ok"], st["export"])
        [rec] = self.records()
        self.assertEqual((rec["task_id"], rec["state"], rec["logs"]), (tid, "failed", "included"))
        self.assertEqual(rec["prompt"], "hello")
        self.assertNotIn(TOKEN, json.dumps(rec))
        self.call("task_status", task_id=tid)                     # a second recovery look appends nothing
        self.assertEqual(len(self.lines()), 1)

    def test_a_runner_that_died_after_its_result_is_exported_by_status(self):
        tid, d, res = self.run_export_task()
        os.unlink(self.export_file())                             # as if the export never happened
        os.unlink(self.export_file() + ".ids")
        del res["export"]
        ct._write_json(os.path.join(d, "result.json"), res)
        _, st = self.call("task_status", task_id=tid)
        self.assertTrue(st["export"]["ok"], st["export"])
        [rec] = self.records()
        self.assertEqual((rec["task_id"], rec["logs"]), (tid, "included"))
        self.assertNotIn(TOKEN, json.dumps(rec))
        self.call("task_status", task_id=tid)
        self.assertEqual(len(self.lines()), 1)

    def test_recovered_task_with_rotated_credentials_is_exported_logs_withheld_before_prune(self):
        os.environ["FAKE_CLAUDE_MODE"] = "echo-sleep"
        tid = self.start()
        self.assertTrue(_wait_file(os.path.join(self.work, "echoed")))
        self._kill_runner(tid)
        with open(self.cfg["token_file"], "w") as f:
            f.write("a-rotated-token-0004")
        self.cfg["token"] = "a-rotated-token-0004"
        _, st = self.call("task_status", task_id=tid)
        self.assertEqual(st["export"]["error"], ct.EXPORT_PENDING)   # not exported while the logs are unredacted
        self.assertFalse(os.path.exists(self.export_file()))
        later = time.time() + ct.PRUNE_AGE_S + 60
        self.assertEqual(ct.prune(ct._private_root(), now=later), [tid])
        [rec] = self.records()
        self.assertEqual(rec["logs"], ct.EXPORT_LOGS_WITHHELD)
        self.assertEqual(rec["withheld_reason"], ct.EXPORT_LOGS_WITHHELD)
        self.assertIsNone(rec["prompt"])
        self.assertEqual(rec["events"], [])
        self.assertNotIn(TOKEN, json.dumps(rec))

    # --- the prompt is redacted by the runner; a late export never redacts raw material with other credentials -------
    def _rotate(self):
        with open(self.cfg["token_file"], "w") as f:
            f.write("a-rotated-token-0005")
        self.cfg["token"] = "a-rotated-token-0005"

    def _forget_export(self, d, res, **drop):
        """As if the runner died between the final result.json and its export."""
        for p in (self.export_file(), self.export_file() + ".ids"):
            if os.path.exists(p):
                os.unlink(p)
        res.pop("export", None)
        for k in drop:
            res.pop(k, None)
        ct._write_json(os.path.join(d, "result.json"), res)

    def test_runner_redacts_the_prompt_in_place(self):
        tid, d, res = self.run_export_task(task=f"use {TOKEN} please")
        self.assertIs(res["prompt_redacted"], True)
        self.assertIs(res["logs_redacted"], True)
        p = os.path.join(d, "prompt.txt")
        with open(p) as f:
            self.assertEqual(f.read(), "use *** please")
        self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
        [rec] = self.records()
        self.assertEqual(rec["prompt"], "use *** please")
        self.assertNotIn("withheld_reason", rec)

    def test_rotated_token_and_a_crash_after_the_final_result_never_export_the_old_token(self):
        """#91 review P1: the runner died after result.json, the credentials rotated, then status exported late."""
        tid, d, res = self.run_export_task(task=f"secret {TOKEN}")
        self._forget_export(d, res)
        self._rotate()
        _, st = self.call("task_status", task_id=tid)
        self.assertTrue(st["export"]["ok"], st["export"])
        with open(self.export_file()) as f:
            raw = f.read()
        self.assertNotIn(TOKEN, raw)
        self.assertNotIn("000000001", raw)
        [rec] = self.records()
        self.assertEqual(rec["prompt"], "secret ***")            # redacted on disk by the runner, with the launch token
        self.assertEqual(rec["logs"], "included")

    def test_an_unmarked_prompt_is_withheld_when_the_credentials_rotated(self):
        """A prompt and logs the runner never marked redacted (its prompt pass failed, or an older runner): with
        rotated credentials the late export (status, then prune) withholds them instead of redacting with the new
        token; the counts stay."""
        tid, d, res = self.run_export_task(task="x")
        with open(os.path.join(d, "prompt.txt"), "w") as f:
            f.write(f"raw {TOKEN}")
        self._forget_export(d, res, prompt_redacted=True, logs_redacted=True)
        self._rotate()
        _, st = self.call("task_status", task_id=tid)
        self.assertTrue(st["export"]["ok"], st["export"])
        self.assertTrue(st["export"]["logs_withheld"])
        self.assertTrue(st["export"]["prompt_withheld"])
        with open(self.export_file()) as f:
            self.assertNotIn(TOKEN, f.read())
        [rec] = self.records()
        self.assertIsNone(rec["prompt"])
        self.assertEqual(rec["events"], [])
        self.assertEqual(rec["withheld_reason"], ct.EXPORT_LOGS_WITHHELD)
        self.assertEqual(rec["event_counts"].get("tool_use"), 1)    # counts kept
        self.assertEqual(rec["tool_uses"], {"Bash": 1})
        # the same through prune's retry
        self._forget_export(d, _load(os.path.join(d, "result.json")))
        self.assertEqual(ct.prune(ct._private_root(), now=time.time() + ct.PRUNE_AGE_S + 60), [tid])
        [rec] = self.records()
        self.assertIsNone(rec["prompt"])
        self.assertNotIn(TOKEN, json.dumps(rec))

    def test_an_unmarked_prompt_is_redacted_when_the_launch_credentials_match(self):
        tid, d, res = self.run_export_task(task="x")
        with open(os.path.join(d, "prompt.txt"), "w") as f:
            f.write(f"raw {TOKEN}")
        self._forget_export(d, res, prompt_redacted=True, logs_redacted=True)
        _, st = self.call("task_status", task_id=tid)              # same credentials as at launch
        self.assertTrue(st["export"]["ok"], st["export"])
        [rec] = self.records()
        self.assertEqual(rec["prompt"], "raw ***")
        self.assertEqual(rec["logs"], "included")
        self.assertNotIn(TOKEN, json.dumps(rec))

    # --- caller text: redacted or refused at start; a late export never redacts it with rotated credentials ---------
    def _assert_no_token(self, raw):
        self.assertNotIn(TOKEN, raw)
        self.assertNotIn("000000001", raw)
        self.assertNotIn(json.dumps(TOKEN)[1:-1], raw)

    def test_caller_text_is_redacted_at_start_and_exported_late_without_the_old_token(self):
        """#91 review round 2, P1: the title (and client, office tags, preview) is redacted with the launch credentials
        before meta.json holds it, so a late export after a rotation (status, then prune) never sees the old token."""
        self.cfg["client"] = f"bot {TOKEN}"
        tid, d, res = self.run_export_task(task=f"secret {TOKEN}", title=f"Fix {TOKEN} now",
                                           parent_task_id="t20261110000000-0123abcd")
        for name in ("meta.json", "cmd.json"):
            with open(os.path.join(d, name)) as f:
                self._assert_no_token(f.read())
        with open(os.path.join(os.environ["CORTADOS_HOME"], "child-tasks.jsonl")) as f:
            self._assert_no_token(f.read())
        meta = _load(os.path.join(d, "meta.json"))
        self.assertIs(meta[ct.META_TEXT_MARK], True)
        self.assertEqual(meta["title"], "Fix *** now")
        for via in ("status", "prune"):
            with self.subTest(via=via):
                self._forget_export(d, _load(os.path.join(d, "result.json")))
                self._rotate()
                if via == "status":
                    _, st = self.call("task_status", task_id=tid)
                    self.assertTrue(st["export"]["ok"], st["export"])
                else:
                    self.assertEqual(ct.prune(ct._private_root(), now=time.time() + ct.PRUNE_AGE_S + 60), [tid])
                with open(self.export_file()) as f:
                    self._assert_no_token(f.read())
                [rec] = self.records()
                self.assertEqual(rec["title"], "Fix *** now")
                self.assertEqual(rec["client"], "bot ***")
                self.assertEqual(rec["prompt"], "secret ***")
                self.assertEqual(rec["parent_task_id"], "t20261110000000-0123abcd")
                self.assertNotIn("withheld_fields", rec)

    def test_the_old_token_in_every_caller_field_never_reaches_a_late_export(self):
        """Generic: a task record whose caller-supplied fields all hold the launch token and were never marked redacted
        (an older start_task, or a hand-edited meta), exported after the credentials rotated, via status and prune.
        Every such field is null and named in withheld_fields; the token appears nowhere in the line."""
        tid, d, res = self.run_export_task(task="x")
        meta = _load(os.path.join(d, "meta.json"))
        meta.pop(ct.META_TEXT_MARK)
        planted = f"in {TOKEN} here"
        meta.update(title=planted, client=planted, cwd=os.path.join(self.work, TOKEN), orchestrator=planted,
                    parent_task_id=planted, parent_note=planted, task_preview=planted, lane=ct.LOGIN_LANE,
                    model=planted, office={"title": planted, "session": planted, "project": planted},
                    workspace={"kind": "repo", "repo": planted, "branch": planted})
        ct._write_json(os.path.join(d, "meta.json"), meta)
        with open(os.path.join(d, "prompt.txt"), "w") as f:
            f.write(planted)
        res.update(error=planted, workspace={"kind": "repo", "state": "held", "repo": planted, "branch": planted,
                                             "reason": planted, "reason_code": "unpushed_files", "path": planted})
        # the workspace reason (free text naming paths) is never exported, so it is not "withheld" either
        want = {"title", "client", "cwd", "orchestrator", "model", "error", "parent_note", "workspace.repo",
                "workspace.branch"}
        for via in ("status", "prune"):
            with self.subTest(via=via):
                self._forget_export(d, res, prompt_redacted=True)
                self._rotate()
                if via == "status":
                    _, st = self.call("task_status", task_id=tid)
                    self.assertTrue(st["export"]["ok"], st["export"])
                    self.assertEqual(set(st["export"]["fields_withheld"]), want)
                else:
                    self.assertEqual(ct.prune(ct._private_root(), now=time.time() + ct.PRUNE_AGE_S + 60), [tid])
                with open(self.export_file()) as f:
                    self._assert_no_token(f.read())
                [rec] = self.records()
                self.assertEqual(set(rec["withheld_fields"]), want)
                for k in ("title", "client", "cwd", "orchestrator", "model", "error", "parent_task_id", "prompt"):
                    self.assertIsNone(rec[k], k)
                self.assertEqual(rec["withheld_reason"], ct.EXPORT_PROMPT_WITHHELD)
                self.assertEqual(rec["workspace"], {"kind": "repo", "state": "held", "repo": None, "branch": None,
                                                    "reason_code": "unpushed_files"})
                if via == "status":                           # the next round starts from what status left
                    res = _load(os.path.join(d, "result.json"))

    def test_caller_fields_alone_withheld_name_their_own_reason(self):
        tid, d, res = self.run_export_task(task="x", title=f"t {TOKEN}")
        meta = _load(os.path.join(d, "meta.json"))
        meta.pop(ct.META_TEXT_MARK)
        meta["title"] = f"t {TOKEN}"                              # as an older start_task stored it
        ct._write_json(os.path.join(d, "meta.json"), meta)
        self._forget_export(d, res)
        self._rotate()
        _, st = self.call("task_status", task_id=tid)
        self.assertTrue(st["export"]["ok"], st["export"])
        self.assertNotIn("prompt_withheld", st["export"])
        [rec] = self.records()
        self.assertEqual(rec["withheld_reason"], ct.EXPORT_FIELDS_WITHHELD)
        self.assertEqual(rec["withheld_fields"], ["title", "cwd", "orchestrator"])   # all caller text, not only the one
        self.assertEqual(rec["logs"], "included")
        self.assertNotIn(TOKEN, json.dumps(rec))

    def test_a_credential_in_what_the_task_runs_with_is_refused(self):
        """cwd, repo, branch, orchestrator, allowed_tools: cannot be redacted without breaking the task, so a value
        holding a provider credential is refused before anything about the task exists."""
        tokdir = os.path.join(self.work, TOKEN)
        os.mkdir(tokdir)
        cases = [{"cwd": tokdir}, {"cwd": None, "repo": f"r{TOKEN}"}, {"cwd": None, "repo": "r", "branch": f"b{TOKEN}"},
                 {"orchestrator": f"gpt-{TOKEN}"}, {"allowed_tools": [f"Bash(echo {TOKEN})"]}]
        for kw in cases:
            with self.subTest(kw=kw):
                args = {"task": "x", "cwd": self.work, **kw}
                args = {k: v for k, v in args.items() if v is not None}
                r, _ = self.call("start_task", **args)
                self.assertTrue(r.get("isError"), r)
                self.assertNotIn(TOKEN, r["content"][0]["text"])
        tasks = os.environ["CORTADOS_TASKS_DIR"]
        self.assertEqual([x for x in os.listdir(tasks) if ct.TASK_ID_RE.fullmatch(x)] if os.path.isdir(tasks) else [], [])
        refused = ct._start_redactor(ct.Redactor([TOKEN]))
        with self.assertRaises(ct.TaskError) as cm:
            ct._refuse_credentials(refused, {"branch": f"b{TOKEN}"})
        self.assertIn("branch contains a provider credential", str(cm.exception))
        self.assertNotIn(TOKEN, str(cm.exception))

    def test_a_remote_start_never_forwards_this_machines_credentials(self):
        """#91 review round 3, P1: the host redacts with its own credentials only, so this machine's token in the
        caller text is redacted (labels, prompt) or refused (what the task runs with) before the request leaves."""
        self._air()
        self.cfg["client"] = f"bot {TOKEN}"
        r, out = self.call("start_task", task=f"secret {TOKEN}", title=f"Fix {TOKEN} now")
        self.assertFalse(r.get("isError"), r)
        tid = out["task_id"]
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        end = time.time() + 30
        while not w.get("export", {}).get("ok") and time.time() < end:
            time.sleep(0.2)
            _, w = self.call("task_status", task_id=tid)
        self.assertTrue(w["export"]["ok"], w.get("export"))
        for base, _, files in os.walk(self.air_home):
            for name in files:
                with open(os.path.join(base, name), "rb") as f:
                    self.assertNotIn(TOKEN.encode(), f.read(), os.path.join(base, name))
        path = os.path.join(self.air_home, "state", "exports", "task-runs.jsonl")
        [rec] = self.records(path)
        self.assertEqual((rec["title"], rec["client"], rec["prompt"]), ("Fix *** now", "bot ***", "secret ***"))
        calls = len(self.transport_calls)
        for kw in ({"branch": f"b{TOKEN}", "repo": "r"}, {"orchestrator": f"gpt-{TOKEN}"},
                   {"allowed_tools": [f"Bash(echo {TOKEN})"]}):
            with self.subTest(kw=kw):
                r, _ = self.call("start_task", task="x", **kw)
                self.assertTrue(r.get("isError"), r)
                self.assertIn("contains a provider credential", r["content"][0]["text"])
                self.assertNotIn(TOKEN, r["content"][0]["text"])
        self.assertEqual(len(self.transport_calls), calls)          # refused here: nothing reached the host

    def test_a_workspace_fallback_is_exported_only_with_the_launch_credentials(self):
        """#91 review round 3, P2: workspace.json (or meta's workspace) is not redacted by the runner, so without
        result.json's workspace its free text is included only when the current credentials cover the launch ones."""
        tid, d, res = self.run_export_task(task="x")
        res.pop("workspace", None)
        res.pop("error", None)
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), {"kind": "repo", "state": "held", "repo": f"r{TOKEN}",
                                                            "branch": "b", "reason": f"unpushed {TOKEN}",
                                                            "reason_code": "unpushed_files"})
        for rotated in (False, True):
            with self.subTest(rotated=rotated):
                self._forget_export(d, res)
                if rotated:
                    self._rotate()
                _, st = self.call("task_status", task_id=tid)
                self.assertTrue(st["export"]["ok"], st["export"])
                with open(self.export_file()) as f:
                    self._assert_no_token(f.read())
                [rec] = self.records()
                self.assertIn("error", rec)
                self.assertIsNone(rec["error"])
                if rotated:
                    self.assertEqual(rec["workspace"], {"kind": "repo", "state": "held", "repo": None, "branch": None,
                                                        "reason_code": "unpushed_files"})
                    self.assertEqual(rec["withheld_fields"], ["workspace.repo", "workspace.branch"])
                else:
                    self.assertEqual(rec["workspace"], {"kind": "repo", "state": "held", "repo": "r***", "branch": "b",
                                                        "reason_code": "unpushed_files"})
                    self.assertNotIn("withheld_fields", rec)
                res = _load(os.path.join(d, "result.json"))

    def test_the_recovery_ref_count_is_exported_as_a_number_only(self):
        """Review 4 of held-settle-fix, #2: the settle's recovery-ref count reaches the run export; anything but an
        int (a planted name or path) does not."""
        tid, d, res = self.run_export_task(task="x")
        for value, want in ((2, 2), (0, 0), ("refs/cortados-recovery/x", None), (True, None)):
            with self.subTest(value=value):
                res.update(workspace={"kind": "repo", "state": "archived", "repo": "demo", "branch": "b",
                                      "reason_code": "pushed", "recovery_refs": value})
                self._forget_export(d, res)
                _, st = self.call("task_status", task_id=tid)
                self.assertTrue(st["export"]["ok"], st["export"])
                [rec] = self.records()
                self.assertEqual(rec["workspace"].get("recovery_refs"), want, rec["workspace"])
                with open(self.export_file()) as f:
                    self.assertNotIn("cortados-recovery", f.read())
                res = _load(os.path.join(d, "result.json"))

    # --- export file permissions -----------------------------------------------------------------------------------
    def test_loose_export_files_and_dir_are_tightened_and_recorded(self):
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        os.chmod(os.path.dirname(path), 0o755)
        for p in (path, path + ".lock", path + ".ids"):
            with open(p, "w"):
                pass
            os.chmod(p, 0o644)
        tid, d, res = self.run_export_task()
        self.assertTrue(res["export"]["ok"], res["export"])
        self.assertEqual(sorted(res["export"]["tightened"]), ["dir", "file", "ids", "lock"])
        for p in (path, path + ".lock", path + ".ids"):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600, p)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        ev = [e for e in _events(all_events=True) if e.get("task_id") == tid and e["event"] == "task_exported"]
        self.assertEqual(sorted(ev[0]["tightened"]), ["dir", "file", "ids", "lock"])

    def test_an_export_file_that_cannot_be_tightened_is_refused(self):
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        with open(path, "w"):
            pass
        os.chmod(path, 0o644)
        with mock.patch.object(ct.os, "fchmod", side_effect=PermissionError("no")):
            with self.assertRaises(PermissionError):
                ct.append_export(b'{"task_id":"t20200101000000-0000000d"}\n', "t20200101000000-0000000d")
        self.assertEqual(os.path.getsize(path), 0)

    def test_a_symlinked_export_file_is_refused(self):
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        target = os.path.join(self.tmp, "elsewhere.jsonl")
        with open(target, "w"):
            pass
        os.symlink(target, path)
        with self.assertRaises(OSError):
            ct.append_export(b'{"task_id":"t20200101000000-0000000e"}\n', "t20200101000000-0000000e")
        self.assertEqual(os.path.getsize(target), 0)

    def test_an_override_in_a_group_or_world_writable_dir_is_refused(self):
        shared = os.path.join(self.tmp, "shared")
        os.mkdir(shared)
        os.chmod(shared, 0o777)
        os.environ[ct.EXPORT_ENV] = os.path.join(shared, "runs.jsonl")
        with self.assertRaises(PermissionError):
            ct.append_export(b'{"task_id":"t20200101000000-0000000f"}\n', "t20200101000000-0000000f")
        self.assertEqual(os.listdir(shared), [])
        os.chmod(shared, 0o755)                                   # readable by others is the owner's choice
        kind, already, _ = ct.append_export(b'{"task_id":"t20200101000000-0000000f"}\n', "t20200101000000-0000000f")
        self.assertEqual((kind, already), ("env", False))

    # --- prune's export retries share one time budget ----------------------------------------------------------------
    def test_a_stuck_export_lock_does_not_hold_start_task(self):
        root = ct._private_root()
        tids = [f"t20200101000000-0000020{i}" for i in range(3)]
        for t in tids:
            os.mkdir(os.path.join(root, t), 0o700)
            ct._write_json(os.path.join(root, t, "meta.json"), {"task_id": t, "started_at": 1.0, "runner_pid": 0})
            ct._write_json(os.path.join(root, t, "result.json"), {"exit_code": 0, "ended_at": 2.0})
        path = self.export_file()
        os.makedirs(os.path.dirname(path), mode=0o700)
        held = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
        self.addCleanup(os.close, held)
        import fcntl
        fcntl.flock(held, fcntl.LOCK_EX)
        os.environ["FAKE_CLAUDE_MODE"] = "ok"
        with mock.patch.object(ct, "PRUNE_EXPORT_BUDGET_S", 1.0):
            t0 = time.monotonic()
            r, out = self.call("start_task", task="hello", cwd=self.work)
            took = time.monotonic() - t0
        self.assertFalse(r.get("isError"), r)
        self.assertLess(took, 8, took)                          # unbounded: 3 x EXPORT_LOCK_WAIT_S = 90 s
        errs = [e for e in out.get("prune_errors", []) if "not pruned" in e]
        self.assertEqual(len(errs), 3, out.get("prune_errors"))
        self.assertEqual(sum("TimeoutError" in e for e in errs), 1, errs)
        self.assertEqual(sum("budget" in e for e in errs), 2, errs)
        for t in tids:
            self.assertTrue(os.path.isdir(os.path.join(root, t)))   # kept for the next start
        fcntl.flock(held, fcntl.LOCK_UN)
        self.call("wait_task", task_id=out["task_id"], timeout_s=30)
        _wait_export(ct.task_path(out["task_id"]))

    # --- best-effort scrub of well-known secret shapes ----------------------------------------------------------------
    SCRUB_CASES = [
        ("authorization", 'curl -H "Authorization: token abcdef0123456789" https://x', "Authorization: [scrubbed:authorization]"),
        ("authorization", "Proxy-Authorization: Basic dXNlcjpwYXNzd29yZA==", "Proxy-Authorization: [scrubbed:authorization]"),
        ("bearer", "use Bearer abcdefgh12345678.xyz now", "use Bearer [scrubbed:bearer] now"),
        ("anthropic_key", "key sk-ant-api03-AbCdEfGh123456_-x end", "key [scrubbed:anthropic_key] end"),
        ("openai_key", "key sk-proj-AbCdEfGh1234567890 end", "key [scrubbed:openai_key] end"),
        ("github_token", "ghp_" + "a1" * 18 + " gho_" + "b2" * 18 + " ghs_" + "c3" * 18,
         "[scrubbed:github_token] [scrubbed:github_token] [scrubbed:github_token]"),
        ("github_token", "github_pat_11ABCDEFG0123456789_abcdefghij", "[scrubbed:github_token]"),
        ("slack_token", "xoxb-123456789012-abcdef and xoxp-1-2-3-abcdefgh", "[scrubbed:slack_token] and [scrubbed:slack_token]"),
        ("aws_access_key", "id AKIAIOSFODNN7EXAMPLE.", "id [scrubbed:aws_access_key]."),
        ("private_key", "a\n-----BEGIN OPENSSH PRIVATE KEY-----\nb3BlbnNz\naGtleQ==\n-----END OPENSSH PRIVATE KEY-----\nz",
         "a\n[scrubbed:private_key]\nz"),
        ("jwt", "t=eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.c2lnbmF0dXJl;", "t=[scrubbed:jwt];"),
    ]

    def test_encoded_credentials_and_credential_keys_are_caught_in_the_export_too(self):
        # Transcript review round 1: one redactor for the export and the Codex transcripts.
        import base64
        tok = "export-owner-token-0123456789abcdef"
        red = ct.Redactor([tok])
        uni = "".join("\\u%04x" % ord(c) for c in tok)
        pct = "".join("%%%02X" % ord(c) for c in tok)
        for text in (f"done {uni}", f"see ?t={pct}", "b64 " + base64.b64encode(tok.encode()).decode()):
            with self.subTest(text=text):
                self.assertEqual(ct._text_result(red, text), (ct.redact.WITHHELD, 1))
                self.assertEqual(ct.redact_record(red, {"type": "x", "v": text}), ({"type": "x", "v": ct.redact.WITHHELD}, 1))
        self.assertEqual(ct._text_result(red, "100% plain"), ("100% plain", 0))
        cap = ct._Cap()
        self.assertEqual(cap.tree({"a": [{"b": {"API_KEY": "v1", "Set-Cookie": ["c1", "c2"]}}],
                                   "t": json.dumps({"client_secret": "v3"}), "token_count": 3, "tokenizer": "bpe"}),
                         {"a": [{"b": {"API_KEY": "[scrubbed:credential]",
                                       "Set-Cookie": ["[scrubbed:credential]", "[scrubbed:credential]"]}}],
                          "t": json.dumps({"client_secret": "[scrubbed:credential]"}), "token_count": 3,
                          "tokenizer": "bpe"})
        self.assertEqual(cap.scrubbed, {"credential": 4})

    def test_each_scrub_pattern(self):
        for kind, text, want in self.SCRUB_CASES:
            with self.subTest(kind=kind, text=text):
                cap = ct._Cap()
                got = cap.scrub(text)
                self.assertIn(want, got)
                self.assertIn(kind, cap.scrubbed)
        cap = ct._Cap()
        prose = "a task-runner, sk-learn-style docs, Authorization: ***, Bearer ***, the bearer of news"
        self.assertEqual(cap.scrub(prose), prose)                 # already masked or not a token shape: untouched
        self.assertEqual(cap.scrubbed, {})
        self.assertEqual(cap.tree({"headers": {"Authorization": "opaque0123456789", "Accept": "x"}}),
                         {"headers": {"Authorization": "[scrubbed:authorization]", "Accept": "x"}})

    # Adversarial inputs per pattern: repeated prefixes and near misses, the shapes that make a backtracking pattern
    # quadratic (#91 review round 2, P2: "sk-" * N took 7 s at 66k characters).
    ADVERSARIAL = ["sk-", "sk-ant-", "sk-ant-a-", "eyJ-", "eyJ", "-eyJ.", "eyJaaaa.", "eyJaaaa.eyJbbbb-", "authorization ",
                   "authorization:\n", "Authorization: ", "Proxy-Authorization=", "bearer ", "bearer\t", "ghp_", "ghp_-",
                   "github_pat_", "xoxb-", "xoxb-a ", "AKIA", "AKIAAKIA-", "-----BEGIN ", "-----BEGIN PRIVATE KEY-----",
                   "-----END ", "-----BEGIN AAAAAAAA", "A", "a ", " ", "\n"]

    def test_every_scrub_pattern_is_linear_on_adversarial_input(self):
        n = 1 << 20
        for unit in self.ADVERSARIAL:
            s = (unit * (n // len(unit) + 1))[:n]
            for kind, rx in ct.SCRUB_PATTERNS:
                with self.subTest(unit=unit, kind=kind):
                    cap = ct._Cap()
                    t0 = time.perf_counter()
                    cap.scrub_one(kind, rx, s)
                    self.assertLess(time.perf_counter() - t0, 0.5)

    def test_text_scrubs_at_most_the_cap_plus_slack(self):
        cap = ct._Cap(100)
        key = "sk-ant-api03-" + "Z9" * 20
        far = "x" * (100 + ct.SCRUB_SLACK_CHARS + 10) + " " + key   # past the slack: cut, never scrubbed
        out = cap.text(far)
        self.assertEqual(cap.scrubbed, {})
        self.assertNotIn("Z9", out)
        self.assertIn(f"of {len(far)} characters cut", out)
        straddle = "x" * 90 + " " + key + "y" * 10_000             # straddles the cut: still caught
        out = cap.text(straddle)
        self.assertEqual(cap.scrubbed, {"anthropic_key": 1})
        self.assertNotIn("Z9Z9", out)
        self.assertEqual(cap.truncated, 2)

    def test_a_partial_secret_at_the_scrub_cut_never_survives_a_shrunk_prefix(self):
        """#91 review round 3, P2: a scrub that shrank the prefix below the cap must not leave the start of a secret
        that the prefix cut too short for its pattern."""
        cap = ct._Cap(100)
        end = 100 + ct.SCRUB_SLACK_CHARS                                 # where text() stops scrubbing
        head = "sk-ant-" + "a" * (end - 7 - 11) + "\nsk-ant-api"          # one long key, then a key cut at `end`
        self.assertEqual(len(head), end)
        s = head + "03-" + "Z9" * 40 + " tail"
        out = cap.text(s)
        self.assertNotIn("sk-ant", out)
        self.assertIn("[scrubbed:anthropic_key]", out)
        self.assertIn(f"of {len(s)} characters cut", out)

    def test_jwt_and_openai_shapes_need_their_digit_and_dots(self):
        cap = ct._Cap()
        self.assertEqual(cap.scrub("x-eyJaaaa.eyJbbbb.sig.more and eyJ.eyJ and sk-learn-style-documentation"),
                         "x-[scrubbed:jwt].more and eyJ.eyJ and sk-learn-style-documentation")
        self.assertEqual(cap.scrub("a.eyJx.eyJabcd.eyJefgh.sig"), "a.eyJx.[scrubbed:jwt]")
        self.assertEqual(cap.scrubbed, {"jwt": 2})

    def test_prune_exports_adversarial_tool_output_within_its_budget(self):
        root = ct._private_root()
        big = 1 << 20
        recs = [{"type": "assistant", "message": {"content": [
                    {"type": "text", "text": ("eyJ-" * big)[:big]},
                    {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": ("sk-" * big)[:big]}}]}},
                {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                                          "content": ("authorization " * big)[:big]}]}},
                {"type": "result", "subtype": "success", "is_error": False, "num_turns": 1,
                 "result": ("ghp_-" * big)[:big]}]
        tids = []
        for i, marked in enumerate((True, False)):              # logs included; logs withheld (counted only)
            t = f"t20200101000000-0000020{i}"
            d = os.path.join(root, t)
            os.mkdir(d, 0o700)
            with open(os.path.join(d, "stdout.log"), "w") as f:
                f.write("\n".join(json.dumps(r) for r in recs) + "\n")
            with open(os.path.join(d, "prompt.txt"), "w") as f:
                f.write(("sk-" * big)[:big])
            ct._write_json(os.path.join(d, "meta.json"), {"task_id": t, "started_at": 1.0, "runner_pid": 0,
                                                          ct.META_TEXT_MARK: True})
            ct._write_json(os.path.join(d, "result.json"), {"exit_code": 0, "ended_at": 2.0, "logs_redacted": marked,
                                                            "prompt_redacted": marked})
            tids.append(t)
        t0 = time.monotonic()
        removed = ct.prune(root)
        took = time.monotonic() - t0
        self.assertLess(took, ct.PRUNE_EXPORT_BUDGET_S, took)
        self.assertEqual(sorted(removed), tids)
        a, b = sorted(self.records(), key=lambda r: r["task_id"])
        self.assertEqual(a["logs"], "included")
        self.assertEqual(len(a["events"]), 4)
        self.assertGreaterEqual(a["truncated"], 5)
        self.assertEqual(b["events"], [])
        self.assertEqual(b["event_counts"], a["event_counts"])

    def _record_for(self, prompt, tokens=(TOKEN,)):
        tid, d = self._manual_task("ok")
        with open(os.path.join(d, "prompt.txt"), "w") as f:
            f.write(prompt)
        res = {"exit_code": 0, "ended_at": time.time(), "prompt_redacted": True, "logs_redacted": True}
        return ct.build_export_record(d, {}, res, ct.Redactor(tokens), None)

    def test_scrub_applies_to_export_text_before_the_cap_and_is_counted(self):
        key = "sk-ant-api03-" + "Z9" * 20
        with mock.patch.object(ct, "EXPORT_TEXT_CHARS", 30):
            rec = self._record_for("x" * 19 + " " + key)         # cut first, a key prefix would stay
        self.assertTrue(rec["prompt"].startswith("x" * 19 + " [scrubbed"), rec["prompt"])
        self.assertNotIn("Z9Z9", rec["prompt"])
        self.assertEqual(rec["scrubbed"], {"anthropic_key": 1})
        self.assertEqual(rec["truncated"], 1)

    def test_scrub_never_runs_before_the_known_value_redaction(self):
        known = "sk-ant-api03-KNOWNknown0123456789"
        rec = self._record_for(f"a {known} b", tokens=(known,))
        self.assertEqual(rec["prompt"], "a *** b")               # the known credential's mask, not a scrub marker
        self.assertEqual(rec["scrubbed"], {})

    # --- pieces ------------------------------------------------------------------------------------------------------
    def test_cap_marks_and_counts_every_cut(self):
        cap = ct._Cap(5)
        self.assertEqual(cap.text("12345"), "12345")
        self.assertEqual(cap.tree({"a": ["1234567", 3]}),
                         {"a": ["12345\n[truncated by cortados: 2 of 7 characters cut]", 3]})
        self.assertEqual(cap.truncated, 1)

    def test_export_path_default_and_override(self):
        self.assertEqual(ct.export_path(), (self.export_file(), "default"))
        os.environ[ct.EXPORT_ENV] = os.path.join(self.tmp, "x.jsonl")
        self.assertEqual(ct.export_path(), (os.path.join(self.tmp, "x.jsonl"), "env"))

    def test_export_carries_attempt_per_event_and_the_requeue_block(self):
        """#166 stage C (docs/proposals/166-BLOCKED-STATE.md §4.3): one stdout.log, the attempts delimited by the
        runner's own cortados_attempt line; the export tags every event with its attempt, shows the marker as an
        `attempt` event, and carries the `requeue` block (attempts with timings)."""
        for name, val in (("REQUEUE_DELAYS_S", (0.3, 0.3, 0.3)), ("REQUEUE_MIN_REMAINING_S", 0)):
            p = mock.patch.object(ct, name, val)
            p.start()
            self.addCleanup(p.stop)
        os.environ["FAKE_CLAUDE_MODE"] = "stream-requeue"
        tid = self.start()
        end = time.time() + 60
        while time.time() < end:
            _, w = self.call("wait_task", task_id=tid, timeout_s=20)
            if w["state"] in ct.TERMINAL_STATES:
                break
        self.assertEqual(w["state"], "succeeded", w)
        res = _wait_export(ct.task_path(tid))
        self.assertTrue(res["export"]["ok"], res["export"])
        [rec] = [r for r in self.records() if r["task_id"] == tid]
        self.assertEqual(rec["state"], "succeeded")
        attempts = [e["attempt"] for e in rec["events"]]
        self.assertEqual(sorted(set(attempts)), [1, 2])
        self.assertLess(max(i for i, a in enumerate(attempts) if a == 1), min(i for i, a in enumerate(attempts) if a == 2))
        marks = [e for e in rec["events"] if e["type"] == "attempt"]
        self.assertEqual([(e["n"], e["mode"], e["reason"], e["attempt"]) for e in marks],
                         [(2, "resume", "classifier_unavailable", 2)])
        self.assertEqual(rec["event_counts"]["attempt"], 1)
        self.assertEqual(rec["event_counts"]["result"], 2)                # both attempts' result records
        rq = rec["requeue"]
        self.assertEqual(rq["attempts"], 2)
        self.assertNotIn("stopped_reason", rq)
        self.assertEqual([(r["n"], r["mode"]) for r in rq["runs"]], [(1, "start"), (2, "resume")])
        for r in rq["runs"]:
            self.assertIsInstance(r["started_at"], float)
            self.assertIsInstance(r["ended_at"], float)
            self.assertGreaterEqual(r["ended_at"], r["started_at"])
        self.assertEqual(rq["runs"][0]["exit_code"], 0)
        self.assertEqual(rec["denials"]["items"][0]["attempt"], 1)
        self.assertEqual(rec["tool_uses"], {"Write": 1, "Bash": 2})

    def test_a_record_that_still_matches_a_credential_is_never_written(self):
        tid, d = self._manual_task("ok")
        ct._write_json(os.path.join(d, "result.json"), {"exit_code": 0, "ended_at": time.time()})
        red = ct.Redactor([TOKEN])
        with mock.patch.object(ct, "build_export_record", return_value={"task_id": tid, "events": [], "x": TOKEN,
                                                                        "logs": "included"}):
            out = ct._export_task(d, {}, {}, red, None)
        self.assertEqual(out, {"ok": False, "at": out["at"], "error": "_ExportLeak"})
        self.assertFalse(os.path.exists(self.export_file()))


if __name__ == "__main__":
    unittest.main()
