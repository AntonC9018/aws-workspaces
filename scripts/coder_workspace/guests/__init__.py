"""Guest operating systems supported on workers."""
from coder_workspace.guests.base import BOOT_LEASE_SECONDS, Guest
from coder_workspace.guests.linux import LinuxGuest

GUESTS: dict[str, type[Guest]] = {guest.name: guest for guest in (LinuxGuest,)}

__all__ = ["BOOT_LEASE_SECONDS", "GUESTS", "Guest", "LinuxGuest"]
