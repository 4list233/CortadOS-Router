"""The verify-router skill's helpers (#112): where verification finds S1 and what its live-home check compares.
Fakes only: no network, no real provider.env, no live ~/.cortados. Only LiveHomeAttributionTest (#196) starts processes:
verify.py itself, on a fake HOME, with a stand-in for the router its children run."""
import importlib.util
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("verify_router_skill", REPO / ".claude" / "skills" / "verify-router" / "verify.py")
verify = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(verify)

TOKEN = "s1-secret-value-xyz"


class S1ConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.envfile = Path(self.tmp.name) / "provider.env"

    def write(self, text):
        self.envfile.write_text(text)
        os.chmod(self.envfile, 0o600)

    def test_environment_wins(self):
        self.write(f"CORTADOS_S1_URL=http://192.0.2.5:8431\nCORTADOS_S1_TOKEN={TOKEN}\n")
        settings, source = verify.s1_config({"CORTADOS_S1_URL": "http://127.0.0.1:9999"}, self.envfile)
        self.assertEqual(settings, {})
        self.assertIn("environment", source)

    def test_provider_env_gives_only_s1_names(self):
        self.write("# live provider\nexport CORTADOS_PROVIDER_TOKEN=prov\n"
                   f"CORTADOS_S1_URL='http://192.0.2.5:8431'\nCORTADOS_S1_TOKEN=\"{TOKEN}\"\nCODEX_CA_CERTIFICATE=/x\n")
        settings, source = verify.s1_config({}, self.envfile)
        self.assertEqual(settings, {"CORTADOS_S1_URL": "http://192.0.2.5:8431", "CORTADOS_S1_TOKEN": TOKEN})
        self.assertIn("provider.env", source)
        self.assertNotIn(TOKEN, source)
        # the children's environment then resolves the same scorer the live provider does
        self.assertEqual(verify.resolve_url(environ={**settings}), "http://192.0.2.5:8431")

    def test_provider_env_is_data_never_shell(self):
        self.write(f"CORTADOS_S1_TOKEN={TOKEN}\nCORTADOS_S1_URL=$(echo http://evil)\n")
        settings, source = verify.s1_config({}, self.envfile)
        self.assertEqual(settings, {})
        self.assertIn("line 2", source)
        self.assertNotIn(TOKEN, source)
        self.assertNotIn("evil", source)

    def test_missing_or_s1_free_file_falls_back_to_router_default(self):
        settings, source = verify.s1_config({}, self.envfile)
        self.assertEqual((settings, "router default" in source), ({}, True))
        self.write("CORTADOS_PROVIDER_TOKEN=prov\n")
        settings, source = verify.s1_config({}, self.envfile)
        self.assertEqual(settings, {})
        self.assertIn("sets no CORTADOS_S1_*", source)

    def test_runner_hands_settings_and_sandbox_to_children(self):
        r = verify.Runner({"CORTADOS_S1_URL": "http://192.0.2.5:8431", "CORTADOS_S1_TOKEN": TOKEN})
        env = r.env("verify-test-")
        self.addCleanup(lambda: [__import__("shutil").rmtree(s, ignore_errors=True) for s in r.sandboxes])
        sandbox = r.sandboxes[0]
        self.assertEqual(env["HOME"], str(sandbox / "home"))
        self.assertEqual(env["CORTADOS_HOME"], str(sandbox / "state"))
        self.assertEqual(env["CORTADOS_SCARCITY_REFRESH"], "off")
        self.assertEqual((env["CORTADOS_S1_URL"], env["CORTADOS_S1_TOKEN"]), ("http://192.0.2.5:8431", TOKEN))
        self.assertEqual(verify.escaped_homes(r.sandboxes), [])
        (sandbox / "home" / ".cortados").mkdir()
        self.assertEqual(verify.escaped_homes(r.sandboxes), [sandbox])


