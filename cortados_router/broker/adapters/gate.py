"""Admission of one upstream's effects against its revocation (#76, docs/CONNECTOR-BROKER.md 7).

A check before a send leaves a gap in which the revocation can finish. Here the check and the effect are one: `step`
runs a single non-blocking system call under the lock `close` takes. So `close` never waits for an upstream, and after
it no byte is handed to the network. An effect that cannot be cut into such calls is a `hold`, which `drain` waits for.
"""
import contextlib
import errno
import selectors
import socket
import ssl
import threading
import time

from . import AdapterError

CHUNK = 64 * 1024


class Gate:
    def __init__(self):
        self._cond = threading.Condition()
        self._closed, self._held = False, 0

    def step(self, effect=lambda: None):
        with self._cond:
            if self._closed:
                raise AdapterError("task_revoked")
            return effect()

    @contextlib.contextmanager
    def hold(self):
        with self._cond:
            if self._closed:
                raise AdapterError("task_revoked")
            self._held += 1
        try:
            yield
        finally:
            with self._cond:
                self._held -= 1
                self._cond.notify_all()

    def close(self):
        with self._cond:
            self._closed = True

    def drain(self, timeout_s):
        """After `close`: wait for the holds admitted before it."""
        with self._cond:
            if not self._cond.wait_for(lambda: not self._held, timeout_s):
                raise AdapterError("upstream_cleanup_failed")


def wait_ready(sock, event, deadline):
    remaining = deadline - time.monotonic()
    with selectors.DefaultSelector() as selector:
        selector.register(sock, event)
        if remaining <= 0 or not selector.select(remaining):
            raise AdapterError("upstream_timeout")


def _until_done(gate, sock, effect, deadline):
    while True:
        try:
            return gate.step(effect)
        except ssl.SSLWantReadError:
            event = selectors.EVENT_READ
        except (BlockingIOError, ssl.SSLWantWriteError):
            event = selectors.EVENT_WRITE
        wait_ready(sock, event, deadline)


def connect(gate, sock, address, deadline):
    sock.setblocking(False)
    code = gate.step(lambda: sock.connect_ex(address))
    if code == errno.EINPROGRESS:
        wait_ready(sock, selectors.EVENT_WRITE, deadline)
        code = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
    if code:
        raise OSError(code, "connect")


def handshake(gate, sock, deadline):
    _until_done(gate, sock, sock.do_handshake, deadline)


def send_all(gate, sock, data, deadline):
    sock.setblocking(False)
    view = memoryview(data)
    while view:
        view = view[_until_done(gate, sock, lambda: sock.send(view[:CHUNK]), deadline):]
