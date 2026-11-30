"""CortadOS Stack child tasks (#133, docs/STACK.md) against a FAKE Stack (tests/fixtures/fake-cstack: a tiny resolver and
two hooks, committed into a throwaway git checkout per test), a fake claude, a fake node and a fake ssh transport. No
real claude, no real Stack, no ssh; every state dir is a throwaway. StackRealResolveTests runs the real cstack resolve
only when CORTADOS_TEST_CSTACK names a checkout (skipped otherwise)."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import child_tasks as ct
from cortados_router import session
from cortados_router import stack
from tests.git_isolation import isolate_git
from tests.test_child_tasks import ChildTaskBase, _load

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "fake-cstack"
ACCEPT = {"profile": "infra-strict", "playbook": "feature", "role": "worker"}
PUSH_MAIN = {"tool_name": "Bash", "tool_input": {"command": "git push origin x:main"}}

# Wraps the suite's fake claude: records the child's whole env and its settings file, then runs the usual fake.
DUMPER = textwrap.dedent('''\
    #!{py}
    import json, os, sys
    s = sys.argv[sys.argv.index("--settings") + 1] if "--settings" in sys.argv else None
    out = os.path.join(os.getcwd(), "stack-seen.json")
    with open(out + ".tmp", "w") as f:       # then renamed: seen() never reads a half-written file
        json.dump({{"env": dict(os.environ), "settings": json.load(open(s)) if s else None}}, f)
    os.replace(out + ".tmp", out)
    os.execv({inner!r}, [{inner!r}] + sys.argv[1:])
''')


def _git(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args], cwd=cwd,
                          check=True, capture_output=True, text=True).stdout.strip()


def make_pack(parent, name="pack", extra_files=()):
    """A committed copy of the fake Stack; returns (checkout, commit)."""
    home = os.path.join(parent, name)
    shutil.copytree(FIXTURE, home)
    for rel in extra_files:
        Path(home, rel).write_text("x\n")
    _git(home, "init", "-q")
    _git(home, "add", "-A")
    _git(home, "commit", "-q", "-m", "fake stack")
    return os.path.realpath(home), _git(home, "rev-parse", "HEAD")


def make_node(parent):
    node = os.path.join(parent, "node")
    with open(node, "w") as f:
        f.write("#!/bin/sh\necho v22.11.0\n")
    os.chmod(node, 0o755)
    return node


def write_config(home_dir, cfg, mode=0o600):
    d = os.path.join(home_dir, ".config", "cortados")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "stack.json")
    with open(path, "w") as f:
        f.write(cfg if isinstance(cfg, str) else json.dumps(cfg))
    os.chmod(path, mode)
    return path


def clear_inherited_stack_env(test):
    """Drop the CSTACK_*/PACK_*/CC_SAFETY_NET_* variables this process inherited (the suite may itself run inside a Stack
    child): child_tasks strips them from every child, so a test comparing a child's env with os.environ would see them
    on one side only. Restored after the test."""
    p = mock.patch.dict(os.environ)
    p.start()
    test.addCleanup(p.stop)
    for k in [k for k in os.environ if k.startswith(stack.ENV_PREFIXES)]:
        del os.environ[k]


class StackUnitTests(unittest.TestCase):
    def setUp(self):
        clear_inherited_stack_env(self)
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        isolate_git(self)
        self.home, self.commit = make_pack(self.tmp)
        self.node = make_node(self.tmp)
        self.cfg = {"pack_home": self.home, "pack_commit": self.commit, "pack_node": self.node, "mode": "log"}

    def conf(self, **kw):
        return write_config(self.tmp, {**self.cfg, **kw})

    def test_request_is_none_without_any_stack_field(self):
        self.assertIsNone(stack.request())
        self.assertIsNone(stack.request("", None, "", ""))

    def test_request_needs_all_three(self):
        with self.assertRaisesRegex(stack.StackError, "missing: playbook"):
            stack.request(profile="infra-strict", role="worker")
        with self.assertRaisesRegex(stack.StackError, "missing: profile, playbook, role"):
            stack.request(overlay="/x/overlay.json")

    def test_request_refuses_values_that_could_be_flags(self):
        for bad in ("--overlay", "Infra", "a b", 5, "x" * 65):
            with self.assertRaises(stack.StackError):
                stack.request(bad, "feature", "worker")
        with self.assertRaisesRegex(stack.StackError, "absolute path"):
            stack.request("infra-strict", "feature", "worker", "rel/overlay.json")

    def test_config_refusals(self):
        missing = os.path.join(self.tmp, "nope.json")
        with self.assertRaisesRegex(stack.StackError, "has no CortadOS Stack config"):
            stack.load_config(missing)
        for body, why in (("{nope", "not valid JSON"), (json.dumps({**self.cfg, "x": 1}), "exactly the keys"),
                          (json.dumps({k: v for k, v in self.cfg.items() if k != "mode"}), "exactly the keys"),
                          (json.dumps({**self.cfg, "mode": "warn"}), "mode in"),
                          (json.dumps({**self.cfg, "pack_commit": "main"}), "40-hex"),
                          (json.dumps({**self.cfg, "pack_node": os.path.join(self.tmp, "no-node")}), "pack_node"),
                          (json.dumps({**self.cfg, "pack_home": "relative/dir"}), "pack_home")):
            with self.assertRaisesRegex(stack.StackError, why):
                stack.load_config(write_config(self.tmp, body))
        with self.assertRaisesRegex(stack.StackError, "writable by no one else"):
            stack.load_config(write_config(self.tmp, self.cfg, mode=0o666))

    def test_checkout_must_be_the_pinned_clean_top_level(self):
        cfg = stack.load_config(self.conf())
        self.assertTrue(stack.check_checkout(cfg).endswith("cstack/bin/cstack"))
        with self.assertRaisesRegex(stack.StackError, "not the pinned pack_commit"):
            stack.check_checkout(stack.load_config(self.conf(pack_commit="0" * 40)))
        with self.assertRaisesRegex(stack.StackError, "not the top level"):
            stack.check_checkout(stack.load_config(self.conf(pack_home=os.path.join(self.home, "cstack"))))
        Path(self.home, "stray.txt").write_text("untracked\n")
        with self.assertRaisesRegex(stack.StackError, "modified or untracked"):
            stack.check_checkout(cfg)
        os.unlink(os.path.join(self.home, "stray.txt"))
        with open(os.path.join(self.home, "cstack", "VERSION"), "a") as f:
            f.write("edited\n")
        with self.assertRaisesRegex(stack.StackError, "modified or untracked"):
            stack.check_checkout(cfg)

    def test_ignored_files_do_not_make_the_checkout_dirty(self):
        Path(self.home, ".gitignore").write_text("__pycache__/\n")
        _git(self.home, "add", ".gitignore")
        _git(self.home, "commit", "-q", "-m", "ignore")
        cfg = stack.load_config(self.conf(pack_commit=_git(self.home, "rev-parse", "HEAD")))
        os.makedirs(os.path.join(self.home, "cstack", "hooks", "__pycache__"))
        Path(self.home, "cstack", "hooks", "__pycache__", "x.pyc").write_text("")
        stack.check_checkout(cfg)

    def test_resolve_and_record(self):
        cfg = stack.load_config(self.conf())
        plan = stack.prepare(cfg, stack.request(**ACCEPT), "here")
        rec = plan["record"]
        self.assertEqual(rec["pack_digest"], plan["bundle"]["cstack_digest"])
        self.assertRegex(rec["pack_digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(rec["bundle_sha256"], stack.bundle_sha256(plan["bundle"]))
        self.assertEqual((rec["pack_commit"], rec["host"], rec["mode"], rec["pack_version"]),
                         (self.commit, "here", "log", "0.0.1-fake"))
        self.assertFalse(rec["mode_confirmed"])

    def test_unknown_values_are_refused_with_the_stacks_message(self):
        cfg = stack.load_config(self.conf())
        with self.assertRaisesRegex(stack.StackError, "cstack: error: unknown profile 'nope'; known profiles"):
            stack.resolve(cfg, stack.request("nope", "feature", "worker"))
        with self.assertRaisesRegex(stack.StackError, "role 'planner' takes no part"):
            stack.resolve(cfg, stack.request("infra-strict", "feature", "planner"))

    def test_unresolved_is_refused_and_an_overlay_resolves_it(self):
        cfg = stack.load_config(self.conf())
        with self.assertRaisesRegex(stack.StackError, "banned_apis unresolved; the task is BLOCKED"):
            stack.resolve(cfg, stack.request("needs-overlay", "feature", "worker"))
        overlay = os.path.join(self.tmp, "overlay.json")
        Path(overlay).write_text(json.dumps({"banned_apis": ["eval"]}))
        plan = stack.prepare(cfg, stack.request("needs-overlay", "feature", "worker", overlay), "here")
        self.assertEqual(plan["record"]["overlay"], overlay)
        self.assertRegex(plan["record"]["overlay_sha256"], r"^sha256:")
        with self.assertRaisesRegex(stack.StackError, "not a file"):
            stack.resolve(cfg, stack.request("needs-overlay", "feature", "worker", overlay + ".missing"))

    def test_a_bundle_echoing_another_mode_is_refused(self):
        home, commit = make_pack(self.tmp, "pack-echo", ["cstack/ECHO_MODE"])
        cfg = stack.load_config(self.conf(pack_home=home, pack_commit=commit))
        plan = stack.prepare(cfg, stack.request(**ACCEPT), "here")
        self.assertTrue(plan["record"]["mode_confirmed"])
        bundle = dict(plan["bundle"], mode="enforce")
        with self.assertRaisesRegex(stack.StackError, "answered mode 'enforce'"):
            stack.check_bundle(bundle, stack.request(**ACCEPT), cfg)

    def test_a_bundle_setting_a_router_owned_variable_is_refused(self):
        cfg = stack.load_config(self.conf())
        req = stack.request(**ACCEPT)
        plan = stack.prepare(cfg, req, "here")
        stack.check_bundle(plan["bundle"], req, cfg)       # the resolver's own CSTACK_HOME / CSTACK_NODE echo passes
        for name in ("CSTACK_APPROVAL_KEY_FILE", "PACK_APPROVAL_KEY_FILE", "CSTACK_MODE", "PACK_MODE",
                     "CSTACK_STATE_DIR", "PACK_STATE_DIR", "CSTACK_TASK_FILE", "PACK_TASK_FILE",
                     "CSTACK_BUNDLE_FILE", "PACK_BUNDLE_FILE", "PACK_HOME", "PACK_NODE"):
            bundle = dict(plan["bundle"], env={**plan["bundle"]["env"], name: "/x"})
            with self.assertRaisesRegex(stack.StackError, f"sets {name}, which only the router sets"):
                stack.check_bundle(bundle, req, cfg)
        bundle = dict(plan["bundle"], env={**plan["bundle"]["env"], "CSTACK_HOME": self.tmp})
        with self.assertRaisesRegex(stack.StackError, "another CSTACK_HOME"):
            stack.check_bundle(bundle, req, cfg)
        # and the env the child gets never carries an approval key, whatever the bundle had
        tdir = os.path.join(self.tmp, "tdir-ok")
        os.makedirs(tdir)
        env = stack.materialize(plan, tdir, "t1", None, "goal")
        self.assertFalse([k for k in env if k.endswith("APPROVAL_KEY_FILE")])
        self.assertEqual(env["CSTACK_HOME"], env["PACK_HOME"])
        self.assertEqual(env["CSTACK_HOME"], os.path.join(self.home, "cstack"))

    def test_bundle_env_is_an_allowlist_and_identity_must_match_the_request(self):
        cfg = stack.load_config(self.conf())
        req = stack.request(**ACCEPT)
        plan = stack.prepare(cfg, req, "here")
        base = plan["bundle"]["env"]
        self.assertTrue(set(base) <= stack.ALLOWED_BUNDLE_ENV)       # the resolver's normal output passes
        stack.check_bundle(plan["bundle"], req, cfg)

        def refused(extra, pattern):
            bundle = dict(plan["bundle"], env={**base, **extra})
            with self.assertRaisesRegex(stack.StackError, pattern) as cm:
                stack.check_bundle(bundle, req, cfg)
            for v in extra.values():                                  # the value never reaches the message
                self.assertNotIn(v, str(cm.exception))
        refused({"CSTACK_ROLE": "admin-x9"}, r"sets CSTACK_ROLE to another role")
        refused({"PACK_PROFILE": "lax-x9"}, r"sets PACK_PROFILE to another profile")
        refused({"CSTACK_PLAYBOOK": "hotfix-x9"}, r"sets CSTACK_PLAYBOOK to another playbook")
        refused({"PACK_ROLE": "admin-x9"}, r"sets PACK_ROLE to another role")
        refused({"CSTACK_FOO": "secret-x9"}, r"env sets CSTACK_FOO, not a variable")
        refused({"CSTACK_OVERLAY": "/secret-x9"}, r"env sets CSTACK_OVERLAY, not a variable")
        refused({"CC_SAFETY_NET_OTHER": "secret-x9"}, r"env sets CC_SAFETY_NET_OTHER, not a variable")
        refused({"NODE_OPTIONS": "--require=/secret-x9"}, r"env sets NODE_OPTIONS, not a variable")
        refused({"PATH": "/secret-x9"}, r"env sets PATH, not a variable")
        refused({"CSTACK_VERSION": "9.9.9-x9"}, r"CSTACK_VERSION to another version")
        refused({"CSTACK_ALLOWED_OUTWARD": "push-x9", "PACK_ALLOWED_OUTWARD": "none-x9"},
                r"CSTACK_ALLOWED_OUTWARD/PACK_ALLOWED_OUTWARD to different values")
        # allowlisted names with the right values pass, under either spelling
        ok = dict(plan["bundle"], env={**base, "PACK_ROLE": req["role"], "CSTACK_VERSION": plan["bundle"]["cstack_version"],
                                       "CSTACK_ALLOWED_OUTWARD": "", "PACK_ALLOWED_OUTWARD": "",
                                       "CC_SAFETY_NET_LEVEL": "strict"})
        stack.check_bundle(ok, req, cfg)

    def test_merge_hooks_keeps_ours_first_and_adds_theirs(self):
        ours = {"PreToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "ours"}]}],
                "PostToolUse": [{"matcher": "*", "hooks": [{"type": "command", "command": "steer"}]}]}
        theirs = {"PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "theirs"}]}],
                  "Stop": [{"hooks": [{"type": "command", "command": "gate"}]}]}
        merged = stack.merge_hooks(ours, theirs)
        self.assertEqual([e["hooks"][0]["command"] for e in merged["PreToolUse"]], ["ours", "theirs"])
        self.assertEqual(merged["PostToolUse"], ours["PostToolUse"])
        self.assertEqual(merged["Stop"], theirs["Stop"])
        self.assertEqual(len(ours["PreToolUse"]), 1)            # inputs untouched

    def test_strip_env(self):
        env = {"PATH": "/bin", "CSTACK_ROLE": "w", "PACK_HOME": "/p", "CC_SAFETY_NET_HOME": "/c", "PACKAGE": "keep"}
        self.assertEqual(stack.strip_env(env), {"PATH": "/bin", "PACKAGE": "keep"})

    def test_request_task_fields_are_validated(self):
        """#161: acceptance / owned_paths / acceptance_paths, the Stack task file's fields."""
        r = stack.request(**ACCEPT)
        self.assertEqual([r[k] for k in stack.TASK_FIELDS], [None, None, None])
        r = stack.request(**ACCEPT, acceptance="make test && make lint", owned_paths=["src/**", "docs/A.md"],
                          acceptance_paths=["tests/exam/**"])
        self.assertEqual(r["acceptance"], ["make test && make lint"])     # one string: one command, unchanged
        self.assertEqual((r["owned_paths"], r["acceptance_paths"]), (["src/**", "docs/A.md"], ["tests/exam/**"]))
        self.assertEqual(stack.request(**ACCEPT, acceptance=["a", "b | tee x 2>&1"])["acceptance"],
                         ["a", "b | tee x 2>&1"])
        # a compound command is fine as one string or a one-element list, refused as a joined LIST element
        self.assertEqual(stack.request(**ACCEPT, acceptance=["a || b"])["acceptance"], ["a || b"])
        for bad, msg in ((["a", "b || true"], "LIST element"), (["a", "b; c"], "LIST element"),
                         (["a", "b & c"], "LIST element"), (["a", "b # note"], "LIST element"),
                         ("", "not empty"), ([], "not empty"), (["a", " "], "blank"), ("a\nb", "one line"),
                         (5, "string"), ({"command": "a"}, "string"), (["x"] * 17, "more than 16"),
                         ("x" * 4001, "longer than 4000")):
            with self.assertRaisesRegex(stack.StackError, msg, msg=repr(bad)[:40]):
                stack.request(**ACCEPT, acceptance=bad)
        for name in ("owned_paths", "acceptance_paths"):
            for bad, msg in (([], "non-empty list"), ("src/**", "non-empty list"), (["/abs/x"], "repo-relative"),
                             (["~/x"], "repo-relative"), (["C:\\x"], "repo-relative"), (["a\\b"], "backslash"),
                             (["a/../b"], "'..'"), ([""], "non-empty strings"), ([3], "non-empty strings"),
                             (["a\nb"], "control"), (["x" * 513], "512"), (["a"] * 65, "more than 64")):
                with self.assertRaisesRegex(stack.StackError, msg, msg=f"{name} {repr(bad)[:40]}"):
                    stack.request(**ACCEPT, **{name: bad})
        with self.assertRaisesRegex(stack.StackError, "acceptance, owned_paths go into the CortadOS Stack task file"):
            stack.request(acceptance="true", owned_paths=["a"])

    def test_task_file_carries_the_fields_and_is_unchanged_without_them(self):
        plain = stack.task_contents("t1", "goal", "title", stack.request(**ACCEPT))
        self.assertEqual(plain, {"id": "t1", "goal": "goal", "title": "title"})     # exactly as before #161
        self.assertEqual(stack.task_contents("t1", "goal", None, {}), {"id": "t1", "goal": "goal"})
        full = stack.task_contents("t1", "goal", "title", stack.request(
            **ACCEPT, acceptance=["python3 -m unittest", "git diff --check"], owned_paths=["src/**"],
            acceptance_paths=["tests/exam/**"]))
        # the stop gate reads acceptance.command (cstack/hooks/stop_gate.py acceptance_commands)
        self.assertEqual(full["acceptance"], {"command": "python3 -m unittest && git diff --check"})
        self.assertEqual((full["owned_paths"], full["acceptance_paths"]), (["src/**"], ["tests/exam/**"]))
        self.assertNotIn("allowed_outward", full)

    def test_settings_content_without_extra_hooks_is_unchanged(self):
        kw = dict(provider_url="http://127.0.0.1:9", token="tok-test-000000001", gate=False, steer_dir="/tmp/x")
        plain = session.settings_content(**kw)
        self.assertEqual(plain, session.settings_content(extra_hooks=None, **kw))
        stop = [{"hooks": [{"type": "command", "command": "gate"}]}]
        merged = session.settings_content(extra_hooks={"Stop": stop, "PreToolUse": stop}, **kw)["hooks"]
        self.assertEqual(merged["Stop"], stop)
        self.assertEqual(merged["PreToolUse"], plain["hooks"]["PreToolUse"] + stop)     # ours first, unchanged


