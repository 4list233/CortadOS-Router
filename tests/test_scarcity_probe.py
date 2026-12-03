"""Usage probes: complete screens, one bounded retry, per-lane backoff. Fake CLIs only (the interpreter in a PTY)."""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from cortados_router import scarcity as sc
from cortados_router.scarcity_poll import Scheduler

# A fake TUI: LATE_S in cooked mode (a CLI that paints before it reads input), then raw mode, then one answer per line.
FAKE = r'''
import os, sys, time, tty, select
log = open(sys.argv[1], "ab", 0)
late, banner, pieces, gap = float(sys.argv[2]), sys.argv[3], eval(sys.argv[4]), float(sys.argv[5])
def out(s): os.write(1, s.encode())
out(banner)
time.sleep(late)
if late < 90:
    import termios
    tty.setraw(0, termios.TCSAFLUSH)     # what was typed before the TUI read input is lost, as on a real one
out("\r\n-> composer\r\n")
line = b""
while True:
    d = os.read(0, 1024)
    if not d: break
    log.write(d)
    line += d
    if b"\r" in line:
        line = b""
        for p in pieces:
            out(p); time.sleep(gap)
'''

CURSOR = "Included 12% used\r\nAuto 10% used\r\nAPI 20% used\r\nResets Dec 28\r\nEsc to close"
CLAUDE = "Current week (all models) 40% used Resets Dec 8 at 3pm (America/Toronto)"

FIXTURES = Path(__file__).parent / "fixtures" / "usage-ready"
# The workspace-trust menu as Claude Code 2.1.336 behaves: raw mode, "No, exit" above "Yes", Down moves the selector,
# Enter acts on it (No: the CLI quits). On Yes it shows the composer and, after that, whatever `after` holds.
FAKE_TRUST = r"""
import os, sys, time, tty, termios
log = open(sys.argv[1], "ab", 0)
trust, composer, after, answer = (open(p, "rb").read() for p in sys.argv[2:6])
delay, yes = float(sys.argv[6]), sys.argv[7] == "yes"
tty.setraw(0, termios.TCSAFLUSH)
os.write(1, b"Starting")
time.sleep(delay)
os.write(1, trust)
data, trusted = b"", False
while True:
    d = os.read(0, 1024)
    if not d: break
    log.write(d)
    data += d.replace(b"\x1b[?62;c", b"")
    if not trusted and b"\x1b[B" in data:
        yes, data = True, data.replace(b"\x1b[B", b"", 1)
        os.write(1, b"\x1b[2J\x1b[H\x1b[4GNo,\x1b[8Gexit\r\n\x1b[2G\xe2\x9d\xaf\x1b[4GYes,\x1b[9GI\x1b[11Gtrust\x1b[17Gthis\x1b[22Gfolder\r\n"
                    b"\x1b[2GEnter\x1b[8Gto\x1b[11Gconfirm\r\n")
    if b"\r" in data:
        data = data.split(b"\r", 1)[1]
        if trusted:
            os.write(1, answer)
        elif yes:
            trusted = True
            os.write(1, composer + after)
        else:
            os.write(1, b"Claude Code didn't start because this folder isn't trusted\r\n")
            break
"""


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for key, value in (("STATE", self.tmp), ("CACHE", self.tmp / "scarcity.json"),
                           ("HISTORY", self.tmp / "history.jsonl"), ("PROBE_DIR", self.tmp / "probes"),
                           ("RETRY_DELAY_S", 0.0)):
            p = mock.patch.object(sc, key, value)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(sc, "_cli_env", return_value={"PATH": "/usr/bin:/bin"})
        p.start()
        self.addCleanup(p.stop)


