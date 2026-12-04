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


def wait_ready(path, status, stop, safety_s):
    """Startup has no behavior deadline: wait for atomic publication or task death.

    A dead fake must fail with its output, not leave the reader waiting forever.
    safety_s only ends a hung test: a live fake that has published nothing by then
    fails with its state and output, after stop() ended it. Behavior deadlines
    begin after this returns.
    """
    end = time.monotonic() + safety_s
    while not os.path.exists(path):
        record = status()
        dead = record["state"] in ("succeeded", "failed", "cancelled")
        if dead or time.monotonic() >= end:
            if os.path.exists(path):
                return
            output = {}
            for key in ("stdout_log", "stderr_log"):
                log = record.get(key)
                if log and os.path.isfile(log):
                    with open(log) as stream:
                        output[key] = stream.read()
            if dead:
                raise AssertionError(f"fake exited before readiness: {record!r}; output={output!r}")
            raise AssertionError(f"fake alive but not ready after {safety_s} s: {record!r}; output={output!r}; "
                                 f"stopped: {stop()!r}")
        time.sleep(0.05)


READY_DIR_ENV = "FAKE_READY_DIR"


def ready_path(task_id):
    """Task `task_id`'s own readiness file: every child shares the directory, ids are never shared. The test names the
    directory in the environment, outside every workspace: a file in a repo task's worktree is untracked work, so the
    settled folder would be held instead of archived (#157)."""
    return os.path.join(os.environ[READY_DIR_ENV], f"fake-ready-{task_id}.json")


def publish_ready():
    """In the fake: its startup is done. start_task gives every child its task id in CORTADOS_TASK_ID; a runner a test
    drives in-process by hand has none, and nobody waits for such a child's readiness (a waiter would fail)."""
    task_id = os.environ.get("CORTADOS_TASK_ID")
    if not task_id:
        return
    with atomic_output(ready_path(task_id)) as stream:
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
