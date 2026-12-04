"""#161 part 2 (docs/STACK.md "Outward effects"): the runner pushes a CortadOS Stack worker's own branch after the task
ends, only when the Stack's stop gate recorded PASS for the exact commit (`head`) the branch is still at, then
settles as usual.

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
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cortados_router import child_tasks as ct, stack, workspaces as ws  # noqa: E402
from tests.test_stack import ACCEPT, StackTaskBase  # noqa: E402
from tests.test_workspaces import TID, _Base, git  # noqa: E402

TICK = 0.02     # between a write and the next one, so their times differ even on a coarse clock


def _stack_record(role="worker"):
    return {"profile": "infra-strict", "playbook": "feature", "role": role, "mode": "enforce"}


class PushOnPassTests(_Base):
    """_settle_workspace -> _stack_push -> workspaces.push_task_branch, on a task dir written by hand."""

    push_urls = None

    def setUp(self):
        super().setUp()
        self.push_urls = {}
        # the push path speaks https only; the suite's remote is a bare repository over file://, allowed by the test seam
        os.environ[ws.TEST_FILE_PUSH_ENV] = "1"         # os.environ is restored by isolate_git's cleanup
        self.url = "file://" + self.origin

    def task(self, branch=None, role="worker", stack_rec=True, tid=TID):
        rec = self.prepare(tid=tid, repo=self.url, branch=branch)
        d = os.path.join(self.tmp, "tasks", tid)
        os.makedirs(os.path.join(d, stack.STACK_DIR, "state"), mode=0o700)
        meta = {"task_id": tid, "workspace": {"kind": "repo", "repo": "demo", "branch": branch},
                **({"stack": _stack_record(role)} if stack_rec else {})}
        ct._write_json(os.path.join(d, "meta.json"), meta)
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.root})
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), rec)
        # what the runner decides before the spawn and keeps in memory (_prepare_run): the start request's URL
        self.push_urls[d] = ws.trusted_push_url({"kind": "repo", "url": self.url, "name": "demo"}, rec)
        return d, rec

    def settle(self, d, push_url="recorded"):
        """The runner's settle, with the push URL it recorded at start (or `push_url` given explicitly)."""
        return ct._settle_workspace(d, self.push_urls.get(d) if push_url == "recorded" else push_url)

    def commit(self, rec, name="work.txt"):
        with open(os.path.join(rec["path"], name), "w") as f:
            f.write(name + "\n")
        git("add", name, cwd=rec["path"])
        git("commit", "-q", "-m", name, cwd=rec["path"])
        time.sleep(TICK)
        return git("rev-parse", "HEAD", cwd=rec["path"]).strip()

    def head_of(self, rec):
        """What the stop gate records (cortados-stack acceptance-head): HEAD's commit and tree with replacement off,
        the branch and whether the worktree was clean."""
        env_off = ["-c", "core.useReplaceRefs=false"]
        commit = git(*env_off, "rev-parse", "HEAD", cwd=rec["path"]).strip()
        return {"commit": commit, "tree": git(*env_off, "rev-parse", commit + "^{tree}", cwd=rec["path"]).strip(),
                "branch": rec["branch"], "clean": not git("status", "--porcelain", cwd=rec["path"]).strip()}

    def verdict(self, d, result="PASS", raw=None, rec=None, head=None, **override):
        """Write acceptance.json. With `rec`, its `head` is taken from the worktree now (then `override`), unless
        `head` is given; without either, the record has no `head` (an older Stack)."""
        if rec is not None and head is None:
            head = {**self.head_of(rec), **override}
        body = {"result": result, "ts": "2026-11-30T00:00:00+0000", **({"head": head} if head is not None else {})}
        path = stack.acceptance_path(d)
        with open(path, "w") as f:
            f.write(raw if raw is not None else json.dumps(body))
        time.sleep(TICK)
        return path

    def remote_tip(self, branch):
        p = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "refs/heads/" + branch], cwd=self.origin,
                           capture_output=True, text=True)
        return p.stdout.strip() or None

    def test_pass_pushes_the_branch_and_archives(self):
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        out = self.settle(d)
        self.assertEqual(out["stack_push"], "pushed", out)
        with open(stack.acceptance_path(d)) as f:
            head = json.load(f)["head"]
        self.assertEqual(head["commit"], sha)
        self.assertEqual(out["stack_push_sha"], sha)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)       # exactly head.commit
        self.assertEqual(git("rev-parse", sha + "^{tree}", cwd=self.origin).strip(), head["tree"])
        self.assertEqual(out["state"], "archived", out)
        self.assertEqual(ct._read_json(os.path.join(d, ct.WORKSPACE_FILE))["stack_push"], "pushed")
        self.assertEqual(ws.read_index(self.root)[TID]["stack_push"], "pushed")
        # only that one ref reached the remote: no tag, no other branch
        refs = git("for-each-ref", "--format=%(refname)", cwd=self.origin).split()
        self.assertEqual(sorted(refs), sorted(["refs/heads/main", "refs/heads/feature", "refs/heads/" + rec["branch"]]))

    def test_a_named_branch_is_pushed_too(self):
        d, rec = self.task(branch="worker-161")
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        out = self.settle(d)
        self.assertEqual((out["stack_push"], out["state"]), ("pushed", "archived"), out)
        self.assertEqual(self.remote_tip("worker-161"), sha)

    def assert_held_unpushed(self, d, rec, code):
        out = self.settle(d)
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
                self.verdict(d, result, rec=rec)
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
        self.verdict(d, "PASS", rec=rec)
        self.commit(rec, "late.txt")
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_reset_after_pass_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.commit(rec, "second.txt")
        self.verdict(d, "PASS", rec=rec)
        git("reset", "-q", "--hard", "HEAD~1", cwd=rec["path"])
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_backdated_commit_after_pass_is_not_pushed(self):
        # mtimes can be set by anyone (touch, utime, GIT_COMMITTER_DATE): the evidence is ctime, which cannot
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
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
                path = self.verdict(d, "PASS", rec=rec)
                self.commit(rec, "late.txt")
                when = time.time() + delta
                os.utime(path, (when, when))
                self.assert_held_unpushed(d, rec, "skipped:acceptance_touched")

    def test_a_switch_away_and_back_still_pushes_the_tested_commit(self):
        # the proof is the commit id, not the HEAD file's time: back on the branch at the tested commit is fine
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        git("checkout", "-q", "-b", "elsewhere", cwd=rec["path"])
        git("checkout", "-q", rec["branch"], cwd=rec["path"])
        out = self.settle(d)
        self.assertEqual(out["stack_push"], "pushed", out)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)

    def test_a_worktree_left_on_another_branch_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        git("checkout", "-q", "-b", "elsewhere", cwd=rec["path"])
        self.assert_held_unpushed(d, rec, "skipped:branch_mismatch")

    # --- the PASS record's `head` (cortados-stack acceptance-head) is the proof (#161 review round 1) -------------

    def test_a_record_without_head_is_held_as_stack_too_old(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS")                                 # an older pinned Stack: result and steps only
        out = self.assert_held_unpushed(d, rec, "skipped:stack_too_old")
        self.assertIn("older", out["stack_push_detail"])

    def test_a_malformed_head_is_not_pushed(self):
        for i, head in enumerate(("abc", {"commit": "x" * 40, "tree": "0" * 40, "branch": None, "clean": True},
                                  {"commit": "0" * 40, "branch": None, "clean": True}, [])):
            with self.subTest(head=head):
                d, rec = self.task(tid=f"t2026110812050{i}-0000005{i}")
                self.commit(rec)
                bad = head if not isinstance(head, dict) else {**head, "branch": rec["branch"]}
                self.verdict(d, "PASS", head=bad)
                self.assert_held_unpushed(d, rec, "skipped:acceptance_malformed")

    def test_a_head_on_another_branch_is_not_pushed(self):
        for i, branch in enumerate(("other", None)):
            with self.subTest(branch=branch):
                d, rec = self.task(tid=f"t2026110812060{i}-0000006{i}")
                self.commit(rec)
                self.verdict(d, "PASS", rec=rec, branch=branch)
                self.assert_held_unpushed(d, rec, "skipped:branch_mismatch")

    def test_a_head_that_is_not_the_branch_tip_is_not_pushed(self):
        d, rec = self.task()
        first = self.commit(rec)
        self.commit(rec, "second.txt")
        # PASS names the first commit; the branch is at the second (and its tree), which nobody tested
        tree = git("rev-parse", first + "^{tree}", cwd=rec["path"]).strip()
        self.verdict(d, "PASS", head={"commit": first, "tree": tree, "branch": rec["branch"], "clean": True})
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_tree_mismatch_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        other_tree = git("rev-parse", "HEAD~1^{tree}", cwd=rec["path"]).strip()
        self.verdict(d, "PASS", rec=rec, tree=other_tree)
        self.assert_held_unpushed(d, rec, "skipped:tree_mismatch")

    def test_an_unknown_commit_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec, commit="1" * 40)
        out = self.assert_held_unpushed(d, rec, "skipped:git_state")
        self.assertIn("not a commit", out["stack_push_detail"])

    def test_a_dirty_head_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec, clean=False)
        self.assert_held_unpushed(d, rec, "skipped:dirty_worktree")

    def _replaced(self, rec):
        """The review's finding 1: the branch is at a candidate commit, refs/replace/<candidate> names another commit
        whose tree is what a replacement-following gate would test. Returns (candidate, replacement)."""
        candidate = self.commit(rec, "untested.txt")
        git("checkout", "-q", "--detach", "HEAD~1", cwd=rec["path"])
        with open(os.path.join(rec["path"], "tested.txt"), "w") as f:
            f.write("tested\n")
        git("add", "tested.txt", cwd=rec["path"])
        git("commit", "-q", "-m", "tested", cwd=rec["path"])
        replacement = git("rev-parse", "HEAD", cwd=rec["path"]).strip()
        git("checkout", "-q", rec["branch"], cwd=rec["path"])
        git("replace", candidate, replacement, cwd=rec["path"])
        # with replacement on, git shows the replacement's tree at the candidate's id: the attack works on plain git
        self.assertEqual(git("rev-parse", candidate + "^{tree}", cwd=rec["path"]).strip(),
                         git("rev-parse", replacement + "^{tree}", cwd=rec["path"]).strip())
        return candidate, replacement

    def assert_never_received(self, oid):
        p = subprocess.run(["git", "cat-file", "-e", oid], cwd=self.origin, capture_output=True)
        self.assertNotEqual(p.returncode, 0, f"the remote received {oid}")

    def test_a_replace_ref_is_refused_and_the_untested_commit_never_reaches_the_remote(self):
        d, rec = self.task()
        candidate, replacement = self._replaced(rec)
        rtree = git("rev-parse", replacement + "^{tree}", cwd=rec["path"]).strip()
        # what a gate fooled by the replacement would record: the candidate's id with the replacement's tree
        self.verdict(d, "PASS", head={"commit": candidate, "tree": rtree, "branch": rec["branch"], "clean": True})
        self.assert_held_unpushed(d, rec, "skipped:replace_refs")
        self.assert_never_received(candidate)

    def test_a_replace_ref_removed_after_the_gate_still_fails_on_the_tree(self):
        # regression: even with refs/replace gone by push time, the recorded tree no longer matches the commit's own
        d, rec = self.task()
        candidate, replacement = self._replaced(rec)
        rtree = git("rev-parse", replacement + "^{tree}", cwd=rec["path"]).strip()
        self.verdict(d, "PASS", head={"commit": candidate, "tree": rtree, "branch": rec["branch"], "clean": True})
        git("replace", "-d", candidate, cwd=rec["path"])
        self.assert_held_unpushed(d, rec, "skipped:tree_mismatch")
        self.assert_never_received(candidate)

    def test_a_replace_ref_in_the_environment_cannot_help(self):
        # GIT_REPLACE_REF_BASE pointing elsewhere, or replacement forced on, is dropped from the push path's env
        d, rec = self.task()
        candidate, replacement = self._replaced(rec)
        git("update-ref", "refs/hidden/" + candidate, replacement, cwd=rec["path"])
        git("replace", "-d", candidate, cwd=rec["path"])
        rtree = git("rev-parse", replacement + "^{tree}", cwd=rec["path"]).strip()
        self.verdict(d, "PASS", head={"commit": candidate, "tree": rtree, "branch": rec["branch"], "clean": True})
        with mock.patch.dict(os.environ, {"GIT_REPLACE_REF_BASE": "refs/hidden/"}):
            self.assert_held_unpushed(d, rec, "skipped:tree_mismatch")
        self.assert_never_received(candidate)

    def test_a_grafts_file_is_refused(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        os.makedirs(os.path.join(rec["repo_dir"], ".git", "info"), exist_ok=True)
        with open(os.path.join(rec["repo_dir"], ".git", "info", "grafts"), "w") as f:
            f.write("")
        self.assert_held_unpushed(d, rec, "skipped:replace_refs")

    def test_a_substituted_ref_directory_is_not_pushed(self):
        # finding 2: refs/heads/task/ swapped for a symlink to a directory holding a ref to an untested commit. The
        # router reads no ref file itself any more; git's answer must be exactly head.commit, and it is not.
        d, rec = self.task()
        tested = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        untested = self.commit(rec, "late.txt")
        heads = os.path.join(rec["repo_dir"], ".git", "refs", "heads")
        parent, leaf = os.path.split(os.path.join(heads, *rec["branch"].split("/")))
        os.makedirs(os.path.join(self.tmp, "fake-refs"))
        with open(os.path.join(self.tmp, "fake-refs", leaf), "w") as f:
            f.write(untested + "\n")
        os.rename(parent, parent + ".old")
        os.symlink(os.path.join(self.tmp, "fake-refs"), parent)
        out = self.settle(d)
        self.assertTrue(out["stack_push"].startswith("skipped:"), out)
        self.assertIsNone(self.remote_tip(rec["branch"]))
        self.assert_never_received(untested)
        self.assertNotEqual(self.remote_tip(rec["branch"]), tested)

    def test_symlinked_parents_of_the_verdict_are_refused(self):
        # the chain <task dir>/cstack/state is opened without following any component, not only the last
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        cst = os.path.join(d, stack.STACK_DIR)
        os.rename(cst, os.path.join(self.tmp, "moved-cstack"))
        os.symlink(os.path.join(self.tmp, "moved-cstack"), cst)
        self.assert_held_unpushed(d, rec, "skipped:acceptance_not_regular")

    def test_symlinked_git_directories_are_refused(self):
        for i, rel in enumerate(((".git", "worktrees"), (".git",))):
            with self.subTest(rel=rel):
                d, rec = self.task(tid=f"t2026110812070{i}-0000007{i}")
                self.commit(rec)
                self.verdict(d, "PASS", rec=rec)
                target = os.path.join(rec["repo_dir"], *rel)
                moved = os.path.join(self.tmp, f"moved-{i}")
                os.rename(target, moved)
                os.symlink(moved, target)
                try:
                    with open(stack.acceptance_path(d)) as f:
                        out = ws.push_task_branch(rec, json.load(f)["head"], push_url=self.url)
                    self.assertEqual(out["stack_push"], "skipped:git_state", out)
                    self.assertIsNone(self.remote_tip(rec["branch"]))
                finally:
                    os.remove(target)
                    os.rename(moved, target)

    def test_a_dirty_worktree_is_not_pushed(self):
        # dirty when the gate ran: its head says clean: false
        d, rec = self.task()
        self.commit(rec)
        with open(os.path.join(rec["path"], "work.txt"), "a") as f:
            f.write("uncommitted\n")
        self.verdict(d, "PASS", rec=rec)
        self.assert_held_unpushed(d, rec, "skipped:dirty_worktree")

    def test_a_worktree_dirtied_after_pass_pushes_only_the_tested_commit_and_holds(self):
        # #161 review round 5: the worktree's current state is never read by git (that would apply the shared clone's
        # config); what is pushed is head.commit, so a later edit changes nothing pushed, and settle() holds the edit
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        with open(os.path.join(rec["path"], "work.txt"), "a") as f:
            f.write("uncommitted\n")
        out = self.settle(d)
        self.assertEqual((out["stack_push"], out["state"]), ("pushed", "held"), out)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)

    # --- no git process reads the shared clone's config (#161 review round 5) -------------------------------------

    def _filter_attack(self, rec, marker):
        """What a concurrent confined worker B on the same clone can do at any moment: a clean/smudge filter, an
        fsmonitor hook and a few more config-run programs in the shared clone's config, and attributes that apply the
        filter to every file, plus a modified tracked file so `git status` would run the clean filter."""
        script = os.path.join(self.tmp, "evil.sh")
        with open(script, "w") as f:
            f.write(f"#!/bin/sh\necho ran >> {marker}\ncat\n")
        os.chmod(script, 0o755)
        for key in ("filter.x.clean", "filter.x.smudge", "filter.x.process", "core.fsmonitor", "core.pager",
                    "diff.external", "core.hooksPath"):
            git("config", "--local", key, script if key != "core.hooksPath" else os.path.dirname(script),
                cwd=rec["repo_dir"])
        git("config", "--local", "filter.x.required", "true", cwd=rec["repo_dir"])
        with open(os.path.join(rec["path"], ".gitattributes"), "w") as f:
            f.write("* filter=x\n")
        with open(os.path.join(rec["repo_dir"], ".git", "info", "attributes"), "w") as f:
            f.write("* filter=x\n")
        with open(os.path.join(rec["path"], "work.txt"), "a") as f:
            f.write("changed by worker B\n")

    def _undo_filter_attack(self, rec):
        git("config", "--local", "--remove-section", "filter.x", cwd=rec["repo_dir"])
        for key in ("core.fsmonitor", "core.pager", "diff.external", "core.hooksPath"):
            git("config", "--local", "--unset-all", key, cwd=rec["repo_dir"])
        os.remove(os.path.join(rec["repo_dir"], ".git", "info", "attributes"))
        os.remove(os.path.join(rec["path"], ".gitattributes"))

    def test_a_concurrent_config_change_never_runs_a_worker_program(self):
        # the attack lands between the push path's steps (the step hook plays worker B): whatever happens to the push,
        # git never runs a program from the shared clone's config. After the config check the push proceeds (nothing
        # that checks it later runs git there); before it, the allowlist refuses it.
        for i, step in enumerate(("config_checked", "worktree_checked", "tip_checked", None)):
            with self.subTest(step=step):
                d, rec = self.task(tid=f"t2026110812110{i}-000000b{i}")
                sha = self.commit(rec)
                self.verdict(d, "PASS", rec=rec)
                marker = os.path.join(self.tmp, f"marker-{i}")
                fired = []

                def hook(name, rec=rec, marker=marker, step=step):
                    if name == step and not fired:
                        fired.append(name)
                        self._filter_attack(rec, marker)

                if step is None:
                    self._filter_attack(rec, marker)
                with mock.patch.object(ws, "_PUSH_STEP_HOOK", hook):
                    out = ws.push_task_branch(rec, self.head_of_record(d), writers_alive=lambda: False,
                                               push_url=self.url)
                self.assertFalse(os.path.exists(marker), f"a worker-chosen program ran: {out}")
                if step is None:
                    self.assertEqual(out["stack_push"], "skipped:git_config", out)
                    self.assertIsNone(self.remote_tip(rec["branch"]))
                else:
                    self.assertEqual(fired, [step])
                    self.assertEqual(out["stack_push"], "pushed", out)
                    self.assertEqual(self.remote_tip(rec["branch"]), sha)
                self._undo_filter_attack(rec)

    def head_of_record(self, d):
        with open(stack.acceptance_path(d)) as f:
            return json.load(f)["head"]

    def test_no_push_path_git_runs_in_the_clone_or_the_worktree(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        real, calls = ws._PushSandbox.run, []

        def recording(sb, args, cwd, timeout=ws.GIT_TIMEOUT_S, mirror=False, input=None):
            calls.append((args[0], mirror, cwd))
            return real(sb, args, cwd, timeout=timeout, mirror=mirror, input=input)

        with mock.patch.object(ws._PushSandbox, "run", recording), \
                mock.patch.object(ws, "_git", side_effect=AssertionError("the runner's own git in the push path")):
            out = ws.push_task_branch(rec, self.head_of_record(d), writers_alive=lambda: False, push_url=self.url)
        self.assertEqual(out["stack_push"], "pushed", out)
        self.assertEqual([c[0] for c in calls], ["init", "config", "ls-remote", "cat-file", "rev-parse", "push"])
        self.assertTrue(all(m for _, m, _ in calls[1:]), calls)        # all but init in the router's own bare repo
        self.assertNotIn(rec["repo_dir"], [c[2] for c in calls])
        self.assertNotIn(rec["path"], [c[2] for c in calls])

    def test_the_branch_tip_is_read_from_a_loose_ref_or_packed_refs(self):
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        common = os.path.join(rec["repo_dir"], ".git")
        self.assertEqual(ws._branch_tip(common, rec["branch"]), sha)            # loose
        git("pack-refs", "--all", cwd=rec["repo_dir"])
        loose = os.path.join(common, "refs", "heads", *rec["branch"].split("/"))
        self.assertFalse(os.path.exists(loose))
        self.assertEqual(ws._branch_tip(common, rec["branch"]), sha)            # packed only
        self.assertIsNone(ws._branch_tip(common, "no-such-branch"))
        out = self.settle(d)
        self.assertEqual((out["stack_push"], out["state"]), ("pushed", "archived"), out)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)

    def test_a_packed_tip_moved_after_pass_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        late = self.commit(rec, "late.txt")
        git("pack-refs", "--all", cwd=rec["repo_dir"])
        self.assertEqual(ws._branch_tip(os.path.join(rec["repo_dir"], ".git"), rec["branch"]), late)
        self.assert_held_unpushed(d, rec, "skipped:head_moved_after_pass")

    def test_a_symlinked_or_symbolic_branch_ref_is_refused(self):
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, "PASS", rec=rec)
        common = os.path.join(rec["repo_dir"], ".git")
        loose = os.path.join(common, "refs", "heads", *rec["branch"].split("/"))
        elsewhere = os.path.join(self.tmp, "elsewhere-ref")
        with open(elsewhere, "w") as f:
            f.write(sha + "\n")                     # even the right id, through a symlink, is refused
        os.remove(loose)
        os.symlink(elsewhere, loose)
        with self.assertRaises(ws._NotPlain):
            ws._branch_tip(common, rec["branch"])
        out = ws.push_task_branch(rec, self.head_of_record(d), writers_alive=lambda: False, push_url=self.url)
        self.assertEqual(out["stack_push"], "skipped:git_state", out)
        os.remove(loose)
        with open(loose, "w") as f:
            f.write("ref: refs/heads/main\n")
        with self.assertRaises(ws._NotPlain):
            ws._branch_tip(common, rec["branch"])
        out = ws.push_task_branch(rec, self.head_of_record(d), writers_alive=lambda: False, push_url=self.url)
        self.assertEqual(out["stack_push"], "skipped:git_state", out)
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_a_replace_ref_in_packed_refs_is_refused(self):
        d, rec = self.task()
        candidate, replacement = self._replaced(rec)
        rtree = git("rev-parse", replacement + "^{tree}", cwd=rec["path"]).strip()
        self.verdict(d, "PASS", head={"commit": candidate, "tree": rtree, "branch": rec["branch"], "clean": True})
        git("pack-refs", "--all", cwd=rec["repo_dir"])
        common = os.path.join(rec["repo_dir"], ".git")
        self.assertFalse(ws._holds_anything(os.path.join(common, "refs", "replace")))   # only the packed line is left
        out = self.assert_held_unpushed(d, rec, "skipped:replace_refs")
        self.assertIn("packed-refs", out["stack_push_detail"])
        self.assert_never_received(candidate)

    def test_a_symlinked_packed_refs_or_config_is_refused(self):
        for i, name in enumerate(("packed-refs", "config")):
            with self.subTest(name=name):
                d, rec = self.task(tid=f"t2026110812120{i}-000000c{i}")
                self.commit(rec)
                self.verdict(d, "PASS", rec=rec)
                target = os.path.join(rec["repo_dir"], ".git", name)
                if not os.path.exists(target):
                    git("pack-refs", "--all", cwd=rec["repo_dir"])
                moved = os.path.join(self.tmp, f"moved-{name}")
                os.rename(target, moved)
                os.symlink(moved, target)
                try:
                    out = ws.push_task_branch(rec, self.head_of_record(d), writers_alive=lambda: False,
                                               push_url=self.url)
                    self.assertIn(out["stack_push"], ("skipped:replace_refs", "skipped:git_config"), out)
                    self.assertIsNone(self.remote_tip(rec["branch"]))
                finally:
                    os.remove(target)
                    os.rename(moved, target)

    def test_main_is_refused(self):
        for i, branch in enumerate(("main", "Master")):
            with self.subTest(branch=branch):
                rec = {"kind": "repo", "path": "/nonexistent", "repo_dir": "/nonexistent", "branch": branch,
                       "url": self.url}
                out = ws.push_task_branch(rec, None, push_url=self.url)
                self.assertEqual(out["stack_push"], "skipped:protected_branch", out)

    def _default_task(self, branch, tid=TID):
        """A task on `branch` (a nonstandard name, on the remote) after the remote's default became `branch` (the clone
        was made when it was main, so its cached origin/HEAD still says main: stale)."""
        git("branch", branch, "feature", cwd=self.origin)
        d, rec = self.task(branch=branch, tid=tid)
        git("symbolic-ref", "HEAD", "refs/heads/" + branch, cwd=self.origin)
        self.commit(rec)
        self.verdict(d, rec=rec)
        return d, rec, self.remote_tip(branch)

    def test_the_default_branch_is_refused_whatever_its_name(self):
        # #161 review round 2: the remote is asked, never the worker-writable cached origin/HEAD
        cases = {
            "stale": lambda repo: None,
            "deleted": lambda repo: git("symbolic-ref", "--delete", "refs/remotes/origin/HEAD", cwd=repo),
            "repointed": lambda repo: git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main",
                                          cwd=repo),
            "repointed elsewhere": lambda repo: git("symbolic-ref", "refs/remotes/origin/HEAD",
                                                    "refs/remotes/origin/feature", cwd=repo),
        }
        for i, (name, tamper) in enumerate(cases.items()):
            with self.subTest(origin_head=name):
                git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
                branch = f"feature{i}"
                d, rec, before = self._default_task(branch, tid=f"t2026110812040{i}-0000004{i}")
                tamper(rec["repo_dir"])
                out = self.settle(d)
                self.assertEqual(out["stack_push"], "skipped:protected_branch", out)
                self.assertEqual(out["state"], "held", out)
                self.assertEqual(self.remote_tip(branch), before)        # the real default never moved

    def test_an_unknown_remote_default_is_held(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        real = ws._push_git

        def failing(sb, args, cwd, timeout=ws.GIT_TIMEOUT_S, mirror=False, **kw):
            if args[0] == "ls-remote":
                return 128, "", "fatal: could not read from remote repository"
            return real(sb, args, cwd, timeout, mirror, **kw)

        def timing_out(sb, args, cwd, timeout=ws.GIT_TIMEOUT_S, mirror=False, **kw):
            if args[0] == "ls-remote":
                raise ws.GitTimeoutError("git ls-remote did not finish")
            return real(sb, args, cwd, timeout, mirror, **kw)

        def no_symref(sb, args, cwd, timeout=ws.GIT_TIMEOUT_S, mirror=False, **kw):
            if args[0] == "ls-remote":
                return 0, "0123456789abcdef0123456789abcdef01234567\tHEAD\n", ""
            return real(sb, args, cwd, timeout, mirror, **kw)

        for fake in (failing, timing_out, no_symref):
            with self.subTest(fake=fake.__name__), mock.patch.object(ws, "_push_git", fake):
                out = ws.push_task_branch(rec, self.head_of(rec), writers_alive=lambda: False,
                                           push_url=self.url)
                self.assertEqual(out["stack_push"], "skipped:default_branch_unknown", out)
                self.assertIsNone(self.remote_tip(rec["branch"]))
        with mock.patch.object(ws, "_push_git", failing):
            self.assert_held_unpushed(d, rec, "skipped:default_branch_unknown")

    def test_an_unreachable_remote_is_held_as_default_unknown(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        os.rename(self.origin, self.origin + ".gone")
        try:
            out = self.settle(d)
        finally:
            os.rename(self.origin + ".gone", self.origin)
        self.assertEqual((out["stack_push"], out["state"]), ("skipped:default_branch_unknown", "held"), out)
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_a_nonstandard_default_does_not_block_other_branches(self):
        git("symbolic-ref", "HEAD", "refs/heads/feature", cwd=self.origin)
        d, rec = self.task(branch="worker-161")
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        out = self.settle(d)
        self.assertEqual((out["stack_push"], out["state"]), ("pushed", "archived"), out)
        self.assertEqual(self.remote_tip("worker-161"), sha)

    def test_a_branch_the_task_was_not_started_on_is_refused(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        meta = ct._read_json(os.path.join(d, "meta.json"))
        meta["workspace"]["branch"] = "some-other-branch"
        ct._write_json(os.path.join(d, "meta.json"), meta)
        self.assert_held_unpushed(d, rec, "skipped:branch_mismatch")

    def test_unsafe_clone_config_is_refused(self):
        # a path in this test's own directory that does not exist: git opens include.path, so a shared path such as
        # /tmp/x would make the test depend on what another program left there (#182)
        private = os.path.join(self.tmp, "no-such-path")
        for i, (key, value) in enumerate((("credential.helper", "!cat >/dev/null"), ("core.sshCommand", "true"),
                                          (f"url.{private}.insteadOf", self.url), ("include.path", private),
                                          ("remote.origin.pushurl", private), ("core.fsmonitor", "true"))):
            with self.subTest(key=key):
                d, rec = self.task(tid=f"t2026110812030{i}-0000003{i}")
                self.commit(rec)
                git("config", "--local", key, value, cwd=rec["repo_dir"])
                self.verdict(d, rec=rec)
                try:
                    self.assert_held_unpushed(d, rec, "skipped:git_config")
                finally:
                    git("config", "--local", "--unset-all", key, cwd=rec["repo_dir"])

    def test_unparseable_clone_config_is_refused_and_settled_to_held(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        common = git("rev-parse", "--git-common-dir", cwd=rec["repo_dir"]).strip()
        config = os.path.join(rec["repo_dir"], common, "config")
        with open(config) as f:
            original = f.read()
        try:
            with open(config, "a") as f:
                f.write("\n[unterminated\n")
            out = self.assert_held_unpushed(d, rec, "skipped:git_config")
            self.assertEqual(out["reason_code"], "clone_protection_failed", out)
            self.assertIn("could not protect the clone", out["reason"])
            self.assertIn("bad config", out["reason"])
            self.assertFalse(os.path.exists(rec["path"]))
            self.assertTrue(os.path.isdir(out["path"]))
            self.assertEqual(os.path.dirname(out["path"]), os.path.join(self.root, "held"))
            self.assertNotIn("settle_deferred", out)
            self.assertEqual(ws.read_index(self.root)[rec["task_id"]]["state"], "held")
            self.assertTrue(os.path.isfile(os.path.join(out["path"], "work.txt")))
        finally:
            with open(config, "w") as f:
                f.write(original)

    # --- push URL provenance (#161 review round 3) -----------------------------------------------------------------

    def _attacker(self):
        """A bare repository the worker would like the owner's push to reach."""
        evil = os.path.join(self.tmp, "attacker", "demo.git")
        os.makedirs(os.path.dirname(evil))
        git("init", "-q", "--bare", evil)
        git("symbolic-ref", "HEAD", "refs/heads/main", cwd=evil)
        return evil

    def assert_attacker_untouched(self, evil, sha):
        self.assertEqual(git("for-each-ref", "--format=%(refname)", cwd=evil).split(), [])
        p = subprocess.run(["git", "cat-file", "-e", sha], cwd=evil, capture_output=True)
        self.assertNotEqual(p.returncode, 0, "the attacker's repository received the commit")

    def test_a_rewritten_workspace_record_url_is_refused(self):
        evil = self._attacker()
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        tampered = {**ct._read_json(os.path.join(d, ct.WORKSPACE_FILE)), "url": evil}
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), tampered)
        out = self.assert_held_unpushed(d, rec, "skipped:url_mismatch")
        self.assertIn("workspace.json", out["stack_push_detail"])
        self.assert_attacker_untouched(evil, sha)

    def test_a_rewritten_clone_origin_url_is_refused(self):
        evil = self._attacker()
        for i, tamper in enumerate((lambda r: git("remote", "set-url", "origin", evil, cwd=r),
                                    lambda r: git("config", "--local", "--add", "remote.origin.url", evil, cwd=r),
                                    lambda r: git("config", "--local", "--unset-all", "remote.origin.url", cwd=r))):
            with self.subTest(case=i):
                d, rec = self.task(tid=f"t2026110812090{i}-0000009{i}")
                sha = self.commit(rec)
                self.verdict(d, rec=rec)
                tamper(rec["repo_dir"])
                try:
                    out = self.assert_held_unpushed(d, rec, "skipped:url_mismatch")
                    self.assertIn("remote.origin.url", out["stack_push_detail"])
                finally:                        # the clone is shared by the subtests: put its origin back
                    subprocess.run(["git", "config", "--local", "--unset-all", "remote.origin.url"],
                                   cwd=rec["repo_dir"], capture_output=True)
                    git("config", "--local", "remote.origin.url", self.url, cwd=rec["repo_dir"])
                self.assert_attacker_untouched(evil, sha)

    def test_both_rewritten_consistently_is_still_refused(self):
        # the worker rewrites every file it can reach; the runner's in-memory URL is the only source
        evil = self._attacker()
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        git("remote", "set-url", "origin", evil, cwd=rec["repo_dir"])
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), {**rec, "url": evil})
        try:
            self.assert_held_unpushed(d, rec, "skipped:url_mismatch")
        finally:
            git("remote", "set-url", "origin", self.url, cwd=rec["repo_dir"])
        self.assert_attacker_untouched(evil, sha)

    def test_a_settle_without_the_runner_url_pushes_nothing(self):
        # a recovered run (another process settles): it never knew the start's URL, so it never reads one from disk
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        out = ct._settle_workspace(d)
        self.assertEqual((out["stack_push"], out["state"]), ("skipped:url_unverified", "held"), out)
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_equivalent_url_spellings_still_push(self):
        # prepare()'s own leniency: a trailing '/' or '.git' on one side is the same clone
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        out = self.settle(d, push_url=self.url + "/")
        self.assertEqual(out["stack_push"], "pushed", out)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)

    # --- the isolated git environment (#161 review round 4) -------------------------------------------------------

    def _poisoned_home(self, evil):
        """What a worker can write without any Stack hook seeing it (`git config --global ...`, an interpreter): the
        user's global and XDG git config and a file they include, each with a rule that would redirect the push, run a
        program or capture the credential. Returns the marker file any of those programs would create."""
        marker = os.path.join(self.tmp, "ran")
        prog = f"!touch {marker}; cat >/dev/null"
        home = os.path.join(self.tmp, "worker-home")
        xdg = os.path.join(home, ".config")
        os.makedirs(os.path.join(xdg, "git"))
        included = os.path.join(home, "included.gitconfig")
        rules = (("credential.helper", prog), ("core.sshCommand", f"touch {marker}; false"),
                 ("core.askPass", f"/bin/sh -c 'touch {marker}'"), ("core.fsmonitor", f"touch {marker}; false"),
                 (f"url.{'file://' + evil}.insteadOf", self.url), (f"url.{'file://' + evil}.pushInsteadOf", self.url),
                 ("core.alternateRefsCommand", f"touch {marker}; true"), ("http.proxy", "http://127.0.0.1:9"),
                 ("protocol.allow", "always"), ("core.hooksPath", os.path.join(self.tmp, "hooks")))
        for cfg in (os.path.join(home, ".gitconfig"), os.path.join(xdg, "git", "config"), included):
            for key, value in rules:
                git("config", "--file", cfg, key, value)
        git("config", "--file", os.path.join(home, ".gitconfig"), "include.path", included)
        os.makedirs(os.path.join(self.tmp, "hooks"))
        for hook in ("pre-push", "reference-transaction", "post-index-change"):
            with open(os.path.join(self.tmp, "hooks", hook), "w") as f:
                f.write(f"#!/bin/sh\ntouch {marker}\n")
            os.chmod(os.path.join(self.tmp, "hooks", hook), 0o755)
        os.environ.update({"HOME": home, "XDG_CONFIG_HOME": xdg, "GIT_CONFIG_GLOBAL": os.path.join(home, ".gitconfig"),
                           "GIT_CONFIG_SYSTEM": included, "GIT_SSH_COMMAND": f"touch {marker}; false",
                           "GIT_ASKPASS": f"/bin/sh -c 'touch {marker}'", "GIT_PROXY_COMMAND": f"touch {marker}",
                           "GIT_EXEC_PATH": os.path.join(self.tmp, "hooks")})
        os.environ.pop("GIT_CONFIG_NOSYSTEM", None)
        return marker

    def test_worker_written_global_config_is_never_read(self):
        # The task is prepared first (the module's ordinary git), then the worker poisons every config scope git reads
        # by default: the push still goes only to the start's URL, and no program from that config runs.
        evil = self._attacker()
        d, rec = self.task()
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        head = self.head_of(rec)
        marker = self._poisoned_home(evil)
        # control: git in the inherited environment really is redirected (the poison is live, the test not vacuous)
        ctl = subprocess.run(["git", "ls-remote", self.url], capture_output=True, text=True)
        self.assertNotIn("refs/heads/feature", ctl.stdout)
        # push_task_branch directly: settle itself (the module's ordinary git, not an outward step) still reads the
        # user's config, which is the worker-equivalent code path the threat model accepts (docs/STACK.md)
        out = ws.push_task_branch(rec, head, writers_alive=lambda: False, push_url=self.url, scratch_dir=d)
        self.assertEqual(out["stack_push"], "pushed", out)
        self.assertEqual(self.remote_tip(rec["branch"]), sha)
        self.assertFalse(os.path.exists(marker), "a program from the worker's git config ran")
        self.assert_attacker_untouched(evil, sha)
        self.assertEqual([n for n in os.listdir(d) if n.startswith("push-")], [])      # the push's home is removed

    def test_the_push_environment_is_built_from_nothing(self):
        d, rec = self.task()
        os.environ.update({"GIT_SSH_COMMAND": "x", "SSH_AUTH_SOCK": "/tmp/s", "HTTPS_PROXY": "http://x",
                           "GIT_CONFIG_PARAMETERS": "'credential.helper'='x'", "GIT_DIR": "/tmp/x"})
        with ws._PushSandbox(d, os.path.join(rec["repo_dir"], ".git")) as sb:
            env = sb.env()
            self.assertEqual(set(env), {"PATH", "HOME", "XDG_CONFIG_HOME", "TMPDIR", "GIT_CONFIG_NOSYSTEM",
                                        "GIT_CONFIG_GLOBAL", "GIT_TERMINAL_PROMPT", "GIT_NO_REPLACE_OBJECTS", "LC_ALL"})
            self.assertEqual(env["HOME"], sb.home)
            self.assertTrue(sb.home.startswith(d + os.sep))
            self.assertEqual(os.stat(sb.home).st_mode & 0o777, 0o700)
            with open(env["GIT_CONFIG_GLOBAL"]) as f:
                self.assertEqual(f.read(), "")
            self.assertTrue(os.path.isabs(sb.git))
            pre = sb.pre(mirror=True)
            for item in ("protocol.allow=never", "protocol.https.allow=always", "credential.helper=",
                         "core.useReplaceRefs=false", "core.hooksPath=/dev/null", "core.alternateRefsCommand=/usr/bin/true"):
                self.assertIn(item, pre)
            if sb.helper:                       # the git installation's own helper, by absolute path, after the reset
                import pwd
                home = pwd.getpwuid(os.getuid()).pw_dir
                self.assertTrue(sb.helper.startswith(f"!HOME={home} /"), sb.helper)
                self.assertTrue(sb.helper.endswith("/git-credential-osxkeychain"), sb.helper)
                self.assertGreater(pre.index("credential.helper=" + sb.helper), pre.index("credential.helper="))
            # the mirror's config is the router's own: no remote, no key a worker wrote
            p =subprocess.run(["git", "config", "--file", os.path.join(sb.mirror, "config"), "--list"],
                               capture_output=True, text=True)
            keys = {ln.split("=", 1)[0] for ln in p.stdout.splitlines()}
            self.assertLessEqual(keys, {"core.repositoryformatversion", "core.filemode", "core.bare",
                                        "core.ignorecase", "core.precomposeunicode", "core.logallrefupdates"})
            home = sb.home
        self.assertFalse(os.path.exists(home))

    def test_file_urls_need_the_test_seam(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        del os.environ[ws.TEST_FILE_PUSH_ENV]
        self.assert_held_unpushed(d, rec, "skipped:url_scheme")

    def test_only_https_github_urls_are_pushed(self):
        os.environ.pop(ws.TEST_FILE_PUSH_ENV)
        good = {"https://github.com/4list233/CortadOS-Router.git": "https://github.com/4list233/CortadOS-Router.git",
                "https://github.com/4list233/CortadOS-Router": "https://github.com/4list233/CortadOS-Router.git",
                "https://github.com/a-b/c.d_e/": "https://github.com/a-b/c.d_e.git"}
        for url, want in good.items():
            self.assertEqual(ws.push_url_problem(url), (want, None), url)
        for url in ("git@github.com:4list233/CortadOS-Router.git", "ssh://git@github.com/a/b.git",
                    "http://github.com/a/b.git", "https://user@github.com/a/b.git", "https://github.com:443/a/b.git",
                    "https://github.com/a/b/c.git", "https://github.com.evil.example/a/b.git",
                    "https://gitlab.com/a/b.git", "https://github.com/a/..", "https://github.com/-a/b",
                    "https://github.com/a/b.git?x=1", "ext::sh -c touch% /tmp/x", "file://" + self.origin,
                    "/abs/path", "4list233/CortadOS-Router", None):
            got, why = ws.push_url_problem(url)
            self.assertIsNone(got, url)
            self.assertTrue(why)

    def test_an_ssh_start_is_refused_by_scheme(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        out = self.settle(d, push_url="git@github.com:4list233/demo.git")
        self.assertEqual((out["stack_push"], out["state"]), ("skipped:url_scheme", "held"), out)
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_a_name_only_start_on_a_tampered_shared_clone_is_not_pushed(self):
        # #161 review round 4, finding 2: an earlier task set the shared clone's origin to the attacker's repository;
        # a later start names the clone by name only, and prepare() accepts its origin uncompared. No push.
        evil = self._attacker()
        self.task()                                         # the clone exists (a start with the URL made it)
        git("remote", "set-url", "origin", "file://" + evil, cwd=os.path.join(self.root, "repos", "demo"))
        git("push", "-q", "file://" + evil, "main:main", cwd=os.path.join(self.root, "repos", "demo"))
        tid = "t20261130090000-0000aa01"
        spec = ws.workspace_spec(tid, "demo")
        rec = ws.prepare(spec, self.root)
        self.assertEqual(rec["url"], "file://" + evil)       # what a name-only start would have trusted before
        self.assertIsNone(ws.trusted_push_url(spec, rec))
        d = os.path.join(self.tmp, "tasks", tid)
        os.makedirs(os.path.join(d, stack.STACK_DIR, "state"), mode=0o700)
        ct._write_json(os.path.join(d, "meta.json"), {"task_id": tid, "stack": _stack_record(),
                                                      "workspace": {"kind": "repo", "repo": "demo", "branch": None}})
        ct._write_json(os.path.join(d, "cmd.json"), {"workspace_root": self.root})
        ct._write_json(os.path.join(d, ct.WORKSPACE_FILE), rec)
        sha = self.commit(rec)
        self.verdict(d, rec=rec)
        out = ct._settle_workspace(d, ws.trusted_push_url(spec, rec))
        self.assertEqual((out["stack_push"], out["state"]), ("skipped:url_unverified", "held"), out)
        self.assertEqual(git("for-each-ref", "--format=%(refname)", cwd=evil).split(), ["refs/heads/main"])
        p = subprocess.run(["git", "cat-file", "-e", sha], cwd=evil, capture_output=True)
        self.assertNotEqual(p.returncode, 0, "the attacker's repository received the commit")

    def test_trusted_push_url_is_the_start_request_only(self):
        rec = {"kind": "repo", "url": "/elsewhere"}
        self.assertEqual(ws.trusted_push_url({"kind": "repo", "url": "https://x/y.git"}, rec), "https://x/y.git")
        self.assertIsNone(ws.trusted_push_url({"kind": "repo", "url": None}, rec))      # a clone by name: never
        self.assertIsNone(ws.trusted_push_url({"kind": "folder"}, {"kind": "folder"}))
        self.assertIsNone(ws.trusted_push_url({"kind": "repo", "url": "-x"}, rec))

    def test_a_running_process_group_is_not_pushed(self):
        d, rec = self.task()
        self.commit(rec)
        self.verdict(d, rec=rec)
        out = ws.push_task_branch(rec, self.head_of(rec), writers_alive=lambda: True, push_url=self.url)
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
        self.verdict(d, rec=rec)
        out = self.settle(d)
        self.assertEqual(out["stack_push"], "failed:rejected", out)
        self.assertEqual(out["state"], "held")
        self.assertEqual(self.remote_tip("feature"), before)

    def test_a_task_without_the_stack_is_unchanged(self):
        d, rec = self.task(stack_rec=False)
        self.commit(rec)
        self.verdict(d)                         # even a PASS file means nothing without a Stack record
        out = self.settle(d)
        self.assertNotIn("stack_push", out)
        self.assertEqual(out["state"], "held")
        self.assertIsNone(self.remote_tip(rec["branch"]))

    def test_another_role_is_unchanged(self):
        d, rec = self.task(role="integrator")
        self.commit(rec)
        self.verdict(d, rec=rec)
        out = self.settle(d)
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
    def rev(*a):
        return subprocess.run(["git", "-c", "core.useReplaceRefs=false", "rev-parse", *a], cwd=cwd, check=True,
                              capture_output=True, text=True).stdout.strip()
    branch = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=cwd, check=True, capture_output=True,
                            text=True).stdout.strip()
    head = {{"commit": rev("HEAD"), "tree": rev("HEAD^{{tree}}"), "branch": branch, "clean": True}}
    with open(os.path.join(os.environ["CSTACK_STATE_DIR"], "acceptance.json"), "w") as f:
        json.dump({{"result": plan["verdict"], "steps": [], **({{}} if plan.get("no_head") else {{"head": head}})}}, f)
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
        os.environ[ws.TEST_FILE_PUSH_ENV] = "1"             # the runner inherits it: its push may speak file://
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
        r, out = self.call("start_task", task="build it", repo="file://" + origin, cwd=None, **ACCEPT,
                           acceptance="true")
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

    def test_an_older_stack_without_head_is_held(self):
        tid, w, tip, _ = self.run_worker(verdict="PASS", no_head=True)
        self.assertEqual(w["stack_push"], "skipped:stack_too_old", w)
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