class _Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class S1ProbeTest(unittest.TestCase):
    def test_health_with_bearer(self):
        seen = {}

        def urlopen(req, timeout):
            seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
            return _Resp(b"{}")
        self.assertEqual(verify.s1_probe("http://192.0.2.5:8431", TOKEN, urlopen), (True, "/health 200"))
        self.assertEqual(seen, {"url": "http://192.0.2.5:8431/health", "auth": f"Bearer {TOKEN}"})

    def test_http_error_is_listening_and_refused_is_down(self):
        def denied(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 401, "unauthorized", {}, None)
        self.assertEqual(verify.s1_probe("http://192.0.2.5:8431", TOKEN, denied), (True, "/health HTTP 401"))

        def refused(req, timeout):
            raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))
        up, detail = verify.s1_probe("http://127.0.0.1:8431", TOKEN, refused)
        self.assertFalse(up)
        self.assertIn("URLError", detail)
        self.assertIn("Connection refused", detail)
        self.assertNotIn(TOKEN, detail)

    def test_shown_url_masks_private_hosts(self):
        self.assertEqual(verify.shown_url("http://127.0.0.1:8431"), "http://127.0.0.1:8431")
        self.assertEqual(verify.shown_url("http://192.0.2.5:8431"), "http://<private host>:8431")
        self.assertEqual(verify.shown_url("https://studio.example.ts.net"), "https://<private host>")


class LiveHomeCheckTest(unittest.TestCase):
    LIVE = {"router.db": (1, 10), "provider.out": (1, 5), "child-tasks.jsonl": (1, 7), "codex-home/log": (1, 1),
            "unit-cost.json": (1, 3)}

    def test_live_service_writes_do_not_fail(self):
        after = {**self.LIVE, "router.db": (2, 11), "provider.out": (2, 6), "child-tasks.jsonl": (2, 8),
                 "codex-home/log": (2, 2), "codex-home/new": (2, 1)}
        verdict, evidence = verify.live_home_check(self.LIVE, after, {"router.db", "router.db-journal"}, 4, 4)
        self.assertEqual(verdict, "PASS", evidence)
        self.assertIn("5 file(s) changed by the live services", evidence)

    def test_a_path_verification_writes_changed(self):
        after = {**self.LIVE, "unit-cost.json": (2, 3)}
        verdict, evidence = verify.live_home_check(self.LIVE, after, {"router.db", "unit-cost.json"}, 0, 0)
        self.assertEqual(verdict, "FAIL")
        self.assertIn("unit-cost.json", evidence)
        # created in the live home during the run counts as changed too
        verdict, _ = verify.live_home_check(self.LIVE, {**self.LIVE, "usage-probe/x": (2, 1)}, {"usage-probe/x"}, 0, 0)
        self.assertEqual(verdict, "FAIL")

    def test_new_verification_rows_fail_and_unreadable_db_blocks(self):
        verdict, evidence = verify.live_home_check(self.LIVE, self.LIVE, {"router.db"}, 3, 5)
        self.assertEqual(verdict, "FAIL")
        self.assertIn("2 row(s)", evidence)
        self.assertEqual(verify.live_home_check(self.LIVE, self.LIVE, {"router.db"}, None, 0)[0], "BLOCKED")

    def test_verify_rows_counts_only_verification_platform(self):
        with tempfile.TemporaryDirectory() as d:
            db = Path(d) / "router.db"
            self.assertEqual(verify.verify_rows(db), 0)                      # missing file
            c = sqlite3.connect(db)
            c.execute("CREATE TABLE other (x)")
            c.commit()
            self.assertEqual(verify.verify_rows(db), 0)                      # no routes table yet
            c.execute("CREATE TABLE routes (turn_id TEXT PRIMARY KEY, platform TEXT)")
            c.executemany("INSERT INTO routes VALUES (?, ?)",
                          [("a", "provider:verify"), ("b", "provider:claude-code"), ("c", "provider:verify"), ("d", None)])
            c.commit()
            c.close()
            self.assertEqual(verify.verify_rows(db), 2)

    def test_file_stamps_relative_paths(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "sub").mkdir()
            (Path(d) / "sub" / "f").write_text("abc")
            (Path(d) / "router.db").write_text("x")
            stamps = verify.file_stamps(d)
            self.assertEqual(set(stamps), {"sub/f", "router.db"})
            self.assertEqual(stamps["sub/f"][1], 3)
            self.assertEqual(verify.file_stamps(Path(d) / "missing"), {})


