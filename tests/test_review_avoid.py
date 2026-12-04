"""#95: a review task stays off the models that built the work it reviews.

start_task(review_of=<task id> | exclude_models=[...]) resolves the builder models on the execution host and the child's
requests carry x-cortados-avoid-model; routing.choose skips those models while another route clears the band, falls
back to the best of them (recorded as exclude_relaxed) when none does, and refuses a pin naming one. Fakes only: a fake
select, a fake claude binary, a fake transport for the remote host; no provider, vendor CLI, ssh or real state."""
import json
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import core, session
from cortados_router import child_tasks as ct
from cortados_router import subagent_mcp as m
from cortados_router.provider import routing
from cortados_router.provider import server as provider_server
from tests.test_child_tasks import ChildTaskBase, _load

OPUS, TERRA = "claude-opus-5-5", "gpt-5.6-terra"


def _answer(provider, model, index, required=0.8, route_id="r-avoid"):
    return {"router": "x", "provider": provider, "model": model, "route_id": route_id,
            "route": {"hard_rules": [], "chosen": {"index": index}, "required_index": required}}


class AvoidRoutingTests(unittest.TestCase):
    """routing.choose(avoid_model=...): the soft exclusion."""

    def setUp(self):
        self._keep = (core.STATE, routing.execution_routing.select, core.lane_health, core.log_exclude_relaxed)
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-avoid-"))   # never the live router.db
        core.lane_health = lambda: {}                                    # never sample the vendor CLIs
        self.calls, self.relaxed = [], []
        core.log_exclude_relaxed = lambda turn_id, rec: self.relaxed.append((turn_id, dict(rec))) or True
        # what select answers: with OPUS excluded (`avoiding`) and without it (`free`)
        self.avoiding = _answer("codex-cli", TERRA, 0.9)
        self.free = _answer("claude-cli", OPUS, 0.95)

        def fake_select(core_, **kw):
            c = kw["constraints"]
            excluded = {m for _, m in c.get("excluded_routes") or []}
            self.calls.append({"excluded": excluded, "log": kw.get("log", True), "route_id": kw.get("route_id"),
                               "notes": list(c.get("notes") or [])})
            got = self.avoiding if OPUS in excluded else self.free
            return {**got, **({"route_id": kw["route_id"]} if kw.get("route_id") and "route_id" in got else {})}
        routing.execution_routing.select = fake_select

    def tearDown(self):
        core.STATE, routing.execution_routing.select, core.lane_health, core.log_exclude_relaxed = self._keep

    def choose(self, model="cortados", **kw):
        return routing.choose(core, {"model": model, "messages": [{"role": "user", "content": "review the diff"}]},
                              client="claude-cli", conversation_id="c", claude_bin="python3", codex_bin="python3", **kw)

    def test_avoided_model_is_filtered_while_another_route_clears_the_band(self):
        r = self.choose(avoid_model="claude-opus-5-5[1m]")
        self.assertEqual((r["provider"], r["model"]), ("codex-cli", TERRA))
        self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, r)
        self.assertEqual(len(self.calls), 1)                       # no probe: the avoiding answer clears the band
        served = {(p, mm) for p, mm in routing.served_routes(core) if mm == OPUS}
        self.assertTrue(served)
        self.assertEqual(self.calls[0]["excluded"], {OPUS})
        self.assertIn("avoided (built the work under review): claude-opus-5-5", self.calls[0]["notes"])
        self.assertEqual(self.relaxed, [])

    def test_relaxed_onto_the_avoided_model_when_nothing_else_clears_the_band(self):
        self.avoiding = _answer("codex-cli", TERRA, 0.5)          # below the required 0.8
        r = self.choose(avoid_model=OPUS)
        self.assertEqual((r["provider"], r["model"]), ("claude-cli", OPUS))
        rec = r[routing.EXCLUDE_RELAXED_KEY]
        self.assertEqual(rec, {"avoided": [OPUS], "reason": "no other route clears the band", "model": OPUS})
        # avoiding select (logged), the unlogged probe without the avoidance, then the logged relaxed select that
        # replaces the avoiding row (same route id)
        self.assertEqual([(c["log"], OPUS in c["excluded"]) for c in self.calls],
                         [(True, True), (False, False), (True, False)])
        self.assertEqual(self.calls[2]["route_id"], "r-avoid")
        self.assertIn("avoidance relaxed: no other route clears the band", self.calls[2]["notes"])
        self.assertEqual(self.relaxed, [("r-avoid", rec)])

    def test_relaxed_when_the_avoiding_select_finds_nothing(self):
        self.avoiding = {"error": "No authenticated, available model fits."}
        r = self.choose(avoid_model=OPUS)
        self.assertEqual(r["model"], OPUS)
        self.assertEqual(r[routing.EXCLUDE_RELAXED_KEY]["reason"], "no other route available")
        self.assertNotIn("client_error", r)                        # never a refusal
        self.assertEqual(len(self.relaxed), 1)

    def test_no_relaxation_when_the_avoided_model_does_not_clear_the_band_either(self):
        self.avoiding = _answer("codex-cli", TERRA, 0.5)
        self.free = _answer("claude-cli", OPUS, 0.6)
        r = self.choose(avoid_model=OPUS)
        self.assertEqual(r["model"], TERRA)                        # nothing gained: the avoidance holds
        self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, r)
        self.assertEqual([c["log"] for c in self.calls], [True, False])
        self.assertEqual(self.relaxed, [])

    def test_unscored_answers_keep_the_avoidance(self):
        self.avoiding = {**_answer("codex-cli", TERRA, 0.5), "route": {"hard_rules": [], "chosen": {}}}
        r = self.choose(avoid_model=OPUS)
        self.assertEqual(r["model"], TERRA)
        self.assertEqual(len(self.calls), 1)

    def test_a_pin_on_an_avoided_model_is_refused(self):
        for pin in ("sub/opus", "sub/claude-opus-5-5"):
            self.calls.clear()
            r = self.choose(pin, avoid_model="claude-sonnet-5," + OPUS)
            self.assertTrue(r["client_error"], pin)
            self.assertEqual(r["error"], "sub/claude-opus-5-5 is a model this review must avoid (x-cortados-avoid-model: "
                                         "it built the work under review); pin another model or use cortados")
            self.assertEqual(self.calls, [])                       # select never ran

    def test_a_route_onto_an_avoided_model_without_a_relaxation_is_refused(self):
        self.avoiding = _answer("claude-cli", OPUS, 0.95)          # select ignoring the exclusion
        r = self.choose(avoid_model=OPUS)
        self.assertTrue(r["error"].startswith("internal: routed to the avoided model claude-opus-5-5"))
        self.assertNotIn("provider", r)

    def test_strict_exclusions_stay_strict_through_the_relaxation(self):
        self.avoiding = _answer("codex-cli", TERRA, 0.5)
        r = self.choose(avoid_model=OPUS, exclude_model="claude-sonnet-5")
        self.assertEqual(r["model"], OPUS)
        self.assertTrue(all("claude-sonnet-5" in c["excluded"] for c in self.calls))

    def test_an_unserved_avoided_model_is_passed_over(self):
        r = self.choose(avoid_model="no-such-model")
        self.assertNotIn("error", r)
        self.assertEqual(self.calls[0]["excluded"], set())         # nothing served to avoid: routed as before

    def test_a_lane_without_a_model_is_a_client_error(self):
        r = self.choose(avoid_model="sub/")
        self.assertTrue(r["client_error"])
        self.assertEqual(self.calls, [])

    def test_no_change_without_the_header(self):
        r = self.choose()
        self.assertEqual(r["model"], OPUS)
        self.assertEqual(self.calls[0]["excluded"], set())
        self.assertEqual(self.calls[0]["notes"], [])
        self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, r)

    # --- fix round 1, finding 1: the soft fallback inside a restricted cloud model-set pick ------------------------
    def pick(self):
        p, err = routing.route_pick(core, f"any:{OPUS}+{TERRA}", None, "cortados")
        self.assertIsNone(err)
        self.assertTrue(p.restricts and not p.local)
        return p

    def test_a_mixed_pick_relaxes_onto_its_capable_avoided_model(self):
        self.avoiding = _answer("codex-cli", TERRA, 0.5)          # the pick's other model: under the band
        with mock.patch.object(routing, "pick_shortfall", return_value=None):   # the pick can meet the turn (OPUS)
            r = self.choose(avoid_model=OPUS, route_pick=self.pick())
        self.assertEqual((r["provider"], r["model"]), ("claude-cli", OPUS))
        rec = r[routing.EXCLUDE_RELAXED_KEY]
        self.assertEqual(rec, {"avoided": [OPUS], "reason": "no other route clears the band", "model": OPUS})
        self.assertEqual([(c["log"], OPUS in c["excluded"]) for c in self.calls],
                         [(True, True), (False, False), (True, False)])
        self.assertEqual(self.relaxed, [("r-avoid", rec)])
        self.assertNotIn(routing.PICK_ESCALATED_KEY, r)

    def test_an_exhausted_pick_uses_its_avoided_model_rather_than_refusing(self):
        self.avoiding = {"error": "No authenticated, available model fits.", "last_route": None}   # TERRA spent
        with mock.patch.object(routing, "pick_shortfall", return_value=None), \
                mock.patch.object(routing, "pick_refusal", side_effect=AssertionError("refused (E2)")):
            r = self.choose(avoid_model=OPUS, route_pick=self.pick())
        self.assertNotIn("error", r)
        self.assertEqual(r["model"], OPUS)
        self.assertEqual(r[routing.EXCLUDE_RELAXED_KEY]["reason"], "no other route available")
        self.assertEqual(len(self.relaxed), 1)

    def test_a_pick_whose_other_model_clears_the_band_keeps_the_avoidance(self):
        with mock.patch.object(routing, "pick_shortfall", return_value=None):
            r = self.choose(avoid_model=OPUS, route_pick=self.pick())
        self.assertEqual(r["model"], TERRA)
        self.assertNotIn(routing.EXCLUDE_RELAXED_KEY, r)
        self.assertEqual(len(self.calls), 1)

    def test_clears_band(self):
        self.assertTrue(routing._clears_band(_answer("p", "m", 0.8, 0.8)))
        self.assertFalse(routing._clears_band(_answer("p", "m", 0.79, 0.8)))
        self.assertTrue(routing._clears_band({"route": {"chosen": {"index": None}, "required_index": 0.8}}))
        self.assertTrue(routing._clears_band({}))


