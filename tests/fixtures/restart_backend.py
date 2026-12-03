"""A backend CLI that is a real process, for tests/test_restart_survival.py (fixtures/restart_provider.py starts it in
place of the Claude CLI or of `codex app-server`). Stdlib only, no network.

argv: <work dir> <provider.lock path> [...the bridge's own arguments, ignored]. It appends its pid to <work>/pids and, for as
long as it lives, keeps trying to take the provider's lock: taking it proves the provider gave its ownership up before this
backend was retired, recorded in <work>/lock_released_early. It ignores SIGTERM and, with <work>/stubborn present, the end of
its stdin, so only the bridge's kill ends it. It dies by itself after 60 s, whatever the test did.
As the Claude CLI (stream-json) it answers "echo: <text>"; a text with "wedge" is never answered. As an app-server it never
answers at all, so the bridge stays in its handshake.
"""
import fcntl
import json
import os
import signal
import sys
import threading
import time
from pathlib import Path

WORK, LOCK = Path(sys.argv[1]), sys.argv[2]


def watch():
    end = time.time() + 60
    fd = os.open(LOCK, os.O_RDWR)
    while time.time() < end:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            time.sleep(0.01)
            continue
        (WORK / "lock_released_early").write_text(str(os.getpid()))
        break
    os._exit(0)


signal.signal(signal.SIGTERM, signal.SIG_IGN)
with open(WORK / "pids", "a") as f:
    f.write(f"{os.getpid()}\n")
threading.Thread(target=watch, daemon=True).start()

if "app-server" not in sys.argv:
    for line in iter(sys.stdin.readline, ""):
        msg = json.loads(line)
        if msg.get("type") != "user":
            continue
        content = msg["message"]["content"]
        text = content if isinstance(content, str) else content[-1].get("text", "")
        with open(WORK / "dispatched", "a") as f:
            f.write(text.replace("\n", " ")[-200:] + "\n")
        if "wedge" in text:
            continue
        for ev in ({"type": "assistant", "message": {"content": [{"type": "text", "text": "echo: " + text[-60:]}]}},
                   {"type": "result", "subtype": "success", "is_error": False, "result": "", "usage": {}}):
            print(json.dumps(ev), flush=True)
else:
    while sys.stdin.readline():
        pass
while (WORK / "stubborn").exists():
    time.sleep(0.05)
os._exit(0)