class CaptureTests(Base):
    def real_boot(self, lane, dialog=False):
        screen = (Path(__file__).parent / "fixtures" / "usage-ready" / (lane + ".ansi")).read_bytes().decode("utf-8")
        from tests.test_router_usage_capture import codex_screen
        argv = self.argv(banner=screen, pieces=(CLAUDE if lane == "claude" else codex_screen(99),))
        original = sc.tui_capture
        def capture(args, command, done, env, **kw):
            kw.update(boot_s=2, run_s=2)
            if dialog:
                args = self.argv(banner=screen + "\r\nEnter to confirm\r\n", pieces=())
            return original(argv if not dialog else args, command, done, dict(os.environ), **kw)
        with mock.patch.object(sc, "tui_capture", side_effect=capture):
            if lane == "claude":
                return sc._claude()
            return sc._codex_probe({}, "/fake/codex", None, [])

    def test_real_trust_dialog_is_not_a_composer(self):
        screen = (Path(__file__).parent / "fixtures" / "usage-ready" / "claude-trust.ansi").read_bytes().decode()
        with self.assertRaises(sc.ProbeRefused):
            sc.tui_capture(self.argv(banner=screen), "/usage", "done", dict(os.environ),
                           boot_s=2, ready=sc._CLAUDE_READY, dialog=sc._INPUT_DIALOG,
                           wait_input=True, answer_trust=False, retype=False)
        self.assertEqual(self.keys(), b"")

    def test_real_claude_composer_can_receive_usage(self):
        self.assertTrue(self.real_boot("claude")["windows"])
        self.assertEqual(self.keys(), b"/usage\r")

    def test_real_codex_composer_can_receive_status(self):
        self.assertTrue(self.real_boot("codex")["windows"])
        self.assertEqual(self.keys(), b"/status\r")

    def test_real_composer_followed_by_dialog_gets_no_command(self):
        for lane in ("claude", "codex"):
            with self.subTest(lane=lane), self.assertRaises(sc.ProbeNotReady):
                self.real_boot(lane, dialog=True)
            self.assertEqual(self.keys(), b"")

    def trust_probe(self, selected="no", after=b"", delay=0.0, **kw):
        """Drive the real trust screen; "yes" is the same screen with the selector moved to its other option."""
        trust = (FIXTURES / "claude-trust.ansi").read_bytes()
        if selected == "yes":
            moved = trust.replace("❯\x1b[4GNo,".encode(), b"\x1b[4GNo,").replace(b"\x1b[4GYes,", "❯\x1b[4GYes,".encode())
            self.assertNotEqual(moved, trust)
            trust = moved
        self.log = self.tmp / "keys"
        self.log.write_bytes(b"")
        script = self.tmp / "fake_trust.py"
        script.write_text(FAKE_TRUST)
        paths = []
        for name, data in (("trust", trust), ("composer", (FIXTURES / "claude.ansi").read_bytes()),
                           ("after", after), ("answer", CLAUDE.encode())):
            (self.tmp / name).write_bytes(data)
            paths.append(str(self.tmp / name))
        return sc.tui_capture([sys.executable, "-u", str(script), str(self.log), *paths, str(delay), selected],
                              "/usage", "% used", dict(os.environ), ready=sc._CLAUDE_READY, dialog=sc._INPUT_DIALOG,
                              wait_input=True, retype=False, **{"boot_s": 4, "run_s": 4, **kw})

    def test_trust_prompt_on_no_gets_down_then_enter(self):
        self.assertIn("40% used", self.trust_probe("no"))
        self.assertEqual(self.keys(), b"\x1b[B\r/usage\r")

    def test_trust_prompt_on_yes_gets_enter_only(self):
        self.assertIn("40% used", self.trust_probe("yes"))
        self.assertEqual(self.keys(), b"\r/usage\r")

    def test_trust_prompt_painted_after_the_boot_read_is_answered_the_same_way(self):
        for selected, answer in (("no", b"\x1b[B\r"), ("yes", b"\r")):
            with self.subTest(selected=selected):
                self.assertIn("40% used", self.trust_probe(selected, delay=6.0))
                self.assertEqual(self.keys(), answer + b"/usage\r")

    def test_other_dialog_after_the_trusted_composer_gets_no_command(self):
        for selected, answer in (("no", b"\x1b[B\r"), ("yes", b"\r")):
            with self.subTest(selected=selected):
                with self.assertRaises(sc.ProbeNotReady):
                    self.trust_probe(selected, after=b"\r\nEnter to confirm\r\n")
                self.assertEqual(self.keys(), answer)

    def argv(self, pieces=("ok done",), late=0.0, banner="Fake", gap=0.0):
        script = self.tmp / "fake.py"
        script.write_text(FAKE)
        self.log = self.tmp / "keys"
        return [sys.executable, "-u", str(script), str(self.log), str(late), banner, repr(list(pieces)), str(gap)]

    def capture(self, argv, done="done", **kw):
        kw.setdefault("boot_s", 6)
        kw.setdefault("run_s", 6)
        return sc.tui_capture(argv, "/usage", done, dict(os.environ), ready="Fake", wait_input=True, retype=False, **kw)

    def keys(self):
        return self.log.read_bytes().replace(b"\x1b[?62;c", b"") if self.log.exists() else b""

    def test_nothing_is_typed_before_the_tui_reads_input(self):
        text = self.capture(self.argv(late=4.0))
        self.assertIn("ok done", text)
        self.assertEqual(self.keys(), b"/usage\r")

    def test_a_tui_that_never_reads_input_gets_no_keystroke_and_is_retryable(self):
        with self.assertRaises(sc.ProbeNotReady) as cm:
            self.capture(self.argv(late=99), boot_s=3)
        self.assertEqual(self.keys(), b"")
        self.assertTrue(sc._retryable(cm.exception))

    def test_continuously_painting_raw_startup_gets_no_keystrokes(self):
        argv = self.argv()
        Path(argv[2]).write_text(r'''
import os, sys, time, tty, select
tty.setraw(0)
with open(sys.argv[1], "ab", 0) as log:
    while True:
        os.write(1, b"Fake starting...\\r\\n")
        if select.select([0], [], [], 0.1)[0]:
            log.write(os.read(0, 1024))
''')
        with self.assertRaises(sc.ProbeNotReady):
            self.capture(argv, boot_s=2)
        self.assertEqual(self.keys(), b"")

    def test_raw_and_quiet_without_ready_marker_gets_no_keystrokes(self):
        with self.assertRaises(sc.ProbeNotReady):
            self.capture(self.argv(banner="Starting"), boot_s=2)
        self.assertEqual(self.keys(), b"")

    def test_a_key_dialog_is_not_typed_into(self):
        with self.assertRaises(sc.ProbeNotReady):
            self.capture(self.argv(banner="Fake\r\nEnter to select, or press the key shown"), boot_s=3,
                         dialog="press the key shown")
        self.assertEqual(self.keys(), b"")

    def test_the_command_is_never_typed_twice(self):
        self.capture(self.argv(pieces=("partial",)), run_s=2)
        self.assertEqual(self.keys(), b"/usage\r")

    def test_the_read_goes_on_until_the_screen_is_stable(self):
        # `done` is on screen at once, the last piece only 3 s later, always painting in between
        pieces = ["done"] + ["."] * 10 + ["LAST"]
        self.assertIn("LAST", self.capture(self.argv(pieces=pieces, gap=0.3), run_s=10))

    def test_the_deadline_caps_the_whole_capture(self):
        started = time.monotonic()
        self.capture(self.argv(pieces=("partial",)), run_s=60, deadline=time.monotonic() + 5)
        self.assertLess(time.monotonic() - started, 20)


