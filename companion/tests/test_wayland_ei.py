"""Exercise the real optional libei ABI and descriptor ownership without a compositor."""
import asyncio
import ctypes.util
import os
import socket
import unittest


@unittest.skipUnless(os.name != "nt" and ctypes.util.find_library("ei"), "Optional system libei required")
class TransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_socket_disconnect_is_reported_and_descriptor_is_owned_until_close(self):
        from kms_companion.wayland_ei import CaptureTransport
        failures = []
        transport = CaptureTransport(failures.append)
        self.addCleanup(transport.close)
        client, server = socket.socketpair()
        descriptor = client.detach()
        transport.connect(descriptor)
        os.fstat(descriptor)
        server.close()
        for _ in range(40):
            if failures:
                break
            await asyncio.sleep(.005)
        self.assertTrue(failures)
        self.assertFalse(transport.connected)
        transport.close()
        with self.assertRaises(OSError):
            os.fstat(descriptor)
