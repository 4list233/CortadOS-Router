"""Publication boundary for fake-process snapshots (#157).

Readers use existence as readiness. Publish only after serialization and close;
JSONL event streams and empty signal files are deliberately not snapshots.
"""
import contextlib
import os
import tempfile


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