class RetryTests(Base):
    def cursor(self, screens):
        with mock.patch.object(sc, "tui_capture", side_effect=list(screens)) as cap:
            return sc._cursor(), cap

    def test_a_partial_screen_is_retried_once(self):
        rec, cap = self.cursor(["Loading usage data...", CURSOR])
        self.assertEqual((cap.call_count, rec["attempts"]), (2, 2))
        self.assertEqual(len(rec["windows"]), 3)

    def test_a_complete_screen_is_not_retried(self):
        rec, cap = self.cursor([CURSOR])
        self.assertEqual((cap.call_count, rec["attempts"]), (1, 1))

    def test_never_more_than_one_retry(self):
        with mock.patch.object(sc, "tui_capture", return_value="Loading") as cap:
            with self.assertRaisesRegex(RuntimeError, "no '% used' lines"):
                sc._cursor()
        self.assertEqual(cap.call_count, 2)

    def test_a_screen_without_the_routing_pool_is_partial(self):
        rec, cap = self.cursor(["Included 12% used", CURSOR])
        self.assertEqual(cap.call_count, 2)

    def test_cursor_requires_marker_all_pools_and_valid_reset(self):
        partials = [
            "Included 12% used\nAuto 10% used",
            CURSOR.replace("Esc to close", ""),
            CURSOR.replace("Included 12% used", ""),
            CURSOR.replace("Auto 10% used", ""),
            CURSOR.replace("API 20% used", ""),
            CURSOR.replace("Resets Dec 28", ""),
            CURSOR.replace("Resets Dec 28", "Resets Feb 31"),
            CURSOR.replace("API 20% used", "API 120% used"),
        ]
        for partial in partials:
            with self.subTest(screen=partial):
                rec, cap = self.cursor([partial, CURSOR])
                self.assertEqual((cap.call_count, rec["attempts"]), (2, 2))
                self.assertTrue(all(w["reset_epoch"] for w in rec["windows"]))

    def test_cursor_partial_failure_keeps_previous_reading(self):
        previous = {"fetched_at": time.time(), "windows": sc.parse_cursor_usage(CURSOR),
                    "error": "previous failure", "failures": 1}
        sc.CACHE.write_text(json.dumps({"lanes": {"cursor": previous}}))
        with mock.patch.object(sc, "tui_capture", return_value="Included 12% used\nAuto 10% used") as cap, \
             mock.patch.object(sc, "SAMPLERS", {"cursor": sc._cursor}), \
             mock.patch.object(sc, "_plans", return_value={}), \
             mock.patch.object(sc, "_learn_unit_costs"), \
             mock.patch.object(sc._reaper, "sweep_stale", return_value={}):
            lane = sc.sample(force=True, only=["cursor"], serial=True)["lanes"]["cursor"]
        self.assertEqual(cap.call_count, 2)
        self.assertEqual(lane["windows"], previous["windows"])
        self.assertEqual(lane["fetched_at"], previous["fetched_at"])
        self.assertEqual(lane["error_kind"], "partial-reading")
        self.assertEqual(lane["failures"], 2)

    def test_no_retry_when_the_total_time_is_spent(self):
        with mock.patch.object(sc, "PROBE_TIMEOUT_S", {**sc.PROBE_TIMEOUT_S, "cursor": 1}), \
             mock.patch.object(sc, "tui_capture", return_value="Loading") as cap:
            with self.assertRaises(RuntimeError):
                sc._cursor()
        self.assertEqual(cap.call_count, 1)

    def test_rate_limit_text_is_not_retried(self):
        for text in ("Usage endpoint is rate limited. Try again later", "Error: HTTP 429", "rate limited until 3:14am"):
            with self.subTest(text), mock.patch.object(sc, "tui_capture", return_value=text) as cap, \
                 mock.patch.object(sc, "claude_login_identity", return_value=None):
                with self.assertRaises(sc.ProbeRateLimited) as cm:
                    sc._claude()
                self.assertEqual(cap.call_count, 1)
                self.assertEqual(sc._failed_record("claude", {}, cm.exception)["error_kind"], "rate-limited")

    def test_claude_last_known_bars_are_not_a_fresh_reading(self):
        with mock.patch.object(sc, "tui_capture", return_value="Showing last-known usage (12m ago) " + CLAUDE) as cap, \
             mock.patch.object(sc, "claude_login_identity", return_value=None):
            with self.assertRaises(sc.ProbeRateLimited):
                sc._claude()
        self.assertEqual(cap.call_count, 1)

    def test_claude_partial_screen_is_retried(self):
        with mock.patch.object(sc, "tui_capture", side_effect=["Current session 5% used", CLAUDE]) as cap, \
             mock.patch.object(sc, "claude_login_identity", return_value=None):
            self.assertEqual(sc._claude()["attempts"], 2)
        self.assertEqual([c.kwargs["nudge"] is None for c in cap.call_args_list], [False, True])
        self.assertEqual(cap.call_args_list[0].kwargs["nudge"][3], 1)

    def codex(self, screens):
        with mock.patch.object(sc, "tui_capture", side_effect=list(screens)) as cap:
            return sc._codex_probe({}, "/bin/codex", None, []), cap

    def good_codex(self):
        when = time.strftime("%-I:%M %p on %-d %b", time.localtime(time.time() + 2 * 86400))
        return f">_ OpenAI Codex (v0.166.0)\n Weekly limit: [###]\n63%\nleft (resets {when})\n"

    def test_codex_half_painted_limit_line_is_retried(self):
        rec, cap = self.codex([">_ OpenAI Codex (v0.166.0)\n Weekly limit:\n", self.good_codex()])
        self.assertEqual((cap.call_count, rec["attempts"]), (2, 2))
        self.assertEqual(rec["windows"][0]["used_pct"], 37)

    def test_codex_parse_failure_twice_fails(self):
        bad = ">_ OpenAI Codex (v0.166.0)\n Weekly limit:\n"
        with mock.patch.object(sc, "tui_capture", return_value=bad) as cap:
            with self.assertRaisesRegex(ValueError, "unreadable limit line"):
                sc._codex_probe({}, "/bin/codex", None, [])
        self.assertEqual(cap.call_count, 2)

    def test_codex_unsupported_version_is_not_retried(self):
        with mock.patch.object(sc, "tui_capture", return_value=self.good_codex().replace("0.166.0", "99.0.0")) as cap:
            with self.assertRaises(ValueError):
                sc._codex_probe({}, "/bin/codex", None, [])
        self.assertEqual(cap.call_count, 1)

    def test_codex_boilerplate_about_rate_limits_is_not_a_rate_limit(self):
        self.assertFalse(sc.rate_limited("information on rate limits and credits"))


