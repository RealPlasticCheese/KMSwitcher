"""Small, optional libei receiver for portal input-capture transport."""
import asyncio
import ctypes as c
import ctypes.util
import os


class CaptureTransport:
    def __init__(self, failed):
        path = ctypes.util.find_library("ei")
        if not path:
            raise RuntimeError("Wayland requires libei (libei on Fedora, libei1 on Debian-based distributions)")
        self.lib = c.CDLL(path)
        self.failed = failed
        self.context = None
        self.fd = None
        self.connected = False
        self.error = None
        pointer = c.c_void_p
        for name, result, arguments in (
                ("ei_new_receiver", pointer, [pointer]),
                ("ei_unref", pointer, [pointer]),
                ("ei_configure_name", None, [pointer, c.c_char_p]),
                ("ei_setup_backend_fd", c.c_int, [pointer, c.c_int]),
                ("ei_get_fd", c.c_int, [pointer]),
                ("ei_dispatch", None, [pointer]),
                ("ei_get_event", pointer, [pointer]),
                ("ei_event_get_type", c.c_int, [pointer]),
                ("ei_event_type_to_string", c.c_char_p, [c.c_int]),
                ("ei_event_get_seat", pointer, [pointer]),
                ("ei_event_unref", pointer, [pointer]),
                ("ei_seat_bind_capabilities", None, [pointer])):
            function = getattr(self.lib, name)
            function.restype, function.argtypes = result, arguments

    def connect(self, fd):
        self.context = self.lib.ei_new_receiver(None)
        if not self.context:
            os.close(fd)
            raise RuntimeError("Cannot create the Wayland input-capture transport")
        self.lib.ei_configure_name(self.context, b"KMSwitcher")
        # libei owns the supplied descriptor and closes it on teardown.
        if self.lib.ei_setup_backend_fd(self.context, fd) != 0:
            raise RuntimeError("Cannot connect the Wayland input-capture transport")
        self.fd = self.lib.ei_get_fd(self.context)
        asyncio.get_running_loop().add_reader(self.fd, self.dispatch)
        self.dispatch()

    def dispatch(self):
        if not self.context:
            return
        self.lib.ei_dispatch(self.context)
        while self.context:
            event = self.lib.ei_get_event(self.context)
            if not event:
                break
            try:
                kind = self.lib.ei_event_type_to_string(self.lib.ei_event_get_type(event))
                if kind == b"EI_EVENT_CONNECT":
                    self.connected = True
                elif kind == b"EI_EVENT_SEAT_ADDED":
                    seat = self.lib.ei_event_get_seat(event)
                    self.lib.ei_seat_bind_capabilities(seat, c.c_int(1), c.c_int(2), c.c_void_p())
                elif kind == b"EI_EVENT_DISCONNECT":
                    self.connected = False
                    self.error = "Wayland input-capture transport disconnected"
                    self.failed(self.error)
            finally:
                self.lib.ei_event_unref(event)

    def close(self):
        if self.fd is not None:
            asyncio.get_running_loop().remove_reader(self.fd)
            self.fd = None
        if self.context:
            self.lib.ei_unref(self.context)
            self.context = None
