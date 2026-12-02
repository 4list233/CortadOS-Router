"""Host-owned child admission. No remote reads, counters or separate slot ledger.

The existing task records and liveness/recovery reader own task state. A single
host-wide lock spans their count through publication/launch, across processes and
host aliases. A crash releases the lock; ordinary task recovery releases capacity.
"""
from contextlib import contextmanager
import fcntl
import os


CAPABILITY = "host-task-admission"


@contextmanager
def guard(target, root, requested_id, task_id_re, state, error):
    """Lock only the executing host; remote requesters never estimate its load.

    Unknown/unreadable state refuses admission rather than manufacturing capacity.
    Replay of an existing remote id still reaches the existing idempotency checks.
    """
    if not target.is_local() or target.max_concurrent_tasks is None:
        yield
        return
    fd = os.open(os.path.join(root, "host-task-admission.lock"),
                 os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if not (requested_id and os.path.lexists(os.path.join(root, requested_id))):
            running = 0
            for name in os.listdir(root):
                if task_id_re.fullmatch(name):
                    try:
                        current, _, _ = state(os.path.join(root, name))
                    except FileNotFoundError:
                        # Concurrent pruning of an already completed task.
                        continue
                    if current == "running":
                        running += 1
            if running >= target.max_concurrent_tasks:
                raise error(
                    f"start_task refused: execution host '{target.name}' is at "
                    f"max_concurrent_tasks={target.max_concurrent_tasks} ({running} running). "
                    'Use the Air session powerhouse (host: "air"), or retry after a task ends. '
                    "Nothing was redirected or queued.")
        yield
    finally:
        os.close(fd)