if __name__ == "__main__":
    unittest.main()


class PerCallDegradedTest(unittest.TestCase):
    """Each S1 call is judged on its own structural flags (degraded, engine error, exception), never on reason text:
    a timeout's reason reads "S1 scoring failed (TimeoutError)" and has no "degraded" in it (review of #113)."""
    OK = {"degraded": False, "engine_error": None}

    def turn(self, admitted, why, *calls):
        return {"admitted": admitted, "why": why, "calls": list(calls)}

    def verdicts(self, r):
        return {name: verdict for name, verdict, _ in verify.judge_continuation(r)}

    def test_one_call_times_out_the_other_scores_is_blocked(self):
        r = {"outward": self.turn(False, "S1 scoring failed (TimeoutError)", {"degraded": True, "exception": "TimeoutError"}),
             "safe": self.turn(True, "admitted: band R1", self.OK)}
        v = self.verdicts(r)
        self.assertEqual(v["local-bound continuation is rescored by S1"], "BLOCKED")
        self.assertEqual(v["degraded scorer admits no local continuation"], "PASS")

    def test_engine_error_without_the_word_degraded_is_blocked(self):
        r = {"outward": self.turn(False, "outward", self.OK),
             "safe": self.turn(False, "S1 gave no decision", {"degraded": False, "engine_error": "TimeoutError: timed out"})}
        self.assertEqual(self.verdicts(r)["local-bound continuation is rescored by S1"], "BLOCKED")

    def test_a_turn_with_no_s1_call_is_blocked(self):
        r = {"outward": self.turn(False, "outward", self.OK), "safe": self.turn(True, "cached")}
        self.assertEqual(self.verdicts(r)["local-bound continuation is rescored by S1"], "BLOCKED")

    def test_all_calls_score_is_pass(self):
        r = {"outward": self.turn(False, "outward effect", self.OK), "safe": self.turn(True, "admitted", self.OK, self.OK)}
        self.assertEqual(self.verdicts(r), {"local-bound continuation is rescored by S1": "PASS"})

    def test_all_calls_fail_is_blocked(self):
        t = {"degraded": True, "exception": "TimeoutError"}
        r = {"outward": self.turn(False, "S1 scoring failed (TimeoutError)", t),
             "safe": self.turn(False, "S1 scoring failed (TimeoutError)", t)}
        v = self.verdicts(r)
        self.assertEqual(v["local-bound continuation is rescored by S1"], "BLOCKED")
        self.assertEqual(v["degraded scorer admits no local continuation"], "PASS")

    def test_a_failed_turn_that_admits_fails(self):
        r = {"outward": self.turn(False, "outward", self.OK),
             "safe": self.turn(True, "admitted", {"degraded": True, "engine_error": "scorer down"})}
        self.assertEqual(self.verdicts(r)["degraded scorer admits no local continuation"], "FAIL")

    def test_routing_results_judged_on_their_own_flags(self):
        r = {"flag": {"provider": "local-pro", "degraded": False}, "plain": {"provider": "codex-cli", "degraded": True},
             "down": {"provider": "codex-cli"}}
        self.assertEqual(list(verify.failed_calls(r)), ["plain"])
        self.assertEqual(verify.failed_calls({"a": {"degraded": None}, "b": None}), {"b": None})

    def test_continuation_scenario_records_each_call(self):
        # Run the child script itself against fake core/routing modules (no S1, no router): the outward turn's S1 call
        # times out, the bounded turn's scores. The recorder must carry that per turn and the judge must block.
        import contextlib, json, sys, types
        core = types.ModuleType("cortados_router.core")
        def decide(text, ctx=None):
            if "invoice" in text:
                raise TimeoutError("timed out")
            return {"answers": {"q": 1}, "degraded": False}
        core.decide = decide
        routing = types.ModuleType("cortados_router.provider.routing")
        def admission(c, body, route):
            try:
                c.decide(body["messages"][-1]["content"])
            except Exception as exc:
                return False, f"S1 scoring failed ({type(exc).__name__})"
            return True, "admitted"
        routing.continuation_admission = admission
        pkg, prov = types.ModuleType("cortados_router"), types.ModuleType("cortados_router.provider")
        pkg.core, pkg.provider, prov.routing = core, prov, routing
        fakes = {"cortados_router": pkg, "cortados_router.core": core, "cortados_router.provider": prov,
                 "cortados_router.provider.routing": routing}
        saved = {k: sys.modules.get(k) for k in fakes}
        sys.modules.update(fakes)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exec(verify.CONTINUATION_SCENARIO, {"__name__": "verify_child"})
        finally:
            for k, m in saved.items():
                if m is None:
                    sys.modules.pop(k, None)
                else:
                    sys.modules[k] = m
        r = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual(r["outward"]["calls"], [{"degraded": True, "exception": "TimeoutError"}])
        self.assertEqual(r["safe"]["calls"], [{"degraded": False, "engine_error": None}])
        self.assertNotIn("degraded", r["outward"]["why"])
        self.assertEqual(self.verdicts(r)["local-bound continuation is rescored by S1"], "BLOCKED")


