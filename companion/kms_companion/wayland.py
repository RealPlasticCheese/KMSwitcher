"""Experimental Wayland desktop boundary; portal I/O stays off the HID worker."""
import asyncio
from concurrent.futures import CancelledError, TimeoutError as FutureTimeout
import math
import threading
import time

from .geometry import Rect, crossing


EDGE_MOTION = ((-1, 0), (1, 0), (0, -1), (0, 1))
CAPTURE_IDLE_TIMEOUT = .12


def pointer_barriers(screens, corner):
    """Create portal barriers only on exposed union edges, excluding monitor corners."""
    result = {}
    for rect in screens:
        for direction, coordinate, start, end in (
                (0, rect.x, rect.y, rect.y + rect.height),
                (1, rect.x + rect.width, rect.y, rect.y + rect.height),
                (2, rect.y, rect.x, rect.x + rect.width),
                (3, rect.y + rect.height, rect.x, rect.x + rect.width)):
            segments = [(start + corner, end - corner)]
            for other in screens:
                if other is rect:
                    continue
                covered = (other.x < coordinate <= other.x + other.width,
                           other.x <= coordinate < other.x + other.width,
                           other.y < coordinate <= other.y + other.height,
                           other.y <= coordinate < other.y + other.height)[direction]
                if covered:
                    low, high = ((other.y, other.y + other.height) if direction < 2
                                 else (other.x, other.x + other.width))
                    segments = [(a, b) for lo, hi in segments
                                for a, b in ((lo, min(hi, low)), (max(lo, high), hi)) if a < b]
            for low, high in segments:
                if low >= high:
                    continue
                line = ((coordinate, low, coordinate, high - 1) if direction < 2
                        else (low, coordinate, high - 1, coordinate))
                result[len(result) + 1] = (direction, line)
    return result


class WaylandDesktop:
    name = "Linux Wayland (experimental)"

    def __init__(self, directory=None, portal_factory=None, session_ready=None):
        from .desktop import LinuxSession
        self.directory = directory
        self.portal_factory = portal_factory
        self.session = LinuxSession()
        self.session_ready = session_ready or self.session.ready
        self.lock = threading.RLock()
        self.rects = []
        self.reason = "Wayland permission required; choose Set up Wayland switching"
        self.available = False
        self.loop = None
        self.portal = None
        self.thread = None
        self.capture = None
        self.capture_deadline = 0
        self.armed = False
        self.corner = 8
        self.closed = False
        self.task = None

    @property
    def reason(self):
        if self.available and not self.session_ready():
            return "Wayland desktop is locked or inactive (experimental)"
        return self._reason

    @reason.setter
    def reason(self, value):
        self._reason = value

    def screens(self):
        with self.lock:
            return list(self.rects)

    def ready(self):
        with self.lock:
            if not self.available or not self.rects:
                return False
        # A session check can wait on logind. Keep the capture lock available for release.
        if not self.session_ready():
            return False
        with self.lock:
            return self.available and bool(self.rects)

    def setup(self):
        with self.lock:
            if self.thread and self.thread.is_alive():
                return {"reason": self.reason}
            self.closed = False
            self.reason = "Waiting for Wayland permission (experimental)"
            self.thread = threading.Thread(target=self._run, daemon=True, name="kms-wayland")
            self.thread.start()
            return {"reason": self.reason}

    def _run(self):
        async def run():
            try:
                self.task = asyncio.current_task()
                from .wayland_portal import WaylandPortal
                self.loop = asyncio.get_running_loop()
                self.portal = (self.portal_factory or WaylandPortal)(self)
                await self.portal.start()
                with self.lock:
                    self.available = True
                    self.reason = "Ready (Wayland experimental; desktop validation pending)"
                while not self.closed and self.available:
                    # HID or radio requests can block the worker while the compositor holds input.
                    with self.lock:
                        if self.capture and time.monotonic() >= self.capture_deadline:
                            self.release()
                    await asyncio.sleep(.02)
            except asyncio.CancelledError:
                pass
            except Exception as error:
                self.failed(str(error))
            finally:
                self.available = False
                if self.portal:
                    await self.portal.close()
                self.loop = None
        asyncio.run(run())

    def failed(self, reason):
        with self.lock:
            self.available = False
            self.armed = False
            self.capture = None
            self.rects = []
            self.reason = reason

    def set_screens(self, screens):
        if not 0 < len(screens) <= 16 or any(not 8 <= r.width <= 32768 or not 8 <= r.height <= 32768
                or not -100000 <= r.x <= 100000 or not -100000 <= r.y <= 100000 for r in screens):
            raise ValueError("Wayland must report 1–16 usable monitor zones")
        with self.lock:
            self.rects = list(screens)
            self.capture = None

    def activated(self, activation, barrier, point):
        with self.lock:
            if not self.armed or not self.available or barrier is None or point is None:
                return False
            direction, line = barrier
            x, y = point
            if not math.isfinite(x) or not math.isfinite(y):
                return False
            if direction < 2:
                x, y = line[0] - (direction == 1), max(line[1], min(line[3], round(y)))
            else:
                x, y = max(line[0], min(line[2], round(x))), line[1] - (direction == 3)
            if crossing(self.rects, (x, y), EDGE_MOTION[direction], self.corner) != direction:
                return False
            self.capture = activation, direction, (x, y)
            self.capture_deadline = time.monotonic() + CAPTURE_IDLE_TIMEOUT
            return True

    def deactivated(self, activation):
        with self.lock:
            if self.capture and self.capture[0] == activation:
                self.capture = None

    def poll_crossing(self, motion, corner):
        if not self.ready():
            return None
        with self.lock:
            if self.capture is None:
                return None
            _, direction, point = self.capture
            if (-motion[0], motion[0], -motion[1], motion[1])[direction] < 0:
                self.release()
                return None
            if crossing(self.rects, point, motion, corner) != direction:
                return None
            self.capture_deadline = time.monotonic() + CAPTURE_IDLE_TIMEOUT
            return direction, point

    def _submit(self, coroutine):
        try:
            if self.loop and self.loop.is_running():
                return asyncio.run_coroutine_threadsafe(coroutine, self.loop)
        except RuntimeError:
            pass  # The permission session may have closed between checking and scheduling.
        coroutine.close()
        return None

    def set_capture(self, enabled, corner=8):
        enabled = bool(enabled and self.ready())
        with self.lock:
            if not enabled:
                corner = self.corner
            if (enabled, corner) == (self.armed, self.corner):
                return
            self.armed, self.corner = enabled, corner
            if not enabled:
                self.capture = None
        if self.portal:
            self._submit(self.portal.set_capture(enabled, corner))

    def wants_capture(self, corner):
        with self.lock:
            return self.available and self.armed and self.corner == corner

    def release(self):
        with self.lock:
            if self.capture is None:
                return
            activation, _, _ = self.capture
            self.capture = None
        if self.portal:
            self._submit(self.portal.release(activation))

    def place(self, x, y):
        self.session.lock_checked = 0
        if not self.ready() or not any(r.contains(x, y) for r in self.screens()):
            return False
        future = self._submit(self.portal.place(x, y))
        try:
            return bool(future and future.result(timeout=.18) and self.ready())
        except (CancelledError, FutureTimeout, RuntimeError, OSError):
            if future:
                future.cancel()
            return False

    def pointer(self):
        raise RuntimeError("Wayland uses edge events; a global pointer query is unavailable")

    def close(self):
        self.closed = True
        self.available = False
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.task.cancel)
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
