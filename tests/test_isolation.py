"""isolation: the container launch kind's docker seam (stage 2a of the container PRD), against tests/fixtures/fake-docker.

No test runs a real docker: tests/__init__.py sets CORTADOS_DOCKER_BIN to the fake, and isolation.docker_bin refuses an
unset value (or a binary outside the fixtures / temp dir) while unittest is loaded."""
import calendar
import json
import os
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import tests  # noqa: E402,F401  (the suite's isolation set-up, also when this module runs alone)
from cortados_router import exec_hosts as eh  # noqa: E402
from cortados_router import isolation as iso  # noqa: E402

FAKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "fake-docker")
TID = "t20261201173547-8cc23565"


def block(**kw):
    return eh.ContainerConfig({"enabled": True, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
                               "vm_memory_mib": 8192, "vm_cpus": 7, **kw})


class FakeDockerBase(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="iso-test-"))
        self.log = os.path.join(self.tmp, "docker.log")
        self.state = os.path.join(self.tmp, "docker-state.json")
        p = mock.patch.dict(os.environ, {"FAKE_DOCKER_LOG": self.log, "FAKE_DOCKER_STATE": self.state,
                                         "CORTADOS_DOCKER_BIN": FAKE})
        p.start()
        self.addCleanup(p.stop)
        self.cfg = block()

    def set_state(self, **st):
        with open(self.state, "w") as f:
            json.dump(st, f)

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as f:
            return [json.loads(line) for line in f]