class StackTaskBase(ChildTaskBase):
    def setUp(self):
        clear_inherited_stack_env(self)                         # first: its cleanup runs last and restores the env
        super().setUp()
        inner = os.environ["CORTADOS_CHILD_CLAUDE_BIN"]
        dumper = os.path.join(self.tmp, "fake-claude-dump")
        with open(dumper, "w") as f:
            f.write(DUMPER.format(py=sys.executable, inner=inner))
        os.chmod(dumper, 0o755)
        os.environ["CORTADOS_CHILD_CLAUDE_BIN"] = dumper
        self.pack, self.commit = make_pack(self.tmp)
        self.node = make_node(self.tmp)
        self.cfg_path = None

    def configure(self, home_dir=None, **kw):
        cfg = {"pack_home": self.pack, "pack_commit": self.commit, "pack_node": self.node, "mode": "log", **kw}
        self.cfg_path = write_config(home_dir or self.tmp, cfg)
        return cfg

    def refused(self, **kw):
        r, _ = self.call("start_task", task=kw.pop("task", "hello"), cwd=kw.pop("cwd", self.work), **kw)
        self.assertTrue(r.get("isError"), r)
        return r["content"][0]["text"]

    def seen(self, cwd=None):
        path = os.path.join(cwd or self.work, "stack-seen.json")
        end = time.time() + 30
        while not os.path.exists(path) and time.time() < end:
            time.sleep(0.1)
        return _load(path)

    def events(self, home=None):
        with open(os.path.join(home or os.environ["CORTADOS_HOME"], "child-tasks.jsonl")) as f:
            return [json.loads(x) for x in f]

    def export_row(self, tid, home=None):
        export = os.path.join(home or os.environ["CORTADOS_HOME"], "exports", "task-runs.jsonl")
        end = time.time() + 30
        while time.time() < end:
            if os.path.exists(export):
                with open(export) as f:
                    rows = [r for r in map(json.loads, f) if r["task_id"] == tid]
                if rows:
                    return rows[0]
            time.sleep(0.2)
        self.fail("no export row for " + tid)

    def run_hook(self, settings, env, event, needle):
        """Run the settings' PreToolUse command hook whose command contains `needle` as Claude Code would."""
        cmds = [h["command"] for e in settings["hooks"]["PreToolUse"] for h in e["hooks"] if needle in h["command"]]
        self.assertEqual(len(cmds), 1, cmds)
        return subprocess.run(cmds[0], shell=True, input=json.dumps(event), capture_output=True, text=True,
                              env=env, timeout=30)


