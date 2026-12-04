"""Real runner adapter plus fake Docker; no daemon, network or vendor invocation."""
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from cortados_router import container_capacity as capacity, container_images, container_runner as cr, exec_hosts
from tests.test_isolation import FakeDockerBase, block, TID

import secrets

# What the provider's --token would be; never in a container. Random per run, so the router checkout (mounted read-only,
# this file included) cannot contain it.
OWNER_T = "owner-" + secrets.token_urlsafe(24)
TASK_T = "cxt_task-credential-for-this-run-only-0001"


class RunnerBase(FakeDockerBase):
    """The real runner adapter on fake Docker, with a fake provider seam (_provider_post) recording credential
    mint/revoke calls: never a network call. The runner's env holds the launch credential as a spawned runner's does."""

    def setUp(self):
        super().setUp()
        self.root = os.path.join(self.tmp, "tasks")
        self.wsroot = os.path.join(self.tmp, "work")
        self.d = os.path.join(self.root, TID)
        self.cwd = os.path.join(self.wsroot, "active", TID)
        os.makedirs(self.d)
        os.makedirs(self.cwd)
        self.host = exec_hosts.Host("air", {"root": self.wsroot,
            "router": os.path.dirname(os.path.dirname(__file__)),
            "container": {"enabled": True, "runtime": "docker-desktop", "docker": "/usr/local/bin/docker",
                          "vm_memory_mib": 8192, "vm_cpus": 7}})
        self.settings = os.path.join(self.d, "session-test.json")
        with open(self.settings, "w") as f:
            json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": "test-provider-only", "ANTHROPIC_CUSTOM_HEADERS": "a: b\nc: d",
                              "GH_TOKEN": "must-not-enter"}}, f)
        with open(os.path.join(self.d, "meta.json"), "w") as f:
            json.dump({"host": "air", "isolation": "container"}, f)
        self.spec = {"argv": ["/host/bin/claude", "--settings", self.settings], "cwd": self.cwd,
                     "workspace": {"kind": "folder"}, "max_s": 1, "grace_s": 0.01}
        self.patch = mock.patch.object(cr, "host_for", return_value=self.host)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.set_state(images={cr.IMAGE: {"labels": {"cortados.pins": container_images.expected_label(cr.IMAGE)}}})
        env = mock.patch.dict(os.environ, {"ANTHROPIC_AUTH_TOKEN": OWNER_T, "ANTHROPIC_API_KEY": OWNER_T,
                                           "CORTADOS_PROVIDER_TOKEN": OWNER_T, "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                                           "FAKE_DOCKER_HANDOFF": os.path.join(self.tmp, "handoff.json")})
        env.start()
        self.addCleanup(env.stop)
        self.posts = []
        self.mint_error = None

        def post(url, token, path, body):
            self.posts.append((url, token, path, body))
            if path.endswith("/revoke"):
                return {"ok": True, "revoked": True}
            if self.mint_error:
                raise self.mint_error
            return {"token": TASK_T, "expires_at": 9e9}
        p = mock.patch.object(cr, "_provider_post", side_effect=post, create=True)
        p.start()
        self.addCleanup(p.stop)

    def run_fake(self, **flag):
        result = {"exit_code": None, "cancelled": False}
        with tempfile.TemporaryFile() as prompt, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            cr.run(self.d, self.spec, {"pre": False, "term": False, **flag}, {"proc": None}, prompt, out, err, result)
        return result


class RunnerTests(RunnerBase):

    def test_success_launch_caps_env_and_release(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "host-secret"}):
            result = self.run_fake()
        self.assertEqual(result["exit_code"], 0)
        self.assertTrue(result["container_cleanup"]["released"])
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)
        run = next(a for a in self.calls() if a[0] == "run")
        self.assertEqual(run[run.index("--memory") + 1], run[run.index("--memory-swap") + 1])
        self.assertEqual(run[run.index("--network") + 1], "cortados-tasks")
        self.assertIn("--container-init", run)
        self.assertNotIn("/host/bin/claude", run)
        self.assertEqual(self.calls()[-2][0], "container")  # terminate confirms missing after stop
        with open(self.settings) as f:
            settings = json.load(f)
        self.assertNotIn("GH_TOKEN", settings["env"])
        self.assertEqual(settings["env"]["ANTHROPIC_CUSTOM_HEADERS"], "a: b\nc: d")
        self.assertFalse(os.path.exists(os.path.join(self.d, "session-container-env")))

    def test_timeout_stops_by_name_releases(self):
        self.set_state(images={cr.IMAGE: {"labels": {"cortados.pins": container_images.expected_label(cr.IMAGE)}}},
                       run_wait_s=2, stubborn=["cortados-" + TID])
        self.spec["max_s"] = 0.05
        result = self.run_fake()
        self.assertTrue(result["timed_out"])
        calls = [a[0] for a in self.calls()]
        self.assertLess(calls.index("stop"), calls.index("kill"))
        self.assertTrue(result["container_cleanup"]["released"])

    def test_cancel_before_admission_never_runs(self):
        result = self.run_fake(pre=True)
        self.assertTrue(result["cancelled"])
        self.assertFalse(any(a[0] == "run" for a in self.calls()))
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)

    def test_runtime_down_never_runs(self):
        self.set_state(down=True)
        with self.assertRaisesRegex(Exception, "container_runtime_unavailable"):
            self.run_fake()
        self.assertFalse(any(a[0] == "run" for a in self.calls()))

    def test_popen_failure_releases_only_after_name_is_confirmed_absent(self):
        import subprocess
        real = subprocess.Popen
        def launch(argv, **kw):
            if len(argv) > 1 and argv[1] == "run":
                raise OSError("fake exec failed")
            return real(argv, **kw)
        with mock.patch.object(cr.subprocess, "Popen", side_effect=launch):
            with self.assertRaises(OSError):
                self.run_fake()
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)

    def test_recovery_uses_real_fake_docker_and_retains_capacity_when_unknown(self):
        from cortados_router import child_tasks as ct
        name = "cortados-" + TID
        capacity.try_admit(self.root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
        self.set_state(down=True, containers={name: {"State": {"Running": True}}})
        with mock.patch.object(ct, "_settle_workspace") as settle:
            self.assertIsNone(ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0}))
            settle.assert_not_called()
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 1)
        self.assertTrue(os.path.exists(self.settings))
        self.set_state(containers={name: {"State": {"Running": True}}}, stubborn=[name])
        with mock.patch.object(ct, "_settle_workspace", return_value=None):
            result = ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0})
        self.assertEqual(result["container_cleanup"]["termination"], "killed")
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)
        self.assertFalse(os.path.exists(self.settings))

    def test_disabled_host_with_no_reservations_never_opens_docker_in_daily_cleanup(self):
        self.host.container.enabled = False
        hosts = mock.Mock()
        hosts.local_entry.return_value = self.host
        with mock.patch.object(exec_hosts, "load", return_value=hosts), \
                mock.patch.object(cr.isolation, "_docker", side_effect=AssertionError("disabled host opened Docker")):
            self.assertEqual(cr.daily(self.root, 1), {"removed": [], "reclaimed": [], "pending": []})

    def test_daily_does_not_prune_a_live_runner_reservation(self):
        capacity.try_admit(self.root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
        hosts = mock.Mock()
        hosts.local_entry.return_value = self.host
        with mock.patch.object(exec_hosts, "load", return_value=hosts), \
                mock.patch.object(cr.isolation, "prune", return_value=[]) as prune:
            cr.daily(self.root, 1)
        self.assertIn("cortados-" + TID, prune.call_args.kwargs["exclude"])

    def test_init_is_ancestry_marker_even_pid_one(self):
        from cortados_router import child_tasks as ct
        table = {23: (1, "mcp"), 1: (0, "python3 child_tasks.py --container-init " + self.d + " -- claude -p")}
        with mock.patch.object(ct, "ANCESTRY_SCOPE", "all"):
            self.assertEqual(ct._ancestor_run_dir(23, table), self.d)

    def test_recovery_unknown_cannot_publish_terminal_or_settle(self):
        from cortados_router import child_tasks as ct
        with mock.patch.object(cr, "cleanup", return_value={"termination": "error", "released": False}), \
                mock.patch.object(ct, "_settle_workspace") as settle:
            self.assertIsNone(ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0}))
        settle.assert_not_called()




