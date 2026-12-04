"""Audited refusals at a listener, within a budget that hides nothing (#76, docs/CONNECTOR-BROKER.md 6.4).

Each refusal is an fsynced `call_decision: denied` record, so a peer that could write them without limit could fill the
disk. A budget therefore closes after BURST refusals and reopens when it has refilled (PER_S); in between refusals are
counted, and the counts go into the audit chain as `refusals_suppressed` records:

    closed     the first refusal not recorded on its own (count 1, its reason)
    counting   per reason, the rest since the last such record; every PERIOD_S while closed, and before `reopened`
    reopened   the total of the closure: the `closed` one plus every `counting`

Budgets are per (listener, peer, group), so no caller uses up another's. The group is the token's own digest when the
broker minted the token presented, `guess` for a token-shaped bearer it never minted, else `anonymous`. Peers alone would
not do: every task on the relay listener comes from 127.0.0.1.

Counts not yet written are lost when the daemon crashes; the `closed` record without a `reopened` shows that gap.
"""
import threading
from collections import Counter, deque

from cortados_router.broker import audit

BURST, PER_S = 60, 1.0      # one minute of refusals at the refill rate: a misconfigured client stays fully recorded
PERIOD_S = 20               # at most this much counting is lost in a crash
MAX_BUDGETS = 4096          # distinct callers tracked at once; past it new ones share one budget per listener and kind


class _Budget:
    __slots__ = ("left", "at", "open", "counts", "total", "written", "ids")

    def __init__(self, now, ids):
        self.left, self.at, self.open = float(BURST), now, True
        self.counts, self.total, self.written, self.ids = Counter(), 0, now, ids


class Refusals:
    def __init__(self, log, clock):
        self._log, self._clock = log, clock
        self._mu = threading.Lock()     # never held over an append: a failing log closes the daemon from inside it
        self._queue = deque()           # (event, fields) in the order of the state changes: filled under _mu
        self._writer = threading.RLock()    # one thread appends at a time, so the chain keeps that order
        self._budgets = {}
        self.unaudited = 0

    def record(self, listener, peer, reason, *, guess=False, token_id=None, task_id=None, server=None):
        """Audit one refusal, or count it. Raises AuditError like any append."""
        now = self._clock.monotonic()
        ids = {k: v for k, v in (("token_id", token_id), ("task_id", task_id)) if v is not None}
        with self._mu:
            key, budget = self._budget(listener, peer, token_id or ("guess" if guess else "anonymous"), ids, now)
            self._refill(key, budget, now)
            if budget.open and budget.left >= 1:
                budget.left -= 1
                extra = {} if server is None else {"server": server}
                self._queue.append(("call_decision", dict(ids, call_id=audit.new_id(), decision="denied", reason=reason,
                                                          peer_ip=peer, **extra)))
            else:
                self.unaudited += 1
                budget.total += 1
                if budget.open:
                    budget.open, budget.written = False, now
                    self._line(key, budget, "closed", 1, reason)
                else:
                    budget.counts[reason] += 1
        self._write()

    def sweep(self, final=False):
        """Write what is due although nobody asks again; `final` (a graceful stop): everything counted so far."""
        now = self._clock.monotonic()
        with self._mu:
            for key, budget in self._budgets.items():
                self._refill(key, budget, now, final)
        self._write()

    # -- under _mu
    def _budget(self, listener, peer, group, ids, now):
        key = (listener, peer, group)
        if key not in self._budgets and len(self._budgets) >= MAX_BUDGETS:
            self._budgets = {k: b for k, b in self._budgets.items()
                             if not b.open or b.left + (now - b.at) * PER_S < BURST}    # the rest hold no state
            if len(self._budgets) >= MAX_BUDGETS:
                key, ids = (listener, None, group if group in ("guess", "anonymous") else "token"), {}
        return key, self._budgets.setdefault(key, _Budget(now, ids))

    def _refill(self, key, budget, now, final=False):
        budget.left = min(float(BURST), budget.left + max(0.0, now - budget.at) * PER_S)
        budget.at = now
        if budget.open:
            return
        reopen = budget.left >= BURST       # full again, not at the first free unit: a flood would flap every second
        if reopen or final or now - budget.written >= PERIOD_S:
            for reason, n in sorted(budget.counts.items()):
                self._line(key, budget, "counting", n, reason)
            budget.counts.clear()
            budget.written = now
        if reopen:
            self._line(key, budget, "reopened", budget.total)
            budget.open, budget.total = True, 0

    def _line(self, key, budget, state, count, reason=None):
        self._queue.append(("refusals_suppressed", dict(budget.ids, listener=key[0], peer_ip=key[1], decision=state,
                                                        count=count, reason=reason)))

    # -- not under _mu
    def _write(self):
        """Returns once everything queued before the call is durable, whoever appended it.

        A failing log runs the daemon's fatal hook inside the append, with the writer held: nobody waits past that."""
        while not self._writer.acquire(timeout=0.1):
            self._check()
        try:
            while self._queue:
                event, fields = self._queue.popleft()
                self._log.append(event, **fields)
        finally:
            self._writer.release()
        self._check()       # the thread that failed may have taken this one's record

    def _check(self):
        if self._log.failed is not None:
            raise audit.AuditError(self._log.failed)
