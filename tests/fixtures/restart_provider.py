"""A real provider process (server.serve) on a fake in-process backend, for tests/test_restart_survival.py. Stdlib only.

argv: <port> <work dir>. Every dispatched turn appends one line (its user text, or "result") to <work>/dispatched. A turn
whose text contains "block" waits for <work>/release, honouring its deadline; "wedge" ignores its deadline too. A turn
whose text contains "use tool" asks for the Read tool; any other answers "echo: <last text>". No vendor CLI is started.
"""
import os
import sys
import threading
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from cortados_router.provider import server                                 # noqa: E402
from cortados_router.provider.bridge import BridgeError                      # noqa: E402

WORK = Path(sys.argv[2])


class Backend:
    def __init__(self, reg, *, model, **_):
        self.id, self.model = uuid.uuid4().hex, model
        self.history, self.lock, self.last_used = [], threading.Lock(), time.time()
        with open(WORK / "backends", "a") as f:
            f.write(f"{model}\n")

    def _sent(self, text):
        self.text = text
        with open(WORK / "dispatched", "a") as f:
            f.write(text.replace("\n", " ")[-200:] + "\n")

    def send_user(self, content, timeout):
        self._sent(content[-1].get("text", "") if content else "")

    def deliver(self, results, timeout=None):
        self._sent("result")

    def run_turn(self, timeout):
        end = time.time() + timeout
        if "block" in self.text or "wedge" in self.text:
            while not (WORK / "release").exists():
                if time.time() > end and "wedge" not in self.text:
                    raise BridgeError("the backend produced nothing for 1s")
                time.sleep(0.02)
        if self.text.endswith("use tool"):
            return ([{"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:12], "name": "Read",
                      "input": {"file_path": "f0.md"}}], "tool_use", {})
        return [{"type": "text", "text": "echo: " + self.text[-60:]}], "end_turn", {}

    def close(self):
        pass


server.SESSION_FACTORIES["claude-cli"] = lambda reg, **kw: Backend(reg, **kw)
server.serve("127.0.0.1", int(sys.argv[1]), "test-token", claude_bin="none", codex_bin="none", codex_home=None,
             fixed_model="fake-model")