class StackTaskTests(StackTaskBase):
    def test_no_profile_start_is_unchanged_and_never_reads_the_config(self):
        self.configure()
        real_prepare = session.prepare
        calls = []

        def spy(argv, base_env, managed_dirs=session.MANAGED_SETTINGS_DIRS, *a, **kw):
            calls.append((dict(base_env), kw))
            return real_prepare(argv, base_env, managed_dirs, *a, **kw)
        with mock.patch.object(stack, "load_config", side_effect=AssertionError("read stack.json")), \
                mock.patch.object(stack, "prepare", side_effect=AssertionError("resolved")), \
                mock.patch.object(ct.session, "prepare", side_effect=spy):
            tid = self.start(task="plain")
        base, kw = calls[0]
        self.assertEqual(kw, {})                                 # no extra_hooks: session.prepare as before
        self.assertEqual(base, {k: v for k, v in os.environ.items() if k not in ct.STRIP_ENV})
        seen = self.seen()
        self.assertFalse([k for k in seen["env"] if k.startswith(stack.ENV_PREFIXES)])
        hooks = seen["settings"]["hooks"]
        self.assertEqual(sorted(hooks), ["PostToolUse", "PostToolUseFailure", "PreToolUse"]
                         if "PostToolUseFailure" in hooks else ["PostToolUse", "PreToolUse"])
        self.assertFalse(["cstack" for e in sum(hooks.values(), []) for h in e["hooks"] if "fake-cstack" in h["command"]
                          or self.pack in h["command"]])
        meta = _load(os.path.join(ct.task_path(tid), "meta.json"))
        self.assertNotIn("stack", meta)
        _, st = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertNotIn("stack", st)
        self.assertNotIn("stack", self.export_row(tid))
        self.assertFalse(os.path.exists(os.path.join(ct.task_path(tid), stack.STACK_DIR)))

    def test_acceptance_infra_strict_worker_gets_the_hooks_and_records_pack_digest(self):
        self.configure(mode="enforce")
        _, out = self.call("start_task", task="build it", cwd=self.work, title="stack accept", **ACCEPT)
        tid = out["task_id"]
        rec = out["stack"]
        self.assertRegex(rec["pack_digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual((rec["profile"], rec["playbook"], rec["role"], rec["mode"], rec["pack_commit"], rec["host"]),
                         ("infra-strict", "feature", "worker", "enforce", self.commit, "here"))
        self.assertTrue(any("does not confirm it implements that mode" in w for w in out["warnings"]))
        seen = self.seen()
        settings, env = seen["settings"], seen["env"]
        # ours first, unchanged: the boundary hook and the steering hook stay; the Stack's are added after
        pre = settings["hooks"]["PreToolUse"]
        self.assertIn("boundary_hook", pre[0]["hooks"][0]["command"])
        self.assertIn(os.path.join(self.pack, "cstack", "hooks", "deny_push.py"), pre[-1]["hooks"][0]["command"])
        self.assertIn("steer.py", settings["hooks"]["PostToolUse"][0]["hooks"][0]["command"])
        self.assertIn("inject_brief.py", settings["hooks"]["SessionStart"][0]["hooks"][0]["command"])
        d = ct.task_path(tid)
        sdir = os.path.join(d, stack.STACK_DIR)
        for name, value in (("HOME", os.path.join(self.pack, "cstack")), ("NODE", self.node), ("MODE", "enforce"),
                            ("STATE_DIR", os.path.join(sdir, "state")), ("TASK_FILE", os.path.join(sdir, "task.json")),
                            ("BUNDLE_FILE", os.path.join(sdir, "bundle.json"))):
            self.assertEqual(env["CSTACK_" + name], value, name)
            self.assertEqual(env["PACK_" + name], value, name)
        self.assertEqual(env["CSTACK_ROLE"], "worker")
        self.assertEqual(env["CC_SAFETY_NET_HOME"], os.path.join(self.pack, "cstack", "policy", "ccsn", "no-outward"))
        self.assertNotIn("CSTACK_APPROVAL_KEY_FILE", env)       # approval minting is #135
        self.assertNotIn("PACK_APPROVAL_KEY_FILE", env)
        task = _load(os.path.join(sdir, "task.json"))
        self.assertEqual((task["id"], task["goal"], task["title"]), (tid, "build it", "stack accept"))
        self.assertEqual(_load(os.path.join(sdir, "bundle.json"))["brief"], "FAKE BRIEF for infra-strict/feature/worker")
        # the hooks are active: the Stack's PreToolUse hook refuses a push to main with exit 2 (enforce)
        p = self.run_hook(settings, env, PUSH_MAIN, "deny_push.py")
        self.assertEqual(p.returncode, 2, p.stderr)
        self.assertIn("BLOCKED", p.stderr)
        brief = subprocess.run(settings["hooks"]["SessionStart"][0]["hooks"][0]["command"], shell=True, env=env,
                               capture_output=True, text=True, input="{}")
        self.assertIn("FAKE BRIEF", brief.stdout)
        # recorded everywhere: meta.json, the start event, task_status, list_tasks and the run export
        meta = _load(os.path.join(d, "meta.json"))
        self.assertEqual(meta["stack"], rec)
        started = [e for e in self.events() if e.get("task_id") == tid and e.get("event") == "started"]
        self.assertEqual(started[0]["stack"]["pack_digest"], rec["pack_digest"])
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertEqual(w["state"], "succeeded", w)
        self.assertEqual(w["stack"], rec)
        _, lst = self.call("list_tasks")
        self.assertEqual([t for t in lst["tasks"] if t["task_id"] == tid][0]["stack"]["pack_digest"], rec["pack_digest"])
        row = self.export_row(tid)
        self.assertEqual(row["stack"]["pack_digest"], rec["pack_digest"])
        self.assertEqual(row["stack"]["bundle_sha256"], rec["bundle_sha256"])
        finished = [e for e in self.events() if e.get("task_id") == tid and e.get("event") == "finished"]
        self.assertEqual(finished[0]["stack"]["profile"], "infra-strict")

    def test_task_file_fields_reach_the_task_file_and_the_record(self):
        """#161: acceptance / owned_paths / acceptance_paths are written into cstack/task.json and recorded in meta.json
        and task_status; events, list rows and the run export do not repeat them."""
        self.configure(mode="enforce")
        fields = {"acceptance": ["python3 -B -m unittest discover -s tests -t .", "git diff --check origin/main"],
                  "owned_paths": ["cortados_router/stack.py", "tests/**"], "acceptance_paths": ["tests/exam/**"]}
        _, out = self.call("start_task", task="build it", cwd=self.work, title="t", **ACCEPT, **fields)
        tid = out["task_id"]
        task = _load(os.path.join(ct.task_path(tid), stack.STACK_DIR, "task.json"))
        self.assertEqual(task["acceptance"], {"command": " && ".join(fields["acceptance"])})
        self.assertEqual((task["owned_paths"], task["acceptance_paths"]),
                         (fields["owned_paths"], fields["acceptance_paths"]))
        self.assertEqual(sorted(task), ["acceptance", "acceptance_paths", "goal", "id", "owned_paths", "title"])
        for k, v in fields.items():
            self.assertEqual(out["stack"][k], v, k)
        meta = _load(os.path.join(ct.task_path(tid), "meta.json"))
        self.assertEqual(meta["stack"], out["stack"])
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertEqual(w["stack"]["acceptance"], fields["acceptance"])
        row = self.export_row(tid)
        started = [e for e in self.events() if e.get("task_id") == tid and e.get("event") == "started"][0]
        for rec in (row["stack"], started["stack"]):
            self.assertFalse([k for k in stack.TASK_FIELDS if k in rec], rec)
            self.assertEqual(rec["pack_digest"], out["stack"]["pack_digest"])

    def test_without_task_fields_the_task_file_is_as_before(self):
        self.configure()
        _, out = self.call("start_task", task="build it", cwd=self.work, title="t", **ACCEPT)
        task = _load(os.path.join(ct.task_path(out["task_id"]), stack.STACK_DIR, "task.json"))
        self.assertEqual(sorted(task), ["goal", "id", "title"])
        self.assertFalse([k for k in stack.TASK_FIELDS if k in out["stack"]])

    def test_invalid_task_fields_are_refused_and_nothing_starts(self):
        self.configure()
        before = sorted(os.listdir(ct.tasks_dir())) if os.path.isdir(ct.tasks_dir()) else []
        for kw, msg in (({"acceptance": ["a", "b || true"]}, "LIST element"),
                        ({"owned_paths": ["../x"]}, "'..'"), ({"acceptance_paths": "/abs"}, "non-empty list")):
            self.assertIn(msg, self.refused(**ACCEPT, **kw))
        # without a profile the fields have no task file to go into
        self.assertIn("need profile, playbook and role", self.refused(acceptance="true"))
        after = sorted(os.listdir(ct.tasks_dir())) if os.path.isdir(ct.tasks_dir()) else []
        self.assertEqual([x for x in after if x.startswith("t2")], [x for x in before if x.startswith("t2")])

    def test_a_credential_in_the_acceptance_command_is_refused(self):
        self.configure()
        tok = "tok-test-000000001"
        text = self.refused(**ACCEPT, acceptance=f"curl -H 'x: {tok}' localhost")
        self.assertIn("acceptance contains a provider credential", text)
        self.assertNotIn(tok, text)

    def test_log_mode_passes_through_and_the_hook_only_logs(self):
        self.configure(mode="log")
        _, out = self.call("start_task", task="t", cwd=self.work, **ACCEPT)
        seen = self.seen()
        self.assertEqual((seen["env"]["CSTACK_MODE"], seen["env"]["PACK_MODE"]), ("log", "log"))
        p = self.run_hook(seen["settings"], seen["env"], PUSH_MAIN, "deny_push.py")
        self.assertEqual(p.returncode, 0, p.stderr)
        with open(os.path.join(seen["env"]["CSTACK_STATE_DIR"], "would-block.jsonl")) as f:
            self.assertIn("git push origin x:main", f.read())
        self.assertEqual(out["stack"]["mode"], "log")
        self.call("wait_task", task_id=out["task_id"], timeout_s=30)

    def test_a_stack_that_echoes_the_mode_is_confirmed(self):
        self.pack, self.commit = make_pack(self.tmp, "pack-echo", ["cstack/ECHO_MODE"])
        self.configure(mode="log")
        _, out = self.call("start_task", task="t", cwd=self.work, **ACCEPT)
        self.assertTrue(out["stack"]["mode_confirmed"])
        self.assertNotIn("warnings", out)
        self.call("wait_task", task_id=out["task_id"], timeout_s=30)

    def _no_task_started(self):
        root = ct.tasks_dir()
        return not os.path.isdir(root) or not [x for x in os.listdir(root) if ct.TASK_ID_RE.fullmatch(x)]

    def test_unknown_profile_is_refused_and_nothing_starts(self):
        self.configure()
        text = self.refused(profile="nope", playbook="feature", role="worker")
        self.assertIn("cstack: error: unknown profile 'nope'", text)
        self.assertTrue(self._no_task_started())

    def test_an_oserror_writing_the_stack_files_is_a_refused_start(self):
        self.configure()
        real_open = os.open

        def failing_open(path, *a, **kw):
            if os.path.basename(str(path)) == "task.json" and stack.STACK_DIR in str(path):
                raise OSError(28, "No space left on device", path)
            return real_open(path, *a, **kw)
        with mock.patch.object(stack.os, "open", side_effect=failing_open):
            text = self.refused(**ACCEPT)
        self.assertIn("start_task refused: cannot write the Stack files in the task dir (OSError: No space left", text)
        self.assertTrue(self._no_task_started())                 # rolled back: no half-made task dir

    def test_host_refusals_start_nothing(self):
        text = self.refused(**ACCEPT)
        self.assertIn("has no CortadOS Stack config", text)
        self.configure(pack_commit="1" * 40)
        self.assertIn("not the pinned pack_commit", self.refused(**ACCEPT))
        self.configure()
        Path(self.pack, "dirty.txt").write_text("x")
        self.assertIn("modified or untracked", self.refused(**ACCEPT))
        os.unlink(os.path.join(self.pack, "dirty.txt"))
        self.configure(pack_node=os.path.join(self.tmp, "missing-node"))
        self.assertIn("pack_node", self.refused(**ACCEPT))
        write_config(self.tmp, "{not json")
        self.assertIn("not valid JSON", self.refused(**ACCEPT))
        self.assertTrue(self._no_task_started())

    def test_partial_request_and_chrome_are_refused(self):
        self.configure()
        self.assertIn("missing: playbook, role", self.refused(profile="infra-strict"))
        self.assertIn("not used with chrome: true", self.refused(chrome=True, **ACCEPT))
        self.assertTrue(self._no_task_started())

    def test_unresolved_is_refused(self):
        self.configure()
        self.assertIn("banned_apis unresolved", self.refused(profile="needs-overlay", playbook="feature", role="worker"))
        overlay = os.path.join(self.tmp, "overlay.json")
        Path(overlay).write_text(json.dumps({"banned_apis": ["eval"]}))
        _, out = self.call("start_task", task="t", cwd=self.work, profile="needs-overlay", playbook="feature",
                           role="worker", overlay=overlay)
        self.assertEqual(out["stack"]["overlay"], overlay)
        self.call("wait_task", task_id=out["task_id"], timeout_s=30)
        row = self.export_row(out["task_id"])
        self.assertNotIn("overlay", row["stack"])                 # the path stays in meta.json / task_status
        self.assertEqual(row["stack"]["overlay_sha256"], out["stack"]["overlay_sha256"])

    def test_a_credential_in_the_overlay_path_is_refused(self):
        """Review finding 2: the overlay path is stored in meta.json's Stack record, so it is checked like cwd."""
        self.configure()
        tok = "tok-test-000000001"                                # the fixture's provider token
        d = os.path.join(self.tmp, tok)
        os.mkdir(d)
        overlay = os.path.join(d, "overlay.json")
        Path(overlay).write_text(json.dumps({"banned_apis": ["eval"]}))
        text = self.refused(profile="needs-overlay", playbook="feature", role="worker", overlay=overlay)
        self.assertIn("overlay contains a provider credential", text)
        self.assertNotIn(tok, text)
        self.assertTrue(self._no_task_started())

    def test_nothing_is_inherited_from_a_stack_run_parent(self):
        # A sub-orchestrator run under the Stack has these in its env; a worker it starts without a profile gets none.
        with mock.patch.dict(os.environ, {"CSTACK_ROLE": "orchestrator", "CSTACK_BUNDLE_FILE": "/x/bundle.json",
                                          "PACK_STATE_DIR": "/x/state", "CC_SAFETY_NET_HOME": "/x/ccsn"}):
            tid = self.start(task="worker")
        seen = self.seen()
        self.assertFalse([k for k in seen["env"] if k.startswith(stack.ENV_PREFIXES)])
        self.call("wait_task", task_id=tid, timeout_s=30)


class StackRemoteTests(StackTaskBase):
    def test_a_host_without_the_stack_capability_refuses_before_sending(self):
        sent = []

        def host(argv, stdin, timeout):
            req = json.loads(stdin)
            sent.append(req["op"])
            if req["op"] == "capabilities":     # the current protocol, without `stack`
                return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True,
                                      "result": {"capabilities": list(ct.REMOTE_CAPABILITIES)}}).encode(), b""
            return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True, "result": {
                "task_id": req["args"]["task_id"], "state": "running", "depth": 1}}).encode(), b""
        self._air(transport=host, caps=False)
        text = self.refused(**ACCEPT, cwd=None)
        self.assertIn("lacks stack", text)
        self.assertEqual(sent, ["capabilities"])
        # a start without a profile is not held back by the missing capability (cached: no second handshake)
        r, out = self.call("start_task", task="plain")
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(sent, ["capabilities", "start"])
        self.assertNotIn("stack", out)

    def test_the_host_resolves_with_its_own_pinned_checkout(self):
        self._air()
        air_pack, air_commit = make_pack(self.tmp, "air-pack")
        # this machine has NO stack.json: the requester never resolves; the Air's own config and commit are used
        self.configure(home_dir=self.air_home, pack_home=air_pack, pack_commit=air_commit)
        r, out = self.call("start_task", task="remote stack", **ACCEPT)
        self.assertFalse(r.get("isError"), r)
        self.assertFalse(os.path.exists(os.path.join(self.tmp, ".config", "cortados", "stack.json")))
        self.assertEqual((out["host"], out["stack"]["host"], out["stack"]["pack_commit"]), ("air", "air", air_commit))
        tid = out["task_id"]
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertEqual(w["state"], "succeeded", w)
        self.assertEqual(w["stack"]["pack_digest"], out["stack"]["pack_digest"])
        _, lst = self.call("list_tasks")
        self.assertEqual([t for t in lst["tasks"] if t["task_id"] == tid][0]["stack"]["pack_commit"], air_commit)
        row = self.export_row(tid, home=os.path.join(self.air_home, "state"))
        self.assertEqual(row["stack"]["pack_commit"], air_commit)

    def test_a_remote_start_refuses_a_credential_in_the_overlay_path_before_sending(self):
        sent = []

        def host(argv, stdin, timeout):
            sent.append(json.loads(stdin)["op"])
            return 1, b"", b"unexpected"
        self._air(transport=host)
        tok = "tok-test-000000001"
        text = self.refused(**ACCEPT, overlay=f"/srv/{tok}/overlay.json", cwd=None)
        self.assertIn("overlay contains a provider credential", text)
        self.assertNotIn(tok, text)
        self.assertNotIn("start", sent)

    def test_the_task_file_fields_reach_the_hosts_task_file(self):
        self._air()
        self.configure(home_dir=self.air_home)
        fields = {"acceptance": "make check", "owned_paths": ["src/**"], "acceptance_paths": ["exam/**"]}
        r, out = self.call("start_task", task="remote stack", **ACCEPT, **fields)
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(out["stack"]["acceptance"], ["make check"])
        tid = out["task_id"]
        task = _load(os.path.join(self.air_home, "tasks", tid, stack.STACK_DIR, "task.json"))
        self.assertEqual((task["acceptance"], task["owned_paths"], task["acceptance_paths"]),
                         ({"command": "make check"}, ["src/**"], ["exam/**"]))
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertEqual(w["stack"]["owned_paths"], ["src/**"])

    def test_a_host_without_the_task_file_capability_refuses_task_fields_before_sending(self):
        sent = []

        def host(argv, stdin, timeout):
            req = json.loads(stdin)
            sent.append(req["op"])
            if req["op"] == "capabilities":     # a host with the Stack but before #161
                return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True, "result": {
                    "capabilities": list(ct.REMOTE_CAPABILITIES) + [ct.STACK_CAPABILITY]}}).encode(), b""
            return 0, json.dumps({"v": ct.exec_hosts.PROTOCOL, "ok": True, "result": {
                "task_id": req["args"]["task_id"], "state": "running", "depth": 1,
                "stack": {"pack_digest": "sha256:" + "0" * 64}}}).encode(), b""
        self._air(transport=host, caps=False)
        text = self.refused(**ACCEPT, acceptance="true", cwd=None)
        self.assertIn("lacks " + ct.STACK_TASK_CAPABILITY, text)
        self.assertEqual(sent, ["capabilities"])
        r, _ = self.call("start_task", task="no task fields", **ACCEPT)   # the Stack alone still starts there
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(sent, ["capabilities", "start"])

    def test_a_remote_refusal_settles_the_start_failed(self):
        self._air()
        self.configure(home_dir=self.air_home)
        text = self.refused(profile="nope", playbook="feature", role="worker", cwd=None)
        self.assertIn("unknown profile 'nope'", text)
        self.assertIn(ct.START_FAILED, text)


