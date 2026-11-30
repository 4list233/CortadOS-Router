import os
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
    with open(sys.argv[2], "w") as f:
        f.write(str(os.getpid()) + " " + str(child.pid))
    time.sleep(60)
elif mode == "sandbox":
    print("sandbox-exec: failed", file=sys.stderr)
    sys.exit(71)
