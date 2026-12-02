"""XDG portal sessions and verified cursor arrival for the experimental backend."""
import asyncio
import json
import math
import os
from pathlib import Path
import secrets
import tempfile
import time

from .desktop import _system_environment
from .geometry import Rect
from .wayland import pointer_barriers

DESTINATION = "org.freedesktop.portal.Desktop"
PATH = "/org/freedesktop/portal/desktop"
PREFIX = "org.freedesktop.portal."


class PortalError(RuntimeError):
    def __init__(self, name, message):
        self.name = name
        super().__init__(message)


class PermissionDeclined(RuntimeError):
    pass


def unpack(value):
    if hasattr(value, "signature") and hasattr(value, "value"):
        return unpack(value.value)
    if isinstance(value, dict):
        return {key: unpack(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [unpack(item) for item in value]
    return value


class PortalConnection:
    def __init__(self, signal):
        from dbus_next import Message, MessageType, Variant
        self.Message, self.MessageType, self.Variant = Message, MessageType, Variant
        self.signal = signal
        self.bus = None
        self.owner = None
        self.pending = {}

    async def connect(self):
        from dbus_next.aio import MessageBus
        self.bus = await MessageBus(negotiate_unix_fd=True).connect()
        reply = await self.bus.call(self.Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="GetNameOwner", signature="s", body=[DESTINATION]))
        if reply.message_type == self.MessageType.ERROR:
            # Activate the portal through a read-only property request, then resolve its owner.
            await self.call("org.freedesktop.DBus.Introspectable", "Introspect")
            reply = await self.bus.call(self.Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                interface="org.freedesktop.DBus", member="GetNameOwner", signature="s", body=[DESTINATION]))
        if reply.message_type == self.MessageType.ERROR:
            raise RuntimeError("The desktop portal is unavailable")
        self.owner = reply.body[0]
        self.bus.add_message_handler(self._message)
        await self.bus.call(self.Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="AddMatch", signature="s",
            body=[f"type='signal',sender='{self.owner}'"]))
        await self.bus.call(self.Message(destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
            interface="org.freedesktop.DBus", member="AddMatch", signature="s",
            body=[f"type='signal',sender='org.freedesktop.DBus',interface='org.freedesktop.DBus',member='NameOwnerChanged',arg0='{DESTINATION}'"]))

    def _message(self, message):
        if (message.message_type == self.MessageType.SIGNAL and message.sender == "org.freedesktop.DBus"
                and message.interface == "org.freedesktop.DBus" and message.member == "NameOwnerChanged"
                and message.body[0] == DESTINATION and message.body[1] == self.owner):
            self.signal(PATH, PREFIX + "Session", "OwnerLost", [])
            return
        if message.message_type != self.MessageType.SIGNAL or message.sender != self.owner:
            return
        if message.interface == PREFIX + "Request" and message.member == "Response":
            future = self.pending.get(message.path)
            if future and not future.done():
                future.set_result(unpack(message.body))
        else:
            self.signal(message.path, message.interface, message.member, unpack(message.body))

    async def call(self, interface, member, signature="", body=None, path=PATH):
        reply = await asyncio.wait_for(self.bus.call(self.Message(destination=self.owner or DESTINATION,
            path=path, interface=interface, member=member, signature=signature, body=body or [])), 2)
        if reply.message_type == self.MessageType.ERROR:
            raise PortalError(reply.error_name, f"Wayland {member}: {reply.error_name}: {' '.join(map(str, reply.body))}")
        return reply

    async def request(self, interface, member, signature, body, timeout=120):
        token = "kms" + secrets.token_hex(12)
        next(item for item in body if isinstance(item, dict))["handle_token"] = self.Variant("s", token)
        sender = self.bus.unique_name.lstrip(":").replace(".", "_")
        path = f"{PATH}/request/{sender}/{token}"
        future = asyncio.get_running_loop().create_future()
        self.pending[path] = future
        try:
            reply = await self.call(PREFIX + interface, member, signature, body)
            if reply.body != [path]:
                raise RuntimeError("The portal returned an unexpected request handle")
            response, results = await asyncio.wait_for(future, timeout)
            if response:
                raise PermissionDeclined("Wayland permission was denied or setup was cancelled")
            return results
        finally:
            self.pending.pop(path, None)
            if not future.done() or future.cancelled():
                try:
                    await self.call(PREFIX + "Request", "Close", path=path)
                except (RuntimeError, OSError, asyncio.TimeoutError):
                    pass

    async def properties(self, interface):
        try:
            reply = await self.call("org.freedesktop.DBus.Properties", "GetAll", "s", [PREFIX + interface])
        except PortalError as error:
            if error.name in ("org.freedesktop.DBus.Error.InvalidArgs", "org.freedesktop.DBus.Error.UnknownInterface"):
                return {}
            raise
        return unpack(reply.body[0])

    def close(self):
        for future in self.pending.values():
            if not future.done():
                future.cancel()
        if self.bus:
            self.bus.disconnect()


