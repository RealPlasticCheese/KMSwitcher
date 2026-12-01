"""Wayland lifecycle and handoff contracts, independent of a running compositor."""
import asyncio
import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from kms_companion.geometry import Rect
from kms_companion.wayland import WaylandDesktop, pointer_barriers


class BarrierTests(unittest.TestCase):
    def test_offset_monitors_exclude_internal_seams_and_corner_pixels(self):
        screens = [Rect(-100, 100, 100, 100), Rect(0, 0, 200, 200)]
        barriers = list(pointer_barriers(screens, 8).values())
        self.assertIn((2, (-92, 100, -9, 100)), barriers)
        self.assertIn((0, (0, 8, 0, 99)), barriers)
        self.assertFalse(any(direction == 1 and line[0] == 0 for direction, line in barriers))
        self.assertFalse(any(direction == 0 and line[0] == 0 and line[3] > 99 for direction, line in barriers))
        self.assertEqual(pointer_barriers([Rect(0, 0, 8, 8)], 8), {})


class FakePortal:
    def __init__(self, desktop):
        self.desktop = desktop
        self.closed = False
        self.releases = 0
        self.placements = []
        self.accept = True

    async def start(self):
        self.desktop.set_screens([Rect(-100, 0, 100, 100)])

    async def close(self): self.closed = True
    async def release(self): self.releases += 1
    async def set_capture(self, enabled, corner): pass
    async def place(self, x, y):
        self.placements.append((x, y))
        return self.accept


