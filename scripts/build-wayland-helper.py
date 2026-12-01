"""Build the optional Linux cursor-metadata reader against the system PipeWire ABI."""
from pathlib import Path
import shlex
import subprocess
import sys


def build(destination):
    root = Path(__file__).resolve().parents[1]
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    flags = shlex.split(subprocess.check_output(
        ["pkg-config", "--cflags", "--libs", "libpipewire-0.3"], text=True))
    subprocess.run(["cc", "-std=gnu11", "-Wall", "-Wextra", "-Werror", "-O2",
                    str(root / "companion/native/wayland_cursor.c"), "-o", str(destination), *flags], check=True)


if __name__ == "__main__":
    build(sys.argv[1] if len(sys.argv) > 1 else "build/kms-wayland-cursor")
