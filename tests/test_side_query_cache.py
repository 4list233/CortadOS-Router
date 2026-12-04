"""The auto-mode classifier's calls on a Claude subscription reuse the prompt cache (docs/SIDE-QUERY-CACHE.md).

A prompt cache hit needs the same system prompt and the same content blocks up to a cache marker an earlier call
wrote, at most LOOKBACK blocks before a marker of this call. These tests read what each headless CLI was really given
(argv, stdin) from a recording fake; no vendor CLI is opened."""
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from cortados_router.provider import anthropic_wire, bridge, quota_move, run_procs
from cortados_router.provider.server import ProviderServer, Registry, RUN_ID_HEADER

TOKEN = "t-side-query"
LOOKBACK = 20                           # blocks the Messages API looks back from a marker for an earlier cache entry
MARK = {"type": "ephemeral"}
SHAPES = json.loads(Path(__file__).with_name("fixtures").joinpath("auto-mode-check-shape.json").read_text())
OK = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "<block>no"}], "usage": {}}},
      {"type": "result", "is_error": False, "result": "done"}]


def api_error(status, error="unknown", text="API Error", **result):
    """What Claude Code 2.1.336 prints for an API error (seen with a local stub answering 400 and 429)."""
    return [{"type": "assistant", "error": error, "api_error_status": status,
             "message": {"stop_reason": "stop_sequence", "content": [{"type": "text", "text": text}]}},
            {"type": "result", "is_error": True, "api_error_status": status, "result": text, **result}]


FAKE = r'''
import json, sys
log, args = sys.argv[1], sys.argv[2:]
for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    with open(log, "a") as f:
        f.write(json.dumps({"argv": args, "content": content}) + "\n")
    kind = "marked" if "cache_control" in json.dumps(content) else "plain"
    for ev in json.load(open(log + ".replies"))[kind]:
        if ev["type"] == "exit":
            sys.exit(1)
        print(json.dumps(ev), flush=True)
'''


def text(t, marked=False):
    return {"type": "text", "text": t, **({"cache_control": {"type": "ephemeral", "ttl": "1h"}} if marked else {})}


def classifier(actions, claude_md=True):
    """Claude Code 2.1.336's classifier request: CLAUDE.md, then the transcript, marked on its last two entries."""
    n = len(actions)
    head = [{"role": "user", "content": [text("The user's CLAUDE.md: be careful", True)]}] if claude_md else []
    return {"model": "cortados", "system": [text("You are a security monitor.", True)], "messages": head + [
        {"role": "user", "content": [text("<transcript>\n")] +
         [text(f"{a}\n", i >= n - 2) for i, a in enumerate(actions)] +
         [text("</transcript>\n"), text("Err on the side of blocking.")]}]}


def recorded(shape):
    """A request of a recorded shape. A block's text depends only on its position, so it repeats in the next call, as
    the recording showed for every block before `</transcript>`."""
    n = iter(range(26))

    def block(b):
        i = next(n)
        return {"type": b["type"], "text": b.get("tag", chr(97 + i)).ljust(b["len"], "\n" if "tag" in b else chr(97 + i)),
                **({"cache_control": b["cache_control"]} if "cache_control" in b else {})}
    return {"model": "cortados", "system": [block(b) for b in shape["system"]],
            "messages": [{"role": m["role"], "content": [block(b) for b in m["content"]]} for m in shape["messages"]]}


class SideQueryCacheTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.log = Path(tmp.name, "calls.jsonl")
        fake = Path(tmp.name, "fake.py")
        fake.write_text(FAKE)
        self.reg = Registry(gateway_url="", token=TOKEN, claude_bin=[sys.executable, str(fake), str(self.log)])
        httpd = ProviderServer(("127.0.0.1", 0), self.reg)
        self.url = self.reg.gateway_url = f"http://127.0.0.1:{httpd.server_port}"
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        memory = mock.patch.object(bridge, "_marker_refused", {})
        memory.start()
        self.addCleanup(memory.stop)
        self.replies()

    def replies(self, marked=OK, plain=OK):
        """What the fake CLI prints for a prompt with a cache marker, and for one without."""
        Path(str(self.log) + ".replies").write_text(json.dumps({"marked": marked, "plain": plain}))

    def calls(self):
        """Every prompt the CLIs got since the last look, as (has a marker, its text)."""
        rows = [json.loads(line)["content"] for line in self.log.read_text().splitlines()]
        self.log.write_text("")
        return [(any("cache_control" in b for b in c), "".join(b["text"] for b in c)) for c in rows]

    def call(self, body, headers=None):
        req = urllib.request.Request(self.url + "/v1/messages", data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}",
                                              **(headers or {})})
        with urllib.request.urlopen(req, timeout=30) as r:
            reply = json.loads(r.read())
        return reply, json.loads(self.log.read_text().splitlines()[-1])

    @staticmethod
    def system(call):
        return call["argv"][call["argv"].index("--system-prompt") + 1]

    @staticmethod
    def marks(call):
        return [i for i, b in enumerate(call["content"]) if "cache_control" in b]

    def test_the_next_call_finds_the_cache_entry_the_last_one_wrote(self):
        for claude_md in (True, False):
            with self.subTest(claude_md=claude_md):
                _, one = self.call(classifier(["user: go", "Bash ls"], claude_md))
                _, two = self.call(classifier(["user: go", "Bash ls", "assistant: ok", "Bash pwd"], claude_md))
                self.assertEqual(self.system(one), self.system(two))
                [m1], [m2] = self.marks(one), self.marks(two)
                self.assertEqual(one["content"][m1]["cache_control"], MARK)
                self.assertIn("Bash ls", one["content"][m1]["text"])            # the action under review: the next
                self.assertIn("Bash pwd", two["content"][m2]["text"])           # call's history
                prefix = [b["text"] for b in one["content"][:m1 + 1]]
                self.assertEqual(prefix, [b["text"] for b in two["content"][:m1 + 1]])
                self.assertTrue(0 < m2 - m1 <= LOOKBACK)
                self.assertLess(m2, len(two["content"]) - 1)                    # the CLI marks the last block itself
                # The marker's 5-minute TTL must equal the CLI's own markers' (a longer one after it is a 400).
                settings = json.loads(one["argv"][one["argv"].index("--settings") + 1])
                self.assertEqual(settings, {"disableAllHooks": True, "promptCacheTtl": "5m"})

    def test_the_judge_is_shown_exactly_what_it_was_shown_before(self):
        """A regression guard: it also passes on the code before the marker."""
        for claude_md in (True, False):
            body = classifier(["user: go", "Bash ls", "Bash rm -r build"], claude_md)
            _, call = self.call(body)
            before = anthropic_wire.one_shot_content(body["messages"])
            self.assertEqual("".join(b["text"] for b in call["content"]), "".join(b["text"] for b in before))

    def test_other_requests_carry_no_marker(self):
        plain = {"model": "cortados", "messages": [{"role": "user", "content": [text("title this", True), text("x")]}]}
        _, call = self.call(plain)
        self.assertEqual(self.marks(call), [])
        unmarked = classifier(["Bash ls"])
        unmarked["messages"] = json.loads(json.dumps(unmarked["messages"]).replace('"cache_control"', '"x_unused"'))
        _, call = self.call(unmarked)
        self.assertEqual(self.marks(call), [])

    def test_the_marker_lands_on_the_shape_claude_code_really_sends(self):
        for name in ("with_claude_md", "without_claude_md"):
            with self.subTest(name):
                last = None
                for shape in SHAPES[name]:
                    body = recorded(shape)
                    flat = [b for m in shape["messages"] for b in m["content"]]
                    action = next(i for i, b in enumerate(flat) if b.get("tag") == "</transcript>") - 1
                    _, call = self.call(body)
                    self.assertIn("cache_control", flat[action])                # the client marks it as well
                    self.assertEqual(self.marks(call), [action])
                    texts = [b["text"] for b in call["content"]]
                    self.assertEqual("".join(texts), "".join(
                        b["text"] for b in anthropic_wire.one_shot_content(body["messages"])))
                    if last:                                                    # all the last call cached is reused
                        self.assertEqual(last, (self.system(call), texts[:len(last[1])]))
                    last = self.system(call), texts[:action + 1]

    def test_an_error_on_a_marked_turn_is_retried_once_without_the_marker(self):
        for error in (api_error(400, text="too many cache breakpoints"), api_error(500), [],
                      [{"type": "result", "is_error": True, "subtype": "error_during_execution"}]):
            with self.subTest(error=error), mock.patch.object(bridge, "_marker_refused", {}), \
                    mock.patch.object(quota_move, "move") as quota_fallback:
                self.replies(marked=error or [{"type": "exit"}])
                with self.assertLogs(bridge.logger, "WARNING") as logs:
                    reply, _ = self.call(classifier(["Bash ls"]))
                self.assertEqual(reply["content"][0]["text"], "<block>no")
                quota_fallback.assert_not_called()                              # an ordinary error is no quota
                self.assertIn("cache marker", "".join(logs.output))
                (marked, text1), (plain, text2) = self.calls()
                self.assertEqual((marked, plain, text1), (True, False, text2))
                self.call(classifier(["Bash ls"]))                              # remembered: no second failure
                self.assertEqual([m for m, _ in self.calls()], [False])

    def test_a_failed_retry_is_an_error_never_a_verdict(self):
        self.replies(marked=api_error(400), plain=api_error(500))
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self.call(classifier(["Bash ls"]))
        self.assertEqual(caught.exception.code, 502)
        self.assertEqual([m for m, _ in self.calls()], [True, False])
        self.replies()                                                          # the marker was not the cause
        self.call(classifier(["Bash ls"]))
        self.assertEqual([m for m, _ in self.calls()], [True])

    def test_limits_and_refusals_are_not_retried(self):
        for error in (api_error(429, "rate_limit"), api_error(400, "billing_error"), api_error(429),
                      api_error(400, api_error="safety_monitor_blocked")):
            with self.subTest(error=error):
                self.replies(marked=error)
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.call(classifier(["Bash ls"]))
                self.assertEqual((caught.exception.code, [m for m, _ in self.calls()]), (502, [True]))
        self.replies(marked=[{"type": "system", "subtype": bridge.REFUSAL_EVENT}] + api_error(400))
        reply, _ = self.call(classifier(["Bash ls"]))
        self.assertEqual((reply["stop_reason"], [m for m, _ in self.calls()]), ("refusal", [True]))

    def test_a_refused_marker_is_remembered_per_account_and_for_a_while(self):
        with mock.patch.object(bridge.time, "monotonic", return_value=1000.0) as now:
            with self.assertLogs(bridge.logger, "WARNING"):
                bridge.pause_marker("/accounts/b")
            self.assertEqual([bridge.marker_allowed(a) for a in ("/accounts/b", "/accounts/a", None)], [False, True, True])
            now.return_value += bridge.MARKER_PAUSE_S
            self.assertTrue(bridge.marker_allowed("/accounts/b"))

    def test_text_added_to_the_turn_is_sent_with_the_marked_prompt_and_its_retry(self):
        new = self.reg._new

        def with_note(*args, **kw):
            session = new(*args, **kw)
            session.tools_note = "one more thing"
            return session
        self.replies(marked=api_error(400))
        with mock.patch.object(self.reg, "_new", with_note):
            self.call(classifier(["Bash ls"]))
        (marked, text1), (plain, text2) = self.calls()
        self.assertEqual((marked, plain, text1), (True, False, text2))
        self.assertTrue(text1.endswith("one more thing"))

    # The marker retry and the quota fallback (quota_move) act on the same failed run_turn. They share ONE
    # classification: bridge.QUOTA_ERRORS (the used-up quotas) inside LIMIT_ERRORS, LIMIT_STATUSES, POLICY_ERRORS, and
    # quota_move.exhausted for a quota the CLI reports only in words. The fake quota fallback below records what it was
    # given and declines (None), as the real one does without a manual-reset credit.

    # The two lists as the two branches wrote them (integrate-20261203-batch-b's quota_refused strings; fix-side-query-
    # cache's LIMIT_ERRORS / LIMIT_STATUSES / POLICY_ERRORS), named here so that dropping one from bridge's shared
    # classification fails this test rather than narrowing it.
    QUOTA_STRINGS = ("rate_limit", "rate_limit_error", "usage_limit")
    LIMIT_STRINGS, LIMIT_HTTP = ("rate_limit", "billing_error"), (402, 429)
    POLICY_STRINGS = ("safety_monitor_blocked", "dlp_request_denied")

    def test_every_error_either_list_names_is_never_retried_with_the_marker(self):
        self.assertLessEqual(set(self.QUOTA_STRINGS), set(bridge.QUOTA_ERRORS))
        self.assertLessEqual(set(self.QUOTA_STRINGS) | set(self.LIMIT_STRINGS), set(bridge.LIMIT_ERRORS))
        self.assertLessEqual(set(self.LIMIT_HTTP), set(bridge.LIMIT_STATUSES))
        self.assertLessEqual(set(self.POLICY_STRINGS), set(bridge.POLICY_ERRORS))
        cases = [(api_error(400, e), True, False) for e in self.QUOTA_STRINGS]
        cases += [(api_error(400, e), e in self.QUOTA_STRINGS, False) for e in self.LIMIT_STRINGS]
        cases += [(api_error(s), False, False) for s in self.LIMIT_HTTP]
        cases += [(api_error(400, api_error=p), False, False) for p in self.POLICY_STRINGS]
        cases += [([{"type": "assistant", "error": e, "message": {"content": []}}, {"type": "exit"}], False, False)
                  for e in self.QUOTA_STRINGS]                                  # the CLI dies after a quota frame
        cases += [(api_error(400, text="You've hit your usage limit"), True, True)]   # a quota in words only
        for error, quota, in_words in cases:
            with self.subTest(error=error):
                seen = []

                def move(reg, old, turn, body, wire, exc, **kw):
                    seen.append(exc)
                    return None
                self.replies(marked=error)
                with mock.patch.object(quota_move, "move", move):
                    with self.assertRaises(urllib.error.HTTPError) as caught:
                        self.call(classifier(["Bash ls"]))
                self.assertEqual((caught.exception.code, [m for m, _ in self.calls()]), (502, [True]))
                self.assertEqual([quota_move.exhausted(e) for e in seen], [quota])   # the fallback saw it, once
                self.assertEqual(isinstance(seen[0], bridge.TurnError), in_words)   # structured: never a TurnError

    def test_a_used_up_quota_on_the_retry_reaches_the_quota_fallback_and_nothing_runs_a_third_time(self):
        seen = []

        def move(reg, old, turn, body, wire, exc, **kw):
            seen.append((old, exc, kw["one_shot"]))
            return None
        self.replies(marked=api_error(400), plain=api_error(429, "usage_limit"))
        with mock.patch.object(quota_move, "move", move):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.call(classifier(["Bash ls"]))
        self.assertEqual((caught.exception.code, [m for m, _ in self.calls()]), (502, [True, False]))
        [(old, exc, one_shot)] = seen
        self.assertTrue(quota_move.exhausted(exc) and one_shot and old._closed)
        self.replies()                                                          # the marker was not blamed
        self.call(classifier(["Bash ls"]))
        self.assertEqual([m for m, _ in self.calls()], [True])

    def test_the_retry_is_an_admitted_tracked_one_shot_of_the_failed_sessions_run(self):
        """run_unmarked runs under Registry.moving, as a quota move's one-shot replacement does: the fresh CLI belongs to
        the failed session's run (run_procs) and to a transient admission record of its own, released when it ends."""
        new, seen = self.reg._new, []

        def watched(*args, **kw):
            s = new(*args, **kw)
            seen.append((run_procs.current(self.reg), run_procs.held_backend(), s))
            return s
        self.replies(marked=api_error(400))
        with mock.patch.object(self.reg, "_new", watched), mock.patch.object(self.reg, "moving", wraps=self.reg.moving) as mv:
            reply, _ = self.call(classifier(["Bash ls"]), headers={RUN_ID_HEADER: "run-side-query-cache"})
        self.assertEqual(reply["content"][0]["text"], "<block>no")
        (run1, b1, first), (run2, b2, retry) = seen
        mv.assert_called_once_with(first, one_shot=True)
        self.assertEqual((run1, run2, first.run_id, retry.run_id), ("run-side-query-cache",) * 4)
        self.assertIsNot(b1, b2)
        self.assertIs(retry.admitted, b2)
        self.assertIn(retry.proc, b2.procs)                                     # counted and watched under its record
        self.assertFalse(b2.held)                                               # given back when the retry ended
        self.assertTrue(first._closed and retry._closed)                        # both CLIs closed


if __name__ == "__main__":
    unittest.main()
