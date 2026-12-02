"""Where the connector broker keeps its audit state (#76, docs/CONNECTOR-BROKER.md 6.3 "Paths").

The production paths are constants: no shell variable moves them, because `audit init` and `audit verify` run as
root. Under unittest they refuse to be used at all (the rule of `child_tasks.tasks_dir()`); the suite
points `OVERRIDE` at throwaway directories in `tests/__init__.py`.
"""
import os
import sys
from dataclasses import dataclass

ROOT_DIR = "/var/db/cortados-broker"                     # root:cortadosbroker 0750: lock, checkpoint, archive
STATE_DIR = "/Users/cortadosbroker/connector-broker"     # the spec's "<broker state>": holds audit/
BROKER_USER = "cortadosbroker"

OVERRIDE = None     # (root_dir, state_dir), set only by tests/__init__.py

_FORBIDDEN_IN_TESTS = (ROOT_DIR, "/Users/cortadosbroker", "/Users/cortadosrunner", "/var/run/cortados-broker",
                       "/var/run/cortados-runner", "/var/run/cortados-gh-read", "/usr/local/libexec/cortados-broker")


class PathsError(RuntimeError):
    """A broker path that must not be used here."""


def under_test() -> bool:
    return "unittest" in sys.modules or "pytest" in sys.modules


def _check(path) -> None:
    if not isinstance(path, str) or not os.path.isabs(path):
        raise PathsError("broker paths must be absolute")
    if not under_test():
        return
    home = os.path.expanduser("~")
    forbidden = _FORBIDDEN_IN_TESTS + tuple(os.path.join(home, x) for x in (".config", ".cortados"))
    forms = {os.path.normpath(path).casefold(), os.path.realpath(path).casefold()}
    for bad in forbidden:
        for root in (os.path.normpath(bad).casefold(), os.path.realpath(bad).casefold()):
            if any(f == root or f.startswith(root + os.sep) for f in forms):
                raise PathsError("test isolation: a production broker path under unittest; use throwaway directories")


@dataclass(frozen=True)
class Layout:
    root_dir: str
    state_dir: str

    def __post_init__(self):
        _check(self.root_dir)
        _check(self.state_dir)


def production() -> Layout:
    return Layout(ROOT_DIR, STATE_DIR)


def current() -> Layout:
    return Layout(*OVERRIDE) if OVERRIDE is not None else production()
