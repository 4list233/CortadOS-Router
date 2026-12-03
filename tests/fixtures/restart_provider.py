"""A real provider process (server.serve) on a fake in-process backend, for tests/test_restart_survival.py. Stdlib only.

argv: <port> <work dir> [fake | claude | codex | hang]. `claude` / `codex`: the provider's own bridge to a real process
(fixtures/restart_backend.py) instead of the in-process backend; `hang`: the in-process one, whose close() never returns.
Of the in-process one: every dispatched turn appends one line (its user text, or "result") to <work>/dispatched. A turn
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
KIND = sys.argv[3] if len(sys.argv) > 3 else "fake"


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
        # A real client may put its own reminders after the prompt: then the installed-client prompt is looked for.
        texts = [c.get("text", "") for c in content] or [""]
        self._sent(next((t for t in texts if t.strip() == "block, then use tool"), texts[-1]))

    def deliver(self, results, timeout=None):
        self._sent("result")

    def run_turn(self, timeout):
        end = time.time() + timeout
        if "block" in self.text or "wedge" in self.text:
            while not (WORK / "release").exists():
                if time.time() > end and "wedge" not in self.text:
                    raise BridgeError("the backend produced nothing for 1s")
                time.sleep(0.02)
        if self.text.strip().endswith("use tool"):
            return ([{"type": "tool_use", "id": "toolu_" + uuid.uuid4().hex[:12], "name": "Read",
                      "input": {"file_path": "f0.md"}}], "tool_use", {})
        return [{"type": "text", "text": "echo: " + self.text[-60:]}], "end_turn", {}

    def close(self):
        if KIND == "hang":
            threading.Event().wait()


CLI = [sys.executable, "-B", str(Path(__file__).with_name("restart_backend.py")), str(WORK),
       os.path.join(os.environ["CORTADOS_HOME"], "recovery", "v1", "provider.lock")]
if KIND == "codex":
    server.SESSION_FACTORIES["claude-cli"] = server._codex_session
elif KIND != "claude":
    server.SESSION_FACTORIES["claude-cli"] = lambda reg, **kw: Backend(reg, **kw)
server.serve("127.0.0.1", int(sys.argv[1]), "test-token", claude_bin=CLI, codex_bin=CLI, codex_home=str(WORK),
             fixed_model="fake-model")
