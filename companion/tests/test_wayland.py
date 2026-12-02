"""Wayland lifecycle and handoff contracts, independent of a running compositor."""
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import AsyncMock, patch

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
        self.releases = []
        self.placements = []
        self.accept = True

    async def start(self, restoring=False):
        self.restoring = restoring
        self.desktop.set_screens([Rect(-100, 0, 100, 100)])

    async def close(self): self.closed = True
    async def release(self, activation): self.releases.append(activation)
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
        self.assertIsNone(desktop.thread)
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

    def test_saved_grants_restore_once_when_the_session_unlocks(self):
        with tempfile.TemporaryDirectory() as directory:
            unlocked = False
            desktop = WaylandDesktop(directory, portal_factory=FakePortal, session_ready=lambda: unlocked)
            self.addCleanup(desktop.close)
            desktop.token_file.write_text(json.dumps({"remote": "remote-token", "capture": "capture-token"}))
            desktop.restore()
            self.assertIsNone(desktop.thread)
            unlocked = True
            desktop.restore()
            self.wait_until(desktop.ready)
            self.assertTrue(desktop.portal.restoring)
            self.assertEqual(desktop.setup_state, "granted")
            desktop.failed("Permission revoked")
            self.wait_until(lambda: not desktop.thread.is_alive())
            thread = desktop.thread
            desktop.restore()
            self.assertIs(desktop.thread, thread)
            self.assertEqual(desktop.setup_state, "reconnect")

    def test_first_run_or_partial_grant_waits_for_explicit_setup(self):
        for tokens in (None, {"remote": "remote-token"}):
            with self.subTest(tokens=tokens), tempfile.TemporaryDirectory() as directory:
                desktop = WaylandDesktop(directory, portal_factory=FakePortal, session_ready=lambda: True)
                self.addCleanup(desktop.close)
                if tokens:
                    desktop.token_file.write_text(json.dumps(tokens))
                desktop.restore()
                self.assertIsNone(desktop.thread)
                self.assertEqual(desktop.setup_state, "required")

    def test_captured_edge_is_used_without_a_global_pointer_query_and_reverse_motion_releases(self):
        desktop = self.make_desktop()
        desktop.set_capture(True, 8)
        barrier = next(edge for edge in pointer_barriers(desktop.screens(), 8).values() if edge[0] == 1)
        desktop.activated(11, barrier, (30, 50))  # Fast motion overshoots the barrier.
        self.assertEqual(desktop.poll_crossing((5, 0), 8), (1, (-1, 50)))
        self.assertIsNone(desktop.poll_crossing((-1, 0), 8))
        self.wait_until(lambda: desktop.portal.releases == [11])
        self.assertIsNone(desktop.capture)
        desktop.failed("Permission revoked")
        self.assertFalse(desktop.ready())
        self.assertIsNone(desktop.poll_crossing((5, 0), 8))

    def test_idle_capture_expires_while_the_worker_waits_for_session_status(self):
        desktop = self.make_desktop()
        desktop.set_capture(True, 8)
        barrier = next(edge for edge in pointer_barriers(desktop.screens(), 0).values() if edge[0] == 1)
        self.assertTrue(desktop.activated(12, barrier, (0, 50)))
        checking, unblock = threading.Event(), threading.Event()

        def slow_session_check():
            checking.set()
            return unblock.wait(2)

        desktop.session_ready = slow_session_check
        worker = threading.Thread(target=desktop.poll_crossing, args=((1, 0), 8))
        worker.start()
        try:
            self.assertTrue(checking.wait(1))
            self.wait_until(lambda: desktop.portal.releases == [12])
            self.assertIsNone(desktop.capture)
            self.assertTrue(worker.is_alive())
        finally:
            unblock.set()
            worker.join(2)

    def test_stopping_during_a_permission_prompt_cancels_setup(self):
        class WaitingPortal(FakePortal):
            async def start(self, restoring=False): await asyncio.Future()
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
        from kms_companion.wayland_portal import PREFIX, WaylandPortal
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.desktop = WaylandDesktop(directory=self.directory.name, session_ready=lambda: True)
        self.desktop.set_screens([Rect(-200, -100, 200, 100)])
        self.desktop.available = True
        self.portal = WaylandPortal(self.desktop)
        self.capture_interface = PREFIX + "InputCapture"
        self.portal.capture = "/test/capture"
        self.portal.zone_set = 17
        self.portal.streams = [(42, {}, self.desktop.screens()[0])]
        self.portal.remote = "/test/remote"
        self.calls = []
        async def call(*args, **kwargs):
            self.calls.append(args)
        self.portal.connection.call = call

    async def test_kde_clears_and_rearms_full_edges_with_corner_exclusion_enabled(self):
        self.portal.kde = True
        # The compositor rejects one of the partial outer edges between offset monitors.
        self.desktop.set_screens([Rect(-100, 100, 100, 100), Rect(0, 0, 200, 200)])
        candidates = pointer_barriers(self.desktop.screens(), 0)
        rejected = next(key for key, edge in candidates.items() if edge == (0, (0, 0, 0, 99)))
        self.portal.connection.request = AsyncMock(side_effect=[
            {"failed_barriers": [rejected]}, {}, {},
        ])

        self.desktop.set_capture(True, 8)
        await self.portal.set_capture(True, 8)
        accepted = {key: edge for key, edge in candidates.items() if key != rejected}
        self.assertEqual(self.portal.barriers, accepted)
        self.desktop.set_capture(False)
        await self.portal.set_capture(False, 8)
        self.assertFalse(self.portal.armed)
        self.assertEqual(self.portal.barriers, {})
        self.desktop.set_capture(True, 8)
        await self.portal.set_capture(True, 8)
        self.assertTrue(self.portal.armed)
        self.assertEqual(self.portal.barriers, accepted)

        requests = self.portal.connection.request.call_args_list
        self.assertEqual([request.args[1] for request in requests], ["SetPointerBarriers"] * 3)
        offered = [{b["barrier_id"].value: tuple(b["position"].value) for b in request.args[3][2]}
                   for request in requests]
        self.assertEqual(offered, [
            {key: edge[1] for key, edge in candidates.items()}, {},
            {key: edge[1] for key, edge in accepted.items()},
        ])
        self.assertEqual([call[1] for call in self.calls], ["Enable", "Enable"])

    async def test_kde_corner_is_released_and_an_old_signal_cannot_cancel_the_next_crossing(self):
        self.portal.kde = True
        self.portal.connection.request = AsyncMock(return_value={})
        self.desktop.set_capture(True, 8)
        await self.portal.set_capture(True, 8)
        right = next(key for key, edge in self.portal.barriers.items() if edge[0] == 1)

        def signal(member, **options):
            self.portal.signal("/portal", self.capture_interface, member, [self.portal.capture, options])

        signal("Activated", activation_id=9, barrier_id=right, cursor_position=(0, -98))
        await asyncio.sleep(0)
        self.assertIsNone(self.desktop.capture)
        self.assertEqual(self.calls[-1][1], "Release")
        self.assertEqual(self.calls[-1][-1][1]["activation_id"].value, 9)

        signal("Activated", activation_id=10, barrier_id=right, cursor_position=(0, -50))
        signal("Deactivated", activation_id=9)
        await self.portal.release(9)
        self.assertEqual(self.portal.activation, 10)
        self.assertEqual(self.desktop.poll_crossing((3, 0), 8), (1, (-1, -50)))

    async def test_gnome_disarms_without_replacing_configured_barriers(self):
        self.portal.kde = False
        self.portal.connection.request = AsyncMock(return_value={})
        self.desktop.set_capture(True, 8)
        await self.portal.set_capture(True, 8)
        self.assertEqual(self.portal.barriers, pointer_barriers(self.desktop.screens(), 8))
        self.desktop.set_capture(False)
        await self.portal.set_capture(False, 8)
        self.desktop.set_capture(True, 8)
        await self.portal.set_capture(True, 8)
        self.portal.connection.request.assert_awaited_once()
        self.assertEqual([call[1] for call in self.calls], ["Enable", "Disable", "Enable"])

    async def test_restore_does_not_prompt_if_portal_cannot_restore_both_sessions(self):
        self.portal.tokens = {"remote": "remote-token", "capture": "capture-token"}
        self.portal.probe = AsyncMock(return_value=(
            {"RemoteDesktop": {"version": 2}, "InputCapture": {"version": 1}}, []))
        self.portal.connection.request = AsyncMock()
        with self.assertRaisesRegex(RuntimeError, "permissions need to be renewed"):
            await self.portal.start(restoring=True)
        self.portal.connection.request.assert_not_awaited()

    async def test_declined_prompt_drops_only_its_restore_token(self):
        from kms_companion.wayland_portal import PermissionDeclined
        self.portal.save_token("remote", {"restore_token": "remote-token"})
        self.portal.save_token("capture", {"restore_token": "capture-token"})
        self.portal.connection.request = AsyncMock(side_effect=PermissionDeclined("Cancelled"))
        with self.assertRaises(PermissionDeclined):
            await self.portal.start_permission("InputCapture", self.portal.capture, {}, "capture")
        self.assertEqual(self.desktop.load_restore_tokens(), {"remote": "remote-token"})

    async def test_parking_waits_for_visible_cursor_metadata_after_capture(self):
        self.portal.cursor[42] = (-150, -50, time.monotonic() - 4)
        parking = asyncio.create_task(self.portal.parking_pointer())
        await asyncio.sleep(0)
        self.assertFalse(parking.done())
        self.portal.cursor[42] = (-149, -51, time.monotonic())
        self.portal.cursor_changed.set()
        self.assertEqual(await parking, (-149, -51))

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