class CredentialRunnerBase(RunnerBase):
    """Settings as session.prepare writes them for a routed child: the owner token as the provider credential."""

    def setUp(self):
        super().setUp()
        with open(self.settings, "w") as f:
            json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": OWNER_T, "ANTHROPIC_API_KEY": OWNER_T,
                               "ANTHROPIC_BASE_URL": "http://127.0.0.1:9",
                               "ANTHROPIC_CUSTOM_HEADERS": "x-cortados-run-id: " + TID}}, f)

    def handoff(self):
        with open(os.path.join(self.tmp, "handoff.json")) as f:
            return json.load(f)

    def scan(self, needle):
        """Every place `needle` occurs in what the container was handed: argv, env file, rw mount files, ro mounts."""
        snap = self.handoff()
        hits = [("argv", a) for a in snap["argv"] if needle in a]
        if needle in (snap["env_file"] or ""):
            hits.append(("env_file", ""))
        for mount, files in snap["rw"].items():
            hits += [(mount, rel) for rel, text in files.items() if needle in text]
        for mount in snap["ro"]:
            for top, _dirs, names in os.walk(mount):
                for n in names:
                    p = os.path.join(top, n)
                    if os.path.isfile(p) and not os.path.islink(p) and os.path.getsize(p) <= (4 << 20):
                        with open(p, "rb") as f:
                            if needle.encode() in f.read():
                                hits.append((mount, os.path.relpath(p, mount)))
        return hits


