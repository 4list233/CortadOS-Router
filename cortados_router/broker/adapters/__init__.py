"""Task-scoped upstream lifecycle, independent of policy and token storage."""
import json
import re
import threading
import time


class AdapterError(ValueError):
    """A fixed upstream failure reason; never includes an upstream body."""


GITHUB_TOKEN = re.compile(r"gh[opusr]_[A-Za-z0-9]{20}|github_pat_[A-Za-z0-9_]{20}")
_TOKEN = re.compile(GITHUB_TOKEN.pattern + r"|cbt_[A-Za-z0-9_-]{20}")
_SECRET_KEY = re.compile(r"secret|token|password|private|api.?key", re.I)
MIN_SECRET = 8      # shorter strings are no credential and would match ordinary text


def _texts(value):
    """Every string in a JSON value, object keys included."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            stack.extend(item)
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _credential_leaves(value):
    """The strings under credential-named keys of a JSON credential file (not its public URLs and ids)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, list):
            stack.extend(item)
        elif isinstance(item, dict):
            for key, leaf in item.items():
                if isinstance(leaf, (dict, list)):
                    stack.append(leaf)
                elif isinstance(leaf, str) and _SECRET_KEY.search(key) and not leaf.startswith(("http:", "https:")):
                    yield leaf


def secret_parts(value):
    """What of one stored value must never come back in a result: whole, JSON-escaped, by line or by credential leaf."""
    parts = {value, value.strip()}
    try:
        bodies = list(_credential_leaves(json.loads(value)))
    except (ValueError, RecursionError):
        bodies = [value]
    for body in bodies:
        parts.add(body)
        parts.update(line.strip() for line in body.splitlines() if not line.startswith("-----"))
    parts |= {json.dumps(part)[1:-1] for part in parts}
    return frozenset(part for part in parts if len(part) >= MIN_SECRET)


def refuse_credentials(result, parts=()):
    """8.5: a stored value or a token never reaches the task, whatever the upstream put in its answer."""
    for text in _texts(result):
        if _TOKEN.search(text) or any(part in text for part in parts):
            raise AdapterError("credential_pattern_in_output")
    return result


class UpstreamPool:
    """At most §7's sixteen (server, task) upstreams; no shared task session."""
    def __init__(self, max_upstreams=16, wait_s=10):
        self.max_upstreams = max_upstreams
        self.wait_s = wait_s
        self._entries = {}
        self._revoked = set()
        self._lock = threading.Condition(threading.RLock())

    def get(self, server, task_id, factory):
        """Return/create one upstream. factory() is trusted, runs under the lock."""
        with self._lock:
            if task_id in self._revoked:
                raise AdapterError("task_revoked")
            key = (server, task_id)
            if key not in self._entries:
                deadline = time.monotonic() + self.wait_s
                while len(self._entries) >= self.max_upstreams:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AdapterError("busy")
                    self._lock.wait(remaining)
                    if task_id in self._revoked:
                        raise AdapterError("task_revoked")
                    if key in self._entries:
                        return self._entries[key]
                try:
                    self._entries[key] = factory()
                except Exception:
                    raise AdapterError("upstream_unavailable") from None
            return self._entries[key]

    def revoke(self, task_id):
        """Permanently fence a task, close all its upstreams, even if one fails."""
        with self._lock:
            self._revoked.add(task_id)
            entries = [(key, entry) for key, entry in self._entries.items() if key[1] == task_id]
        failed = False
        for key, entry in entries:
            try:
                entry.revoke()
            except Exception:
                failed = True
            else:
                # A still-closing upstream continues occupying its resource slot.
                with self._lock:
                    if self._entries.get(key) is entry:
                        self._entries.pop(key)
                    self._lock.notify_all()
        if failed:
            raise AdapterError("upstream_cleanup_failed")
