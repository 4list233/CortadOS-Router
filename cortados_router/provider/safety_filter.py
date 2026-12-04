"""Safety-check content-filter fallback (#193), never a permission verdict cache.

Only the app-server's structured contentFilter diagnostic qualifies. Assistant prose,
generic 403s, and mentions of cybersecurity do not. Unknown error shapes fail closed.
"""
from collections import OrderedDict
import logging
import threading
import time

from cortados_router.provider.bridge import BridgeError

logger = logging.getLogger(__name__)
# The longest child lifetime is six hours. Retaining longer leaks idle run identities;
# shorter forgets the preference mid-task. A bounded FIFO caps memory under run churn.
TTL_S = 6 * 60 * 60
MAX_RUNS = 1024
_lock = threading.Lock()
_runs = OrderedDict()


class SafetyContentFilter(BridgeError):
    def __init__(self):
        super().__init__("safety_content_filter: Codex refused the safety check")


def check(error, *, safety_check):
    if safety_check and isinstance(error, dict) and error.get("codexErrorInfo") == "contentFilter":
        raise SafetyContentFilter()


def prefers_claude(run_id, *, remember=False):
    if not isinstance(run_id, str) or not run_id or len(run_id) > 256:
        return False
    now = time.monotonic()
    with _lock:
        for key in list(_runs):
            if now - _runs[key] >= TTL_S:
                del _runs[key]
        if remember and run_id not in _runs:
            _runs[run_id] = now
            while len(_runs) > MAX_RUNS:
                _runs.popitem(last=False)
        return run_id in _runs


def record(reg, route):
    """Record the refusal even if the retry cannot start or fails. No vendor error text."""
    rid = (route or {}).get("route_id")
    logger.warning("safety_content_filter: safety check refused (route %s); Claude retry required", rid)
    if rid and getattr(reg, "route_note", None):
        try:
            reg.route_note(rid, "safety_content_filter: refused; same safety check requires Claude subscription")
        except Exception as exc:
            logger.warning("safety_content_filter: route note failed (%s)", type(exc).__name__)
