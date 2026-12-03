"""The auto-mode classifier's calls on a Claude subscription reuse the prompt cache (docs/SIDE-QUERY-CACHE.md).

A prompt cache hit needs the same system prompt and the same content blocks up to a cache marker an earlier call
wrote, at most LOOKBACK blocks before a marker of this call. These tests read what each headless CLI was really given
(argv, stdin) from a recording fake; no vendor CLI is opened."""
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from cortados_router.provider import anthropic_wire, bridge
from cortados_router.provider.server import ProviderServer, Registry

TOKEN = "t-side-query"
LOOKBACK = 20                           # blocks the Messages API looks back from a marker for an earlier cache entry
MARK = {"type": "ephemeral"}
FAKE = r'''
import json, os, sys
log, args = sys.argv[1], sys.argv[2:]
for line in sys.stdin:
    content = json.loads(line)["message"]["content"]
    with open(log, "a") as f:
        f.write(json.dumps({"argv": args, "content": content}) + "\n")
    if os.path.exists(log + ".refuse") and "cache_control" in json.dumps(content):
        out = [{"type": "result", "is_error": True, "result": "API Error: 400 A maximum of 4 blocks with cache_control may be provided."}]
    else:
        out = [{"type": "assistant", "message": {"content": [{"type": "text", "text": "<block>no"}], "usage": {}}},
               {"type": "result", "is_error": False, "result": "done"}]
    for ev in out:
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
        self.addCleanup(setattr, bridge, "_marker_refused", False)

    def call(self, body):
        req = urllib.request.Request(self.url + "/v1/messages", data=json.dumps(body).encode(), method="POST",
                                     headers={"content-type": "application/json", "authorization": f"Bearer {TOKEN}"})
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

    def test_a_refused_marker_is_not_sent_again(self):
        Path(str(self.log) + ".refuse").touch()
        with self.assertRaises(urllib.error.HTTPError):
            self.call(classifier(["Bash ls"]))
        reply, call = self.call(classifier(["Bash ls"]))                        # the client's own retry
        self.assertEqual((reply["content"][0]["text"], self.marks(call)), ("<block>no", []))


if __name__ == "__main__":
    unittest.main()
