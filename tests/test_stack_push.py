"""#161 part 2 (docs/STACK.md "Outward effects"): the runner pushes a CortadOS Stack worker's own branch after the task
ends, only when the Stack's stop gate recorded PASS and nothing moved since, then settles as usual.

Fakes only: a throwaway bare 'origin' in a temp dir (git on this machine, nothing leaves the temp dir), a hand-written
acceptance.json, and for the end-to-end runner test the suite's fake claude (wrapped so it commits and records a
verdict like a worker and its stop gate would) and fake Stack (tests/fixtures/fake-cstack)."""
import json
import os
import subprocess
import sys
import textwrap
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cortados_router import child_tasks as ct, stack, workspaces as ws  # noqa: E402
from tests.test_stack import ACCEPT, StackTaskBase  # noqa: E402
from tests.test_workspaces import TID, _Base, git  # noqa: E402

TICK = 0.02     # between a write and the next one, so their times differ even on a coarse clock


def _stack_record(role="worker"):
    return {"profile": "infra-strict", "playbook": "feature", "role": role, "mode": "enforce"}


class PushOnPassTests(_Base):
    """_settle_workspace -> _stack_push -> workspaces.push_task_branch, on a task dir written by hand."""

    def task(self, branch=None, role="worker", stack_rec=True, tid=TID):
        rec = self.prepare(tid=tid, repo=self.origin, branch=branch)
        d = os.path.join(self.tmp, "tasks", tid)
        os.makedirs(os.path.join(d, stack.STACK_DIR, "state"), mode=0o700)
        meta = {"task_id": tid, "workspace": {"kind": "repo", "repo": "demo", "branch": branch},
                **({"stack": _stack_record(role)} if stack_rec else {})}
        ct._write_json(os.path.join(d, "meta.json"), meta)
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.root})
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), rec)
        return d, rec

    def commit(self, rec, name="work.txt"):
        with open(os.path.join(rec["path"], name), "w") as f:
            f.write(name + "\n")
        git("add", name, cwd=rec["path"])
        git("commit", "-q", "-m", name, cwd=rec["path"])
        time.sleep(TICK)
        return git("rev-parse", "HEAD", cwd=rec["path"]).strip()

    def verdict(self, d, result="PASS", raw=None):
        path = stack.acceptance_path(d)
        with open(path, "w") as f:
            f.write(raw if raw is not None else json.dumps({"result": result, "ts": "2026-11-30T00:00:00+0000"}))
        time.sleep(TICK)
        return path

    def remote_tip(self, branch):
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/heads/" + branch], cwd=self.origin,
                           capture_output=True, text=True)
        return p.stdout.strip() or None

    def test_pass_pushes_the_branch_and_archives(self):
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS")
        out = ct._settle_workspace(d)
        self.assertEqual(out["stack_push"], "pushed", out)
        self.assertEqual(out["stack_push_sha"], sha)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)
        self.assertEqual(out["state"], "archived", out)
        self.assertEqual(ct._read_json(os.path.join(d, ct.WORKSPACE_FILE))["stack_push"], "pushed")
        self.assertEqual(ws.read_index(self.root)[TID]["stack_push"], "pushed")
        # only that one ref reached the remote: no tag, no other branch
        refs = git("for-each-ref", "--format=%(refname)", cwd=self.origin).split()
        self.assertEqual(sorted(refs), sorted(["refs/heads/main", "refs/heads/feature", "refs/heads/" + rec["branch"]]))

    def test_a_named_branch_is_pushed_too(self):
        d, rec = self.task(branch="worker-161")
        sha = self.commit(rec)
        self.verdict(d)
        out = ct._settle_workspace(d)
        self.assertEqual((out["stack_push"], out["state"]), ("pushed", "archived"), out)
        self.assertEqual(self.remote_tip("worker-161"), sha)

    def assert_held_unpushed(self, d, rec, code):
        out = ct._settle_workspace(d)
        self.assertEqual(out["stack_push"], code, out)
        self.assertEqual(out["state"], "held", out)
        self.assertIsNone(self.remote_tip(rec["branch"]))
        return out

    def test_fail_blocked_and_unknown_verdicts_do_not_push(self):
        for i, (result, code) in enumerate((("FAIL", "skipped:acceptance_fail"),
                                            ("BLOCKED", "skipped:acceptance_blocked"),
                                            ("pass", "skipped:acceptance_not_pass"))):
            with self.subTest(result=result):
                d, rec = self.task(tid=f"t2026110812000{i}-0000000{i}")
                self.commit(rec)
                self.verdict(d, result)
                self.assert_held_unpushed(d, rec, code)

    def test_a_missing_verdict_does_not_push(self):
        d, rec = self.task()
        self.commit(rec)
        self.assert_held_unpushed(d, rec, "skipped:acceptance_missing")

    def test_malformed_verdicts_do_not_push(self):
        for i, raw in enumerate(("{not json", "[]", json.dumps({"result": True}), json.dumps({"verdict": "PASS"}),
                                 json.dumps({"result": "PASS", "pad": "x" * stack.ACCEPTANCE_MAX_BYTES}))):
            with self.subTest(raw=raw[:30]):
                d, rec = self.task(tid=f"t2026110812010{i}-0000001{i}")
                self.commit(rec)
                self.verdict(d, raw=raw)
                self.assert_held_unpushed(d, rec, "skipped:acceptance_malformed")

    def test_a_symlinked_or_linked_verdict_does_not_push(self):
        d, rec = self.task()
        self.commit(rec)
        real = os.path.join(self.tmp, "elsewhere.json")
        with open(real, "w") as f:
            json.dump({"result": "PASS"}, f)
        os.symlink(real, stack.acceptance_path(d))
        self.assert_held_unpushed(d, rec, "skipped:acceptance_not_regular")
        # a hard link to a PASS written elsewhere is not the stop gate's own file either
        d2, rec2 = self.task(tid="t20261108120200-00000020")
        self.commit(rec2)
        os.link(real, stack.acceptance_path(d2))
        self.assert_held_unpushed(d2, rec2, "skipped:acceptance_not_regular")

    def test_a_symlinked_state_dir_does_not_push(self):
        d, rec = self.task()
        self.commit(rec)
        state = os.path.join(d, stack.STACK_DIR, "state")
        os.rmdir(state)
        other = os.path.join(self.tmp, "other-state")
        os.mkdir(other)
        with open(os.path.join(other, stack.ACCEPTANCE_FILE), "w") as f:
            json.dump({"result": "PASS"}, f)
        os.symlink(other, state)
        self.assert_held_unpushed(d, rec, "skipped:acceptance_not_regular")

    def test_a_commit_after_pass_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS")
        self.commit(rec, "late.txt")
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_reset_after_pass_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.commit(rec, "second.txt")
        self.verdict(d, "PASS")
        git("reset", "-q", "--hard", "HEAD~1", cwd=rec["path"])
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_backdated_commit_after_pass_is_not_pushed(self):
        # mtimes can be set by anyone (touch, utime, GIT_COMMITTER_DATE): the evidence is ctime, which cannot
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS")
        self.commit(rec, "late.txt")
        old = time.time() - 3600
        ref = os.path.join(rec["repo_dir"], ".git", "refs", "heads", *rec["branch"].split("/"))
        os.utime(ref, (old, old))
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_verdict_touched_after_it_was_written_is_not_trusted(self):
        # moved into the future to cover a later commit: its ctime (now) and mtime disagree
        for i, delta in enumerate((3600, -3600)):
            with self.subTest(delta=delta):
                d, rec = self.task(tid=f"t2026110812040{i}-0000004{i}")
                self.commit(rec)
                path = self.verdict(d, "PASS")
                self.commit(rec, "late.txt")
                when = time.time() + delta
                os.utime(path, (when, when))
                self.assert_held_unpushed(d, rec, "skipped:acceptance_touched")

    def test_a_branch_switch_after_pass_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS")
        git("checkout", "-q", "-b", "elsewhere", cwd=rec["path"])
        git("checkout", "-q", rec["branch"], cwd=rec["path"])   # back on the branch, but HEAD was rewritten after PASS
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_dirty_worktree_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        with open(os.path.join(rec["path"], "work.txt"), "a") as f:
            f.write("uncommitted\n")
        self.verdict(d, "PASS")
        self.assert_held_unpushed(d, rec, "skipped:dirty_worktree")

    def test_main_is_refused(self):
        for i, branch in enumerate(("main", "Master")):
            with self.subTest(branch=branch):
                rec = {"kind": "repo", "path": "/nonexistent", "repo_dir": "/nonexistent", "branch": branch,
                       "url": self.origin}
                out = ws.push_task_branch(rec, time.time_ns())
                self.assertEqual(out["stack_push"], "skipped:protected_branch", out)

    def test_the_default_branch_is_refused_whatever_its_name(self):
        # the clone itself has the default branch checked out when it is cloned, so a task reaches it only when the
        # remote's default changed since: origin/HEAD is now the task's branch
        d, rec = self.task(branch="feature")
        git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/feature", cwd=rec["repo_dir"])
        self.commit(rec)
        self.verdict(d)
        out = ct._settle_workspace(d)
        self.assertEqual(out["stack_push"], "skipped:protected_branch", out)
        self.assertEqual(out["state"], "held")

    def test_a_branch_the_task_was_not_started_on_is_refused(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d)
        meta = ct._read_json(os.path.join(d, "meta.json"))
        meta["workspace"]["branch"] = "some-other-branch"
        ct._write_json(os.path.join(d, "meta.json"), meta)
        self.assert_held_unpushed(d, rec, "skipped:branch_mismatch")

    def test_unsafe_clone_config_is_refused(self):
        for i, (key, value) in enumerate((("credential.helper", "!cat >/dev/null"), ("core.sshCommand", "true"),
                                          ("url./tmp/x.insteadOf", self.origin), ("include.path", "/tmp/x"),
                                          ("remote.origin.pushurl", "/tmp/x"), ("core.fsmonitor", "true"))):
            with self.subTest(key=key):
                d, rec = self.task(tid=f"t2026110812030{i}-0000003{i}")
                self.commit(rec)
                git("config", "--local", key, value, cwd=rec["repo_dir"])
                self.verdict(d)
                try:
                    self.assert_held_unpushed(d, rec, "skipped:git_config")
                finally:
                    git("config", "--local", "--unset-all", key, cwd=rec["repo_dir"])

    def test_a_running_process_group_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        path = self.verdict(d)
        out = ws.push_task_branch(rec, os.stat(path).st_mtime_ns, writers_alive=lambda: True)
        self.assertEqual(out["stack_push"], "skipped:writers_running")
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_a_rejected_push_fails_and_holds(self):
        d, rec = self.task(branch="feature")
        self.commit(rec)
        # someone else moved origin/feature meanwhile: no force, so the push is rejected
        other = os.path.join(self.tmp, "other")
        git("clone", "-q", "-b", "feature", self.origin, other)
        with open(os.path.join(other, "o.txt"), "w") as f:
            f.write("o\n")
        git("add", ".", cwd=other)
        git("commit", "-q", "-m", "other", cwd=other)
        git("push", "-q", "origin", "feature", cwd=other)
        before = self.remote_tip("feature")
        self.verdict(d)
        out = ct._settle_workspace(d)
        self.assertEqual(out["stack_push"], "failed:rejected", out)
        self.assertEqual(out["state"], "held")
        self.assertEqual(self.remote_tip("feature"), before)

    def test_a_task_without_the_stack_is_unchanged(self):
        d, rec = self.task(stack_rec=False)
        self.commit(rec)
        self.verdict(d)                         # even a PASS file means nothing without a Stack record
        out = ct._settle_workspace(d)
        self.assertNotIn("stack_push", out)
        self.assertEqual(out["state"], "held")
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_another_role_is_unchanged(self):
        d, rec = self.task(role="integrator")
        self.commit(rec)
        self.verdict(d)
        out = ct._settle_workspace(d)
        self.assertNotIn("stack_push", out)
        self.assertEqual(out["state"], "held")
        self.assertIsNone(self.remote_tip(rec["branch"]))


