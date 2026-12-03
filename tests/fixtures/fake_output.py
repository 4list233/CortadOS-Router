"""Publication boundary for fake-process snapshots (#157).

Readers use existence as readiness. Publish only after serialization and close;
JSONL event streams and empty signal files are deliberately not snapshots.
Startup readers use wait_ready; wall-clock budgets belong to post-ready behavior.
"""
import contextlib
import json
import os
import tempfile
import time


def wait_ready(path, status):
    """Startup has no test deadline: wait for atomic publication or task death.

    The runner owns process lifetime; a dead fake must fail with its output, not
    leave the reader waiting forever. Behavior deadlines begin after this returns.
    """
    while not os.path.exists(path):
        record = status()
        if record["state"] in ("succeeded", "failed", "cancelled"):
            if os.path.exists(path):
                return
            output = {}
            for key in ("stdout_log", "stderr_log"):
                log = record.get(key)
                if log and os.path.isfile(log):
                    with open(log) as stream:
                        output[key] = stream.read()
            raise AssertionError(f"fake exited before readiness: {record!r}; output={output!r}")
        time.sleep(0.05)


def ready_path(directory, task_id):
    """Task `task_id`'s own readiness file: children may share a directory, ids are never shared."""
    return os.path.join(os.fspath(directory), f"fake-ready-{task_id}.json")


def publish_ready():
    """In the fake: its startup is done. The runner gives every child its task id in CORTADOS_TASK_ID."""
    with atomic_output(ready_path(os.getcwd(), os.environ["CORTADOS_TASK_ID"])) as stream:
        json.dump({"pid": os.getpid()}, stream)


@contextlib.contextmanager
def atomic_output(path):
    path = os.fspath(path)
    fd, pending = tempfile.mkstemp(prefix=".fake-output-", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w") as stream:
            yield stream
        os.replace(pending, path)
    finally:
        if os.path.exists(pending):
            os.unlink(pending)