class OneDecisionTests(unittest.TestCase):
    """Fix round 1, finding 2: one S1 decision per request through the REAL execution_routing.select, so a degraded
    answer (timeout, 503), which the score cache never keeps, is not asked again by the probe or the relaxation."""

    def setUp(self):
        self._keep = (core.STATE, core.lane_health, core.log_exclude_relaxed, core.decide, core.log_route)
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-avoid-s1-"))   # never the live router.db
        core.lane_health = lambda: {}
        core.log_exclude_relaxed = lambda turn_id, rec: True
        core.log_route = lambda *a, **k: None
        routing.execution_routing._scores.clear()
        self.addCleanup(routing.execution_routing._scores.clear)
        # core.resolve reads the scarcity cache; a throwaway home is always "due", and the background sample would open
        # the real vendor CLIs: the switch keeps it on disk, and a cache-only read is forced on top of it
        env = mock.patch.dict(os.environ, {"CORTADOS_SCARCITY_REFRESH": "off"})
        env.start()
        self.addCleanup(env.stop)
        sc = core._scarcity_module()
        real_current = sc.current
        cur = mock.patch.object(sc, "current", lambda *a, **k: real_current(*a, **{**k, "refresh": False}))
        cur.start()
        self.addCleanup(cur.stop)
        self.sampled = []
        smp = mock.patch.object(sc, "sample", lambda *a, **k: self.sampled.append(1) or {})   # never a vendor CLI
        smp.start()
        self.addCleanup(smp.stop)
        self.addCleanup(lambda: self.assertEqual(self.sampled, [], "a scarcity sample was attempted"))

    def tearDown(self):
        core.STATE, core.lane_health, core.log_exclude_relaxed, core.decide, core.log_route = self._keep

    def run_degraded(self, error):
        asked = []

        def decide(request, meta):
            asked.append(request)
            return {"degraded": True, "answers": None, "error": error, "engine": "s1", "engine_ms": 0}
        core.decide = decide
        served = {m for _, m in routing.served_routes(core)}
        # avoid every served Codex model: the degraded scorer withholds Claude, so the avoiding select finds nothing
        # and the probe and relaxation both run
        codex = sorted(m for p, m in routing.served_routes(core) if p == "codex-cli")
        self.assertTrue(codex and served)
        r = routing.choose(core, {"model": "cortados", "messages": [{"role": "user", "content": "review the diff"}]},
                           client="claude-cli", conversation_id="c-" + error, claude_bin="python3", codex_bin="python3",
                           avoid_model=",".join(codex[:8]))
        return asked, r

    def test_the_scorer_is_asked_once_under_a_timeout(self):
        asked, r = self.run_degraded("timeout")
        # the avoiding select, the probe and the relaxation all ran (relaxed onto an avoided Codex model) on one answer
        self.assertEqual(r.get(routing.EXCLUDE_RELAXED_KEY, {}).get("reason"), "no other route available", r)
        self.assertEqual(len(asked), 1, r)

    def test_the_scorer_is_asked_once_under_a_503(self):
        asked, r = self.run_degraded("HTTP 503")
        self.assertEqual(len(asked), 1, r)

    def test_select_reuses_a_given_decision(self):
        core.decide = lambda *a, **k: self.fail("S1 asked although the decision was given")
        given = {"degraded": True, "answers": None, "error": "timeout", "engine": "s1", "engine_ms": 0}
        r = routing.execution_routing.select(
            routing._NoClaudeWhenDegraded(core), prompt="x", session_id="s", platform="cortados-provider",
            face="provider", constraints={"allowed_routes": list(routing.served_routes(core))},
            credential_resolver=lambda **k: None, decision=given, log=False)
        self.assertEqual(r["decision"], given)
        self.assertIsNot(r["decision"], given)                  # a copy: the caller's record is never changed