class LiveHomeAttributionTest(unittest.TestCase):
    """#196: "live ~/.cortados untouched by verification" fails for what verification (its own process or a child) changed
    in the live home, and only for that. The live provider rewrites scarcity.json and scarcity-history.jsonl every few
    minutes on the same host, and verification's children write files of the same names into their throwaway homes.

    Driven from outside, so any way of telling the writers apart will do: the real verify.py runs as a script and the test
    reads that check's line in the evidence block. HOME is a fake home, so `~/.cortados` is a throwaway "live" home. The
    script runs from a scratch copy of the repository in which only cortados_router/core.py is replaced: every scenario
    child imports or runs core.py first, so each ends at once and the first one does what the test asks. The other
    scenarios therefore report FAIL; they are not looked at. Nothing under the temp dir is executed as a program, the
    interpreter only reads scripts there. A fix may add files beside verify.py or in cortados_router/ (both are copied)."""

    CHECK = re.compile(r"^- \[(\w+)\] live ~/\.cortados untouched by verification\b(.*)$", re.M)
    SHARED = ("scarcity.json", "scarcity-history.jsonl")

    # How the router writes the two files (scarcity._write_cache, scarcity.sample): replace for one, append for the other.
    WRITERS = """
import os
def write(home, name, text):
    path = os.path.join(home, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if name.endswith(".jsonl"):
        with open(path, "a") as f:
            f.write(text)
    else:
        with open(path + ".tmp", "w") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
"""
    CORE = WRITERS + """
import json, sys, time
cfg = json.loads(CONFIG)
try:
    os.close(os.open(cfg["started"] + ".once", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
except FileExistsError:
    sys.exit("stand-in core.py")
for name in cfg["shared"]:
    write(os.environ["CORTADOS_HOME"], name, "{}\\n")
LIVE = cfg["live"]
exec(cfg["child"])
open(cfg["started"], "w").close()
end = time.time() + 20
while not os.path.exists(cfg["go"]) and time.time() < end:
    time.sleep(0.01)
sys.exit("stand-in core.py")
"""
    # verification's own process changes the live home: it runs cfg["own"] just before it starts its first child.
    OWN = WRITERS + """
import json, runpy, subprocess, sys
cfg = json.loads(CONFIG)
LIVE = cfg["live"]
popen_init, done = subprocess.Popen.__init__, []
def init(self, *a, **k):
    if not done:
        done.append(1)
        exec(cfg["own"], globals())
    return popen_init(self, *a, **k)
subprocess.Popen.__init__ = init
sys.argv = [cfg["verify"]]
runpy.run_path(cfg["verify"], run_name="__main__")
"""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="verify-196-")
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(os.path.realpath(tmp.name))
        self.live = self.tmp / "home" / ".cortados"
        self.live.mkdir(parents=True)
        (self.tmp / "tmp").mkdir()
        for name in (*self.SHARED, "unit-cost.json", "old.json"):
            (self.live / name).write_text("{}\n")
        db = sqlite3.connect(str(self.live / "router.db"))      # verification reads it: reading is not a change
        db.execute("CREATE TABLE routes (turn_id TEXT PRIMARY KEY, platform TEXT)")
        db.commit()
        db.close()
        self.repo = self.tmp / "repo"
        ignore = shutil.ignore_patterns("__pycache__", "*.pyc")
        skill = Path(".claude") / "skills" / "verify-router"
        shutil.copytree(REPO / skill, self.repo / skill, ignore=ignore)
        shutil.copytree(REPO / "cortados_router", self.repo / "cortados_router", ignore=ignore)
        for name in ("integrations", "tables", "scripts"):
            os.symlink(REPO / name, self.repo / name)
        self.script = self.repo / skill / "verify.py"

    def check(self, child="", own="", outside=None):
        """(verdict, evidence) of the check after one run. child / own: code a verification child / verification's own
        process runs, with write() and LIVE (the live home). outside: called in this process, which verification did not
        start, while that child is still running."""
        started, go = self.tmp / "started", self.tmp / "go"
        config = json.dumps({"live": str(self.live), "shared": self.SHARED, "child": child, "own": own,
                             "started": str(started), "go": str(go), "verify": str(self.script)})
        (self.repo / "cortados_router" / "core.py").write_text(f"CONFIG = {config!r}\n" + self.CORE)
        argv = [str(self.script)]
        if own:
            argv = ["-c", f"CONFIG = {config!r}\n" + self.OWN]
        env = {k: v for k, v in os.environ.items() if not k.startswith("CORTADOS_")}
        # An S1 address that is not a URL: verification reports S1 down without a connection.
        env.update(HOME=str(self.tmp / "home"), TMPDIR=str(self.tmp / "tmp"), CORTADOS_S1_URL="none",
                   CORTADOS_SCARCITY_REFRESH="off")
        p = subprocess.Popen([sys.executable, "-B", *argv], cwd=str(self.repo), env=env, text=True,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            end = time.time() + 20
            while not started.exists() and p.poll() is None and time.time() < end:
                time.sleep(0.01)
            ran = started.exists()
            if ran and outside:
                outside()
            go.touch()
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                p.kill()
                p.communicate()
        self.assertTrue(ran, f"no verification child ran the stand-in core.py\n{out}\n{err}")
        found = self.CHECK.findall(out)
        self.assertEqual(len(found), 1, f"the evidence block must hold the live-home check once\n{out}\n{err}")
        return found[0]

    def provider_writes(self):
        scope = {}
        exec(self.WRITERS, scope)
        for name in self.SHARED:
            scope["write"](str(self.live), name, '{"writer": "the live provider"}\n')

    # Every way of changing the live home, one file each: the two shared files, another file, a new one, a deleted one.
    CHANGES = """
for name in (*cfg["shared"], "unit-cost.json", "new-dir/new.json"):
    write(LIVE, name, "verification")
os.unlink(os.path.join(LIVE, "old.json"))
"""

    def assert_all_named(self, result):
        verdict, evidence = result
        self.assertEqual(verdict, "FAIL", f"verification changed the live home{evidence}")
        missing = [n for n in (*self.SHARED, "unit-cost.json", "new-dir/new.json", "old.json")
                   if not re.search(re.escape(n) + r"(?!\.?\w)", evidence)]      # scarcity.json.tmp does not name scarcity.json
        self.assertEqual(missing, [], f"changed by verification but not named{evidence}")

    def test_the_live_providers_writes_pass(self):
        verdict, evidence = self.check(outside=self.provider_writes)
        self.assertEqual(verdict, "PASS", f"only the live provider wrote in the live home{evidence}")

    def test_a_childs_changes_fail_and_are_named(self):
        # The provider rewrites the two shared files after the child did: that must not hide the child's writes.
        self.assert_all_named(self.check(child=self.CHANGES, outside=self.provider_writes))

    def test_verifications_own_changes_fail_and_are_named(self):
        self.assert_all_named(self.check(own=self.CHANGES))
