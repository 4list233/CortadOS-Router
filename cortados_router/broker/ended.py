"""The tasks whose token ended (#76, docs/CONNECTOR-BROKER.md 4.2): one record for tokens, policy and upstreams.

An ended task gets no token, decision or upstream again. Ids start with their creation time, so old ones need not be
kept: `forget_before(floor)` drops every id below `floor` and from then on counts every such id as ended, seen or not.
The floor never goes back, whatever the clock does, so a dropped id can never become usable.
"""
import threading
import time


def oldest_id(ts) -> str:
    """The smallest task id (`t<14 digits>-<8 hex>`) of that moment: ids compare as text in time order."""
    return time.strftime("t%Y%m%d%H%M%S", time.gmtime(ts))


class Ended:
    def __init__(self):
        self._mu = threading.Lock()     # a leaf: nothing is called under it
        self._ids = set()
        self._floor = ""

    def add(self, task_id):
        with self._mu:
            if task_id >= self._floor:
                self._ids.add(task_id)

    def __contains__(self, task_id):
        with self._mu:
            return task_id < self._floor or task_id in self._ids

    def __len__(self):
        with self._mu:
            return len(self._ids)

    def forget_before(self, floor):
        with self._mu:
            self._floor = max(self._floor, floor)
            self._ids = {t for t in self._ids if t >= self._floor}
