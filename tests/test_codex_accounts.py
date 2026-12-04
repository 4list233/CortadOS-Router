"""#38: several Codex accounts, each on its own dedicated CODEX_HOME, chosen by scarcity; the provider's Codex backend and
the usage sampler run on the same home. Fakes and temp dirs only: no vendor CLI, no ~/.codex, no credential file."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from cortados_router import core, execution_routing, scarcity as sc, scarcity_poll
from cortados_router.provider import floor, route_options, routing, usage
from cortados_router.provider import server as provider_server
from cortados_router.provider.server import Registry, UnservedProvider

ROOT = Path(__file__).resolve().parents[1]
MODEL = "gpt-6.1-sol"
FIT = {"known": True, "assembled": True, "input_tokens": 10, "input_bytes": 40, "source": "test"}
DECISION = {"answers": {"steps": 3, "ambiguity": 2, "blast_radius": 0, "context_size": 0, "novelty": 1,
                        "parallelizability": 0, "outward": False, "work_kind": "code", "urgency": "now",
                        "needs_clarification": False, "parts": 0, "diversity": False},
            "degraded": False, "engine": "test", "engine_ms": 1}
MS = {"use_cases": {"code": ""}, "reference_index": {b: {"general": v, "code": v} for b, v in
                                                     (("R1", 10), ("R2", 50), ("R3", 80), ("R4", 95))},
      "models": [{"family": MODEL, "ceiling": False, "proxy": False, "index": {"general": 60, "code": 58},
                  "price_1m_blended_usd": 4.0,
                  "reach": [{"lane": "codex", "provider": "openai-codex", "model": MODEL}]}]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tables = os.path.realpath(tempfile.mkdtemp())
        self.home = os.path.realpath(tempfile.mkdtemp())
        self.user = os.path.realpath(tempfile.mkdtemp())           # HOME: the user's own ~/.codex would be here
        self.a, self.b = (os.path.join(self.home, x) for x in ("codex-a", "codex-b"))
        for d in (self.a, self.b):
            os.mkdir(d, 0o700)
        p = mock.patch.dict(os.environ, {"CORTADOS_ROUTER_TABLES": self.tables, "CORTADOS_HOME": self.home,
                                         "HOME": self.user, "CORTADOS_SCARCITY_REFRESH": "off",
                                         "CORTADOS_ROUTING_TABLE": str(ROOT / "tables/routing-table.json")})
        p.start(); self.addCleanup(p.stop)
        for k in ("CORTADOS_PROVIDER_CODEX_HOME", "CODEX_HOME", "OPENAI_API_KEY"):
            os.environ.pop(k, None)
        context = {**core._context_cfg(), "provider_ceiling_tokens": {"codex-cli": 123456}}   # not the lane's ceiling
        for k, v in {"_context_cfg": lambda: context, "model_scores": lambda: MS, "_table": None, "STATE": Path(self.home)}.items():
            p = mock.patch.object(core, k, v)
            p.start(); self.addCleanup(p.stop)

    def write(self, data):
        Path(self.tables, "accounts.json").write_text(data if isinstance(data, str) else json.dumps(data))

    def two(self, **b):
        self.write({"codex": [{"id": "a", "codex_home": self.a}, {"id": "b", "codex_home": self.b, **b}]})

    def row(self, home, scarcity=0.0, ok=True):
        return {"ok": ok, "why": None if ok else "week 100% used", "scarcity": scarcity, "expiring_pct": 0,
                "tightest": {"window": "week", "used_pct": 10 if ok else 100}, "pools": {}, "config_dir": home}

    def health(self, **rows):
        p = mock.patch.object(core, "lane_health", lambda **kw: {k.replace("_", "#"): v for k, v in rows.items()})
        p.start(); self.addCleanup(p.stop)

    def select(self, aware=True, **constraints):
        return execution_routing.select(core, prompt="refactor the auth module", platform="cli", face="provider",
                                        entrypoint="provider", input_fit=FIT, decision=DECISION, log=False,
                                        constraints={"allowed_routes": list(routing.served_routes(core)), **constraints},
                                        credential_resolver=lambda *, requested, target_model: None,
                                        supports_accounts=aware)


class ConfigTests(Base):
    def test_unconfigured_is_the_default_login(self):
        for data in (None, {}, {"codex": []}, {"claude": [{"id": "a", "config_dir": "/x"}]}):
            if data is not None:
                self.write(data)
            self.assertEqual(core.codex_accounts(), [{"lane": "codex", "provider": "codex-cli", "account": None,
                                                      "reserve": False, "config_dir": None}])
            self.assertEqual(sc.codex_lanes(), [("codex", None)])

    def test_two_accounts_first_keeps_the_bare_lane(self):
        self.two(reserve=True)
        self.assertEqual([(r["lane"], r["provider"], r["account"], r["reserve"], r["config_dir"])
                          for r in core.codex_accounts()],
                         [("codex", "codex-cli", "a", False, self.a), ("codex#b", "codex-cli#b", "b", True, self.b)])
        self.assertEqual(sc.codex_lanes(), [("codex", self.a), ("codex#b", self.b)])

    def test_home_is_canonical(self):
        link = os.path.join(self.home, "link")
        os.symlink(self.b, link)
        self.write({"codex": [{"id": "b", "codex_home": link}]})
        self.assertEqual(core.codex_accounts()[0]["config_dir"], self.b)

    def test_bad_configs_refuse_codex_everywhere(self):
        os.mkdir(os.path.join(self.user, ".codex"))
        own = os.path.join(self.home, "own")
        os.symlink(os.path.join(self.user, ".codex"), own)
        A = {"id": "a", "codex_home": self.a}
        for bad in ("{nope", "[]", {"codex": None}, {"codex": {}}, {"codex": ["x"]}, {"codex": [{"id": "a"}]},
                    {"codex": [{"codex_home": self.a}]}, {"codex": [{"id": "a", "config_dir": self.a}]},
                    {"codex": [{"id": "a", "codex_home": "relative/home"}]},
                    {"codex": [{"id": "x@y.z", "codex_home": self.a}]}, {"codex": [{"id": "a#b", "codex_home": self.a}]},
                    {"codex": [{**A, "reserve": "false"}]},
                    {"codex": [A, {"id": "a", "codex_home": self.b}]},           # duplicate id
                    {"codex": [A, {"id": "b", "codex_home": self.a + "/"}]},     # one login counted as two
                    {"codex": [{"id": "a", "codex_home": "~/.codex"}]},          # not a dedicated home
                    {"codex": [{"id": "a", "codex_home": own}]}):                # nor through a symlink
            with self.subTest(bad=bad):
                self.write(bad)
                with self.assertRaises(core.AccountsConfigError):
                    core.codex_accounts()
                self.assertEqual(sc.codex_lanes(), [])
                self.assertEqual([p for p, _ in routing.served_routes(core) if p.startswith("codex-cli")], [])
                self.assertEqual(core._expand_codex_accounts([{"lane": "codex", "provider": "codex-cli", "model": "m"}],
                                                             True), [])
                r = routing.choose_pinned(core, {"messages": [{"role": "user", "content": "x"}]}, MODEL, client="t",
                                          conversation_id="c", claude_bin="python3", codex_bin="python3")
                self.assertIn("accounts.json", r["error"])
                self.assertFalse(r.get("client_error"))

    def test_a_broken_codex_list_leaves_claude_alone(self):
        self.write({"claude": [{"id": "a", "config_dir": "/x/a"}], "codex": None})
        self.assertEqual(core._vendor_accounts("claude", "claude", "claude-cli")[0]["account"], "a")
        self.assertEqual(sc.claude_lanes(), [("claude", "/x/a")])


class SelectionTests(Base):
    def test_scarcity_chooses_the_account(self):
        self.two()
        for sa, sb, want in ((0.9, 0.0, ("codex-cli#b", "b", self.b)), (0.0, 0.9, ("codex-cli", "a", self.a))):
            with self.subTest(want=want):
                with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(self.a, sa),
                                                                         "codex#b": self.row(self.b, sb)}):
                    r = self.select()
                self.assertEqual((r["provider"], r["account"], r["config_dir"]), want)
                self.assertEqual(r["context_length"], 123456)

    def test_spent_account_hands_over_and_all_spent_refuses(self):
        self.two()
        with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(self.a, 1.0, ok=False),
                                                                 "codex#b": self.row(self.b)}):
            self.assertEqual(self.select()["account"], "b")
        self.health(codex=self.row(self.a, 1.0, ok=False), codex_b=self.row(self.b, 1.0, ok=False))
        self.assertIn("error", self.select())

    def test_reserve_account_spared_until_needed(self):
        self.two(reserve=True)
        with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(self.a, 0.6),
                                                                 "codex#b": self.row(self.b)}):
            self.assertEqual(self.select()["account"], "a")
        self.health(codex=self.row(self.a, 1.0, ok=False), codex_b=self.row(self.b))
        self.assertEqual(self.select()["account"], "b")

    def test_an_unsampled_or_other_login_account_is_not_chosen(self):
        self.two()
        with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(None), "codex#b": self.row(self.b)}):
            self.assertEqual(self.select()["account"], "b")          # codex's reading is the old default login's
        with mock.patch.object(core, "lane_health", lambda **k: {"codex#b": self.row(self.b)}):
            self.assertEqual(self.select()["account"], "b")          # a never-sampled home has proved no login
        self.health(codex=self.row(self.b), codex_b=self.row(self.a))   # accounts reordered
        self.assertIn("error", self.select())
        self.assertTrue(core._reading_for_other_login({"windows": []}, {"lane": "codex#b", "config_dir": self.b}))

    def test_host_without_account_support_is_offered_no_codex_cli(self):
        self.two()
        self.health(codex=self.row(self.a), codex_b=self.row(self.b))
        self.assertIn("error", self.select(aware=False))

    def test_vision_keeps_the_sibling(self):
        self.two()
        self.health(codex=self.row(self.a, 1.0, ok=False), codex_b=self.row(self.b))
        self.assertEqual(self.select(required_capabilities=["vision"])["account"], "b")

    def test_unconfigured_route_is_unchanged(self):
        self.health(codex=self.row(None))
        r = self.select()
        self.assertEqual((r["provider"], r["account"], r["config_dir"]), ("codex-cli", None, None))

    def pin(self, **kw):
        return routing.choose_pinned(core, {"messages": [{"role": "user", "content": "x"}]}, MODEL, client="t",
                                     conversation_id="c", claude_bin="python3", codex_bin="python3", **kw)

    def test_burst_cooling_and_probe_keep_the_other_account_available(self):
        from cortados_router.provider import cooldown
        import time
        self.two()
        self.health(codex=self.row(self.a), codex_b=self.row(self.b))
        cooldown.reset()
        self.addCleanup(cooldown.reset)
        body = {"model": "cortados", "messages": [{"role": "user", "content": "refactor"}]}
        def choose():
            with mock.patch.object(core, "decide", return_value=DECISION):
                return routing.choose(core, body, client="t", conversation_id="burst", claude_bin="python3",
                                      codex_bin="python3")
        cooldown.note("codex", MODEL, "stall")
        r = choose()
        self.assertNotIn("error", r)
        self.assertEqual(r["account"], "b")
        self.assertNotIn("exclude_relaxed", r)
        cooldown.reset()
        cooldown.note("codex", MODEL, "stall", now=time.monotonic() - cooldown.STALL_BASE_S)
        cooldown.avoid(object())  # account A's probe is already out
        r = choose()
        self.assertNotIn("error", r)
        self.assertEqual(r["account"], "b")
        self.assertNotIn("exclude_relaxed", r)

    def test_burst_cooling_survives_a_broken_claude_accounts_section(self):
        # Review of 589bc8d: an active Codex cool-down read accounts.json's Claude section to name lanes, so a broken
        # `claude` entry raised AccountsConfigError (HTTP 503) for a request only Codex could serve.
        from cortados_router.provider import cooldown
        cases = (("not a list", {"oops": True}),
                 ("account without config_dir", [{"id": "x"}]))
        for name, claude in cases:
            with self.subTest(name):
                self.write({"codex": [{"id": "a", "codex_home": self.a}, {"id": "b", "codex_home": self.b}],
                            "claude": claude})
                with self.assertRaises(core.AccountsConfigError):     # the fixture really is broken for Claude
                    core._vendor_accounts("claude", "claude", "claude-cli")
                self.health(codex=self.row(self.a), codex_b=self.row(self.b))
                cooldown.reset()
                self.addCleanup(cooldown.reset)
                cooldown.note("codex", MODEL, "stall")
                with mock.patch.object(core, "decide", return_value=DECISION):
                    r = routing.choose(core, {"model": "cortados", "messages": [{"role": "user", "content": "refactor"}]},
                                       client="t", conversation_id="burst-broken-claude", claude_bin="python3",
                                       codex_bin="python3")
                self.assertNotIn("error", r)
                self.assertEqual(r["account"], "b")
                self.assertNotIn("exclude_relaxed", r)

    def test_burst_strict_route_exclusion_keeps_same_model_on_other_account(self):
        self.two()
        self.health(codex=self.row(self.a), codex_b=self.row(self.b))
        with mock.patch.object(core, "decide", return_value=DECISION):
            r = routing.choose(core, {"messages": [{"role": "user", "content": "refactor"}]},
                               client="t", conversation_id="move", claude_bin="python3", codex_bin="python3",
                               exclude_route=("codex-cli", MODEL))
        self.assertNotIn("error", r)
        self.assertEqual(r["account"], "b")

    def test_pin_takes_the_account_with_room(self):
        self.two()
        with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(self.a, 1.0, ok=False),
                                                                 "codex#b": self.row(self.b)}):
            r = self.pin()
        self.assertEqual((r["provider"], r["account"], r["config_dir"], r["route"]["chosen"]["lane"]),
                         ("codex-cli#b", "b", self.b, "codex#b"))
        self.assertEqual(r["context_length"], 123456)
        self.assertEqual([m for p, m in routing.pinnable_models(core) if p == "codex-cli"].count(MODEL), 1)
        with mock.patch.object(core, "lane_health", lambda **k: {"codex": self.row(self.a, 0.9),
                                                                 "codex#b": self.row(self.b, 0.0)}):
            self.assertEqual(self.pin()["account"], "b")

    def test_a_missing_home_directory_is_never_routed_to(self):
        self.two()
        os.rmdir(self.b)
        self.health(codex=self.row(self.a, 0.9), codex_b=self.row(self.b))
        check = routing._credentials("python3", "python3")
        check(requested="codex-cli", target_model=MODEL)
        with self.assertRaises(execution_routing.CredentialsUnavailable):
            check(requested="codex-cli#b", target_model=MODEL)
        self.assertEqual(self.pin()["account"], "a")


class FloorTests(Base):
    def test_floor_checks_the_accounts_own_home(self):
        self.two()
        cand = {"lane": "codex#b", "provider": "codex-cli#b", "account": "b", "config_dir": self.b, "codex_home": self.a}
        self.assertEqual(floor.executing_login(cand), self.b)
        self.assertEqual(routing._bind_codex(cand, "/provider/home"), {"codex_login": self.b})
        self.assertIsNone(floor._identity_unproven(cand, {"login": self.b}))
        self.assertTrue(floor._identity_unproven(cand, {"login": self.a}))


class BackendTests(Base):
    TURN = SimpleNamespace(system="", tools=[], safety_check=False)

    def new(self, route, **kw):
        made = []

        def factory(reg, **k):
            made.append(k)
            return SimpleNamespace(id="c" * 32, history=[], close=lambda: None)
        reg = Registry(gateway_url="", token="t", session_factories={"codex-cli": factory}, **kw)
        return reg.new(self.TURN, keep=False, route=route), made

    def test_each_account_runs_on_its_own_home_and_stays_there(self):
        self.two()
        for prov, acct, home in (("codex-cli", "a", self.a), ("codex-cli#b", "b", self.b)):
            s, made = self.new({"provider": prov, "account": acct, "model": "m", "config_dir": home},
                               codex_home="/provider/home")
            self.assertEqual((made[0]["codex_home"], s.codex_login), (home, home))

    def test_account_without_a_home_is_refused(self):
        with self.assertRaises(UnservedProvider):
            self.new({"provider": "codex-cli#b", "account": "b", "model": "m", "config_dir": None})

    def test_unnamed_account_is_refused_when_accounts_are_configured(self):
        self.two()
        route = {"provider": "codex-cli", "account": None, "model": "m", "config_dir": None}
        with self.assertRaises(UnservedProvider):
            self.new(route, codex_home="/provider/home")
        s, _ = self.new({**route, "codex_home": self.b})       # a running conversation's frozen home still rebuilds
        self.assertEqual(s.codex_login, self.b)

    def test_unconfigured_keeps_the_provider_home(self):
        s, _ = self.new({"provider": "codex-cli", "account": None, "model": "m"}, codex_home=self.a)
        self.assertEqual(s.codex_login, self.a)

    def test_route_lane_and_ledger_pool_are_the_accounts(self):
        from cortados_router import unitcost
        self.assertEqual(provider_server._route_lane({"provider": "codex-cli#b"}), "codex#b")
        self.assertEqual(unitcost.pool_of("codex", "m", "codex#b"), "codex#b:all")
        self.assertEqual(core._pool_keys("codex#b", "all"), ("codex#b:all", "codex:all"))

    def test_cli_home_reaches_the_in_process_sampler(self):
        with mock.patch.object(provider_server, "serve"), mock.patch.object(provider_server, "raise_nofile_limit"), \
                mock.patch.dict(os.environ, {"CORTADOS_PROVIDER_TOKEN": "t"}):
            provider_server.main(["--codex-home", self.a])
            self.assertEqual(os.environ["CORTADOS_PROVIDER_CODEX_HOME"], self.a)


class SamplerTests(Base):
    def probe(self, *args, **env):
        seen = {}

        def fake(child, binary, missing, notes, login=None):
            seen.update(env=child, login=login)
            return {"windows": [], "login": login}
        with mock.patch.dict(os.environ, env), mock.patch.object(sc, "STATE", Path(self.home)), \
                mock.patch.object(sc, "_codex_binary", return_value=("/fake/codex", None)), \
                mock.patch.object(sc, "_codex_probe", fake):
            return sc._codex(*args), seen

    def test_account_probe_uses_only_its_own_home(self):
        rec, seen = self.probe(self.b, CODEX_HOME=self.a, OPENAI_API_KEY="x", CORTADOS_PROVIDER_CODEX_HOME=self.a)
        self.assertEqual((seen["env"]["CODEX_HOME"], rec["login"], rec["config_dir"]), (self.b, self.b, self.b))
        self.assertNotIn("OPENAI_API_KEY", seen["env"])

    def test_default_probe_follows_the_providers_dedicated_home(self):
        rec, seen = self.probe(CODEX_HOME=self.a, CORTADOS_PROVIDER_CODEX_HOME=self.b, OPENAI_API_KEY="x")
        self.assertEqual((seen["env"]["CODEX_HOME"], rec["login"], rec["config_dir"]), (self.b, self.b, None))
        self.assertNotIn("OPENAI_API_KEY", seen["env"])
        rec, seen = self.probe(CODEX_HOME=self.a)
        self.assertEqual((seen["env"]["CODEX_HOME"], rec["config_dir"]), (self.a, None))

    def sample(self, only=None):
        calls = []

        def codex(*args):
            calls.append(args)
            return {"windows": [], "login": (args or (None,))[0], "config_dir": (args or (None,))[0]}
        with mock.patch.multiple(sc, STATE=Path(self.home), CACHE=Path(self.home, "scarcity.json"),
                                 HISTORY=Path(self.home, "h.jsonl"), PROBE_DIR=Path(self.home, "probe")), \
                mock.patch.object(sc, "SAMPLERS", {"codex": codex}), mock.patch.object(sc, "_plans", return_value={}), \
                mock.patch.object(sc._reaper, "sweep_stale", return_value=None), \
                mock.patch.object(sc, "_learn_unit_costs"):
            out = sc._sample_locked(force=True, only=only)
        return calls, out["lanes"]

    def test_one_reading_per_account(self):
        self.two()
        calls, lanes = self.sample(only=["codex"])
        self.assertEqual(sorted(calls), [(self.a,), (self.b,)])
        self.assertEqual({k: v["config_dir"] for k, v in lanes.items()}, {"codex": self.a, "codex#b": self.b})

    def test_default_sampler_call_is_unchanged(self):
        self.assertEqual(self.sample(only=["codex"])[0], [()])

    def test_broken_config_samples_no_codex_login(self):
        self.write({"codex": None})
        self.assertEqual(self.sample(only=["codex"])[0], [])

    def test_scheduler_polls_every_account(self):
        self.two()
        lanes = scarcity_poll.Scheduler()._lanes()
        self.assertIn("codex", lanes)
        self.assertIn("codex#b", lanes)
        self.assertEqual(sc.poll_interval_s("codex#b"), sc.poll_interval_s("codex"))


class ViewTests(Base):
    def test_route_options_lists_every_account_and_no_path(self):
        self.two()
        self.health(codex=self.row(self.a), codex_b=self.row(self.b, 1.0, ok=False))
        view = route_options.cloud_section(core, "R0")
        routes = [r for m in view["models"] if MODEL in m["ids"] for r in m["routes"]]
        self.assertEqual([(r["provider"], r["lane"], r["account"], r["state"]) for r in routes],
                         [("codex-cli", "codex", "A", "ok"), ("codex-cli#b", "codex#b", "B", "spent")])
        self.assertNotIn(self.home, json.dumps(view))

    def test_usage_hides_another_logins_reading(self):
        lane = {"windows": [], "config_dir": self.a, "fetched_at": 1.0}
        got = usage._lanes({"lanes": {"codex": lane}}, 2.0, None, {"codex": self.b})
        self.assertEqual(got[0]["error"], "reading_for_other_login")
        got = usage._lanes({"lanes": {"codex": lane}}, 2.0, None, {"codex": self.a})
        self.assertIsNone(got[0]["error"])
        self.assertNotIn(self.home, json.dumps(got))

    def test_v2_excludes_a_reading_of_another_login(self):
        self.two()
        lanes = {"codex": {"config_dir": None}, "codex#b": {"config_dir": self.b}}
        self.assertEqual(core._other_login_lanes({"lanes": lanes}), {"codex"})
        self.write("{nope")
        self.assertEqual(core._other_login_lanes({"lanes": lanes}), {"codex", "codex#b"})


if __name__ == "__main__":
    unittest.main()