class ExcludeRelaxedColumnTests(unittest.TestCase):
    def test_the_routes_row_records_the_relaxation(self):
        keep = core.STATE
        core.STATE = Path(tempfile.mkdtemp(prefix="cortados-avoid-db-"))
        self.addCleanup(setattr, core, "STATE", keep)
        c = core._db()
        try:
            c.execute("INSERT INTO routes (turn_id, ts, band) VALUES (?, ?, ?)", ("t1", time.time(), "R2"))
            c.commit()
        finally:
            c.close()
        self.assertTrue(core.log_exclude_relaxed("t1", {"avoided": [OPUS], "model": OPUS,
                                                        "reason": "no other route clears the band", "x": "dropped"}))
        with sqlite3.connect(core.STATE / "router.db") as c:
            raw = c.execute("SELECT exclude_relaxed FROM routes WHERE turn_id='t1'").fetchone()[0]
        self.assertEqual(json.loads(raw), {"avoided": [OPUS], "model": OPUS, "reason": "no other route clears the band"})


class AvoidHeaderTests(unittest.TestCase):
    def test_header_names_and_grammar_agree(self):
        self.assertEqual(session.AVOID_MODEL_HEADER, routing.AVOID_MODEL_HEADER)
        self.assertEqual(provider_server.AVOID_MODEL_HEADER, routing.AVOID_MODEL_HEADER)
        self.assertEqual(session.AVOID_MODEL_RE.pattern, provider_server._EXCLUDE_MODEL_RE.pattern)
        self.assertEqual(session.AVOID_MODEL_MAX, provider_server.EXCLUDE_MODEL_MAX)

    def test_custom_headers_carry_the_avoided_models(self):
        h = session.custom_headers("t20261129000000-abcdef01", avoid_models=[OPUS, " ", OPUS, TERRA]).split("\n")
        self.assertIn(f"x-cortados-avoid-model: {OPUS},{TERRA}", h)
        self.assertFalse([x for x in session.custom_headers("t20261129000000-abcdef01").split("\n")
                          if x.startswith("x-cortados-avoid-model")])
        for bad in (["a b"], ["x\nx-api-key: y"], [f"m{i}" for i in range(9)]):
            with self.assertRaises(session.SessionError):
                session.custom_headers(None, avoid_models=bad)

    def test_the_server_reads_the_header(self):
        h = {provider_server.AVOID_MODEL_HEADER: f" {OPUS}, ,{TERRA}"}
        self.assertEqual(provider_server._exclude_model_header(h, provider_server.AVOID_MODEL_HEADER),
                         (f"{OPUS},{TERRA}", True))
        self.assertEqual(provider_server._exclude_model_header({}, provider_server.AVOID_MODEL_HEADER), (None, True))
        self.assertFalse(provider_server._exclude_model_header({provider_server.AVOID_MODEL_HEADER: "a b"},
                                                               provider_server.AVOID_MODEL_HEADER)[1])
        # the strict header is untouched by the soft one
        self.assertEqual(provider_server._exclude_model_header(h), (None, True))

    def test_the_mcp_schema_offers_both_options(self):
        props = next(t for t in m.CHILD_TOOLS if t["name"] == "start_task")["inputSchema"]["properties"]
        self.assertEqual(props["review_of"]["type"], "string")
        self.assertEqual(props["exclude_models"], {**props["exclude_models"], "type": "array",
                                                   "items": {"type": "string"}})