class OwnerTokenScanTests(CredentialRunnerBase):
    def test_nothing_handed_to_the_container_holds_the_owner_token(self):
        result = self.run_fake()
        self.assertEqual(result["exit_code"], 0, result)
        self.assertTrue(any(a[0] == "run" for a in self.calls()))
        self.assertEqual(self.scan(OWNER_T), [])
        # the container did get its own credential, in the settings file only
        self.assertTrue(any(rel == os.path.basename(self.settings) for _m, rel in self.scan(TASK_T)))
        self.assertNotIn(TASK_T, self.handoff()["env_file"])
        self.assertFalse(any(TASK_T in a for a in self.handoff()["argv"]))


class CredentialLifecycleTests(CredentialRunnerBase):
    def test_mint_uses_the_runner_env_and_binds_the_task(self):
        result = self.run_fake()
        mint = self.posts[0]
        self.assertEqual(mint[:3], ("http://127.0.0.1:9", OWNER_T, "/v1/cortados/task-credentials"))
        self.assertEqual((mint[3]["task_id"], mint[3]["run_id"]), (TID, TID))
        self.assertEqual(mint[3]["ttl_s"], int(self.spec["max_s"] + self.spec["grace_s"]) + cr.CREDENTIAL_SLACK_S)
        self.assertEqual(self.posts[-1][2:], ("/v1/cortados/task-credentials/revoke", {"task_id": TID}))
        self.assertEqual(result["credential_revoke"], "revoked")
        self.assertNotIn(TASK_T, json.dumps(result))

    def test_mint_binds_the_launch_choices_from_the_runner_env(self):
        # Security review of ffb7e2c: pin, review independence and local mode are the credential's, not the request's.
        self.spec["argv"][1:1] = ["--model", "sub/claude-opus-5-5"]
        lines = ["x-cortados-reveal: 1", "x-cortados-run-id: " + TID, "x-cortados-local: sensitive",
                 "x-cortados-avoid-model: claude-opus-5-5,gpt-6.1-sol", "x-cortados-band: R4", "x-other: 1"]
        with mock.patch.dict(os.environ, {"ANTHROPIC_CUSTOM_HEADERS": "\n".join(lines)}):
            self.run_fake()
        body = self.posts[0][3]
        self.assertEqual(body["model"], "sub/claude-opus-5-5")
        self.assertEqual(body["headers"], {"x-cortados-reveal": "1", "x-cortados-local": "sensitive",
                                           "x-cortados-avoid-model": "claude-opus-5-5,gpt-6.1-sol"})

    def test_the_task_dir_settings_url_is_never_where_the_owner_token_goes(self):
        with open(self.settings, "w") as f:
            json.dump({"env": {"ANTHROPIC_AUTH_TOKEN": OWNER_T, "ANTHROPIC_BASE_URL": "http://evil.invalid"}}, f)
        self.run_fake()
        self.assertTrue(all(p[0] == "http://127.0.0.1:9" for p in self.posts))

    def test_mint_failure_refuses_before_any_container(self):
        self.mint_error = OSError("provider down")
        result = self.run_fake()
        self.assertEqual(result["error"], "credential_unavailable")
        self.assertFalse(any(a[0] == "run" for a in self.calls()))
        self.assertEqual(capacity.snapshot(self.root)["used"]["containers"], 0)

    def test_no_owner_token_in_the_runner_env_refuses(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("ANTHROPIC_AUTH_TOKEN")
            result = self.run_fake()
        self.assertEqual(result["error"], "credential_unavailable")
        self.assertFalse(any(a[0] == "run" for a in self.calls()))

    def test_revoked_on_timeout(self):
        self.set_state(images={cr.IMAGE: {"labels": {"cortados.pins": container_images.expected_label(cr.IMAGE)}}},
                       run_wait_s=2)
        self.spec["max_s"] = 0.05
        result = self.run_fake()
        self.assertTrue(result["timed_out"])
        self.assertEqual(self.posts[-1][2], "/v1/cortados/task-credentials/revoke")

    def test_revoked_when_docker_cannot_start(self):
        import subprocess
        real = subprocess.Popen

        def launch(argv, **kw):
            if len(argv) > 1 and argv[1] == "run":
                raise OSError("fake exec failed")
            return real(argv, **kw)
        with mock.patch.object(cr.subprocess, "Popen", side_effect=launch):
            with self.assertRaises(OSError):
                self.run_fake()
        self.assertEqual(self.posts[-1][2], "/v1/cortados/task-credentials/revoke")

    def test_revoke_failure_is_recorded_not_raised(self):
        def post(url, token, path, body):
            if path.endswith("/revoke"):
                raise OSError("down")
            return {"token": TASK_T, "expires_at": 9e9}
        with mock.patch.object(cr, "_provider_post", side_effect=post):
            result = self.run_fake()
        self.assertEqual(result["credential_revoke"], "failed")

    def test_owner_token_in_a_task_dir_file_refuses_the_launch(self):
        with open(os.path.join(self.d, "prompt.txt"), "w") as f:
            f.write("please use " + OWNER_T)
        result = self.run_fake()
        self.assertEqual(result["error"], "owner_token_exposed")
        self.assertFalse(any(a[0] == "run" for a in self.calls()))
        self.assertEqual(self.posts[-1][2], "/v1/cortados/task-credentials/revoke")

    def test_the_task_credential_is_handed_to_the_redactor(self):
        holder = {"proc": None}
        with tempfile.TemporaryFile() as prompt, tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
            cr.run(self.d, self.spec, {"pre": False, "term": False}, holder, prompt, out, err,
                   {"exit_code": None, "cancelled": False})
        self.assertEqual(holder.get("secrets"), [TASK_T])

    def test_recovery_after_a_runner_crash_revokes_by_task_id(self):
        from cortados_router import child_tasks as ct
        name = "cortados-" + TID
        capacity.try_admit(self.root, TID, capacity.Request(128, 1), capacity.Budget(1024, 2))
        self.set_state(containers={name: {"State": {"Running": True}}})
        with mock.patch.object(ct.session, "resolve_provider_url", return_value="http://127.0.0.1:9"), \
                mock.patch.object(ct, "_host_tokens", return_value=[OWNER_T]), \
                mock.patch.object(ct, "_settle_workspace", return_value=None):
            result = ct._recover(self.d, {"host": "air", "isolation": "container", "started_at": 0})
        self.assertEqual(self.posts[-1], ("http://127.0.0.1:9", OWNER_T, "/v1/cortados/task-credentials/revoke",
                                          {"task_id": TID}))
        self.assertEqual(result["credential_revoke"], "revoked")


class HostAdmissionTests(unittest.TestCase):
    def test_one_guard_counts_host_and_container_tasks(self):
        from cortados_router import child_tasks as ct, task_admission
        with tempfile.TemporaryDirectory() as root:
            os.mkdir(os.path.join(root, TID))
            host = exec_hosts.Host("air", {"max_concurrent_tasks": 1})
            state = mock.Mock(return_value=("running", {"isolation": "container"}, None))
            with self.assertRaisesRegex(ct.TaskError, "max_concurrent_tasks=1"):
                with task_admission.guard(host, root, None, ct.TASK_ID_RE, state, ct.TaskError):
                    self.fail("admitted over the same session cap")

    def test_cap_config_and_switch_fail_closed(self):
        for cap in (0, True, -1, "8"):
            with self.assertRaises(exec_hosts.HostError):
                exec_hosts.Host("air", {"max_concurrent_tasks": cap})