class DockerBinTests(FakeDockerBase):
    def test_the_suite_points_at_the_fake(self):
        self.assertEqual(os.path.realpath(iso.docker_bin(self.cfg)), os.path.realpath(FAKE))

    def test_unset_under_unittest_is_refused_never_the_host_docker(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("CORTADOS_DOCKER_BIN", None)
            with self.assertRaises(AssertionError) as cm:
                iso.docker_bin(self.cfg)               # the block names /usr/local/bin/docker: never used in a test
            self.assertIn("test isolation", str(cm.exception))

    def test_a_real_docker_path_under_unittest_is_refused(self):
        for p in ("/usr/local/bin/docker", "/opt/homebrew/bin/docker", "docker"):
            with mock.patch.dict(os.environ, {"CORTADOS_DOCKER_BIN": p}):
                with self.assertRaises(AssertionError, msg=p):
                    iso.docker_bin(self.cfg)

    def test_only_the_repo_fake_is_accepted_not_any_temp_executable(self):
        # Non-blocking review note: the guard is an identity check on tests/fixtures/fake-docker, not "anything
        # under a temp dir" (a symlink to the fake resolves to it and is accepted).
        other = os.path.join(self.tmp, "docker")
        with open(other, "w") as f:
            f.write("#!/bin/sh\nexit 0\n")
        os.chmod(other, 0o755)
        link = os.path.join(self.tmp, "fake-link")
        os.symlink(FAKE, link)
        with mock.patch.dict(os.environ, {"CORTADOS_DOCKER_BIN": other}):
            with self.assertRaises(AssertionError):
                iso.docker_bin(self.cfg)
        with mock.patch.dict(os.environ, {"CORTADOS_DOCKER_BIN": link}):
            self.assertEqual(iso.docker_bin(self.cfg), link)

    def test_outside_unittest_the_host_block_names_the_binary(self):
        with mock.patch.object(iso, "_under_unittest", return_value=False), mock.patch.dict(os.environ):
            os.environ.pop("CORTADOS_DOCKER_BIN", None)
            self.assertEqual(iso.docker_bin(self.cfg), "/usr/local/bin/docker")
            with self.assertRaises(iso.IsolationError) as cm:
                iso.docker_bin(None)
            self.assertEqual(cm.exception.reason, iso.CONTAINER_DISABLED)
            os.environ["CORTADOS_DOCKER_BIN"] = "docker"           # an override must be an exact binary
            with self.assertRaises(iso.IsolationError) as cm:
                iso.docker_bin(self.cfg)
            self.assertEqual(cm.exception.reason, iso.CONTAINER_RUNTIME_UNAVAILABLE)

    def test_every_call_went_to_the_fake(self):
        self.set_state(server_version="27.3.1")
        iso.version(self.cfg)
        self.assertEqual(self.calls(), [["version", "--format", "{{.Server.Version}}"]])


class SwitchTests(unittest.TestCase):
    def test_launch_check_refuses_while_off(self):
        h = eh.Host("air", {"root": "/w"})
        with self.assertRaises(iso.IsolationError) as cm:
            iso.require_enabled(h)
        self.assertEqual(cm.exception.reason, iso.CONTAINER_DISABLED)
        h = eh.Host("air", {"root": "/w", "container": {"enabled": False}})
        with self.assertRaises(iso.IsolationError) as cm:
            iso.require_enabled(h)
        self.assertEqual(cm.exception.reason, iso.CONTAINER_DISABLED)
        h = eh.Host("air", {"root": "/w", "container": {"enabled": True, "slots": 4}})
        with self.assertRaises(iso.IsolationError) as cm:
            iso.require_enabled(h)
        self.assertEqual(cm.exception.reason, iso.CONTAINER_CONFIG_INVALID)
        h = eh.Host("air", {"root": "/w", "container": {"enabled": True, "runtime": "colima", "docker": "/d",
                                                         "vm_memory_mib": 4096, "vm_cpus": 2}})
        self.assertIs(iso.require_enabled(h), h.container)

    def test_reasons_are_fixed_constants(self):
        for r in ("container_disabled", "container_runtime_unavailable", "image_missing", "image_pins_mismatch",
                  "resources_exceed_host", "queue_timeout", "capacity_ledger_corrupt", "mount_outside_root",
                  "env_name_refused"):
            self.assertIn(r, iso.REASONS)
        self.assertEqual(iso.CAPABILITY, "isolation-container")


class VersionTests(FakeDockerBase):
    def test_supported_version(self):
        self.set_state(server_version="27.3.1")
        self.assertEqual(iso.version(self.cfg), "27.3.1")

    def test_runtime_down_unsupported_or_garbage_is_unavailable(self):
        for st in ({"down": True}, {"server_version": "19.03.1"}, {"server_version": "nonsense"},
                   {"fail": {"version": {"rc": 1, "stderr": "boom"}}}):
            self.set_state(**st)
            with self.assertRaises(iso.IsolationError, msg=st) as cm:
                iso.version(self.cfg)
            self.assertEqual(cm.exception.reason, iso.CONTAINER_RUNTIME_UNAVAILABLE, st)

    def test_missing_binary_is_unavailable(self):
        with mock.patch.dict(os.environ, {"CORTADOS_DOCKER_BIN": os.path.join(self.tmp, "no-such-docker")}), \
                mock.patch.object(iso, "_test_fake", return_value=True):     # a binary that does not exist
            with self.assertRaises(iso.IsolationError) as cm:
                iso.version(self.cfg)
            self.assertEqual(cm.exception.reason, iso.CONTAINER_RUNTIME_UNAVAILABLE)


class PinsTests(FakeDockerBase):
    def test_pins_ok_mismatch_missing(self):
        self.set_state(images={"cortados-task": {"labels": {"cortados.pins": "abc"}},
                               "unlabelled": {"labels": None}})
        self.assertTrue(iso.image_pins_ok("cortados-task", self.cfg, expected="abc"))
        with self.assertRaises(iso.IsolationError) as cm:
            iso.image_pins_ok("cortados-task", self.cfg, expected="def")
        self.assertEqual(cm.exception.reason, iso.IMAGE_PINS_MISMATCH)
        with self.assertRaises(iso.IsolationError) as cm:
            iso.image_pins_ok("unlabelled", self.cfg, expected="abc")
        self.assertEqual(cm.exception.reason, iso.IMAGE_PINS_MISMATCH)
        with self.assertRaises(iso.IsolationError) as cm:
            iso.image_pins_ok("cortados-harness-codex", self.cfg, expected="abc")
        self.assertEqual(cm.exception.reason, iso.IMAGE_MISSING)
        self.assertEqual(self.calls()[0], ["image", "inspect", "--format", "{{json .Config.Labels}}", "cortados-task"])

    def test_expected_label_comes_from_container_images_lazily(self):
        self.set_state(images={"cortados-task": {"labels": {"cortados.pins": "h1"}}})
        fake_mod = mock.Mock(LABEL="cortados.pins")
        fake_mod.expected_label.return_value = "h1"
        with mock.patch.dict(sys.modules, {"cortados_router.container_images": fake_mod}):
            self.assertTrue(iso.image_pins_ok("cortados-task", self.cfg))
            fake_mod.expected_label.side_effect = ValueError("unknown image")
            with self.assertRaises(iso.IsolationError) as cm:
                iso.image_pins_ok("cortados-task", self.cfg)
            self.assertEqual(cm.exception.reason, iso.IMAGE_PINS_MISMATCH)

    def test_runtime_down_during_inspect(self):
        self.set_state(down=True)
        with self.assertRaises(iso.IsolationError) as cm:
            iso.image_pins_ok("cortados-task", self.cfg, expected="abc")
        self.assertEqual(cm.exception.reason, iso.CONTAINER_RUNTIME_UNAVAILABLE)


class RunArgvTests(unittest.TestCase):
    def setUp(self):
        t = os.path.realpath(tempfile.mkdtemp(prefix="iso-argv-"))
        self.tasks_root = os.path.join(t, "tasks")
        self.ws_root = os.path.join(t, "CortadOS")
        self.task_dir = os.path.join(self.tasks_root, TID)
        self.ws = os.path.join(self.ws_root, "active", TID)
        self.repo = os.path.join(self.ws_root, "repos", "CortadOS-Router")
        self.router = os.path.join(t, "cortados-router")
        self.pack = os.path.join(t, "cortados-stack")
        for p in (self.task_dir, self.ws, self.repo, self.router, self.pack):
            os.makedirs(p)

    def spec(self, **kw):
        base = dict(task_id=TID, image="cortados-task", harness="claude", network="cortados-tasks", ip="10.77.0.10",
                    memory_mib=768, cpus=1.0, cwd=self.ws, task_dir=self.task_dir, workspace=self.ws,
                    repo_dir=self.repo, router=self.router, pack=self.pack, tasks_root=self.tasks_root,
                    ws_root=self.ws_root, argv_tail=["claude", "-p", "--output-format", "stream-json"])
        base.update(kw)
        return iso.RunSpec(**base)

    def test_exact_argv(self):
        got = iso.run_argv(self.spec(cpus=1.5, memory_mib=1536))
        want = ["run", "--rm", "--name", f"cortados-{TID}", "--label", f"cortados.task={TID}",
                "--label", "cortados.harness=claude", "--network", "cortados-tasks", "--ip", "10.77.0.10",
                "--memory", "1536m", "--memory-swap", "1536m", "--cpus", "1.5", "--pids-limit", "512",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--read-only",
                "--tmpfs", "/tmp:rw,size=1g", "--tmpfs", "/run", "--user", "1000:1000", "--workdir", self.ws,
                "-v", f"{self.task_dir}:{self.task_dir}", "-v", f"{self.ws}:{self.ws}",
                "-v", f"{self.repo}:{self.repo}", "-v", f"{self.router}:{self.router}:ro",
                "-v", f"{self.pack}:{self.pack}:ro",
                "--env-file", os.path.join(self.task_dir, "session-container-env"),
                "cortados-task", "python3", "-B", os.path.join(self.router, "cortados_router", "child_tasks.py"),
                "--container-init", self.task_dir, "--", "claude", "-p", "--output-format", "stream-json"]
        self.assertEqual(got, want)

    def test_folder_task_without_stack_has_no_repo_or_pack_mount(self):
        got = iso.run_argv(self.spec(repo_dir=None, pack=None, cpus=1.0))
        vols = [got[i + 1] for i, a in enumerate(got) if a == "-v"]
        self.assertEqual(vols, [f"{self.task_dir}:{self.task_dir}", f"{self.ws}:{self.ws}",
                                f"{self.router}:{self.router}:ro"])
        self.assertEqual(got[got.index("--cpus") + 1], "1")

    def test_command_prepends_the_docker_binary(self):
        with mock.patch.dict(os.environ, {"CORTADOS_DOCKER_BIN": FAKE}):
            cmd = iso.run_command(block(), self.spec())
        self.assertEqual(cmd[0], FAKE)
        self.assertEqual(cmd[1:], iso.run_argv(self.spec()))

    def test_mounts_outside_the_roots_are_refused(self):
        home = os.path.expanduser("~")
        bad = [dict(task_dir="/etc"), dict(task_dir=self.tasks_root),
               dict(workspace=os.path.join(self.ws_root, "held", TID), cwd=os.path.join(self.ws_root, "held", TID)),
               dict(workspace=self.ws + "/../../..", cwd=self.ws),
               dict(cwd="/tmp"),
               dict(repo_dir=os.path.join(self.ws_root, "active", "x")),
               dict(repo_dir=self.repo + ":/etc"),
               dict(router="/"), dict(router=home), dict(router=os.path.dirname(self.tasks_root)),
               dict(pack=os.path.dirname(home)),
               dict(workspace="relative/ws", cwd="relative/ws"),
               dict(task_dir=self.task_dir + "/"),
               dict(task_dir=os.path.join(self.tasks_root, "t20261201173547-00000000")),   # another task's dir
               dict(workspace=os.path.join(self.ws_root, "active", "t20261201173547-00000000"),
                    cwd=os.path.join(self.ws_root, "active", "t20261201173547-00000000"))]
        for kw in bad:
            with self.assertRaises(iso.IsolationError, msg=kw) as cm:
                iso.run_argv(self.spec(**kw))
            self.assertEqual(cm.exception.reason, iso.MOUNT_OUTSIDE_ROOT, kw)

    def test_a_symlink_out_of_the_root_is_refused(self):
        os.rmdir(self.ws)
        os.symlink("/etc", self.ws)                  # the workspace's own path leads out of the root
        with self.assertRaises(iso.IsolationError) as cm:
            iso.run_argv(self.spec())
        self.assertEqual(cm.exception.reason, iso.MOUNT_OUTSIDE_ROOT)

    def test_bad_identity_fields_are_refused(self):
        for kw in (dict(task_id="t1; rm -rf /"), dict(harness="bash"), dict(ip="10.77.0.300"),
                   dict(network="--privileged"), dict(image="--privileged"), dict(memory_mib=0), dict(cpus=0),
                   dict(argv_tail=[]), dict(argv_tail=["claude", "a\x00b"])):
            with self.assertRaises((iso.IsolationError, ValueError), msg=kw):
                iso.run_argv(self.spec(**kw))


class EnvFileTests(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp(prefix="iso-env-")
        self.path = os.path.join(self.d, "session-container-env")

    def test_mode_content_and_allowlist(self):
        vals = {"HOME": "/t/home", "ANTHROPIC_BASE_URL": "http://cortados-egress:8432", "LC_ALL": "C.UTF-8",
                "CSTACK_ROLE": "worker", "CORTADOS_TASK_ID": TID, "HTTPS_PROXY": "http://cortados-egress:3128"}
        iso.write_env_file(self.path, vals)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        with open(self.path) as f:
            lines = f.read().splitlines()
        self.assertEqual(lines, sorted(f"{k}={v}" for k, v in vals.items()))

    def test_refused_names(self):
        for name in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "CODEX_API_KEY", "SOME_VENDOR_API_KEY", "GH_TOKEN",
                     "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "ANTHROPIC_AUTH_TOKEN", "CORTADOS_PROVIDER_TOKEN",
                     "CORTADOS_ANTHROPIC_API_KEY_2", "PACK_GITHUB_TOKEN", "CSTACK_GH_TOKEN", "SSH_AUTH_SOCK",
                     "AWS_SECRET_ACCESS_KEY", "NOT_LISTED", "lower", "A=B"):
            with self.assertRaises(iso.IsolationError, msg=name) as cm:
                iso.write_env_file(self.path, {name: "x"})
            self.assertEqual(cm.exception.reason, iso.ENV_NAME_REFUSED, name)
            self.assertFalse(os.path.exists(self.path), name)    # nothing written on a refusal

    def test_refused_values(self):
        for v in ("a\nb", "a\rb", "a\x00b", 5):
            with self.assertRaises(iso.IsolationError, msg=repr(v)) as cm:
                iso.write_env_file(self.path, {"HOME": v})
            self.assertEqual(cm.exception.reason, iso.ENV_VALUE_REFUSED)
            self.assertFalse(os.path.exists(self.path))

    def test_never_overwrites_or_follows_a_link(self):
        os.symlink(os.path.join(self.d, "elsewhere"), self.path)
        with self.assertRaises(OSError):
            iso.write_env_file(self.path, {"HOME": "/h"})
        self.assertFalse(os.path.exists(os.path.join(self.d, "elsewhere")))

    def test_container_env_filters_never_inherits(self):
        prepared = {"HOME": "/h", "PATH": "/usr/bin", "ANTHROPIC_API_KEY": "sk-1", "GITHUB_TOKEN": "g",
                    "SSH_AUTH_SOCK": "/s", "CSTACK_MODE": "strict", "CLAUDE_CODE_SUBAGENT_MODEL": "cortados"}
        with mock.patch.dict(os.environ, {"GH_TOKEN": "inherited", "LANG": "en_US.UTF-8"}):
            got = iso.container_env(prepared)
        self.assertEqual(got, {"HOME": "/h", "PATH": "/usr/bin", "CSTACK_MODE": "strict",
                               "CLAUDE_CODE_SUBAGENT_MODEL": "cortados"})


class LifecycleTests(FakeDockerBase):
    def running(self, *names, **extra):
        return {n: {"State": {"Running": True, "ExitCode": 0, "OOMKilled": False, "Status": "running"},
                    "Created": "2026-12-01T00:00:00.123456789Z", "Labels": {"cortados.task": n[len("cortados-"):]},
                    **extra} for n in names}

    def test_container_name(self):
        self.assertEqual(iso.container_name(TID), f"cortados-{TID}")
        with self.assertRaises(ValueError):
            iso.container_name("x")

    def test_stop_then_kill_by_name(self):
        name = iso.container_name(TID)
        self.set_state(containers=self.running(name), stubborn=[name])
        self.assertEqual(iso.terminate(name, 10, self.cfg), "killed")
        self.assertEqual(self.calls(), [["stop", "--time", "10", name],
                                        ["container", "inspect", "--format", "{{json .State}}", name],
                                        ["kill", name]])
        self.assertFalse(iso.exists(name, self.cfg))

    def test_stop_suffices(self):
        name = iso.container_name(TID)
        self.set_state(containers=self.running(name))
        self.assertEqual(iso.terminate(name, 5, self.cfg), "stopped")
        self.assertNotIn(["kill", name], self.calls())

    def test_terminate_absent_is_gone(self):
        self.set_state()
        self.assertEqual(iso.terminate(iso.container_name(TID), 5, self.cfg), "gone")

    def test_stop_kill_exists(self):
        name = iso.container_name(TID)
        self.set_state(containers=self.running(name))
        self.assertTrue(iso.exists(name, self.cfg))
        self.assertEqual(iso.kill(name, self.cfg), "ok")
        self.assertFalse(iso.exists(name, self.cfg))
        self.assertEqual(iso.kill(name, self.cfg), "gone")
        self.assertEqual(iso.stop(name, 3, self.cfg), "gone")
        self.set_state(down=True)
        self.assertIsNone(iso.exists(name, self.cfg))           # unknown, never "gone"
        self.assertEqual(iso.kill(name, self.cfg), "error")

    def test_inspect_parses_state_including_oom(self):
        name = iso.container_name(TID)
        self.set_state(containers={name: {"State": {"Running": False, "ExitCode": 137, "OOMKilled": True,
                                                    "Status": "exited"}}})
        self.assertEqual(iso.inspect(name, self.cfg),
                         {"running": False, "exit_code": 137, "oom_killed": True, "status": "exited"})
        self.set_state(containers=self.running(name))
        self.assertEqual(iso.inspect(name, self.cfg)["running"], True)
        self.set_state()
        self.assertIsNone(iso.inspect(name, self.cfg))
        self.set_state(down=True)
        with self.assertRaises(iso.IsolationError) as cm:
            iso.inspect(name, self.cfg)
        self.assertEqual(cm.exception.reason, iso.CONTAINER_RUNTIME_UNAVAILABLE)
        self.set_state(fail={"container inspect": {"rc": 0, "stdout": "not json"}})
        with self.assertRaises(iso.IsolationError):
            iso.inspect(name, self.cfg)

    def test_container_gone_check_maps_exists(self):
        # B1 part b's wiring: gone = True only when docker says there is no such container.
        name = iso.container_name(TID)
        gone = iso.container_gone_check(self.cfg)
        self.set_state(containers=self.running(name))
        self.assertIs(gone(TID), False)
        self.set_state()
        self.assertIs(gone(TID), True)
        self.set_state(down=True)
        self.assertIsNone(gone(TID))                                   # daemon down: unknown, never gone
        self.set_state(fail={"container inspect": {"rc": 1, "stderr": "permission denied"}})
        self.assertIsNone(gone(TID))                                   # any other failure: unknown
        self.assertEqual(self.calls()[0], ["container", "inspect", "--format", "{{.Id}}", name])

    def test_removal_failure_keeps_the_reservation_and_success_reclaims_it(self):
        from cortados_router import container_capacity as cc
        root = tempfile.mkdtemp(prefix="iso-cc-")
        budget = cc.Budget(memory_mib=1024, cpus=1.0)
        name = iso.container_name(TID)
        other = "t20261201000000-0000beef"
        self.assertIsInstance(cc.try_admit(root, TID, cc.Request(1024, 1.0), budget, runner=(11, "a"),
                                           alive=lambda p, s: True), cc.Admitted)
        dead = (lambda p, s: p != 11)                                  # TID's runner died
        self.set_state(containers=self.running(name), stubborn=[name],
                       fail={"kill": {"rc": 1, "stderr": "cannot kill"}})
        self.assertEqual(iso.terminate(name, 1, self.cfg), "error")    # the dead runner's recovery could not remove it
        gone = iso.container_gone_check(self.cfg)
        r = cc.try_admit(root, other, cc.Request(512, 0.5), budget, runner=(12, "b"), alive=dead, container_gone=gone)
        self.assertIsInstance(r, cc.Queued)
        self.set_state(containers=self.running(name))
        self.assertEqual(iso.terminate(name, 1, self.cfg), "stopped")  # a later cleanup removes it
        r = cc.try_admit(root, other, cc.Request(512, 0.5), budget, runner=(12, "b"), alive=dead, container_gone=gone)
        self.assertIsInstance(r, cc.Admitted)
        self.assertEqual(r.ip_index, 10)

    def test_list_by_label_and_prune(self):
        old, new = "cortados-t20261101000000-00000001", "cortados-t20261201000000-00000002"
        cs = self.running(old, new)
        cs[old]["Created"] = "2026-11-01T00:00:00.5Z"
        cs["other"] = {"State": {"Running": True}, "Created": "2020-01-01T00:00:00Z", "Labels": {}}
        self.set_state(containers=cs)
        self.assertEqual(iso.list_by_label("cortados.task", self.cfg), [old, new])
        now = calendar.timegm((2026, 12, 1, 1, 0, 0)) + 0.0          # an hour after `new` was created
        removed = iso.prune("cortados.task", 3 * 86400, self.cfg, now=now)
        self.assertEqual(removed, [old])
        self.assertEqual(iso.list_by_label("cortados.task", self.cfg), [new])
        self.assertIn(["rm", "-f", old], self.calls())
        self.assertFalse(any(c[:1] == ["rm"] and c[-1] == "other" for c in self.calls()))


if __name__ == "__main__":
    unittest.main()
