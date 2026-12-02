import os
from fake_output import atomic_output
import signal
import subprocess
import sys
import time

mode = sys.argv[1]
if mode == "success":
    print("ok")
elif mode == "stdin":
    print(sys.stdin.read())
elif mode == "refuse":
    os.write(1, b"login key")
    time.sleep(.1)
    os.write(1, b"chain is locked")
    time.sleep(30)
elif mode == "cap":
    os.write(2, b"x" * 10000)
    time.sleep(30)
elif mode == "timeout":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = subprocess.Popen([sys.executable, "-c",
        "import signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); time.sleep(60)"])
    with atomic_output(sys.argv[2]) as f:
        f.write(str(os.getpid()) + " " + str(child.pid))
    time.sleep(60)
elif mode == "json-mentions":
    # A reply that talks about login and rate limits is an answer, not a refusal.
    print('{"type":"result","result":"Authentication required means 429 Too Many Requests"}')
    sys.stdout.flush()
    time.sleep(.2)
elif mode == "refuse-stderr":
    os.write(1, b'{"type":"result"')
    os.write(2, b"Authentication required")
    time.sleep(30)
elif mode == "big":
    chunk = b"x" * 65536
    left = 3_900_000
    while left > 0:
        n = min(left, len(chunk))
        os.write(1, chunk[:n])
        left -= n
elif mode == "env":
    import json
    tmp = os.environ.get("TMPDIR", "")
    print(json.dumps({"TMPDIR": tmp, "TMP": os.environ.get("TMP"), "TEMP": os.environ.get("TEMP"),
                      "isdir": os.path.isdir(tmp), "cwd": os.getcwd()}))
elif mode == "sandbox":
    print("sandbox-exec: failed", file=sys.stderr)
    sys.exit(71)
