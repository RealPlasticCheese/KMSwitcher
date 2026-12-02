# Experimental Wayland automatic switching

The Wayland companion backend is opt-in and experimental. Real GNOME/KDE Wayland
handoffs have **not been validated**. Windows and Linux X11 remain the established
backends. Ordinary USB keyboard/mouse operation and manual dongle selection do not
depend on this backend.

## Setup

1. [Install Companion](installing.md#linux), log into a Wayland desktop and
   start KMSwitcher from the application menu as your desktop user.
2. Run `kmswitcher wayland check` to inspect the required portal capabilities.
   This is read-only and does not request permission or move the pointer.
3. Open **Desk layout** and choose **Enable Wayland switching**, or run
   `kmswitcher wayland setup` with the background helper running.
4. Grant pointer-control and edge-capture access in the desktop's permission
   dialogs. Select **every monitor** when asked which screens to share.
5. Check `kmswitcher status`. The backend must report
   `Linux Wayland (experimental)` and a ready desktop before automatic switching
   can be offered to the controller. Save station placement as usual.

On first use, KMSwitcher waits for you to enable Wayland switching. When both grants
have been remembered, the helper tries to restore them once after startup while
automatic switching is enabled and the desktop is unlocked. The desktop may ask
again if a saved grant is stale. If you decline, use **Reconnect Wayland switching**
when you are ready to grant access again. The read-only `desktop` diagnostic
never opens permission dialogs. Restore tokens live in the local KMSwitcher
configuration directory.

## Required desktop support

The backend checks capabilities rather than distribution names:

- Input Capture portal with pointer capability and exposed-edge barriers.
- Remote Desktop portal with pointer control and absolute pointer motion.
- Screen Cast portal with monitor sources and cursor metadata.
- Matching logical monitor coordinates across capture zones and screen streams.
- The system libei library (`libei` on Fedora, `libei1` on Debian-based
  distributions that provide it) for capture transport.
- PipeWire and the packaged `kms-wayland-cursor` metadata reader.
- An active, unlocked graphical login session reported by logind.

For a source checkout, install the companion's Linux dependencies and the
PipeWire headers (`pipewire-devel` on Fedora or `libpipewire-0.3-dev` on
Debian-based distributions). Install `pkg-config` and build the reader:

```sh
python3 scripts/build-wayland-helper.py companion/kms_companion/kms-wayland-cursor
```

The release build compiles and packages this reader automatically. libei and the
desktop's portal implementations are system components; the companion does not
install or replace a compositor.

## Handoff behavior

Capture barriers follow exposed screen edges. KDE Plasma requires barriers that
span a full monitor edge, so partially exposed edges on offset monitors may be
unavailable. On KDE, the companion immediately releases a capture inside the
configured corner exclusion. Edge pressure, held-key suppression and the
switching cooldown also apply.

The companion arms capture only while its receiver is selected and automatic
switching is enabled. It releases capture on cancellation or inactivity and
disarms before a handoff or when the receiver is deselected. On KDE, the default
shortcut for releasing active capture is **Meta+Shift+Esc**. KDE shows its Input
Capture Started notification when a screen-edge barrier activates. Manual
selection routes USB input through the controller without activating capture.

On arrival, the companion requests the destination position and checks cursor
metadata from the authorized screen stream. A matching coordinate must be
observed in a frame with a fresh monotonic timestamp before the companion sends
success to the controller. A portal method return or a libei acknowledgement is
not accepted as proof of placement. Wrong, hidden, stale or missing cursor
metadata rejects arrival; input remains on the source or follows the controller's
existing eligible-destination retry behavior.

Screen-sharing permission is required to obtain this position feedback. The
reader consumes cursor metadata; it does not inspect, save or transmit video
pixels. The desktop may display its normal screen-sharing indicator while the
permission session is open. **Park pointer after an edge switch** in **Desk
layout** reuses these permissions to move the source pointer after a confirmed
handoff. The companion skips parking if it cannot observe the source pointer
or the pointer moves during confirmation.

When monitors are added, removed, or rearranged, the companion updates the desk
layout from the new capture zones. Switching pauses while the companion refreshes
the edge barriers and rebuilds the cursor-verification streams as needed. It
uses the saved pointer-control grant to reconnect. If the grant needs renewal,
use **Reconnect Wayland switching** in **Desk layout**. The layout keeps updating
while the input-capture session is open.

If a permission session is revoked, the portal restarts, or a verification
stream disconnects outside a display change, use **Reconnect Wayland switching**
to rebuild the sessions. Arrival confirmation requires fresh monotonic cursor
feedback.

## Validation status

Automated checks cover monitor-union barriers, corner exclusion, negative origins,
fresh cursor feedback, rejected arrivals, cancellation while permission is pending,
session revocation, display changes, restore-token rotation and cleanup. Linux
checks use a private D-Bus daemon to exercise request/response ordering and ignore
signals from other senders. The native cursor reader is compiled with warnings
treated as errors, and the real libei transport is tested without a compositor.

These checks do not establish compositor compatibility, screen-stream coordinate
semantics, frame timestamp behavior, end-to-end latency or physical desk handoffs.
The remaining acceptance work is a real GNOME session and a real KDE session,
including mixed scaling, inside-corner handoffs in all four directions, lock/unlock,
monitor unplug/replug, permission revocation and portal restart. Cinnamon Wayland
must likewise be tested on a version that provides all required portals.

Protocol references: [Input Capture](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.InputCapture.html),
[Remote Desktop](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.RemoteDesktop.html),
[Screen Cast](https://flatpak.github.io/xdg-desktop-portal/docs/doc-org.freedesktop.portal.ScreenCast.html),
[libei](https://libinput.pages.freedesktop.org/libei/).