class WaylandPortal:
    def __init__(self, desktop):
        self.desktop = desktop
        self.connection = PortalConnection(self.signal)
        self.sessions = []
        self.remote = self.capture = None
        self.activation = None
        self.transport = None
        self.processes = []
        self.readers = []
        self.streams = []
        self.cursor = {}
        self.streaming = set()
        self.cursor_changed = asyncio.Event()
        self.guard = asyncio.Lock()
        self.kde = "kde" in os.environ.get("XDG_CURRENT_DESKTOP", "").casefold().split(":")
        self.armed = False
        self.barriers = {}
        self.barrier_corner = None
        self.accepted_barriers = {}
        self.zone_set = None
        self.closing = False
        self.failure = None
        self.token_file = desktop.token_file
        self.tokens = desktop.load_restore_tokens()

    def variants(self, **values):
        return {key: self.connection.Variant(signature, value) for key, (signature, value) in values.items()}

    def fail(self, reason):
        if not self.closing and self.failure is None:
            self.failure = reason
            self.desktop.failed(reason)

    async def probe(self):
        await self.connection.connect()
        properties = {name: await self.connection.properties(name)
                      for name in ("InputCapture", "RemoteDesktop", "ScreenCast")}
        missing = []
        for name, prop, mask in (("InputCapture", "SupportedCapabilities", 2),
                                 ("RemoteDesktop", "AvailableDeviceTypes", 2),
                                 ("ScreenCast", "AvailableCursorModes", 4),
                                 ("ScreenCast", "AvailableSourceTypes", 1)):
            if not properties[name].get(prop, 0) & mask:
                missing.append(f"{name}.{prop}")
        return properties, missing

    def save_token(self, name, response):
        token = response.get("restore_token")
        if token:
            self.tokens[name] = token
        else:
            self.tokens.pop(name, None)
        self.token_file.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(dir=self.token_file.parent, prefix=".wayland-permissions-")
        temporary = Path(name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(self.tokens, stream)
            temporary.replace(self.token_file)
        finally:
            temporary.unlink(missing_ok=True)

    def restore_options(self, name):
        options = self.variants(persist_mode=("u", 2))
        if isinstance(self.tokens.get(name), str):
            options.update(self.variants(restore_token=("s", self.tokens[name])))
        return options

    async def start_permission(self, interface, session, options, token_name):
        try:
            result = await self.connection.request(interface, "Start", "osa{sv}", [session, "", options])
        except PermissionDeclined:
            # A later helper startup should wait for an explicit setup after a declined prompt.
            if token_name in self.tokens:
                self.save_token(token_name, {})
            raise
        self.save_token(token_name, result)
        return result

    async def start(self, restoring=False):
        properties, missing = await self.probe()
        if missing:
            raise RuntimeError("Wayland desktop missing required support: " + ", ".join(missing))
        remote_version = properties["RemoteDesktop"].get("version", 0)
        capture_version = properties["InputCapture"].get("version", 0)
        if restoring and (min(remote_version, capture_version) < 2 or not all(
                isinstance(self.tokens.get(name), str) and self.tokens[name] for name in ("remote", "capture"))):
            raise RuntimeError("Wayland permissions need to be renewed in Desk layout")
        from .wayland_ei import CaptureTransport
        self.transport = CaptureTransport(self.fail)
        helper = Path(__file__).with_name("kms-wayland-cursor")
        if not helper.is_file():
            raise RuntimeError("Wayland cursor verifier is missing; build scripts/build-wayland-helper.py into companion/kms_companion/kms-wayland-cursor")
        result = await self.connection.request("RemoteDesktop", "CreateSession", "a{sv}",
            [self.variants(session_handle_token=("s", "kms" + secrets.token_hex(12)))])
        self.remote = result["session_handle"]; self.sessions.append(self.remote)
        options = self.variants(types=("u", 2))
        if remote_version >= 2:
            options.update(self.restore_options("remote"))
        await self.connection.request("RemoteDesktop", "SelectDevices", "oa{sv}", [self.remote, options])
        await self.connection.request("ScreenCast", "SelectSources", "oa{sv}",
            [self.remote, self.variants(types=("u", 1), multiple=("b", True), cursor_mode=("u", 4))])
        result = await self.start_permission("RemoteDesktop", self.remote, {}, "remote")
        if not result.get("devices", 0) & 2:
            raise RuntimeError("Wayland pointer-control permission was not granted")
        self.streams = result.get("streams", [])
        if capture_version >= 2:
            reply = await self.connection.call(PREFIX + "InputCapture", "CreateSession2", "a{sv}",
                [self.variants(session_handle_token=("s", "kms" + secrets.token_hex(12)))])
            self.capture = unpack(reply.body[0])["session_handle"]; self.sessions.append(self.capture)
            options = self.restore_options("capture")
            options.update(self.variants(capabilities=("u", 2)))
            result = await self.start_permission("InputCapture", self.capture, options, "capture")
        else:
            result = await self.connection.request("InputCapture", "CreateSession", "sa{sv}",
                ["", self.variants(session_handle_token=("s", "kms" + secrets.token_hex(12)), capabilities=("u", 2))])
            self.capture = result["session_handle"]; self.sessions.append(self.capture)
        if not result.get("capabilities", 0) & 2:
            raise RuntimeError("Wayland edge-capture permission was not granted")
        zones = await self.connection.request("InputCapture", "GetZones", "oa{sv}", [self.capture, {}])
        screens = [Rect(x, y, w, h) for w, h, x, y in zones["zones"]]
        self.zone_set = zones["zone_set"]
        self.desktop.set_screens(screens)
        mapped = []
        for node, info in self.streams:
            if "position" not in info or "size" not in info or info.get("source_type", 1) != 1:
                raise RuntimeError("Wayland screen streams must provide monitor position and logical size")
            rect = Rect(*info["position"], *info["size"])
            if rect not in screens or rect in [item[2] for item in mapped]:
                if "remote" in self.tokens:
                    self.save_token("remote", {})
                raise RuntimeError("Wayland capture zones and screen streams use incompatible coordinates")
            mapped.append((node, info, rect))
        if len(mapped) != len(screens):
            if "remote" in self.tokens:
                self.save_token("remote", {})
            raise RuntimeError("Select every monitor so Wayland can verify pointer arrival across the desktop")
        self.streams = mapped
        reply = await self.connection.call(PREFIX + "InputCapture", "ConnectToEIS", "oa{sv}", [self.capture, {}])
        self.transport.connect(reply.unix_fds[reply.body[0]])
        for node, info, rect in self.streams:
            reply = await self.connection.call(PREFIX + "ScreenCast", "OpenPipeWireRemote", "oa{sv}", [self.remote, {}])
            fd = reply.unix_fds[reply.body[0]]
            try:
                target = f"serial:{info['pipewire-serial']}" if "pipewire-serial" in info else str(node)
                process = await asyncio.create_subprocess_exec(str(helper), str(fd), target,
                    pass_fds=(fd,), env=_system_environment(), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            finally:
                os.close(fd)
            self.processes.append(process)
            self.readers.append(asyncio.create_task(self.read_cursor(process, node, rect)))
        deadline = time.monotonic() + 5
        while len(self.streaming) != len(mapped) or not self.transport.connected:
            if (time.monotonic() > deadline or self.transport.error or self.failure
                    or any(p.returncode is not None for p in self.processes)):
                raise RuntimeError("Wayland cursor-verification streams did not start")
            await asyncio.sleep(.02)
        if self.failure:
            raise RuntimeError(self.failure)

    async def read_cursor(self, process, node, rect):
        try:
            while line := await process.stdout.readline():
                event = json.loads(line)
                if event.get("stream"):
                    self.streaming.add(node)
                elif event.get("hidden"):
                    self.cursor.pop(node, None)
                elif "x" in event and "y" in event:
                    captured = event.get("time", -1)
                    if (not isinstance(captured, (int, float)) or not math.isfinite(captured)
                            or not 0 <= time.monotonic() - captured < 5):
                        self.cursor.pop(node, None)
                        continue
                    self.cursor[node] = (rect.x + event["x"] * rect.width,
                                         rect.y + event["y"] * rect.height, captured)
                self.cursor_changed.set()
            self.fail("Wayland cursor-verification stream disconnected; run setup again")
        except (TypeError, ValueError, OSError) as error:
            self.fail(f"Wayland cursor metadata failed: {error}")

    def signal(self, path, interface, member, body):
        if self.closing:
            return
        if interface == PREFIX + "Session" and member == "OwnerLost":
            self.fail("Wayland desktop portal restarted; run setup again")
        elif interface == PREFIX + "Session" and member == "Closed" and path in self.sessions:
            self.fail("Wayland permission session ended; run setup again")
        elif interface == PREFIX + "InputCapture" and body and body[0] == self.capture:
            if member == "Activated":
                activation = body[1].get("activation_id")
                if activation is None:
                    self.fail("Wayland did not identify the active input capture")
                    return
                self.activation = activation
                barrier = self.barriers.get(body[1].get("barrier_id")) if self.armed else None
                if not self.desktop.activated(activation, barrier, body[1].get("cursor_position")):
                    asyncio.create_task(self.release(activation))
            elif member == "Deactivated":
                activation = body[1].get("activation_id")
                if activation == self.activation:
                    self.activation = None
                self.desktop.deactivated(activation)
            elif member == "Disabled":
                self.armed = False
                self.desktop.deactivated(self.activation)
                self.activation = None
            elif member == "ZonesChanged":
                self.fail("Wayland display geometry changed; run setup again to rebuild sessions")

    async def release(self, activation):
        if not self.closing and self.capture and self.activation == activation:
            self.activation = None
            try:
                await self.connection.call(PREFIX + "InputCapture", "Release", "oa{sv}",
                    [self.capture, self.variants(activation_id=("u", activation))])
            except (RuntimeError, OSError, asyncio.TimeoutError) as error:
                self.fail(f"Wayland capture could not be released: {error}")

    async def replace_barriers(self, candidates):
        barriers = [self.variants(barrier_id=("u", identifier), position=("(iiii)", list(line)))
                    for identifier, (_, line) in candidates.items()]
        result = await self.connection.request("InputCapture", "SetPointerBarriers", "oa{sv}aa{sv}u",
            [self.capture, {}, barriers, self.zone_set], timeout=2)
        self.desktop.deactivated(self.activation)
        self.activation = None
        failed = result.get("failed_barriers", [])
        return {identifier: barrier for identifier, barrier in candidates.items() if identifier not in failed}

    async def disarm(self):
        if not self.armed and self.activation is None:
            return
        self.armed = False
        if self.kde:
            # KDE can acknowledge Disable while leaving KWin armed. Replacing
            # the barriers with an empty set suspends capture and removes the triggers.
            self.barriers = await self.replace_barriers({})
        else:
            await self.connection.call(PREFIX + "InputCapture", "Disable", "oa{sv}", [self.capture, {}])
            self.desktop.deactivated(self.activation)
            self.activation = None

    async def set_capture(self, enabled, corner):
        async with self.guard:
            if self.closing or self.failure or not self.capture:
                return
            try:
                if not enabled:
                    await self.disarm()
                    return
                if not self.desktop.wants_capture(corner):
                    return
                barrier_corner = 0 if self.kde else corner
                if self.barrier_corner != barrier_corner:
                    await self.disarm()
                    screens = self.desktop.screens()
                    candidates = pointer_barriers(screens, barrier_corner)
                    accepted = await self.replace_barriers(candidates)
                    if barrier_corner and accepted != candidates:
                        accepted = await self.replace_barriers(pointer_barriers(screens, 0))
                    if candidates and not accepted:
                        raise RuntimeError("Wayland rejected all usable screen-edge barriers")
                    self.barrier_corner = barrier_corner
                    self.barriers = self.accepted_barriers = accepted
                elif not self.barriers and self.accepted_barriers:
                    self.barriers = await self.replace_barriers(self.accepted_barriers)
                    if not self.barriers:
                        raise RuntimeError("Wayland rejected all usable screen-edge barriers")
                if self.barriers and not self.armed and not self.failure and self.desktop.wants_capture(corner):
                    await self.connection.call(PREFIX + "InputCapture", "Enable", "oa{sv}", [self.capture, {}])
                    self.armed = True
            except (RuntimeError, OSError, asyncio.TimeoutError) as error:
                self.fail(str(error) or "Wayland screen-edge capture timed out")

    async def place(self, x, y):
        # An arrival timeout must not cancel the release of local desktop input.
        await asyncio.shield(self.set_capture(False, self.desktop.corner))
        target = next(((node, rect) for node, _, rect in self.streams if rect.contains(x, y)), None)
        if target is None or not self.desktop.ready():
            return False
        node, rect = target
        before = time.monotonic()
        await self.connection.call(PREFIX + "RemoteDesktop", "NotifyPointerMotionAbsolute", "oa{sv}udd",
            [self.remote, {}, node, float(x - rect.x), float(y - rect.y)])
        deadline = before + .12
        while self.desktop.ready():
            observed = self.cursor.get(node)
            if observed and observed[2] >= before and abs(observed[0] - x) <= 1 and abs(observed[1] - y) <= 1:
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            self.cursor_changed.clear()
            try:
                await asyncio.wait_for(self.cursor_changed.wait(), remaining)
            except asyncio.TimeoutError:
                return False
        return False

    async def parking_pointer(self):
        # Releasing capture may leave the cursor hidden in the stream until its next frame.
        deadline = time.monotonic() + .07
        while not self.closing and not self.failure:
            now = time.monotonic()
            latest = max(self.cursor.values(), key=lambda sample: sample[2], default=None)
            # The pointer can be stationary on the edge during up to two seconds of edge pressure.
            if latest and 0 <= now - latest[2] <= 3:
                return latest[:2]
            if now >= deadline:
                break
            self.cursor_changed.clear()
            try:
                await asyncio.wait_for(self.cursor_changed.wait(), deadline - now)
            except asyncio.TimeoutError:
                break
        return None

    async def close(self):
        self.closing = True
        # Tear down input capture before waiting for unrelated PipeWire processes.
        if self.transport:
            self.transport.close()
        for session in reversed(self.sessions):
            try:
                await self.connection.call(PREFIX + "Session", "Close", path=session)
            except (RuntimeError, OSError, asyncio.TimeoutError):
                pass
        self.connection.close()
        for task in self.readers:
            task.cancel()
        if self.readers:
            await asyncio.gather(*self.readers, return_exceptions=True)
        for process in self.processes:
            if process.returncode is None:
                try:
                    process.terminate()
                except ProcessLookupError:
                    pass
                try:
                    await asyncio.wait_for(process.wait(), 1)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
