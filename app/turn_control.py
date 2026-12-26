"""Owner-scoped control. No models, account data or channel lookups in this module."""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Lock
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Origin:
    key: str
    approve: Callable | None = None


ORIGIN: ContextVar[Origin | None] = ContextVar("owner_origin", default=None)


def origin_for(channel, inputs, approve):
    if channel == "desktop":
        return Origin("desktop", approve)
    if channel == "mobile" and getattr(inputs, "owner_chat", ""):
        return Origin("wechat/" + inputs.owner_chat)
    return None


async def interrupt(inputs, reader, notify, read_frame, confirmed):
    """Drain only this request's terminal frame. Do not run a permission handler here."""
    async def drain():
        await notify()
        while True:
            frame = await read_frame()
            if confirmed(frame):
                return True

    if reader is not None:
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
    try:
        if await asyncio.wait_for(drain(), 0.65):
            handle = getattr(inputs, "handle", None)
            if handle and handle.stopped:
                handle.stop_result = "ack"
    except Exception:
        # Includes EOF, malformed frames and timeout. Session disposal is the fallback.
        pass


class TurnHandle:
    """One foreground request. Only queue and provider waits can be interrupted."""

    def __init__(self):
        self.route_label = "Jarvis"
        self.mobile = False
        self._lock = Lock()
        self._task = None
        self._phase = "queued"
        self._stopped = False
        self._socket = None
        self.stop_result = ""
        self.has_receipt = False

    @property
    def phase(self):
        with self._lock:
            return self._phase

    @property
    def can_cancel(self):
        return self.phase in ("queued", "waiting")

    @property
    def stopped(self):
        with self._lock:
            return self._stopped

    def cancel(self) -> bool:
        # Lock the boundary against both queue admission and the transition
        # from the HTTP response into a potentially side-effecting tool call.
        with self._lock:
            if self._phase not in ("queued", "waiting"):
                return False
            if self._task is not None:
                try:
                    self._task.get_loop().call_soon_threadsafe(self._interrupt)
                except RuntimeError:
                    return False
            if self._phase == "queued":
                self.stop_result = "queued"
            sock = self._socket
            self._stopped = True
            self._phase = "stopping"
            if sock is not None:
                self._disconnect(sock)
            return True

    def _disconnect(self, sock):
        import socket
        # Do not close the buffered reader from the UI: it can hold its lock
        # for the full provider timeout. The worker owns close()/cleanup.
        try:
            sock.shutdown(socket.SHUT_RDWR)
            self.stop_result = "disconnected"
        except OSError:
            pass

    @contextmanager
    def watching(self, sock):
        with self._lock:
            if self._stopped:
                self._disconnect(sock)
                raise asyncio.CancelledError
            self._socket = sock
        try:
            yield
        finally:
            with self._lock:
                if self._socket is sock:
                    self._socket = None

    def _interrupt(self):
        with self._lock:
            if self._task and self._phase == "stopping":
                self._task.cancel()

    @contextmanager
    def cli_wait(self):
        if self._task is not asyncio.current_task():
            yield
            return
        self._enter("waiting")
        try:
            yield
        finally:
            # A provider can finish before the event loop handles cancel().
            # Never let a late answer pass through the tool or history boundary.
            self.admitted()

    def _enter(self, phase):
        with self._lock:
            if self._stopped:
                self._phase = "closing"
                raise asyncio.CancelledError
            self._phase = phase

    def admitted(self):
        self._enter("running")

    async def run(self, turn, on_stopped):
        with self._lock:
            self._task = asyncio.current_task()
            already_stopped = self._stopped
        try:
            if already_stopped:
                turn.close()
            else:
                await turn
        except asyncio.CancelledError:
            if not self.stopped:
                raise
        finally:
            with self._lock:
                self._task = None
                self._phase = "done"
            if self.stopped:
                on_stopped()

    async def wait_for_response(self, send, request):
        # Only the owning coroutine can offer cancellation. Other tasks may
        # inherit its context, but must never make that coroutine interruptible.
        if self._task is not asyncio.current_task():
            return await asyncio.to_thread(send, request)

        def transmit():
            token = _TRANSMITTING.set(self)
            try:
                check_http_stop()
                return send(request)
            finally:
                _TRANSMITTING.reset(token)

        self._enter("waiting")
        try:
            return await asyncio.to_thread(transmit)
        finally:
            # A stop may win before the queued task.cancel reaches the loop.
            # Recheck synchronously before parsing, retrying, or invoking tools.
            self.admitted()


HTTP_STOP: ContextVar[TurnHandle | None] = ContextVar("http_stop", default=None)
_TRANSMITTING: ContextVar[TurnHandle | None] = ContextVar("transmitting", default=None)


async def branch_request(send, request):
    """Each isolated request owns its socket, even when the parent has two children."""
    handle = TurnHandle()

    def transmit():
        token = _TRANSMITTING.set(handle)
        try:
            check_http_stop()
            return send(request)
        finally:
            _TRANSMITTING.reset(token)

    try:
        return await asyncio.to_thread(transmit)
    except asyncio.CancelledError:
        handle.cancel()
        raise


def instrument_opener(opener):
    """Bind the requesting worker to its own socket, including the wait for headers."""
    import http.client
    import urllib.request as net
    stop = _TRANSMITTING.get()
    if not stop or not isinstance(opener, net.OpenerDirector):
        return opener

    class Cancellable:
        def send(self, data):
            check_http_stop()
            super().send(data)

        def getresponse(self):
            with stop.watching(self.sock):
                return super().getresponse()

    class Plain(Cancellable, http.client.HTTPConnection):
        pass

    class Secure(Cancellable, http.client.HTTPSConnection):
        pass

    class Handler(net.HTTPHandler, net.HTTPSHandler):
        handler_order = 490  # after ProxyHandler but before the standard HTTP handlers

        def http_open(self, request):
            return self.do_open(Plain, request)

        def https_open(self, request):
            return self.do_open(Secure, request)

    opener.add_handler(Handler())
    return opener


def open_model_request(request, timeout):
    import urllib.request as net
    if _TRANSMITTING.get() is None:
        return net.urlopen(request, timeout=timeout)
    return instrument_opener(net.build_opener()).open(request, timeout=timeout)


@contextmanager
def watch_response(resp):
    import socket
    stop = _TRANSMITTING.get()
    sock = getattr(getattr(getattr(resp, "fp", None), "raw", None), "_sock", None)
    if stop and isinstance(sock, socket.socket):
        with stop.watching(sock):
            yield
    else:
        check_http_stop()
        yield


def check_http_stop():
    # A blocking read can outlive the UI turn. Do not start another request
    # or read further stream events on behalf of the abandoned turn.
    stop = _TRANSMITTING.get()
    if stop is not None and stop.stopped:
        raise asyncio.CancelledError