class BackoffTests(Base):
    def test_backoff_starts_at_the_interval_and_is_capped_at_twice_it(self):
        base = sc.poll_interval_s("codex")
        got = [sc.next_poll_s("codex", {"error": "x", "failures": n}) for n in (1, 2, 3, 9, 10 ** 6)]
        self.assertEqual(got, [base, 2 * base, 2 * base, 2 * base, 2 * base])
        self.assertEqual(sc.next_poll_s("codex", {"error": None}), base)
        self.assertEqual(sc.next_poll_s("codex", None), base)

    def test_odd_failure_counts_never_go_below_the_interval(self):
        for bad in (None, "x", -3, 0, True, float("nan"), 2.7):
            self.assertGreaterEqual(sc.next_poll_s("claude#b", {"error": "x", "failures": bad}),
                                    sc.poll_interval_s("claude#b"))

    def test_consecutive_failures_count_and_a_success_clears_them(self):
        answers = [RuntimeError("a"), RuntimeError("b"), {"windows": []}, RuntimeError("c")]

        def probe():
            a = answers.pop(0)
            if isinstance(a, Exception):
                raise a
            return a
        seen = []
        with mock.patch.object(sc, "SAMPLERS", {"codex": probe}), mock.patch.object(sc, "_plans", return_value={}), \
             mock.patch.object(sc, "MIN_INTERVAL", {"codex": 0}), \
             mock.patch.object(sc, "_learn_unit_costs"), mock.patch.object(sc._reaper, "sweep_stale", return_value={}):
            for _ in range(4):
                out = sc.sample(force=True, only=["codex"], serial=True)
                seen.append(out["lanes"]["codex"].get("failures", 0))
        self.assertEqual(seen, [1, 2, 0, 1])

    def test_scheduler_and_sample_agree_on_the_backoff(self):
        base = sc.poll_interval_s("codex")
        probe = mock.Mock(return_value={"windows": []})
        lane = {"tried_at": time.time() - base - 5, "error": "x", "failures": 2}
        cache = {"fetched_at": time.time(), "learned_at": time.time(), "lanes": {"codex": lane}}
        sc.CACHE.write_text(json.dumps(cache))
        s = Scheduler(sample=mock.Mock(), clock=time.time, lanes=["codex"])
        with mock.patch.object(sc, "SAMPLERS", {"codex": probe}), mock.patch.object(sc, "_plans", return_value={}), \
             mock.patch.object(sc._reaper, "sweep_stale", return_value={}):
            self.assertEqual(s._due(cache, time.time()), [])
            sc.sample(only=["codex"], serial=True)
            probe.assert_not_called()
            lane["tried_at"] -= base
            sc.CACHE.write_text(json.dumps(cache))
            self.assertEqual(s._due(cache, time.time()), ["codex"])
            sc.sample(only=["codex"], serial=True)
            probe.assert_called_once()

    def test_owner_polling_cadences(self):
        expected = {"claude": 1200, "codex": 1200, "cursor": 2100,
                    "antigravity": 2100, "anthropic-api": 300}
        budgets = json.loads((Path(__file__).resolve().parents[1] / "tables/budgets.json").read_text())["lanes"]
        self.assertEqual({k: budgets[k]["poll_interval_s"] for k in expected}, expected)
        self.assertEqual({k: sc.POLL_DEFAULTS[k] for k in expected}, expected)
        self.assertEqual({k: sc.poll_interval_s(k) for k in expected}, expected)
        self.assertEqual(sc.poll_interval_s("claude#b"), 1200)


if __name__ == "__main__":
    unittest.main()
