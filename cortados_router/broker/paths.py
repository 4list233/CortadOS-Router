"""Where the connector broker keeps its audit state and sockets (#76, docs/CONNECTOR-BROKER.md 6.3 "Paths", 4.3).

The production paths are constants: no shell variable moves them, because `audit init` and `audit verify` run as
root. Under unittest they refuse to be used at all (the rule of `child_tasks.tasks_dir()`); the suite
points `OVERRIDE` at throwaway directories in `tests/__init__.py`.
"""
import os
import sys
from collections import namedtuple
from dataclasses import dataclass

ROOT_DIR = "/var/db/cortados-broker"                     # root:cortadosbroker 0750: lock, checkpoint, archive
STATE_DIR = "/Users/cortadosbroker/connector-broker"     # the spec's "<broker state>": holds audit/
BROKER_USER = "cortadosbroker"

# 4.3: one socket per directory, one client group per directory. `owner` is the owner's own user, named at install.
SocketSpec = namedtuple("SocketSpec", "directory name owner group peer")
SOCKETS = {
    "mint": SocketSpec("/var/run/cortados-broker-mint", "mint.sock", BROKER_USER, "cortadosmint", "cortadosrunner"),
    "owner": SocketSpec("/var/run/cortados-broker-owner", "owner.sock", BROKER_USER, "cortadosadmin", "cortadosadmin"),
    "start": SocketSpec("/var/run/cortados-runner", "start.sock", "cortadosrunner", "cortadossubmit", "owner"),
    "gh_read": SocketSpec("/var/run/cortados-gh-read", "gh-read.sock", "owner", "cortadosghread", BROKER_USER),
    "checkpoint": SocketSpec("/var/run/cortados-broker-checkpoint", "checkpoint.sock", "root", BROKER_USER, BROKER_USER),
}

OVERRIDE = None     # (root_dir, state_dir), set only by tests/__init__.py

_FORBIDDEN_IN_TESTS = (ROOT_DIR, "/Users/cortadosbroker", "/Users/cortadosrunner", "/usr/local/libexec/cortados-broker",
                       ) + tuple(s.directory for s in SOCKETS.values())


class PathsError(RuntimeError):
    """A broker path that must not be used here."""


def under_test() -> bool:
    return "unittest" in sys.modules or "pytest" in sys.modules


def check(path) -> None:
    """Refuse a relative path always, and a production path (audit state or socket) under unittest."""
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
        check(self.root_dir)
        check(self.state_dir)


def production() -> Layout:
    return Layout(ROOT_DIR, STATE_DIR)


def current() -> Layout:
    return Layout(*OVERRIDE) if OVERRIDE is not None else production()
