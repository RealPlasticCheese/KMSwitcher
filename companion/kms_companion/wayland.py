"""Experimental Wayland desktop boundary; portal I/O stays off the HID worker."""
import asyncio
from concurrent.futures import CancelledError, TimeoutError as FutureTimeout
import json
import math
from pathlib import Path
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
        from .agent import config_directory
        from .desktop import LinuxSession
        self.token_file = Path(directory or config_directory()) / "wayland-permissions.json"
        self.portal_factory = portal_factory
        self.session = LinuxSession()
        self.session_ready = session_ready or self.session.ready
        self.lock = threading.RLock()
        self.rects = []
        self.reason = "Wayland permission required. Enable Wayland switching in Desk layout."
        self.setup_state = "required"
        self.restore_attempted = False
        self.available = False
        self.loop = None
        self.portal = None
        self.thread = None
        self.capture = None
        self.capture_deadline = 0
        self.armed = False
        self.corner = 8
        self.closed = False
        self.session_failed = False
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

    def load_restore_tokens(self):
        try:
            tokens = json.loads(self.token_file.read_text(encoding="utf-8"))
            if isinstance(tokens, dict):
                return tokens
        except (OSError, ValueError):
            pass
        return {}

    def restore(self):
        if self.restore_attempted or not self.session_ready():
            return
        self.restore_attempted = True
        tokens = self.load_restore_tokens()
        if all(isinstance(tokens.get(name), str) and tokens[name] for name in ("remote", "capture")):
            self.setup(restoring=True)

    def setup(self, restoring=False):
        with self.lock:
            if self.thread and self.thread.is_alive():
                if self.setup_state == "reconnect" and not self.session_failed and self.loop:
                    self.set_switching_status("requesting", "Waiting for Wayland permission")
                    self.loop.call_soon_threadsafe(self.portal.request_reconnect)
                return {"reason": self.reason}
            self.restore_attempted = True
            self.closed = False
            self.session_failed = False
            self.set_switching_status("restoring" if restoring else "requesting",
                                      "Restoring Wayland permissions" if restoring else "Waiting for Wayland permission")
            self.thread = threading.Thread(target=self._run, args=(restoring,), daemon=True, name="kms-wayland")
            self.thread.start()
            return {"reason": self.reason}

    def _run(self, restoring):
        async def run():
            try:
                self.task = asyncio.current_task()
                from .wayland_portal import WaylandPortal
                self.loop = asyncio.get_running_loop()
                self.portal = (self.portal_factory or WaylandPortal)(self)
                await self.portal.start(restoring=restoring)
                while not self.closed and not self.session_failed:
                    await self.portal.refresh_display()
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

    def set_switching_status(self, state, reason):
        with self.lock:
            self.available = state == "granted"
            if not self.available:
                self.armed = False
                self.capture = None
            self.setup_state = state
            self.reason = reason

    def failed(self, reason):
        with self.lock:
            self.session_failed = True
            self.rects = []
            self.set_switching_status("reconnect", reason)

    def set_screens(self, screens):
        if len(screens) > 16 or any(not 8 <= r.width <= 32768 or not 8 <= r.height <= 32768
                or not -100000 <= r.x <= 100000 or not -100000 <= r.y <= 100000 for r in screens):
            raise ValueError("Wayland reported invalid monitor zones")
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
        return bool(self._portal_result(self.portal.place(x, y), .18) and self.ready())

    def parking_pointer(self):
        """Read the last visible cursor position from the authorized monitor streams."""
        if self.ready():
            return self._portal_result(self.portal.parking_pointer(), .1)
        return None

    def _portal_result(self, coroutine, timeout):
        future = self._submit(coroutine)
        try:
            return future.result(timeout=timeout) if future else None
        except (CancelledError, FutureTimeout, RuntimeError, OSError):
            if future:
                future.cancel()
            return None

    def pointer(self):
        raise RuntimeError("Wayland uses edge events; a global pointer query is unavailable")

    def close(self):
        self.closed = True
        self.available = False
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self.task.cancel)
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=2)