# The suite's fake claude, wrapped: after it ran, the "worker" commits its work and the "stop gate" records a verdict in
# CSTACK_STATE_DIR, as the real ones would; the plan file says which verdict and whether a commit follows it.
WORKER = textwrap.dedent('''\
    #!{py}
    import json, os, subprocess, sys, time
    p = subprocess.run([{inner!r}] + sys.argv[1:])
    plan = json.load(open({plan!r}))
    cwd = os.getcwd()
    os.remove(os.path.join(cwd, "fake-argv.json"))
    def commit(name):
        with open(os.path.join(cwd, name), "w") as f:
            f.write(name + "\\n")
        for a in (["add", name], ["commit", "-q", "-m", name]):
            subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@x", *a], cwd=cwd, check=True,
                           capture_output=True)
        time.sleep(0.02)
    commit("work.txt")
    with open(os.path.join(os.environ["CSTACK_STATE_DIR"], "acceptance.json"), "w") as f:
        json.dump({{"result": plan["verdict"], "steps": []}}, f)
    time.sleep(0.02)
    if plan.get("late_commit"):
        commit("late.txt")
    sys.exit(p.returncode)
''')


class PushOnPassRunnerTests(StackTaskBase):
    """A real runner on this host ("here"): start_task with repo + a worker profile, wait, read task_status."""

    def setUp(self):
        super().setUp()
        self.plan = os.path.join(self.tmp, "worker-plan.json")
        wrapper = os.path.join(self.tmp, "fake-claude-worker")
        with open(wrapper, "w") as f:
            f.write(WORKER.format(py=sys.executable, inner=os.path.join(self.tmp, "fake-claude"), plan=self.plan))
        os.chmod(wrapper, 0o755)
        os.environ["CORTADOS_CHILD_CLAUDE_BIN"] = wrapper
        self.configure()

    def _origin(self):
        origin = os.path.join(self.tmp, "origin", "demo.git")
        os.makedirs(os.path.dirname(origin))
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@x"}
        run = lambda *a, **k: subprocess.run(["git", *a], check=True, capture_output=True, env=env, **k)  # noqa: E731
        run("-c", "init.defaultBranch=main", "init", "-q", "--bare", origin)
        seed = os.path.join(self.tmp, "seed")
        run("clone", "-q", origin, seed)
        with open(os.path.join(seed, "README.md"), "w") as f:
            f.write("demo\n")
        run("add", ".", cwd=seed)
        run("commit", "-q", "-m", "init", cwd=seed)
        run("push", "-q", "origin", "HEAD:main", cwd=seed)
        return origin

    def run_worker(self, **plan):
        with open(self.plan, "w") as f:
            json.dump(plan, f)
        origin = self._origin()
        r, out = self.call("start_task", task="build it", repo=origin, cwd=None, **ACCEPT, acceptance="true")
        self.assertFalse(r.get("isError"), r)
        tid = out["task_id"]
        _, w = self.call("wait_task", task_id=tid, timeout_s=45)
        self.assertEqual(w["state"], "succeeded", w)
        tip = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/heads/task/" + tid], cwd=origin,
                             capture_output=True, text=True).stdout.strip()
        finished = [e for e in self.events() if e.get("event") == "finished" and e.get("task_id") == tid]
        return tid, w, tip, finished

    def test_pass_is_pushed_archived_and_recorded(self):
        tid, w, tip, finished = self.run_worker(verdict="PASS")
        self.assertEqual(w["stack_push"], "pushed", w)
        self.assertEqual((w["workspace"]["stack_push"], w["workspace"]["state"]), ("pushed", "archived"), w)
        self.assertEqual(tip, w["workspace"]["stack_push_sha"])
        self.assertEqual([e.get("stack_push") for e in finished], ["pushed"])
        self.assertEqual(self.export_row(tid)["workspace"]["stack_push"], "pushed")

    def test_fail_is_held_and_recorded(self):
        tid, w, tip, finished = self.run_worker(verdict="FAIL")
        self.assertEqual(w["stack_push"], "skipped:acceptance_fail", w)
        self.assertEqual(w["workspace"]["state"], "held")
        self.assertEqual(tip, "")
        self.assertEqual([e.get("stack_push") for e in finished], ["skipped:acceptance_fail"])

    def test_a_commit_after_pass_is_held(self):
        tid, w, tip, _ = self.run_worker(verdict="PASS", late_commit=True)
        self.assertEqual(w["stack_push"], "skipped:head_moved_after_pass", w)
        self.assertEqual(w["workspace"]["state"], "held")
        self.assertEqual(tip, "")

    def test_a_host_without_the_push_capability_refuses_a_worker_repo_start(self):
        sent = []

        def host(argv, stdin, timeout):
            req = json.loads(stdin)
            sent.append(req["op"])
            if req["op"] == "capabilities":     # a host with the task file but before part 2
                return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True, "result": {
                    "capabilities": list(ct.REMOTE_CAPABILITIES) + [ct.STACK_CAPABILITY, ct.STACK_TASK_CAPABILITY]}}
                ).encode(), b""
            return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True, "result": {
                "task_id": req["args"]["task_id"], "state": "running", "depth": 1,
                "stack": {"pack_digest": "sha256:" + "0" * 64}}}).encode(), b""
        self._air(transport=host, caps=False)
        text = self.refused(**ACCEPT, repo="https://example.invalid/demo.git", cwd=None)
        self.assertIn("lacks " + ct.STACK_PUSH_CAPABILITY, text)
        self.assertEqual(sent, ["capabilities"])
        r, _ = self.call("start_task", task="no repo", **ACCEPT)      # a worker without a repo does not need it
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(sent, ["capabilities", "start"])


if __name__ == "__main__":
    unittest.main()
