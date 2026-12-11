"""Desktop backend tests for environment, readiness and pointer placement."""
from ctypes import wintypes
import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from kms_companion.desktop import ArrivalOutcome, LinuxSession, WindowsDesktop, X11Desktop, _system_environment


class DesktopEnvironmentTests(unittest.TestCase):
    def test_source_process_environment_is_preserved(self):
        environment = dict(DISPLAY=":0", LD_LIBRARY_PATH="/custom/lib")
        with patch.dict(os.environ, environment, clear=True), patch.object(sys, "frozen", False, create=True):
            self.assertEqual(_system_environment(), environment)

    def test_frozen_process_without_original_path_uses_host_defaults(self):
        environment = dict(DISPLAY=":0", DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/1000/bus",
                           LD_LIBRARY_PATH="/app/_internal")
        with patch.dict(os.environ, environment, clear=True), \
             patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", "/app/_internal", create=True):
            result = _system_environment()
            self.assertNotIn("LD_LIBRARY_PATH", result)
            self.assertEqual(result["DISPLAY"], ":0")
            self.assertEqual(result["DBUS_SESSION_BUS_ADDRESS"], environment["DBUS_SESSION_BUS_ADDRESS"])
            self.assertEqual(dict(os.environ), environment)

    def test_nested_frozen_helper_preserves_only_original_host_paths(self):
        original = os.pathsep.join(("/app/_internal", "/custom/lib", "/app/_internal/PySide6/Qt/lib"))
        with patch.dict(os.environ, dict(LD_LIBRARY_PATH="/app/_internal", LD_LIBRARY_PATH_ORIG=original), clear=True), \
             patch.object(sys, "frozen", True, create=True), patch.object(sys, "_MEIPASS", "/app/_internal", create=True):
            result = _system_environment()
        self.assertEqual(result, dict(LD_LIBRARY_PATH="/custom/lib"))


class WindowsArrivalTests(unittest.TestCase):
    def setUp(self):
        self.desktop = WindowsDesktop.__new__(WindowsDesktop)
        self.desktop.w = wintypes
        self.desktop.user = Mock()
        self.desktop.kernel = Mock()
        self.desktop.advapi = Mock()
        self.desktop.ready = Mock(return_value=True)
        self.desktop.pointer = Mock(return_value=(40, 50))
        self.desktop.user.SetCursorPos.return_value = False
        self.desktop.user.GetForegroundWindow.return_value = 10
        self.desktop.user.GetWindowThreadProcessId.side_effect = self._foreground_pid
        self.desktop.kernel.OpenProcess.return_value = 20
        self.desktop.advapi.OpenProcessToken.side_effect = self._open_token
        self.desktop.advapi.GetTokenInformation.side_effect = self._elevated
        for name, value in (("set_last_error", None), ("get_last_error", 5)):
            replacement = patch(f"kms_companion.desktop.ctypes.{name}", return_value=value, create=True)
            setattr(self, name, replacement.start())
            self.addCleanup(replacement.stop)

    @staticmethod
    def _foreground_pid(window, pid):
        pid._obj.value = 11
        return 1

    @staticmethod
    def _open_token(process, access, token):
        token._obj.value = 30
        return True

    @staticmethod
    def _elevated(token, info_class, value, size, returned_size):
        value._obj.value = 1
        return True

    def test_elevated_foreground_allows_arrival_without_moving_pointer(self):
        for error in (5, 0):
            with self.subTest(error=error):
                self.get_last_error.return_value = error
                self.desktop.kernel.CloseHandle.reset_mock()
                self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.UNPLACED)
                closed = [getattr(entry.args[0], "value", entry.args[0])
                          for entry in self.desktop.kernel.CloseHandle.call_args_list]
                self.assertEqual(closed, [30, 20])
        self.desktop.pointer.assert_not_called()

    def test_other_placement_failures_decline_arrival(self):
        self.desktop.advapi.GetTokenInformation.side_effect = None
        self.desktop.advapi.GetTokenInformation.return_value = True
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)
        self.desktop.advapi.GetTokenInformation.side_effect = self._elevated
        self.get_last_error.return_value = 87
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)

    def test_unreadable_token_requires_an_explicit_access_denial(self):
        self.desktop.advapi.OpenProcessToken.side_effect = None
        self.desktop.advapi.OpenProcessToken.return_value = False
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.UNPLACED)
        self.get_last_error.return_value = 0
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)

    def test_focus_or_desktop_change_declines_arrival(self):
        self.desktop.user.GetForegroundWindow.side_effect = [10, 12]
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)
        self.desktop.user.GetForegroundWindow.side_effect = None
        self.desktop.ready.side_effect = [True, False]
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)

    def test_success_still_requires_matching_cursor_position(self):
        self.desktop.user.SetCursorPos.return_value = True
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.REJECTED)
        self.desktop.pointer.return_value = (2, 50)
        self.assertIs(self.desktop.place_arrival(2, 50), ArrivalOutcome.PLACED)
        self.desktop.user.GetForegroundWindow.assert_not_called()

    def test_parking_does_not_accept_a_blocked_cursor_move(self):
        self.assertFalse(self.desktop.place(2, 50))
        self.desktop.user.GetForegroundWindow.assert_not_called()


