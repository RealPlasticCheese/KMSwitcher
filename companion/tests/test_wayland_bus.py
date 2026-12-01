"""Exercise actual D-Bus request ordering on a private bus, without desktop access."""
import asyncio
import importlib.util
import os
import shutil
import unittest
from unittest.mock import patch


@unittest.skipUnless(os.name != "nt" and shutil.which("dbus-daemon") and importlib.util.find_spec("dbus_next"),
                     "Private Linux D-Bus daemon required")
class BusTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from dbus_next import Message, MessageType, Variant
        from dbus_next.aio import MessageBus
        from kms_companion.wayland_portal import DESTINATION, PATH, PREFIX, PortalConnection
        self.daemon = await asyncio.create_subprocess_exec("dbus-daemon", "--session", "--nofork", "--print-address=1",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        address = (await self.daemon.stdout.readline()).decode().strip()
        if not address:
            _, error = await self.daemon.communicate()
            self.fail("Could not start the private D-Bus daemon: " + error.decode(errors="replace").strip())
        self.environment = patch.dict(os.environ, {"DBUS_SESSION_BUS_ADDRESS": address})
        self.environment.start()
        self.service = await MessageBus(bus_address=address).connect()
        await self.service.request_name(DESTINATION)
        def handle(message):
            if message.message_type != MessageType.METHOD_CALL or message.path != PATH:
                return
            if message.member == "GetAll":
                return Message.new_method_return(message, "a{sv}", [{"version": Variant("u", 1)}])
            if message.member in ("CreateSession", "NoResponse"):
                token = message.body[0]["handle_token"].value
                sender = message.sender.lstrip(":").replace(".", "_")
                path = f"{PATH}/request/{sender}/{token}"
                # Response deliberately arrives before the method return.
                if message.member == "CreateSession":
                    self.service.send(Message.new_signal(path, PREFIX + "Request", "Response", "ua{sv}",
                        [0, {"session_handle": Variant("o", "/test/session")}]))
                return Message.new_method_return(message, "o", [path])
        self.service.add_message_handler(handle)
        self.connection = PortalConnection(lambda *args: None)
        await self.connection.connect()

    async def asyncTearDown(self):
        self.connection.close()
        self.service.disconnect()
        await asyncio.sleep(.01)
        self.daemon.terminate()
        await self.daemon.wait()
        self.environment.stop()

    async def test_response_before_method_reply_is_not_lost(self):
        result = await self.connection.request("RemoteDesktop", "CreateSession", "a{sv}", [{}], timeout=1)
        self.assertEqual(result, {"session_handle": "/test/session"})

    async def test_signals_from_an_untrusted_sender_are_ignored(self):
        from dbus_next import Message, MessageType
        message = Message(path="/test", interface="org.freedesktop.portal.Request", member="Response",
                          message_type=MessageType.SIGNAL, signature="ua{sv}", body=[0, {}], sender=":1.999")
        future = asyncio.get_running_loop().create_future()
        self.connection.pending["/test"] = future
        self.connection._message(message)
        self.assertFalse(future.done())
        future.cancel()

    async def test_missing_response_times_out_and_removes_the_pending_request(self):
        with self.assertRaises(asyncio.TimeoutError):
            await self.connection.request("RemoteDesktop", "NoResponse", "a{sv}", [{}], timeout=.02)
        self.assertEqual(self.connection.pending, {})