class HelperTests(unittest.TestCase):
    def test_model_ids(self):
        self.assertEqual(ct.model_ids(None), [])
        self.assertEqual(ct.model_ids([" a ", "a", "b"]), ["a", "b"])
        for bad in ("opus", [1], ["a b"], ["x;y"]):
            with self.assertRaises(ct.TaskError):
                ct.model_ids(bad)

    def test_pinned_avoided(self):
        self.assertIsNone(ct.pinned_avoided("cortados", [OPUS]))
        self.assertEqual(ct.pinned_avoided("opus", [OPUS + "[1m]"]), OPUS + "[1m]")
        self.assertEqual(ct.pinned_avoided("claude-opus-5-5", [OPUS]), OPUS)
        self.assertEqual(ct.pinned_avoided("GPT 6.1", ["gpt-6.1-sol"]), "gpt-6.1-sol")
        self.assertIsNone(ct.pinned_avoided("sonnet", [OPUS]))
        self.assertIsNone(ct.pinned_avoided("opus", []))

    def test_run_builders(self):
        self.assertEqual(ct._run_builders({"builder_models": [OPUS], "models": [OPUS, "h"]}), [OPUS])
        self.assertEqual(ct._run_builders({"builder_models": [], "models": ["h"]}), ["h"])   # conservative
        self.assertEqual(ct._run_builders({"builder_models": [], "models": []}), [])
        self.assertIsNone(ct._run_builders({"error": "provider returned HTTP 404"}))
        self.assertIsNone(ct._run_builders(None))

    def test_avoid_list_cap(self):
        self.assertEqual(ct.avoid_list(["a"], ["a", "b", "bad id"]), ["a", "b"])
        with self.assertRaises(ct.TaskError):
            ct.avoid_list([f"m{i}" for i in range(5)], [f"n{i}" for i in range(4)])