class DesktopTests(unittest.TestCase):
    def wait_until(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(predicate())

    def make_desktop(self):
        desktop = WaylandDesktop(portal_factory=FakePortal, session_ready=lambda: True)
        self.addCleanup(desktop.close)
        self.assertFalse(desktop.ready())
        self.assertIsNone(desktop.thread)  # Starting the companion never opens permission dialogs.
        desktop.setup()
        self.wait_until(desktop.ready)
        return desktop

    def test_permission_setup_placement_and_shutdown(self):
        desktop = self.make_desktop()
        self.assertTrue(desktop.place(-50, 50))
        self.assertFalse(desktop.place(50, 50))
        desktop.portal.accept = False
        self.assertFalse(desktop.place(-50, 50))
        desktop.session_ready = lambda: False
        desktop.portal.accept = True
        self.assertFalse(desktop.ready())
        self.assertFalse(desktop.place(-50, 50))
        desktop.close()
        self.assertTrue(desktop.portal.closed)
        self.assertFalse(desktop.thread.is_alive())

    def test_captured_edge_is_used_without_a_global_pointer_query_and_reverse_motion_releases(self):
        desktop = self.make_desktop()
        desktop.set_capture(True, 8)
        identifier = next(key for key, value in pointer_barriers(desktop.screens(), 8).items() if value[0] == 1)
        desktop.activated(11, identifier, (30, 50))  # Fast motion overshoots the barrier.
        self.assertEqual(desktop.poll_crossing((5, 0), 8), (1, (-1, 50)))
        self.assertIsNone(desktop.poll_crossing((-1, 0), 8))
        self.wait_until(lambda: desktop.portal.releases > 0)
        self.assertIsNone(desktop.capture)
        desktop.failed("Permission revoked")
        self.assertFalse(desktop.ready())
        self.assertIsNone(desktop.poll_crossing((5, 0), 8))

    def test_stopping_during_a_permission_prompt_cancels_setup(self):
        class WaitingPortal(FakePortal):
            async def start(self): await asyncio.Future()
        desktop = WaylandDesktop(portal_factory=WaitingPortal, session_ready=lambda: True)
        self.addCleanup(desktop.close)
        desktop.setup()
        self.wait_until(lambda: desktop.portal is not None)
        desktop.close()
        self.assertFalse(desktop.thread.is_alive())
        self.assertTrue(desktop.portal.closed)

    def test_wayland_factory_never_uses_xwayland(self):
        from kms_companion.desktop import create_desktop
        with patch("kms_companion.desktop.sys.platform", "linux"), patch.dict(os.environ, {"XDG_SESSION_TYPE": "wayland"}):
            self.assertIsInstance(create_desktop(), WaylandDesktop)

    def test_desktop_diagnostic_does_not_open_a_permission_session(self):
        from kms_companion.cli import execute, parser
        desktop = WaylandDesktop(session_ready=lambda: True)
        with patch("kms_companion.desktop.create_desktop", return_value=desktop):
            result = execute(parser().parse_args(["desktop"]))
        self.assertFalse(result["ready"])
        self.assertIsNone(result["pointer"])
        self.assertIsNone(desktop.thread)


@unittest.skipUnless(importlib.util.find_spec("dbus_next"), "Optional Linux D-Bus dependency not installed")
class PortalTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from kms_companion.wayland_portal import WaylandPortal
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.desktop = WaylandDesktop(directory=self.directory.name, session_ready=lambda: True)
        self.desktop.set_screens([Rect(-200, -100, 200, 100)])
        self.desktop.available = True
        self.portal = WaylandPortal(self.desktop)
        self.portal.streams = [(42, {}, self.desktop.screens()[0])]
        self.portal.remote = "/test/remote"
        self.calls = []
        async def call(*args, **kwargs):
            self.calls.append(args)
        self.portal.connection.call = call

    async def test_placement_requires_fresh_matching_cursor_metadata(self):
        self.portal.cursor[42] = (-150, -50, time.monotonic() - 1)
        self.assertFalse(await self.portal.place(-150, -50))
        async def cursor_update():
            await asyncio.sleep(.01)
            self.portal.cursor[42] = (-150.2, -49.8, time.monotonic())
            self.portal.cursor_changed.set()
        task = asyncio.create_task(cursor_update())
        self.assertTrue(await self.portal.place(-150, -50))
        await task
        self.assertEqual(self.calls[-1][-1], ["/test/remote", {}, 42, 50.0, 50.0])

    async def test_wrong_position_hidden_cursor_and_revocation_never_acknowledge_arrival(self):
        async def wrong_position():
            await asyncio.sleep(.01)
            self.portal.cursor[42] = (-140, -50, time.monotonic())
            self.portal.cursor_changed.set()
        task = asyncio.create_task(wrong_position())
        self.assertFalse(await self.portal.place(-150, -50))
        await task
        self.portal.cursor.clear()
        self.assertFalse(await self.portal.place(-150, -50))
        self.desktop.failed("Permission revoked")
        self.assertFalse(await self.portal.place(-150, -50))

    async def test_unknown_coordinates_are_rejected_before_sending_input(self):
        self.assertFalse(await self.portal.place(10, 10))
        self.assertEqual(self.calls, [])

    async def test_monitor_changes_and_permission_revocation_withdraw_readiness(self):
        from kms_companion.wayland_portal import PREFIX
        self.portal.capture = "/test/capture"
        self.portal.sessions = [self.portal.remote, self.portal.capture]
        self.portal.signal("/portal", PREFIX + "InputCapture", "ZonesChanged", [self.portal.capture, {}])
        self.assertFalse(self.desktop.ready())
        self.assertIn("geometry changed", self.desktop.reason)
        self.desktop.available = True
        self.portal.signal(self.portal.remote, PREFIX + "Session", "Closed", [])
        self.assertFalse(self.desktop.ready())

    async def test_restore_tokens_are_rotated_and_not_saved_when_portal_declines_persistence(self):
        self.portal.save_token("remote", {"restore_token": "one"})
        self.portal.save_token("remote", {"restore_token": "two"})
        self.assertEqual(self.portal.token_file.stat().st_mode & 0o777, 0o600)
        self.assertIn('"two"', Path(self.portal.token_file).read_text())
        self.assertNotIn('"one"', Path(self.portal.token_file).read_text())
        self.portal.save_token("remote", {})
        self.assertEqual(Path(self.portal.token_file).read_text(), "{}")

    async def test_probe_reports_each_required_missing_capability(self):
        async def connect(): pass
        async def properties(name): return {}
        self.portal.connection.connect = connect
        self.portal.connection.properties = properties
        _, missing = await self.portal.probe()
        self.assertEqual(len(missing), 4)
        self.assertIn("InputCapture.SupportedCapabilities", missing)