class X11ReadinessTests(unittest.TestCase):
    def setUp(self):
        self.desktop = X11Desktop.__new__(X11Desktop)
        self.desktop.session = LinuxSession()
        self.environment = dict(DISPLAY=":0", XDG_SESSION_ID="c2", XDG_CURRENT_DESKTOP="X-Cinnamon",
                                LD_LIBRARY_PATH="/app/_internal", LD_LIBRARY_PATH_ORIG="/app/_internal")
        patches = (patch.dict(os.environ, self.environment, clear=True),
                   patch.object(sys, "frozen", True, create=True),
                   patch.object(sys, "_MEIPASS", "/app/_internal", create=True),
                   patch("kms_companion.desktop.time.monotonic", return_value=10))
        for replacement in patches:
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_monitor_and_unlock_queries_use_host_environment(self):
        with patch("kms_companion.desktop.subprocess.check_output", side_effect=[
                "Monitors: 1\n 0: +*HDMI-1 1366/344x768/194+0+0 HDMI-1\n",
                "Active=yes\nLockedHint=no\n", "(false,)\n"]) as output:
            self.assertEqual(self.desktop.screens()[0].width, 1366)
            self.assertTrue(self.desktop.ready())
        self.assertEqual([call.args[0][0] for call in output.call_args_list], ["xrandr", "loginctl", "gdbus"])
        for call in output.call_args_list:
            self.assertNotIn("LD_LIBRARY_PATH", call.kwargs["env"])
            self.assertNotIn("LD_LIBRARY_PATH_ORIG", call.kwargs["env"])
            self.assertEqual(call.kwargs["env"]["XDG_SESSION_ID"], "c2")

    def test_locked_or_inactive_session_is_not_ready(self):
        for info in ("Active=yes\nLockedHint=yes\n", "Active=no\nLockedHint=no\n"):
            with self.subTest(info=info), patch("kms_companion.desktop.subprocess.check_output", return_value=info) as output:
                self.desktop.session.lock_checked = 0
                self.assertFalse(self.desktop.ready())
                output.assert_called_once()

    def test_active_screensaver_is_not_ready(self):
        with patch("kms_companion.desktop.subprocess.check_output", side_effect=["Active=yes\nLockedHint=no\n", "(true,)\n"]):
            self.assertFalse(self.desktop.ready())

    def test_failed_screensaver_query_is_not_ready(self):
        with patch("kms_companion.desktop.subprocess.check_output", side_effect=[
                "Active=yes\nLockedHint=no\n", subprocess.CalledProcessError(127, "gdbus")]):
            self.assertFalse(self.desktop.ready())