class ReviewStartTests(ChildTaskBase):
    """start_task with review_of / exclude_models, local and remote."""

    BUILDER = "t20261129100000-0badc0de"

    def builder(self, root, builders=(OPUS,), result=True, meta=None):
        os.makedirs(root, mode=0o700, exist_ok=True)
        os.chmod(root, 0o700)                                   # the launcher refuses a tasks root that is not 0700
        d = os.path.join(root, self.BUILDER)
        os.mkdir(d, 0o700)
        with open(os.path.join(d, "meta.json"), "w") as f:
            json.dump(meta or {"task_id": self.BUILDER, "started_at": time.time()}, f)
        if result:
            with open(os.path.join(d, "result.json"), "w") as f:
                json.dump({"exit_code": 0, "builder_models": list(builders)}, f)
        return d

    def headers(self, folder):
        with open(os.path.join(folder, "fake-argv.json")) as f:
            return json.load(f)["headers"].split("\n")

    def err(self, **kw):
        r, _ = self.call("start_task", task="review", cwd=kw.pop("cwd", self.work), **kw)
        self.assertTrue(r.get("isError"), r)
        return r["content"][0]["text"]

    def test_review_of_resolves_the_recorded_builder_models(self):
        self.builder(ct.tasks_dir(), builders=(OPUS, TERRA))
        r, out = self.call("start_task", task="review", cwd=self.work, review_of=self.BUILDER,
                           exclude_models=["claude-sonnet-5"])
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(out["exclude_models"], ["claude-sonnet-5", OPUS, TERRA])
        self.assertEqual(out["review_of"], self.BUILDER)
        _, w = self.call("wait_task", task_id=out["task_id"], timeout_s=30)
        self.assertEqual(w["state"], "succeeded", w)
        self.assertEqual((w["exclude_models"], w["review_of"]), (out["exclude_models"], self.BUILDER))
        self.assertIn(f"x-cortados-avoid-model: claude-sonnet-5,{OPUS},{TERRA}", self.headers(self.work))
        meta = _load(os.path.join(ct.task_path(out["task_id"]), "meta.json"))
        self.assertEqual((meta["exclude_models"], meta["review_of"]), (out["exclude_models"], self.BUILDER))

    def test_review_of_a_running_task_asks_the_provider(self):
        self.builder(ct.tasks_dir(), result=False)
        self.runs[self.BUILDER] = {"model": OPUS, "models": [OPUS, "claude-haiku-5-5"], "builder_models": [OPUS]}
        with mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_TOKEN": "tok-test-000000001"}):
            r, out = self.call("start_task", task="review", cwd=self.work, review_of=self.BUILDER)
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(out["exclude_models"], [OPUS])
        self.assertTrue(any("still running" in w for w in out.get("warnings", [])), out)

    def test_review_of_without_a_readable_record_is_refused(self):
        self.builder(ct.tasks_dir(), result=False)                # no result, provider has no run
        self.assertIn("could not be read", self.err(review_of=self.BUILDER))
        self.assertIn("no task t20991231000000-00000000", self.err(review_of="t20991231000000-00000000"))
        self.assertIn("review_of must be a task id", self.err(review_of="../etc"))

    def test_review_of_a_task_on_another_host_is_refused_here(self):
        os.makedirs(ct.tasks_dir(), mode=0o700, exist_ok=True)
        os.chmod(ct.tasks_dir(), 0o700)
        d = os.path.join(ct.tasks_dir(), self.BUILDER)
        os.mkdir(d, 0o700)
        with open(os.path.join(d, ct.REMOTE_STUB), "w") as f:
            json.dump({"host": "air", "created_at": time.time()}, f)
        msg = self.err(review_of=self.BUILDER)
        self.assertIn("ran on execution host air", msg)
        self.assertIn("exclude_models", msg)

    def test_a_pin_on_an_avoided_model_is_refused(self):
        self.assertIn("a model this review must avoid (exclude_models)",
                      self.err(exclude_models=[OPUS], orchestrator="opus"))
        self.builder(ct.tasks_dir())
        msg = self.err(review_of=self.BUILDER, orchestrator="claude-opus-5-5")
        self.assertIn(f"it built task {self.BUILDER}", msg)
        self.assertEqual(os.listdir(ct.tasks_dir()), [self.BUILDER])     # nothing started

    def test_bad_options_are_refused(self):
        self.assertIn("exclude_models must be a list", self.err(exclude_models="opus"))
        self.assertIn("is not a model id", self.err(exclude_models=["a b"]))
        self.assertIn("not used with chrome: true", self.err(exclude_models=[OPUS], chrome=True))

    def test_no_change_without_the_options(self):
        r, out = self.call("start_task", task="plain", cwd=self.work)
        self.assertFalse(r.get("isError"), r)
        self.assertNotIn("exclude_models", out)
        self.call("wait_task", task_id=out["task_id"], timeout_s=30)
        self.assertFalse([h for h in self.headers(self.work) if h.startswith("x-cortados-avoid-model")])
        meta = _load(os.path.join(ct.task_path(out["task_id"]), "meta.json"))
        self.assertNotIn("exclude_models", meta)
        self.assertNotIn("review_of", meta)

    def test_remote_review_of_resolves_on_the_host(self):
        self._air()
        self.builder(os.path.join(self.air_home, "tasks"))     # the builder ran on the Air: its record is there
        r, out = self.call("start_task", task="review", review_of=self.BUILDER)
        self.assertFalse(r.get("isError"), r)
        self.assertEqual(out["host"], "air")
        self.assertEqual(out["exclude_models"], [OPUS])
        self.assertFalse([w for w in out.get("warnings", []) if "exclude_models" in w], out)
        tid = out["task_id"]
        _, w = self.call("wait_task", task_id=tid, timeout_s=30)
        self.assertEqual(w["state"], "succeeded", w)
        self.assertEqual(w["exclude_models"], [OPUS])
        self.assertIn(f"x-cortados-avoid-model: {OPUS}", self.headers(os.path.join(self.air_root, "archive", tid)))
        # the requester sent review_of as is: nothing was resolved here
        self.assertFalse(os.path.exists(os.path.join(ct.tasks_dir(), self.BUILDER)))

    def test_a_replayed_remote_start_returns_the_existing_review(self):
        # fix round 1, finding 3: the replay (same requester-chosen id) answers with the task it started, even when the
        # builder's record is no longer readable on the host: a refusal would read as "nothing started" to the requester
        self._air()
        air_tasks = os.path.join(self.air_home, "tasks")
        builder = self.builder(air_tasks)
        tid = "t20261129120000-cafef00d"
        req = {"v": ct.exec_hosts.PROTOCOL, "op": "start", "host": "air",
               "args": {"task": "review", "depth": 1, "task_id": tid, "review_of": self.BUILDER}}
        argv = ["ssh", "-o", "BatchMode=yes", "--", "air-fake", "x"]
        first = json.loads(ct.exec_hosts.TRANSPORT(argv, json.dumps(req).encode(), 60)[1])
        self.assertTrue(first.get("ok"), first)
        self.assertEqual((first["result"]["task_id"], first["result"]["exclude_models"]), (tid, [OPUS]))
        self.assertNotIn("duplicate", first["result"])
        import shutil
        shutil.rmtree(builder)                                  # the builder's record is gone on the host
        second = json.loads(ct.exec_hosts.TRANSPORT(argv, json.dumps(req).encode(), 60)[1])
        self.assertTrue(second.get("ok"), second)
        self.assertEqual((second["result"]["task_id"], second["result"]["duplicate"]), (tid, True))
        # The host admission lock is durable host metadata, not another task.
        self.assertEqual(sorted(n for n in os.listdir(air_tasks) if ct.TASK_ID_RE.fullmatch(n)), [tid])
        self.assertTrue(os.path.isfile(os.path.join(air_tasks, "host-task-admission.lock")))
        # Selective host-admission dependency: only its durable lock plus the original task.
        self.assertEqual(sorted(os.listdir(air_tasks)), ["host-task-admission.lock", tid])
        # a fresh id with the same unreadable builder is still refused (the check did not go away)
        fresh = json.loads(ct.exec_hosts.TRANSPORT(argv, json.dumps(
            {**req, "args": {**req["args"], "task_id": "t20261129120001-cafef00d"}}).encode(), 60)[1])
        self.assertFalse(fresh.get("ok"), fresh)

    def test_remote_review_of_unknown_on_the_host_is_refused(self):
        self._air()
        r, _ = self.call("start_task", task="review", review_of=self.BUILDER)
        self.assertTrue(r.get("isError"), r)
        self.assertIn(f"no task {self.BUILDER}", r["content"][0]["text"])

    def test_a_host_without_the_capability_is_refused_before_sending(self):
        sent = []

        def canned(argv, stdin, timeout):
            sent.append(json.loads(stdin).get("op"))
            return 1, b"", b"unexpected"
        self._air(transport=canned)                            # answers capabilities without review_of
        r, _ = self.call("start_task", task="review", exclude_models=[OPUS])
        self.assertTrue(r.get("isError"), r)
        self.assertIn("lacks review_of", r["content"][0]["text"])
        self.assertEqual(sent, [])                              # no start was sent


if __name__ == "__main__":
    unittest.main()
