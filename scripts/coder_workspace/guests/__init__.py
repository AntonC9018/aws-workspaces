"""Guest operating systems supported on workers."""
from coder_workspace.guests.base import BOOT_LEASE_SECONDS, Guest
from coder_workspace.guests.linux import LinuxGuest
from coder_workspace.guests.windows import WindowsGuest

GUESTS: dict[str, type[Guest]] = {guest.name: guest for guest in (LinuxGuest, WindowsGuest)}

__all__ = ["BOOT_LEASE_SECONDS", "GUESTS", "Guest", "LinuxGuest", "WindowsGuest"]