@unittest.skipUnless(os.environ.get("CORTADOS_TEST_CSTACK"), "set CORTADOS_TEST_CSTACK to a cortados-stack checkout")
class StackRealResolveTests(unittest.TestCase):
    """The real `cstack resolve` of the checkout CORTADOS_TEST_CSTACK names (its HEAD is pinned; it must be clean).
    CORTADOS_TEST_CSTACK_NODE (a Node >= 22) adds the full acceptance: a resolved infra-strict worker bundle whose real
    deny-outward hook refuses `git push origin x:main` with exit 2."""

    def setUp(self):
        clear_inherited_stack_env(self)
        self.tmp = os.path.realpath(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, True)
        home = os.path.realpath(os.environ["CORTADOS_TEST_CSTACK"])
        commit = subprocess.run(["git", "-C", home, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()
        node = os.environ.get("CORTADOS_TEST_CSTACK_NODE") or make_node(self.tmp)
        self.cfg = stack.load_config(write_config(self.tmp, {"pack_home": home, "pack_commit": commit,
                                                             "pack_node": node, "mode": "enforce"}))
        try:
            stack.check_checkout(self.cfg)
        except stack.StackError as exc:
            self.skipTest(str(exc))

    def test_unknown_profile_is_refused_by_the_real_resolver(self):
        with self.assertRaisesRegex(stack.StackError, "cstack: error: .*nope"):
            stack.resolve(self.cfg, stack.request("nope", "feature", "worker"))

    def test_the_real_bundle_env_is_within_the_allowlist(self):
        overlay = os.path.join(self.tmp, "allow-overlay.json")
        Path(overlay).write_text(json.dumps({
            "cstack_overlay": 1, "project": "router-test", "profile": "infra-strict",
            "commands": {"lint": "true", "typecheck": "true", "full_suite": "true"}, "banned_apis": ["eval"]}))
        plan = stack.prepare(self.cfg, stack.request("infra-strict", "feature", "worker", overlay), "here")
        env = plan["bundle"]["env"]
        self.assertTrue(set(env) <= stack.ALLOWED_BUNDLE_ENV, sorted(set(env) - stack.ALLOWED_BUNDLE_ENV))
        self.assertEqual((env["CSTACK_PROFILE"], env["CSTACK_PLAYBOOK"], env["CSTACK_ROLE"]),
                         ("infra-strict", "feature", "worker"))

    def _stop_gate(self, name, **fields):
        """Resolve an infra-strict worker (profile commands all `true`), write its task file with `fields` and run the
        real stop-gate hook as Claude Code would at Stop. Returns (exit code, acceptance.json)."""
        work, d = os.path.join(self.tmp, name + "-work"), os.path.join(self.tmp, name + "-task")
        os.mkdir(work)
        os.mkdir(d, 0o700)
        overlay = os.path.join(self.tmp, name + "-overlay.json")
        Path(overlay).write_text(json.dumps({
            "cstack_overlay": 1, "project": "router-test", "profile": "infra-strict",
            "commands": {"lint": "true", "typecheck": "true", "full_suite": "true"}, "banned_apis": ["eval"]}))
        plan = stack.prepare(self.cfg, stack.request("infra-strict", "feature", "worker", overlay, **fields), "here")
        env = {**stack.strip_env(dict(os.environ)),
               **stack.materialize(plan, d, "t20261129000000-00000000", "t", "x"), "CLAUDE_PROJECT_DIR": work}
        cmd = [h["command"] for e in stack.hook_events(plan["bundle"])["Stop"] for h in e["hooks"]
               if "stop_gate" in h["command"]][0]
        p = subprocess.run(cmd, shell=True, cwd=work, env=env, capture_output=True, text=True, timeout=120,
                           input=json.dumps({"hook_event_name": "Stop", "cwd": work}))
        return p.returncode, _load(os.path.join(env["CSTACK_STATE_DIR"], "acceptance.json"))

    def test_the_real_stop_gate_runs_the_task_files_acceptance(self):
        """#161: without `acceptance` the real stop gate is BLOCKED on the step `task`; with it, it runs it."""
        code, acc = self._stop_gate("none")
        self.assertEqual((code, acc["result"], acc.get("unset")), (2, "BLOCKED", "task"))
        code, acc = self._stop_gate("pass", acceptance=["true", "python3 -c 'print(1)'"], owned_paths=["src/**"])
        self.assertEqual((code, acc["result"]), (0, "PASS"), acc)
        self.assertEqual(acc["steps"][0], {"step": "task", "command": "true && python3 -c 'print(1)'", "exit": 0})
        code, acc = self._stop_gate("fail", acceptance="false")
        self.assertEqual((code, acc["result"], acc["steps"][0]["exit"]), (2, "FAIL", 1))

    def _push_main(self, cfg, name):
        """Resolve an infra-strict worker with `cfg`, materialize it and run its real deny-outward hook on a push to
        main, with the env the router gives the child. Returns (completed process, child env)."""
        work = os.path.join(self.tmp, name + "-work")
        os.mkdir(work)
        overlay = os.path.join(self.tmp, name + "-overlay.json")
        Path(overlay).write_text(json.dumps({
            "cstack_overlay": 1, "project": "router-test", "profile": "infra-strict",
            "commands": {"lint": "true", "typecheck": "true", "full_suite": "true"}, "banned_apis": ["eval"]}))
        plan = stack.prepare(cfg, stack.request("infra-strict", "feature", "worker", overlay), "here")
        self.assertEqual(plan["record"]["pack_digest"], plan["bundle"]["cstack_digest"])
        d = os.path.join(self.tmp, name + "-task")
        os.mkdir(d, 0o700)
        env = {**stack.strip_env(dict(os.environ)),
               **stack.materialize(plan, d, "t20261128000000-00000000", "t", "x"), "CLAUDE_PROJECT_DIR": work}
        pre = stack.hook_events(plan["bundle"])["PreToolUse"]
        cmd = [h["command"] for e in pre for h in e["hooks"] if "deny_outward" in h["command"]][0]
        p = subprocess.run(cmd, shell=True, cwd=work, env=env, capture_output=True, text=True, timeout=60,
                           input=json.dumps({**PUSH_MAIN, "cwd": work, "hook_event_name": "PreToolUse"}))
        return p, env

    @unittest.skipUnless(os.environ.get("CORTADOS_TEST_CSTACK_NODE"), "set CORTADOS_TEST_CSTACK_NODE to a Node >= 22")
    def test_infra_strict_worker_refuses_a_push_to_main(self):
        p, env = self._push_main(self.cfg, "enforce")
        self.assertEqual(p.returncode, 2, p.stderr)
        # the real resolver's env passed the allowlist and carries the requested identity
        self.assertEqual((env["CSTACK_PROFILE"], env["CSTACK_PLAYBOOK"], env["CSTACK_ROLE"]),
                         ("infra-strict", "feature", "worker"))

    @unittest.skipUnless(os.environ.get("CORTADOS_TEST_CSTACK_NODE"), "set CORTADOS_TEST_CSTACK_NODE to a Node >= 22")
    def test_shadow_trial_refuses_log_mode_and_logs_each_refusal(self):
        # The Stack's D-26 (pinned 03397f4 or later; #165 option A): the trial ENFORCES and every refusal appends a
        # redacted line to $CSTACK_STATE_DIR/refusals.jsonl; its resolver refuses CSTACK_MODE=log (dev override only).
        with self.assertRaisesRegex(stack.StackError, "CSTACK_MODE=log is refused"):
            self._push_main({**self.cfg, "mode": "log"}, "log")
        p, env = self._push_main(self.cfg, "trial")
        self.assertEqual(p.returncode, 2, p.stderr)
        with open(os.path.join(env["CSTACK_STATE_DIR"], "refusals.jsonl")) as f:
            line = json.loads(f.readline())
        self.assertEqual((line["decision"], line["tool"]), ("blocked", "Bash"))
        self.assertNotIn("x:main", line["summary"])                # redacted by construction: program and arg count


if __name__ == "__main__":
    unittest.main()
